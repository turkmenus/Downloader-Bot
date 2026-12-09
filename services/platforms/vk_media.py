from __future__ import annotations

import asyncio
from collections import OrderedDict
import glob
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Optional
from urllib.parse import parse_qs, urlparse

import yt_dlp

from services.logger import logger as logging
from services.platforms import CobaltMediaService
from services.platforms.ytdlp_helpers import resolve_downloaded_path, run_ytdlp_download
from utils.cobalt_media import parse_cobalt_media_response
from utils.download_manager import (
    DownloadConfig,
    DownloadError as DownloadError,  # noqa: F401
    DownloadMetrics,
    DownloadProgress,
    ProgressCallback,
    ResilientDownloader,
)

logging = logging.bind(service="vk_media")

_VK_HOSTS = frozenset(
    {
        "vkvideo.ru",
        "www.vkvideo.ru",
        "m.vkvideo.ru",
        "vk.com",
        "www.vk.com",
        "m.vk.com",
        "vk.ru",
        "www.vk.ru",
        "m.vk.ru",
    }
)

VK_URL_REGEX = (
    r"(https?://(?:(?:www|m)\.)?(?:vkvideo\.ru|vk\.com|vk\.ru)/"
    r"(?:(?:(?:video/)?playlist/[^/\s]+/)?(?:video|clip)-?\d+_\d+(?:_[A-Za-z0-9]+)?(?:\?\S*)?"
    r"|video_ext\.php\?\S+"
    r"|[^\s?]*\?[^\s#]*\bz=(?:video|clip)-?\d+_\d+[^\s#]*))"
)

_VK_PATH_RE = re.compile(
    r"^/(?:(?:video/)?playlist/[^/]+/)?(video|clip)(-?\d+_\d+)(?:_([A-Za-z0-9]{6,64}))?/?$",
    re.IGNORECASE,
)
_VK_Z_PARAM_RE = re.compile(
    r"^(video|clip)(-?\d+_\d+)(?:/([A-Za-z0-9]{6,64}))?",
    re.IGNORECASE,
)
_VK_ACCESS_KEY_RE = re.compile(r"^[A-Za-z0-9]{6,64}$")
_TRAILING_PUNCTUATION = ".,;:!?)]}>\"'"


def _valid_access_key(value: str | None) -> Optional[str]:
    cleaned = (value or "").strip()
    if cleaned and _VK_ACCESS_KEY_RE.fullmatch(cleaned):
        return cleaned
    return None


def parse_vk_url(url: str | None) -> tuple[str, str, Optional[str]] | None:
    """Return ``(kind, vk_id, access_key)`` for a VK / VK Video URL.

    ``kind`` is ``"video"`` or ``"clip"``; ``vk_id`` is ``"<owner_id>_<item_id>"``.
    """
    raw = (url or "").strip().rstrip(_TRAILING_PUNCTUATION)
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except Exception:
        return None

    host = (parsed.netloc or "").lower()
    if host not in _VK_HOSTS:
        return None

    path = parsed.path or ""
    query = parse_qs(parsed.query or "")

    # 1. Embedded player: /video_ext.php?oid=-12345&id=67890[&hash=...]
    if path.rstrip("/").lower() == "/video_ext.php":
        oid = ((query.get("oid") or [""])[0]).strip()
        vid = ((query.get("id") or [""])[0]).strip()
        if re.fullmatch(r"-?\d+", oid) and re.fullmatch(r"\d+", vid):
            access_key = _valid_access_key((query.get("hash") or [""])[0])
            return "video", f"{oid}_{vid}", access_key
        return None

    # 2. Direct / playlist video or clip path: /video-123_456, /clip-123_456, /playlist/.../video-123_456
    match = _VK_PATH_RE.match(path)
    if match:
        kind = match.group(1).lower()
        vk_id = match.group(2)
        path_key = _valid_access_key(match.group(3))
        query_key = _valid_access_key(
            (query.get("access_key") or query.get("list") or [""])[0]
        )
        return kind, vk_id, (path_key or query_key)

    # 3. Query parameter ?z=video-123_456 or ?z=clip-123_456 (from wall/feed links)
    z_value = ((query.get("z") or [""])[0]).strip()
    if z_value:
        z_match = _VK_Z_PARAM_RE.match(z_value)
        if z_match:
            kind = z_match.group(1).lower()
            vk_id = z_match.group(2)
            z_key = _valid_access_key(z_match.group(3))
            return kind, vk_id, z_key

    return None


def strip_vk_url(url: str) -> str:
    """Normalize any VK / VK Video URL into canonical ``https://vkvideo.ru/<kind><owner>_<id>``."""
    parsed = parse_vk_url(url)
    if not parsed:
        return (url or "").strip().rstrip(_TRAILING_PUNCTUATION)
    kind, vk_id, access_key = parsed
    base = f"https://vkvideo.ru/{kind}{vk_id}"
    if access_key:
        return f"{base}?list={access_key}"
    return base


@dataclass
class VkMedia:
    url: str
    type: str
    thumb: Optional[str] = None
    headers: Optional[dict[str, str]] = None


@dataclass
class VkPost:
    id: str
    description: str
    media_list: list[VkMedia]
    source_url: Optional[str] = None
    author: Optional[str] = None
    duration: Optional[int] = None
    use_ytdlp: bool = False


def get_vk_preview_url(media: Optional[VkMedia]) -> Optional[str]:
    if not media:
        return None
    return media.thumb or None


def parse_vk_post(
    data: dict,
    *,
    source_url: Optional[str] = None,
) -> Optional[VkPost]:
    parsed = parse_cobalt_media_response(data, allow_multi_tunnel=True, source="vk")
    if not parsed:
        return None

    media_list = [
        VkMedia(url=media_url, type=media_type, thumb=thumb)
        for media_url, media_type, thumb in parsed.items
    ]

    description = ""
    output = data.get("output")
    if isinstance(output, dict) and isinstance(output.get("metadata"), dict):
        val = output["metadata"].get("title") or output["metadata"].get("description")
        if isinstance(val, str) and val.strip():
            description = val.strip()

    parsed_id = parse_vk_url(source_url)
    post_id = (
        f"{parsed_id[0]}{parsed_id[1]}"
        if parsed_id
        else hashlib.blake2s(
            json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8"),
            digest_size=8,
        ).hexdigest()
    )

    return VkPost(
        id=post_id,
        description=description,
        media_list=media_list,
        source_url=source_url,
        use_ytdlp=False,
    )


def _resolve_vk_max_height(video_quality: Optional[str]) -> int:
    quality = (video_quality or "best").strip().lower()
    if quality == "saver":
        return 480
    if quality == "balanced":
        return 720
    return 1080


def _select_direct_progressive_format(
    info: dict[str, Any],
    *,
    max_height: int = 1080,
) -> Optional[tuple[str, dict[str, str]]]:
    """Select the highest progressive muxed MP4 URL and its signed HTTP headers from yt-dlp VK formats."""
    formats = info.get("formats")
    if not isinstance(formats, list):
        return None

    candidates: list[tuple[int, str, dict[str, str]]] = []
    for item in formats:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            continue
        protocol = (item.get("protocol") or "").lower()
        if protocol and protocol not in {"http", "https"}:
            continue
        fmt_id = str(item.get("format_id") or "").lower()
        ext = (item.get("ext") or "").lower()
        vcodec = (item.get("vcodec") or "").lower()
        acodec = (item.get("acodec") or "").lower()
        is_progressive_url = fmt_id.startswith("url")
        if not is_progressive_url:
            if ext != "mp4" or vcodec == "none" or acodec == "none":
                continue
        raw_height = item.get("height")
        height = int(raw_height) if isinstance(raw_height, (int, float)) else 0
        if height <= 0 and is_progressive_url:
            m = re.search(r"(\d+)", fmt_id)
            if m:
                height = int(m.group(1))
        raw_headers = item.get("http_headers")
        headers: dict[str, str] = (
            {str(k): str(v) for k, v in raw_headers.items() if v is not None}
            if isinstance(raw_headers, dict)
            else {}
        )
        headers.setdefault("Referer", "https://vkvideo.ru/")
        candidates.append((height, url, headers))

    if not candidates:
        return None

    within_limit = [c for c in candidates if c[0] <= max_height]
    chosen = max(within_limit, key=lambda c: c[0]) if within_limit else min(candidates, key=lambda c: c[0])
    return chosen[1], chosen[2]


def _select_direct_progressive_url(
    info: dict[str, Any],
    *,
    max_height: int = 1080,
) -> Optional[str]:
    """Select the highest progressive muxed MP4 URL from yt-dlp VK formats."""
    selected = _select_direct_progressive_format(info, max_height=max_height)
    return selected[0] if selected else None


class VkMediaService(CobaltMediaService):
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
            source="vk",
            cobalt_api_url=cobalt_api_url,
            cobalt_api_key=cobalt_api_key,
            fetch_cobalt_data_func=fetch_cobalt_data_func,
            retry_async_operation_func=retry_async_operation_func,
            logger=logging,
            download_error_message="Error downloading VK media: url=%s error=%s",
            download_headers={"Referer": "https://vkvideo.ru/"},
        )
        self._downloader = ResilientDownloader(
            output_dir,
            config=DownloadConfig(
                chunk_size=512 * 1024,
                multipart_threshold=8 * 1024 * 1024,
                max_part_size=8 * 1024 * 1024,
                max_workers=12,
                max_retries=5,
                retry_backoff=0.8,
            ),
            source="vk",
        )
        self._output_dir = output_dir
        self._youtube_dl_factory = youtube_dl_factory
        self._url_headers: OrderedDict[str, dict[str, str]] = OrderedDict()

    def _remember_url_headers(self, url: str, headers: dict[str, str]) -> None:
        self._url_headers[url] = dict(headers)
        self._url_headers.move_to_end(url)
        while len(self._url_headers) > 64:
            self._url_headers.popitem(last=False)

    @staticmethod
    def _cleanup_ytdlp_partials(stem: str) -> None:
        for path in glob.glob(f"{glob.escape(stem)}*.part*"):
            try:
                os.remove(path)
            except OSError:
                pass

    def _extract_ytdlp_info_sync(self, url: str) -> Optional[dict[str, Any]]:
        target_url = strip_vk_url(url)
        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 20,
            "http_headers": {"Referer": "https://vkvideo.ru/"},
        }
        with self._youtube_dl_factory(ydl_opts) as ydl:
            info = ydl.extract_info(target_url, download=False)
        if not isinstance(info, dict):
            return None
        if isinstance(info.get("entries"), list) and info["entries"]:
            first = info["entries"][0]
            if isinstance(first, dict):
                return first
        return info

    def _download_with_ytdlp_sync(
        self,
        url: str,
        filename: str,
        *,
        progress_callback: Optional[Callable[[DownloadProgress], None]] = None,
    ) -> DownloadMetrics:
        os.makedirs(self._output_dir, exist_ok=True)
        expected_path = os.path.join(self._output_dir, filename)
        stem, _ = os.path.splitext(expected_path)
        target_url = strip_vk_url(url)
        started_at = time.perf_counter()
        last_emit = 0.0

        def _progress_hook(status: dict[str, Any]) -> None:
            nonlocal last_emit
            if progress_callback is None:
                return
            state = status.get("status")
            if state not in {"downloading", "finished"}:
                return
            now = time.monotonic()
            done = state == "finished"
            if not done and now - last_emit < 1.0:
                return
            downloaded = int(status.get("downloaded_bytes") or 0)
            total = int(status.get("total_bytes") or status.get("total_bytes_estimate") or 0)
            elapsed = max(0.001, time.perf_counter() - started_at)
            speed = float(status.get("speed") or (downloaded / elapsed if downloaded > 0 else 0.0))
            eta_raw = status.get("eta")
            eta = float(eta_raw) if isinstance(eta_raw, (int, float)) and eta_raw >= 0 else None
            progress_callback(
                DownloadProgress(
                    downloaded_bytes=max(0, downloaded),
                    total_bytes=max(0, total),
                    elapsed=elapsed,
                    speed_bps=max(0.0, speed),
                    eta_seconds=eta,
                    done=done,
                )
            )
            last_emit = now

        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "overwrites": True,
            "socket_timeout": 20,
            "retries": 5,
            "fragment_retries": 5,
            "concurrent_fragment_downloads": 8,
            "http_headers": {"Referer": "https://vkvideo.ru/"},
            "format": "best[height<=1080][ext=mp4]/bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "merge_output_format": "mp4",
            "outtmpl": f"{stem}.%(ext)s",
        }
        if progress_callback is not None:
            ydl_opts["progress_hooks"] = [_progress_hook]
        try:
            run_ytdlp_download(self._youtube_dl_factory, target_url, ydl_opts)
            final_path = resolve_downloaded_path(expected_path)
            return DownloadMetrics(
                url=target_url,
                path=final_path,
                size=os.path.getsize(final_path),
                elapsed=time.perf_counter() - started_at,
                used_multipart=False,
                resumed=False,
            )
        except Exception:
            self._cleanup_ytdlp_partials(stem)
            raise

    def _download_audio_with_ytdlp_sync(
        self,
        url: str,
        base_name: str,
        *,
        max_filesize: Optional[int] = None,
    ) -> DownloadMetrics:
        os.makedirs(self._output_dir, exist_ok=True)
        safe_base = re.sub(r"[^A-Za-z0-9_.-]+", "_", base_name).strip("._") or "vk_audio"
        expected_path = os.path.join(self._output_dir, f"{safe_base}.mp3")
        stem, _ = os.path.splitext(expected_path)
        target_url = strip_vk_url(url)
        started_at = time.perf_counter()
        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "overwrites": True,
            "socket_timeout": 20,
            "retries": 5,
            "fragment_retries": 5,
            "concurrent_fragment_downloads": 8,
            "http_headers": {"Referer": "https://vkvideo.ru/"},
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
        run_ytdlp_download(self._youtube_dl_factory, target_url, ydl_opts)
        final_path = resolve_downloaded_path(expected_path)
        return DownloadMetrics(
            url=target_url,
            path=final_path,
            size=os.path.getsize(final_path),
            elapsed=time.perf_counter() - started_at,
            used_multipart=False,
            resumed=False,
        )

    async def extract_info(self, url: str) -> Optional[dict[str, Any]]:
        try:
            return await asyncio.to_thread(self._extract_ytdlp_info_sync, url)
        except Exception as exc:
            logging.debug("VK yt-dlp info lookup skipped: url=%s error=%s", url, exc)
            return None

    async def download_with_ytdlp(
        self,
        url: str,
        filename: str,
        *,
        on_progress: Optional[ProgressCallback] = None,
    ) -> Optional[DownloadMetrics]:
        progress_bridge = (
            ResilientDownloader._build_progress_bridge(asyncio.get_running_loop(), on_progress)
            if on_progress is not None
            else None
        )
        try:
            return await asyncio.to_thread(
                self._download_with_ytdlp_sync,
                url,
                filename,
                progress_callback=progress_bridge,
            )
        except Exception as exc:
            logging.error("Error downloading VK video via yt-dlp: url=%s error=%s", url, exc)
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
            logging.error("Error downloading VK audio via yt-dlp: url=%s error=%s", url, exc)
            return None

    async def download_media(
        self,
        url: str,
        filename: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        user_id: Optional[int] = None,
        chat_id: Optional[int] = None,
        request_id: Optional[str] = None,
        size_hint: Optional[int] = None,
        on_queued=None,
        on_progress=None,
        on_retry=None,
    ) -> Optional[DownloadMetrics]:
        if parse_vk_url(url) is not None:
            return await self.download_with_ytdlp(url, filename, on_progress=on_progress)
        effective_headers = (
            dict(headers)
            if headers is not None
            else self._url_headers.get(url)
        )
        return await super().download_media(
            url,
            filename,
            headers=effective_headers,
            user_id=user_id,
            chat_id=chat_id,
            request_id=request_id,
            size_hint=size_hint,
            on_queued=on_queued,
            on_progress=on_progress,
            on_retry=on_retry,
        )

    async def fetch_post(
        self,
        url: str,
        *,
        video_quality: Optional[str] = None,
    ) -> Optional[VkPost]:
        normalized_url = strip_vk_url(url)
        max_height = _resolve_vk_max_height(video_quality)

        # Primary: extract direct VK CDN progressive MP4 via yt-dlp so ResilientDownloader
        # can use 8-way parallel Range multipart downloads + chunk resume (avoiding
        # Cobalt's single-stream expiring tunnel on long/large VK videos).
        try:
            info = await asyncio.to_thread(self._extract_ytdlp_info_sync, normalized_url)
        except Exception as exc:
            logging.warning("VK yt-dlp extraction failed; trying Cobalt fallback: url=%s error=%s", normalized_url, exc)
            info = None

        if info:
            parsed_id = parse_vk_url(normalized_url)
            post_id = (
                (f"{parsed_id[0]}{parsed_id[1]}" if parsed_id else None)
                or str(info.get("id") or "").strip()
                or hashlib.blake2s(normalized_url.encode("utf-8"), digest_size=8).hexdigest()
            )
            description = str(info.get("title") or info.get("description") or "").strip()
            thumb = info.get("thumbnail") if isinstance(info.get("thumbnail"), str) and info.get("thumbnail") else None
            author = info.get("uploader") if isinstance(info.get("uploader"), str) and info.get("uploader") else None
            raw_dur = info.get("duration")
            duration = int(raw_dur) if isinstance(raw_dur, (int, float)) and raw_dur > 0 else None
            selected = _select_direct_progressive_format(info, max_height=max_height)
            direct_url = selected[0] if selected else None
            direct_headers = selected[1] if selected else None
            if direct_url and direct_headers:
                self._remember_url_headers(direct_url, direct_headers)

            return VkPost(
                id=post_id,
                description=description,
                media_list=[
                    VkMedia(
                        url=direct_url or normalized_url,
                        type="video",
                        thumb=thumb,
                        headers=direct_headers,
                    )
                ],
                source_url=normalized_url,
                author=author,
                duration=duration,
                use_ytdlp=direct_url is None,
            )

        if self._cobalt_api_url and self._fetch_cobalt_data:
            payload = {
                "url": normalized_url,
                "downloadMode": "auto",
                "videoQuality": str(max_height),
                "alwaysProxy": False,
                "localProcessing": "disabled",
            }
            data = await self._fetch_cobalt_json(payload)
            if data:
                post = parse_vk_post(data, source_url=normalized_url)
                if post:
                    return post

        return None
