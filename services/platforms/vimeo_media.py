from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import parse_qs, urlparse

import aiohttp
import yt_dlp

from services.logger import logger as logging
from services.platforms import CobaltMediaService
from services.platforms.ytdlp_helpers import resolve_downloaded_path, run_ytdlp_download
from utils.cobalt_media import parse_cobalt_media_response
from utils.download_manager import (
    DownloadError as DownloadError,  # noqa: F401
    DownloadMetrics,
)
from utils.http_client import get_http_session

logging = logging.bind(service="vimeo_media")

VIMEO_URL_REGEX = (
    r"(https?://(?:(?:www|m)\.)?vimeo\.com/"
    r"(?:(?:channels/[^/\s]+|groups/[^/\s]+/videos|album/\d+/video|showcase/\d+/video|manage/videos|ondemand/[^/\s]+)/)?"
    r"\d+(?:/[a-fA-F0-9]{6,32})?(?:\?\S*)?"
    r"|https?://player\.vimeo\.com/video/\d+(?:\?\S*)?)"
)

_VIMEO_ID_PATTERNS = (
    re.compile(r"^/video/(\d+)(?:/([a-fA-F0-9]{6,32}))?/?$"),
    re.compile(r"^/(\d+)(?:/([a-fA-F0-9]{6,32}))?/?$"),
    re.compile(r"^/channels/[^/]+/(\d+)(?:/([a-fA-F0-9]{6,32}))?/?$"),
    re.compile(r"^/groups/[^/]+/videos/(\d+)(?:/([a-fA-F0-9]{6,32}))?/?$"),
    re.compile(r"^/(?:album|showcase)/\d+/video/(\d+)(?:/([a-fA-F0-9]{6,32}))?/?$"),
    re.compile(r"^/manage/videos/(\d+)(?:/([a-fA-F0-9]{6,32}))?/?$"),
    re.compile(r"^/ondemand/[^/]+/(\d+)(?:/([a-fA-F0-9]{6,32}))?/?$"),
)

_TRAILING_PUNCTUATION = ".,;:!?)]}>\"'"


def parse_vimeo_url(url: str | None) -> tuple[str, Optional[str]] | None:
    """Return ``(video_id, privacy_hash)`` for a Vimeo page or player embed URL."""
    raw = (url or "").strip().rstrip(_TRAILING_PUNCTUATION)
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except Exception:
        return None

    host = (parsed.netloc or "").lower()
    if host not in {"vimeo.com", "www.vimeo.com", "m.vimeo.com", "player.vimeo.com"}:
        return None

    path = parsed.path or ""
    if "progressive_redirect" in path.lower():
        return None

    query = parse_qs(parsed.query or "")
    query_hash = ((query.get("h") or [""])[0]).strip() or None
    if query_hash and not re.fullmatch(r"[a-fA-F0-9]{6,32}", query_hash):
        query_hash = None

    for pattern in _VIMEO_ID_PATTERNS:
        match = pattern.match(path)
        if match:
            video_id = match.group(1)
            path_hash = match.group(2) if match.lastindex and match.lastindex >= 2 else None
            return video_id, (path_hash or query_hash)

    return None


def strip_vimeo_url(url: str) -> str:
    """Normalize any Vimeo video URL into canonical ``https://vimeo.com/<id>[/<hash>]``."""
    parsed = parse_vimeo_url(url)
    if not parsed:
        return (url or "").strip().rstrip(_TRAILING_PUNCTUATION)
    video_id, privacy_hash = parsed
    if privacy_hash:
        return f"https://vimeo.com/{video_id}/{privacy_hash}"
    return f"https://vimeo.com/{video_id}"


def build_vimeo_player_url(url: str) -> str:
    """Build the embed player URL that yt-dlp can fetch without web login cookies."""
    parsed = parse_vimeo_url(url)
    if not parsed:
        return url
    video_id, privacy_hash = parsed
    if privacy_hash:
        return f"https://player.vimeo.com/video/{video_id}?h={privacy_hash}"
    return f"https://player.vimeo.com/video/{video_id}"


async def fetch_vimeo_oembed(url: str) -> dict[str, Any]:
    """Best-effort fetch of Vimeo oEmbed metadata (title, author, thumbnail)."""
    canonical = strip_vimeo_url(url)
    try:
        session = await get_http_session()
        timeout = aiohttp.ClientTimeout(total=8, connect=4)
        async with session.get(
            "https://vimeo.com/api/oembed.json",
            params={"url": canonical},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=timeout,
        ) as resp:
            if resp.status >= 400:
                return {}
            body = await resp.json(content_type=None)
            return body if isinstance(body, dict) else {}
    except Exception as exc:
        logging.debug("Vimeo oEmbed lookup skipped: url=%s error=%s", canonical, exc)
        return {}


@dataclass
class VimeoMedia:
    url: str
    type: str
    thumb: Optional[str] = None


@dataclass
class VimeoPost:
    id: str
    description: str
    media_list: list[VimeoMedia]
    source_url: Optional[str] = None
    author: Optional[str] = None
    duration: Optional[int] = None
    use_ytdlp: bool = False


def get_vimeo_preview_url(media: Optional[VimeoMedia]) -> Optional[str]:
    if not media:
        return None
    return media.thumb or None


def parse_vimeo_post(
    data: dict,
    *,
    source_url: Optional[str] = None,
    oembed: Optional[dict[str, Any]] = None,
) -> Optional[VimeoPost]:
    parsed = parse_cobalt_media_response(data, allow_multi_tunnel=True, source="vimeo")
    if not parsed:
        return None

    oembed_data = oembed or {}
    oembed_thumb = oembed_data.get("thumbnail_url")
    media_list = [
        VimeoMedia(url=media_url, type=media_type, thumb=thumb or oembed_thumb)
        for media_url, media_type, thumb in parsed.items
    ]

    description = ""
    title = oembed_data.get("title")
    if isinstance(title, str) and title.strip():
        description = title.strip()
    else:
        output = data.get("output")
        if isinstance(output, dict) and isinstance(output.get("metadata"), dict):
            val = output["metadata"].get("title") or output["metadata"].get("description")
            if isinstance(val, str) and val.strip():
                description = val.strip()

    parsed_id = parse_vimeo_url(source_url)
    post_id = (
        parsed_id[0]
        if parsed_id
        else hashlib.blake2s(
            json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8"),
            digest_size=8,
        ).hexdigest()
    )

    author = oembed_data.get("author_name") if isinstance(oembed_data.get("author_name"), str) else None
    raw_duration = oembed_data.get("duration")
    duration = int(raw_duration) if isinstance(raw_duration, (int, float)) and raw_duration > 0 else None

    return VimeoPost(
        id=post_id,
        description=description,
        media_list=media_list,
        source_url=source_url,
        author=author,
        duration=duration,
        use_ytdlp=False,
    )


class VimeoMediaService(CobaltMediaService):
    def __init__(
        self,
        output_dir: str,
        *,
        cobalt_api_url: Optional[str],
        cobalt_api_key: Optional[str],
        fetch_cobalt_data_func: Callable[..., Awaitable[dict | None]],
        retry_async_operation_func: Callable[..., Awaitable[DownloadMetrics | None]],
        youtube_dl_factory: Callable[[dict[str, Any]], Any] = yt_dlp.YoutubeDL,
    ) -> None:
        super().__init__(
            output_dir,
            source="vimeo",
            cobalt_api_url=cobalt_api_url,
            cobalt_api_key=cobalt_api_key,
            fetch_cobalt_data_func=fetch_cobalt_data_func,
            retry_async_operation_func=retry_async_operation_func,
            logger=logging,
            download_error_message="Error downloading Vimeo media: url=%s error=%s",
        )
        self._output_dir = output_dir
        self._youtube_dl_factory = youtube_dl_factory

    def _extract_ytdlp_info_sync(self, url: str) -> Optional[dict[str, Any]]:
        player_url = build_vimeo_player_url(url)
        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 15,
            "http_headers": {"Referer": "https://vimeo.com/"},
        }
        with self._youtube_dl_factory(ydl_opts) as ydl:
            info = ydl.extract_info(player_url, download=False)
        if not isinstance(info, dict):
            return None
        if isinstance(info.get("entries"), list) and info["entries"]:
            first = info["entries"][0]
            if isinstance(first, dict):
                return first
        return info

    def _download_with_ytdlp_sync(self, url: str, filename: str) -> DownloadMetrics:
        os.makedirs(self._output_dir, exist_ok=True)
        expected_path = os.path.join(self._output_dir, filename)
        stem, _ = os.path.splitext(expected_path)
        player_url = build_vimeo_player_url(url)
        started_at = time.perf_counter()
        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "overwrites": True,
            "socket_timeout": 20,
            "retries": 2,
            "fragment_retries": 2,
            "http_headers": {"Referer": "https://vimeo.com/"},
            "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best[ext=mp4]/best",
            "merge_output_format": "mp4",
            "outtmpl": f"{stem}.%(ext)s",
        }
        run_ytdlp_download(self._youtube_dl_factory, player_url, ydl_opts)
        final_path = resolve_downloaded_path(expected_path)
        return DownloadMetrics(
            url=player_url,
            path=final_path,
            size=os.path.getsize(final_path),
            elapsed=time.perf_counter() - started_at,
            used_multipart=False,
            resumed=False,
        )

    def _download_audio_with_ytdlp_sync(
        self,
        url: str,
        base_name: str,
        *,
        max_filesize: Optional[int] = None,
    ) -> DownloadMetrics:
        os.makedirs(self._output_dir, exist_ok=True)
        safe_base = re.sub(r"[^A-Za-z0-9_.-]+", "_", base_name).strip("._") or "vimeo_audio"
        expected_path = os.path.join(self._output_dir, f"{safe_base}.mp3")
        stem, _ = os.path.splitext(expected_path)
        player_url = build_vimeo_player_url(url)
        started_at = time.perf_counter()
        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "overwrites": True,
            "socket_timeout": 20,
            "retries": 2,
            "fragment_retries": 2,
            "http_headers": {"Referer": "https://vimeo.com/"},
            "format": "bestaudio/best",
            "outtmpl": f"{stem}.%(ext)s",
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }
        if max_filesize and max_filesize > 0:
            ydl_opts["max_filesize"] = int(max_filesize)
        run_ytdlp_download(self._youtube_dl_factory, player_url, ydl_opts)
        final_path = resolve_downloaded_path(expected_path)
        return DownloadMetrics(
            url=player_url,
            path=final_path,
            size=os.path.getsize(final_path),
            elapsed=time.perf_counter() - started_at,
            used_multipart=False,
            resumed=False,
        )

    async def download_with_ytdlp(self, url: str, filename: str) -> Optional[DownloadMetrics]:
        try:
            return await asyncio.to_thread(self._download_with_ytdlp_sync, url, filename)
        except Exception as exc:
            logging.error("Error downloading Vimeo video via yt-dlp: url=%s error=%s", url, exc)
            return None

    async def download_audio_with_ytdlp(
        self,
        url: str,
        base_name: str,
        *,
        max_filesize: Optional[int] = None,
    ) -> Optional[DownloadMetrics]:
        try:
            return await asyncio.to_thread(
                self._download_audio_with_ytdlp_sync,
                url,
                base_name,
                max_filesize=max_filesize,
            )
        except Exception as exc:
            logging.error("Error downloading Vimeo audio via yt-dlp: url=%s error=%s", url, exc)
            return None

    async def download_media(
        self,
        url: str,
        filename: str,
        *,
        user_id: Optional[int] = None,
        chat_id: Optional[int] = None,
        request_id: Optional[str] = None,
        size_hint: Optional[int] = None,
        on_queued=None,
        on_progress=None,
        on_retry=None,
    ) -> Optional[DownloadMetrics]:
        if parse_vimeo_url(url) is not None:
            return await self.download_with_ytdlp(url, filename)
        return await super().download_media(
            url,
            filename,
            user_id=user_id,
            chat_id=chat_id,
            request_id=request_id,
            size_hint=size_hint,
            on_queued=on_queued,
            on_progress=on_progress,
            on_retry=on_retry,
        )

    async def fetch_post(self, url: str) -> Optional[VimeoPost]:
        normalized_url = strip_vimeo_url(url)
        oembed = await fetch_vimeo_oembed(normalized_url)

        if self._cobalt_api_url and self._fetch_cobalt_data:
            payload = {
                "url": normalized_url,
                "downloadMode": "auto",
                "videoQuality": "1080",
                "alwaysProxy": False,
                "localProcessing": "disabled",
            }
            data = await self._fetch_cobalt_json(payload)
            if data:
                post = parse_vimeo_post(data, source_url=normalized_url, oembed=oembed)
                if post:
                    return post

        try:
            info = await asyncio.to_thread(self._extract_ytdlp_info_sync, normalized_url)
        except Exception as exc:
            logging.warning("Vimeo yt-dlp fallback failed: url=%s error=%s", normalized_url, exc)
            return None

        if not info:
            return None

        parsed_id = parse_vimeo_url(normalized_url)
        post_id = (
            (parsed_id[0] if parsed_id else None)
            or str(info.get("id") or "").strip()
            or hashlib.blake2s(normalized_url.encode("utf-8"), digest_size=8).hexdigest()
        )
        description = str(
            info.get("title") or oembed.get("title") or info.get("description") or ""
        ).strip()
        thumb = (
            info.get("thumbnail")
            if isinstance(info.get("thumbnail"), str) and info.get("thumbnail")
            else oembed.get("thumbnail_url")
        )
        author = (
            info.get("uploader")
            if isinstance(info.get("uploader"), str) and info.get("uploader")
            else oembed.get("author_name")
        )
        raw_dur = info.get("duration") or oembed.get("duration")
        duration = int(raw_dur) if isinstance(raw_dur, (int, float)) and raw_dur > 0 else None

        return VimeoPost(
            id=post_id,
            description=description,
            media_list=[VimeoMedia(url=normalized_url, type="video", thumb=thumb)],
            source_url=normalized_url,
            author=author,
            duration=duration,
            use_ytdlp=True,
        )
