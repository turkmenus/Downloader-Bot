from __future__ import annotations

import asyncio
import base64
import html
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import aiohttp

from config import OUTPUT_DIR, SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, SPOTIFY_MARKET
from services.logger import logger as logging
from services.media.artist_names import normalize_artist_names
from utils.download_manager import DownloadMetrics, DownloadTooLargeError

logging = logging.bind(service="spotify_media")


class SpotifyError(RuntimeError):
    pass


_token: str | None = None
_token_expires_at = 0.0


def get_high_resolution_spotify_image_url(url: str | None) -> str | None:
    if not url:
        return None
    # Spotify oEmbed returns the 300px album-art rendition. The same immutable
    # image key exposes the native 640px rendition used by the Web API.
    return url.replace("ab67616d00001e02", "ab67616d0000b273")


def parse_spotify_url(url: str) -> tuple[str, str] | None:
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() == "spotify":
        parts = [part for part in re.split(r"[:/]", parsed.path.strip("/")) if part]
    else:
        if parsed.netloc.lower() not in {
            "open.spotify.com",
            "spotify.com",
            "www.spotify.com",
        }:
            return None
        parts = [part for part in parsed.path.strip("/").split("/") if part]

    for kind in ("track", "episode", "album", "playlist", "show"):
        if kind in parts:
            index = parts.index(kind)
            if index + 1 < len(parts) and re.fullmatch(r"[A-Za-z0-9]+", parts[index + 1]):
                return kind, parts[index + 1]
    return None


def strip_spotify_url(url: str) -> str:
    parsed_entity = parse_spotify_url(url)
    if parsed_entity:
        kind, spotify_id = parsed_entity
        return f"https://open.spotify.com/{kind}/{spotify_id}"
    parsed = urlparse(url.strip())
    return urlunparse(("https", parsed.netloc.lower(), parsed.path, "", "", ""))


async def _read_json_response(response: aiohttp.ClientResponse, action: str) -> dict[str, Any]:
    text = await response.text()
    if not text.strip():
        raise SpotifyError(f"Spotify returned an empty response while {action}.")
    try:
        body = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SpotifyError(f"Spotify returned an invalid response while {action}.") from exc
    if not isinstance(body, dict):
        raise SpotifyError(f"Spotify returned an unexpected response while {action}.")
    return body


async def _get_token(session: aiohttp.ClientSession) -> str:
    global _token, _token_expires_at
    if _token and time.time() < _token_expires_at:
        return _token
    if not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
        raise SpotifyError("Spotify API credentials are not configured.")

    credentials = base64.b64encode(
        f"{SPOTIFY_CLIENT_ID}:{SPOTIFY_CLIENT_SECRET}".encode()
    ).decode()
    try:
        async with session.post(
            "https://accounts.spotify.com/api/token",
            headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"grant_type": "client_credentials"},
        ) as response:
            body = await _read_json_response(response, "authorizing")
            if response.status >= 400 or not body.get("access_token"):
                raise SpotifyError("Spotify authorization failed.")
            _token = str(body["access_token"])
            _token_expires_at = time.time() + max(
                60, int(body.get("expires_in", 3600)) - 60
            )
            return _token
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise SpotifyError("Spotify API is unavailable right now.") from exc


def parse_spotify_description(description: str, fallback_title: str) -> dict[str, str]:
    parts = [html.unescape(part.strip()) for part in description.split("·") if part.strip()]
    metadata: dict[str, str] = {}
    if len(parts) >= 2:
        metadata["artists"] = normalize_artist_names(parts[0]) or parts[0]
        metadata["title"] = parts[1]
    elif fallback_title:
        metadata["title"] = html.unescape(fallback_title)
    date = next(
        (part for part in parts if re.fullmatch(r"\d{4}(?:-\d{2}-\d{2})?", part)),
        None,
    )
    if date:
        metadata["date"] = date
    return metadata


async def _get_page_metadata(session: aiohttp.ClientSession, url: str) -> dict[str, str]:
    try:
        async with session.get(url, headers={"User-Agent": "Mozilla/5.0"}) as response:
            if response.status >= 400:
                return {}
            page = await response.text()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return {}

    patterns = (
        r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\'](.*?)["\']',
        r'<meta[^>]+content=["\'](.*?)["\'][^>]+property=["\']og:description["\']',
    )
    for pattern in patterns:
        match = re.search(pattern, page, re.IGNORECASE)
        if match:
            return parse_spotify_description(html.unescape(match.group(1)), "")
    return {}


async def _get_oembed_track(
    session: aiohttp.ClientSession,
    url: str,
    spotify_id: str,
) -> dict[str, Any]:
    try:
        async with session.get(
            "https://open.spotify.com/oembed", params={"url": url}
        ) as response:
            body = await _read_json_response(response, "loading track metadata")
            if response.status >= 400 or not body.get("title"):
                raise SpotifyError("Spotify could not find this track.")
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise SpotifyError("Spotify is unavailable right now.") from exc

    page_metadata = await _get_page_metadata(session, url)
    author_name = str(body.get("author_name") or "").strip()
    artists = normalize_artist_names(page_metadata.get("artists"))
    if not artists and author_name.lower() != "spotify":
        artists = normalize_artist_names(author_name)
    return {
        "id": f"spotify:{spotify_id}",
        "spotify_id": spotify_id,
        # oEmbed is track-scoped; the page description can name the album.
        "title": body["title"],
        "artists": artists or "Unknown artist",
        "album": None,
        "album_artist": None,
        "date": page_metadata.get("date"),
        "duration": None,
        "track_number": None,
        "disc_number": None,
        "thumbnail": get_high_resolution_spotify_image_url(body.get("thumbnail_url")),
        "url": url,
        "source_url": url,
    }


async def _get_embed_episode(
    session: aiohttp.ClientSession,
    spotify_id: str,
) -> dict[str, Any]:
    canonical_url = f"https://open.spotify.com/episode/{spotify_id}"
    embed_url = f"https://open.spotify.com/embed/episode/{spotify_id}"
    try:
        async with session.get(
            embed_url,
            headers={"User-Agent": "Mozilla/5.0"},
        ) as response:
            if response.status >= 400:
                return await _get_oembed_track(session, canonical_url, spotify_id)
            page = await response.text()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return await _get_oembed_track(session, canonical_url, spotify_id)

    match = re.search(
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        page,
        re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return await _get_oembed_track(session, canonical_url, spotify_id)

    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError:
        return await _get_oembed_track(session, canonical_url, spotify_id)

    state_data = (
        payload.get("props", {})
        .get("pageProps", {})
        .get("state", {})
        .get("data", {})
    )
    entity = state_data.get("entity") if isinstance(state_data, dict) else None
    if not isinstance(entity, dict) or not (entity.get("title") or entity.get("name")):
        return await _get_oembed_track(session, canonical_url, spotify_id)

    title = html.unescape(str(entity.get("title") or entity.get("name") or "Unknown episode")).strip()
    show_name = html.unescape(str(entity.get("subtitle") or "")).replace("\xa0", " ").strip()
    artists = normalize_artist_names(show_name) or show_name or "Spotify Podcast"

    duration_ms = entity.get("duration")
    duration = (
        round(int(duration_ms) / 1000)
        if isinstance(duration_ms, (int, float)) and duration_ms > 0
        else None
    )

    release_date = None
    raw_release = entity.get("releaseDate")
    if isinstance(raw_release, dict) and isinstance(raw_release.get("isoString"), str):
        release_date = raw_release["isoString"][:10]
    elif isinstance(raw_release, str):
        release_date = raw_release[:10]

    direct_audio_urls: list[str] = []
    dafo = state_data.get("defaultAudioFileObject") if isinstance(state_data, dict) else None
    if isinstance(dafo, dict):
        passthrough_url = str(dafo.get("passthroughUrl") or "").strip()
        if passthrough_url.startswith(("http://", "https://")):
            direct_audio_urls.append(passthrough_url)
        raw_urls = dafo.get("url")
        if isinstance(raw_urls, list):
            for candidate in raw_urls:
                if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
                    if candidate not in direct_audio_urls:
                        direct_audio_urls.append(candidate)

    return {
        "id": f"spotify:episode:{spotify_id}",
        "spotify_id": spotify_id,
        "kind": "episode",
        "title": title,
        "artists": artists,
        "album": show_name or None,
        "album_artist": artists,
        "date": release_date,
        "duration": duration,
        "track_number": None,
        "disc_number": None,
        "thumbnail": _extract_embed_cover_url(entity),
        "url": canonical_url,
        "source_url": canonical_url,
        "direct_audio_urls": direct_audio_urls,
    }


async def get_spotify_track(url: str) -> dict[str, Any]:
    parsed = parse_spotify_url(url)
    if not parsed:
        raise SpotifyError("Invalid Spotify URL.")
    kind, spotify_id = parsed
    if kind not in {"track", "episode"}:
        raise SpotifyError("Send a Spotify track or episode link, not an album or playlist link.")

    canonical_url = strip_spotify_url(url)
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        if kind == "episode":
            return await _get_embed_episode(session, spotify_id)

        if not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
            return await _get_oembed_track(session, canonical_url, spotify_id)

        try:
            token = await _get_token(session)
        except SpotifyError as exc:
            logging.warning(
                "Spotify authorization failed; using oEmbed fallback: error=%s",
                exc,
            )
            return await _get_oembed_track(session, canonical_url, spotify_id)
        try:
            async with session.get(
                f"https://api.spotify.com/v1/tracks/{spotify_id}",
                headers={"Authorization": f"Bearer {token}"},
                params={"market": SPOTIFY_MARKET or "UA"},
            ) as response:
                if response.status in {401, 403, 429}:
                    logging.debug(
                        "Spotify catalog metadata unavailable; continuing with oEmbed fallback: status=%s",
                        response.status,
                    )
                    return await _get_oembed_track(session, canonical_url, spotify_id)
                body = await _read_json_response(response, "loading track metadata")
                if response.status >= 400:
                    raise SpotifyError("Spotify could not find this track in the configured market.")
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise SpotifyError("Spotify API is unavailable right now.") from exc

    artists = normalize_artist_names(body.get("artists"))
    album = body.get("album") or {}
    album_artists = normalize_artist_names(album.get("artists"))
    images = album.get("images") or []
    return {
        "id": f"spotify:{spotify_id}",
        "spotify_id": spotify_id,
        "title": body.get("name") or "Unknown title",
        "artists": artists or "Unknown artist",
        "album": album.get("name"),
        "album_artist": album_artists or artists,
        "date": album.get("release_date"),
        "duration": round((body.get("duration_ms") or 0) / 1000) or None,
        "track_number": body.get("track_number"),
        "disc_number": body.get("disc_number"),
        "thumbnail": images[0].get("url") if images else None,
        "url": canonical_url,
        "source_url": canonical_url,
    }


def _extract_embed_cover_url(entity: dict[str, Any]) -> str | None:
    related_art = entity.get("relatedEntityCoverArt")
    if isinstance(related_art, list):
        best_url = None
        best_area = -1
        for item in related_art:
            if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"]:
                area = int(item.get("maxWidth") or 0) * int(item.get("maxHeight") or 0)
                if area >= best_area:
                    best_area = area
                    best_url = item["url"]
        if best_url:
            return get_high_resolution_spotify_image_url(best_url)
    cover_art = entity.get("coverArt")
    if isinstance(cover_art, dict):
        sources = cover_art.get("sources")
        if isinstance(sources, list):
            for item in sources:
                if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"]:
                    return get_high_resolution_spotify_image_url(item["url"])
    visual = entity.get("visualIdentity")
    if isinstance(visual, dict):
        images = visual.get("image")
        if isinstance(images, list):
            best_url = None
            best_area = -1
            for item in images:
                if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"]:
                    area = int(item.get("maxWidth") or 0) * int(item.get("maxHeight") or 0)
                    if area >= best_area:
                        best_area = area
                        best_url = item["url"]
            if best_url:
                return get_high_resolution_spotify_image_url(best_url)
    return None


async def _get_embed_collection(
    session: aiohttp.ClientSession,
    kind: str,
    spotify_id: str,
    max_items: int,
) -> dict[str, Any]:
    embed_url = f"https://open.spotify.com/embed/{kind}/{spotify_id}"
    try:
        async with session.get(
            embed_url,
            headers={"User-Agent": "Mozilla/5.0"},
        ) as response:
            if response.status >= 400:
                raise SpotifyError(f"Spotify could not find this {kind}.")
            page = await response.text()
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise SpotifyError("Spotify is unavailable right now.") from exc

    match = re.search(
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        page,
        re.IGNORECASE | re.DOTALL,
    )
    if not match:
        raise SpotifyError(f"Spotify could not load this {kind}.")

    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise SpotifyError(f"Spotify returned invalid data for this {kind}.") from exc

    entity = (
        payload.get("props", {})
        .get("pageProps", {})
        .get("state", {})
        .get("data", {})
        .get("entity", {})
    )
    if not isinstance(entity, dict):
        raise SpotifyError(f"Spotify could not load this {kind}.")

    collection_title = (
        str(entity.get("name") or entity.get("title") or "").strip()
        or f"Spotify {kind.title()}"
    )
    cover_url = _extract_embed_cover_url(entity)
    release_date = None
    raw_release = entity.get("releaseDate")
    if isinstance(raw_release, dict) and isinstance(raw_release.get("isoString"), str):
        release_date = raw_release["isoString"][:10]
    elif isinstance(raw_release, str):
        release_date = raw_release[:10]

    raw_tracks = entity.get("trackList") or []
    if not isinstance(raw_tracks, list) or not raw_tracks:
        raise SpotifyError(f"No playable tracks found in this Spotify {kind}.")

    limit = max(1, int(max_items))
    tracks: list[dict[str, Any]] = []
    for index, item in enumerate(raw_tracks, start=1):
        if not isinstance(item, dict):
            continue
        uri = str(item.get("uri") or "").strip()
        parts = uri.split(":")
        item_kind = "track"
        if len(parts) >= 3 and parts[-2] in {"track", "episode"}:
            item_kind = parts[-2]
            track_id = parts[-1]
        else:
            track_id = str(item.get("id") or "").strip()
        if not track_id or not re.fullmatch(r"[A-Za-z0-9]+", track_id):
            continue
        track_title = html.unescape(str(item.get("title") or "Unknown title")).strip()
        raw_subtitle = html.unescape(str(item.get("subtitle") or "")).replace("\xa0", " ").strip()
        artists = normalize_artist_names(raw_subtitle) or raw_subtitle or "Unknown artist"
        duration_ms = item.get("duration")
        duration = round(int(duration_ms) / 1000) if isinstance(duration_ms, (int, float)) and duration_ms > 0 else None
        track_url = f"https://open.spotify.com/{item_kind}/{track_id}"
        tracks.append(
            {
                "id": f"spotify:{item_kind}:{track_id}" if item_kind == "episode" else f"spotify:{track_id}",
                "spotify_id": track_id,
                "kind": item_kind,
                "title": track_title,
                "artists": artists,
                "album": collection_title if kind == "album" else None,
                "album_artist": artists if kind == "album" else None,
                "date": release_date,
                "duration": duration,
                "track_number": index,
                "disc_number": 1,
                "thumbnail": cover_url,
                "url": track_url,
                "source_url": track_url,
                "needs_fetch": item_kind == "episode",
            }
        )
        if len(tracks) >= limit:
            break

    if not tracks:
        raise SpotifyError(f"No playable tracks found in this Spotify {kind}.")

    return {
        "id": f"spotify:{kind}:{spotify_id}",
        "spotify_id": spotify_id,
        "kind": kind,
        "title": collection_title,
        "thumbnail": cover_url,
        "tracks": tracks,
        "total_count": len(raw_tracks),
    }


async def _get_show_collection(
    session: aiohttp.ClientSession,
    spotify_id: str,
    max_items: int,
) -> dict[str, Any]:
    limit = max(1, int(max_items))
    show_title = "Spotify Podcast"
    cover_url: str | None = None
    episode_ids: list[str] = []

    try:
        async with session.get(
            f"https://open.spotify.com/embed/show/{spotify_id}",
            headers={"User-Agent": "Mozilla/5.0"},
        ) as resp:
            if resp.status < 400:
                embed_html = await resp.text()
                m = re.search(
                    r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
                    embed_html,
                    re.IGNORECASE | re.DOTALL,
                )
                if m:
                    payload = json.loads(m.group(1))
                    ent = (
                        payload.get("props", {})
                        .get("pageProps", {})
                        .get("state", {})
                        .get("data", {})
                        .get("entity", {})
                    )
                    if isinstance(ent, dict):
                        subtitle = html.unescape(str(ent.get("subtitle") or "")).strip()
                        if subtitle:
                            show_title = subtitle
                        cover_url = _extract_embed_cover_url(ent)
                        ep_id = str(ent.get("id") or "").strip()
                        if ep_id and re.fullmatch(r"[A-Za-z0-9]+", ep_id):
                            episode_ids.append(ep_id)
    except Exception:
        pass

    try:
        async with session.get(
            f"https://open.spotify.com/show/{spotify_id}",
            headers={"User-Agent": "Mozilla/5.0"},
        ) as resp:
            if resp.status < 400:
                show_html = await resp.text()
                title_match = re.search(
                    r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\'](.*?)["\']',
                    show_html,
                    re.IGNORECASE,
                )
                if title_match and title_match.group(1).strip():
                    show_title = html.unescape(title_match.group(1).strip())
                for ep_id in re.findall(r"/episode/([A-Za-z0-9]{22})", show_html):
                    if ep_id not in episode_ids:
                        episode_ids.append(ep_id)
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        if not episode_ids:
            raise SpotifyError("Spotify is unavailable right now.") from exc

    if not episode_ids:
        raise SpotifyError("No playable episodes found in this Spotify show.")

    tracks: list[dict[str, Any]] = []
    for index, ep_id in enumerate(episode_ids[:limit], start=1):
        ep_url = f"https://open.spotify.com/episode/{ep_id}"
        tracks.append(
            {
                "id": f"spotify:episode:{ep_id}",
                "spotify_id": ep_id,
                "kind": "episode",
                "title": f"{show_title} #{index}",
                "artists": show_title,
                "album": show_title,
                "album_artist": show_title,
                "date": None,
                "duration": None,
                "track_number": index,
                "disc_number": 1,
                "thumbnail": cover_url,
                "url": ep_url,
                "source_url": ep_url,
                "needs_fetch": True,
            }
        )

    return {
        "id": f"spotify:show:{spotify_id}",
        "spotify_id": spotify_id,
        "kind": "show",
        "title": show_title,
        "thumbnail": cover_url,
        "tracks": tracks,
        "total_count": len(episode_ids),
    }


def _normalize_match_text(value: str | None) -> str:
    return re.sub(r"[^a-z0-9çğıöşüа-яё]+", " ", (value or "").lower()).strip()


async def find_podcast_rss_audio_url(
    show_name: str | None,
    episode_title: str | None,
) -> str | None:
    """Resolve a direct MP3/M4A enclosure URL from a podcast's public RSS feed via Apple iTunes Search."""
    query = (show_name or "").strip() or (episode_title or "").strip()
    if not query:
        return None
    target_norm = _normalize_match_text(episode_title)
    target_tokens = set(target_norm.split())
    if not target_tokens:
        return None

    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                "https://itunes.apple.com/search",
                params={"media": "podcast", "entity": "podcast", "term": query, "limit": 5},
                headers={"User-Agent": "Mozilla/5.0"},
            ) as resp:
                if resp.status >= 400:
                    return None
                data = json.loads(await resp.text())
            feed_urls = [
                str(item.get("feedUrl") or "").strip()
                for item in (data.get("results") or [])
                if isinstance(item, dict) and str(item.get("feedUrl") or "").startswith(("http://", "https://"))
            ]
            for feed_url in feed_urls[:3]:
                try:
                    async with session.get(feed_url, headers={"User-Agent": "Mozilla/5.0"}) as feed_resp:
                        if feed_resp.status >= 400:
                            continue
                        xml_text = await feed_resp.text()
                    root = ET.fromstring(xml_text)
                except Exception:
                    continue

                best_url: str | None = None
                best_score = 0.0
                for item in root.findall(".//item"):
                    enclosure = item.find("enclosure")
                    enc_url = enclosure.attrib.get("url") if enclosure is not None else None
                    if not enc_url or not enc_url.startswith(("http://", "https://")):
                        continue
                    item_title = _normalize_match_text(item.findtext("title"))
                    if not item_title:
                        continue
                    if item_title == target_norm:
                        return enc_url
                    item_tokens = set(item_title.split())
                    overlap = len(target_tokens & item_tokens) / max(1, len(target_tokens))
                    if overlap > best_score:
                        best_score = overlap
                        best_url = enc_url
                if best_url and best_score >= 0.65:
                    return best_url
    except Exception as exc:
        logging.debug("Podcast RSS lookup failed: show=%s error=%s", show_name, exc)
    return None


def _is_mp3_bytes(header: bytes, content_type: str, url: str) -> bool:
    if header.startswith(b"ID3") or (len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0):
        return True
    if "audio/mpeg" in content_type.lower():
        return True
    return url.lower().split("?", 1)[0].endswith(".mp3")


async def download_direct_audio_as_mp3(
    urls: list[str],
    base_name: str,
    *,
    output_dir: str = OUTPUT_DIR,
    max_file_size: int = 2000 * 1024 * 1024,
) -> DownloadMetrics | None:
    """Download a direct podcast/episode audio URL and ensure an MP3 output file."""
    valid_urls = [u for u in urls if isinstance(u, str) and u.startswith(("http://", "https://"))]
    if not valid_urls:
        return None

    os.makedirs(output_dir, exist_ok=True)
    safe_base = re.sub(r"[^A-Za-z0-9_.-]+", "_", base_name).strip("._") or "spotify_episode"
    raw_path = Path(output_dir) / f"{safe_base}_{int(time.time() * 1000)}.raw"
    mp3_path = Path(output_dir) / f"{safe_base}_{int(time.time() * 1000)}.mp3"
    started = time.monotonic()

    timeout = aiohttp.ClientTimeout(total=300, connect=20)
    chosen_url: str | None = None
    content_type = ""
    header_bytes = b""

    async with aiohttp.ClientSession(timeout=timeout) as session:
        for url in valid_urls:
            try:
                async with session.get(url, headers={"User-Agent": "Mozilla/5.0"}) as resp:
                    if resp.status >= 400:
                        continue
                    declared = resp.content_length
                    if declared and declared >= max_file_size:
                        raise DownloadTooLargeError(declared, max_file_size)
                    content_type = resp.headers.get("Content-Type", "")
                    total = 0
                    first_chunk = True
                    with open(raw_path, "wb") as out_f:
                        async for chunk in resp.content.iter_chunked(256 * 1024):
                            if not chunk:
                                continue
                            if first_chunk:
                                header_bytes = chunk[:16]
                                first_chunk = False
                            total += len(chunk)
                            if total >= max_file_size:
                                out_f.close()
                                raw_path.unlink(missing_ok=True)
                                raise DownloadTooLargeError(total, max_file_size)
                            out_f.write(chunk)
                    if total > 0:
                        chosen_url = url
                        break
                    raw_path.unlink(missing_ok=True)
            except DownloadTooLargeError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                logging.debug("Direct audio candidate failed: url=%s error=%s", url[:80], exc)
                raw_path.unlink(missing_ok=True)
                continue

    if not chosen_url or not raw_path.exists():
        return None

    try:
        if _is_mp3_bytes(header_bytes, content_type, chosen_url):
            raw_path.replace(mp3_path)
        else:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(raw_path),
                "-vn",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "128k",
                str(mp3_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=240)
            raw_path.unlink(missing_ok=True)
            if proc.returncode != 0 or not mp3_path.exists() or mp3_path.stat().st_size == 0:
                logging.warning(
                    "ffmpeg episode transcode failed: rc=%s err=%s",
                    proc.returncode,
                    (stderr or b"").decode("utf-8", errors="ignore")[:300],
                )
                mp3_path.unlink(missing_ok=True)
                return None

        final_size = mp3_path.stat().st_size
        if final_size >= max_file_size:
            mp3_path.unlink(missing_ok=True)
            raise DownloadTooLargeError(final_size, max_file_size)

        return DownloadMetrics(
            url=chosen_url,
            path=str(mp3_path),
            size=final_size,
            elapsed=max(0.01, time.monotonic() - started),
            used_multipart=False,
            resumed=False,
        )
    except DownloadTooLargeError:
        raw_path.unlink(missing_ok=True)
        mp3_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        logging.warning("Direct episode audio processing failed: error=%s", exc)
        raw_path.unlink(missing_ok=True)
        mp3_path.unlink(missing_ok=True)
        return None


async def get_spotify_playlist(url: str, max_items: int = 500) -> dict[str, Any]:
    parsed = parse_spotify_url(url)
    if not parsed:
        raise SpotifyError("Invalid Spotify URL.")
    kind, spotify_id = parsed
    if kind not in {"playlist", "album", "show"}:
        raise SpotifyError("Expected a Spotify playlist, album, or show link.")

    limit = max(1, int(max_items))
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        if kind == "show":
            return await _get_show_collection(session, spotify_id, limit)

        if not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
            return await _get_embed_collection(session, kind, spotify_id, limit)

        try:
            token = await _get_token(session)
        except SpotifyError as exc:
            logging.warning(
                "Spotify authorization failed for %s; using embed fallback: error=%s",
                kind,
                exc,
            )
            return await _get_embed_collection(session, kind, spotify_id, limit)

        endpoint = (
            f"https://api.spotify.com/v1/playlists/{spotify_id}"
            if kind == "playlist"
            else f"https://api.spotify.com/v1/albums/{spotify_id}"
        )
        try:
            async with session.get(
                endpoint,
                headers={"Authorization": f"Bearer {token}"},
                params={"market": SPOTIFY_MARKET or "UA"},
            ) as response:
                if response.status in {401, 403, 404, 429}:
                    return await _get_embed_collection(session, kind, spotify_id, limit)
                body = await _read_json_response(response, f"loading {kind} metadata")
                if response.status >= 400:
                    return await _get_embed_collection(session, kind, spotify_id, limit)
        except (aiohttp.ClientError, asyncio.TimeoutError, SpotifyError):
            return await _get_embed_collection(session, kind, spotify_id, limit)

        collection_title = str(body.get("name") or f"Spotify {kind.title()}").strip()
        images = body.get("images") or []
        cover_url = images[0].get("url") if images and isinstance(images[0], dict) else None
        tracks_container = body.get("tracks") or {}
        raw_items = list(tracks_container.get("items") or []) if isinstance(tracks_container, dict) else []
        if not raw_items:
            return await _get_embed_collection(session, kind, spotify_id, limit)

        next_url = tracks_container.get("next") if isinstance(tracks_container, dict) else None
        while isinstance(next_url, str) and next_url and len(raw_items) < limit:
            try:
                async with session.get(
                    next_url,
                    headers={"Authorization": f"Bearer {token}"},
                ) as next_resp:
                    if next_resp.status >= 400:
                        break
                    next_body = await _read_json_response(next_resp, f"loading {kind} page")
                    page_items = next_body.get("items")
                    if not isinstance(page_items, list) or not page_items:
                        break
                    raw_items.extend(page_items)
                    next_url = next_body.get("next")
            except (aiohttp.ClientError, asyncio.TimeoutError, SpotifyError):
                break

        tracks: list[dict[str, Any]] = []
        album_release_date = body.get("release_date") if kind == "album" else None
        album_artists = normalize_artist_names(body.get("artists")) if kind == "album" else None

        for index, raw_item in enumerate(raw_items, start=1):
            if not isinstance(raw_item, dict):
                continue
            track_obj = raw_item.get("track") if kind == "playlist" else raw_item
            if not isinstance(track_obj, dict):
                continue
            track_id = str(track_obj.get("id") or "").strip()
            if not track_id or not re.fullmatch(r"[A-Za-z0-9]+", track_id):
                continue
            artists = normalize_artist_names(track_obj.get("artists")) or album_artists or "Unknown artist"
            track_album = (track_obj.get("album") or {}) if kind == "playlist" else body
            t_images = track_album.get("images") or []
            t_thumb = t_images[0].get("url") if t_images and isinstance(t_images[0], dict) else cover_url
            track_url = f"https://open.spotify.com/track/{track_id}"
            tracks.append(
                {
                    "id": f"spotify:{track_id}",
                    "spotify_id": track_id,
                    "title": track_obj.get("name") or "Unknown title",
                    "artists": artists,
                    "album": track_album.get("name") or (collection_title if kind == "album" else None),
                    "album_artist": normalize_artist_names(track_album.get("artists")) or artists,
                    "date": track_album.get("release_date") or album_release_date,
                    "duration": round((track_obj.get("duration_ms") or 0) / 1000) or None,
                    "track_number": track_obj.get("track_number") or index,
                    "disc_number": track_obj.get("disc_number") or 1,
                    "thumbnail": t_thumb,
                    "url": track_url,
                    "source_url": track_url,
                }
            )
            if len(tracks) >= limit:
                break

        if not tracks:
            return await _get_embed_collection(session, kind, spotify_id, limit)

        total_count = int(tracks_container.get("total") or len(raw_items) or len(tracks))
        return {
            "id": f"spotify:{kind}:{spotify_id}",
            "spotify_id": spotify_id,
            "kind": kind,
            "title": collection_title,
            "thumbnail": cover_url,
            "tracks": tracks,
            "total_count": total_count,
        }
