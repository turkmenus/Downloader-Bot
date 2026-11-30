from __future__ import annotations

import asyncio
import base64
import html
import json
import re
import time
from typing import Any
from urllib.parse import urlparse, urlunparse

import aiohttp

from config import SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, SPOTIFY_MARKET
from services.logger import logger as logging
from services.media.artist_names import normalize_artist_names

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

    for kind in ("track", "album", "playlist"):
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


async def get_spotify_track(url: str) -> dict[str, Any]:
    parsed = parse_spotify_url(url)
    if not parsed:
        raise SpotifyError("Invalid Spotify URL.")
    kind, spotify_id = parsed
    if kind != "track":
        raise SpotifyError("Send a Spotify track link, not an album or playlist link.")

    canonical_url = strip_spotify_url(url)
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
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
        track_id = parts[-1] if len(parts) >= 3 and parts[-2] == "track" else str(item.get("id") or "").strip()
        if not track_id or not re.fullmatch(r"[A-Za-z0-9]+", track_id):
            continue
        track_title = html.unescape(str(item.get("title") or "Unknown title")).strip()
        raw_subtitle = html.unescape(str(item.get("subtitle") or "")).replace("\xa0", " ").strip()
        artists = normalize_artist_names(raw_subtitle) or raw_subtitle or "Unknown artist"
        duration_ms = item.get("duration")
        duration = round(int(duration_ms) / 1000) if isinstance(duration_ms, (int, float)) and duration_ms > 0 else None
        track_url = f"https://open.spotify.com/track/{track_id}"
        tracks.append(
            {
                "id": f"spotify:{track_id}",
                "spotify_id": track_id,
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


async def get_spotify_playlist(url: str, max_items: int = 500) -> dict[str, Any]:
    parsed = parse_spotify_url(url)
    if not parsed:
        raise SpotifyError("Invalid Spotify URL.")
    kind, spotify_id = parsed
    if kind not in {"playlist", "album"}:
        raise SpotifyError("Expected a Spotify playlist or album link.")

    limit = max(1, int(max_items))
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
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
