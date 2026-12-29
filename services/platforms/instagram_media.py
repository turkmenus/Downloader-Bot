import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

import yt_dlp
from yt_dlp.extractor.instagram import InstagramIE
from yt_dlp.utils import traverse_obj

from services.logger import logger as logging
from services.platforms import CobaltMediaService, strip_url_query
from utils.cobalt_media import parse_cobalt_media_response
from utils.download_manager import (
    DownloadError as DownloadError,  # noqa: F401  (re-exported for handlers)
    DownloadMetrics,
)

logging = logging.bind(service="instagram_media")

INSTAGRAM_URL_REGEX = (
    r"(https?://(?:(?:www|m)\.)?instagram\.com/"
    r"(?:(?:[A-Za-z0-9._-]+/)?(?:p|reels|reel|tv)/[^/?#&\s]+|share/(?:(?:p|reel|reels)/)?[^/?#&\s]+))"
)

strip_instagram_url = strip_url_query


@dataclass
class InstagramMedia:
    url: str
    type: str
    thumb: Optional[str] = None


@dataclass
class InstagramVideo:
    id: str
    description: str
    author: str
    media_list: list[InstagramMedia]


def get_instagram_preview_url(media: Optional[InstagramMedia]) -> Optional[str]:
    if not media:
        return None
    if media.type == "photo":
        return media.url
    return media.thumb or None


def _extract_cobalt_description(data: dict, fallback_url: str) -> str:
    metadata = data.get("metadata") or data.get("output", {}).get("metadata") or {}
    if isinstance(metadata, dict):
        fields = ("description", "caption", "title", "text")
        for field_name in fields:
            val = metadata.get(field_name)
            if isinstance(val, str) and val.strip():
                return val.strip()
    if isinstance(data.get("filename"), str) and data["filename"].strip():
        return data["filename"].strip()
    return ""


def _extract_cobalt_author(data: dict, filename: str) -> str:
    metadata = data.get("metadata") or data.get("output", {}).get("metadata") or {}
    if isinstance(metadata, dict):
        fields = ("author", "uploader", "username", "creator", "channel")
        for field_name in fields:
            val = metadata.get(field_name)
            if isinstance(val, str) and val.strip():
                return val.strip()
    if filename:
        parts = filename.replace("\\", "/").split("/")
        for part in parts:
            part = part.strip()
            if part and not part.startswith(".") and "_" in part:
                maybe = part.split("_")[0]
                if maybe and len(maybe) >= 2:
                    return maybe
    return ""


def _extract_instagram_post_id(url: str) -> str:
    match = re.search(
        r"instagram\.com/(?:[A-Za-z0-9._-]+/)?(?:p|reels|reel|tv)/([^/?#&\s]+)",
        url,
        re.IGNORECASE,
    )
    if match:
        return match.group(1)
    return ""


def _is_instagram_reel_url(url: str) -> bool:
    return bool(
        re.search(
            r"instagram\.com/(?:(?:[A-Za-z0-9._-]+/)?reels?|share/reels?)/",
            url,
            re.IGNORECASE,
        )
    )


def _pick_best_polaris_image_url(node: dict[str, Any]) -> Optional[str]:
    candidates = traverse_obj(node, ("image_versions2", "candidates")) or []
    valid = [
        item
        for item in candidates
        if isinstance(item, dict)
        and isinstance(item.get("url"), str)
        and item["url"].startswith(("http://", "https://"))
    ]
    if valid:
        sized = [
            item
            for item in valid
            if isinstance(item.get("width"), (int, float))
            and isinstance(item.get("height"), (int, float))
            and item["width"] > 0
            and item["height"] > 0
        ]
        if sized:
            best = max(sized, key=lambda item: int(item["width"]) * int(item["height"]))
            return best["url"]
        # Instagram orders image_versions2.candidates highest-res (original unresized) first.
        return valid[0]["url"]

    for fallback_key in ("display_uri", "display_url"):
        val = node.get(fallback_key)
        if isinstance(val, str) and val.startswith(("http://", "https://")):
            return val
    return None


def _pick_best_polaris_video_url(node: dict[str, Any]) -> Optional[str]:
    versions = node.get("video_versions") or []
    valid = [
        item
        for item in versions
        if isinstance(item, dict)
        and isinstance(item.get("url"), str)
        and item["url"].startswith(("http://", "https://"))
    ]
    if not valid:
        return None
    sized = [
        item
        for item in valid
        if isinstance(item.get("width"), (int, float))
        and isinstance(item.get("height"), (int, float))
        and item["width"] > 0
        and item["height"] > 0
    ]
    if sized:
        return max(sized, key=lambda item: int(item["width"]) * int(item["height"]))["url"]
    return valid[0]["url"]


def _parse_polaris_product_info(
    product_info: dict[str, Any],
    *,
    fallback_post_id: str,
) -> Optional[InstagramVideo]:
    if not isinstance(product_info, dict):
        return None

    media_list: list[InstagramMedia] = []
    carousel = product_info.get("carousel_media")
    if isinstance(carousel, list) and carousel:
        for item in carousel:
            if not isinstance(item, dict):
                continue
            vid_url = _pick_best_polaris_video_url(item)
            img_url = _pick_best_polaris_image_url(item)
            if vid_url:
                media_list.append(InstagramMedia(url=vid_url, type="video", thumb=img_url))
            elif img_url:
                media_list.append(InstagramMedia(url=img_url, type="photo"))
    else:
        vid_url = _pick_best_polaris_video_url(product_info)
        img_url = _pick_best_polaris_image_url(product_info)
        if vid_url:
            media_list.append(InstagramMedia(url=vid_url, type="video", thumb=img_url))
        elif img_url:
            media_list.append(InstagramMedia(url=img_url, type="photo"))

    if not media_list:
        return None

    caption_obj = product_info.get("caption")
    description = ""
    if isinstance(caption_obj, dict) and isinstance(caption_obj.get("text"), str):
        description = caption_obj["text"].strip()
    elif isinstance(caption_obj, str):
        description = caption_obj.strip()

    user_obj = product_info.get("user") or product_info.get("owner") or {}
    author = ""
    if isinstance(user_obj, dict) and isinstance(user_obj.get("username"), str):
        author = user_obj["username"].strip()

    post_id = str(product_info.get("code") or fallback_post_id or "").strip() or fallback_post_id
    return InstagramVideo(
        id=post_id,
        description=description,
        author=author or "instagram_user",
        media_list=media_list,
    )


def _fetch_polaris_fallback_sync(url: str) -> Optional[InstagramVideo]:
    """Fallback Instagram extractor via yt-dlp's Polaris webpage payload.

    Recovers public single photos, carousels, and videos when Cobalt returns
    ``error.api.fetch.empty``.
    """
    shortcode = _extract_instagram_post_id(url)
    is_share_link = "/share/" in url.lower()
    if not is_share_link and len(shortcode) < 5:
        return None

    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 15,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ie = InstagramIE(ydl)
            ie.initialize()
            target_url = (
                url
                if is_share_link
                else f"https://www.instagram.com/p/{shortcode}"
            )
            webpage, urlh = ie._download_webpage_handle(
                target_url,
                shortcode or "instagram",
                impersonate=ie._can_impersonate,
            )
            final_url = str(getattr(urlh, "url", "") or target_url)
            if "/accounts/login" in final_url:
                return None

            resolved_id = _extract_instagram_post_id(final_url) or shortcode
            if is_share_link and resolved_id and not webpage:
                webpage, _ = ie._download_webpage_handle(
                    f"https://www.instagram.com/p/{resolved_id}",
                    resolved_id,
                    impersonate=ie._can_impersonate,
                )

            media = traverse_obj(
                webpage,
                (
                    {ie._SJS_RE.findall},
                    ...,
                    {json.loads},
                    "require",
                    ...,
                    ...,
                    ...,
                    "__bbox",
                    "require",
                    lambda _, v: v[0] == "RelayPrefetchedStreamCache",
                    ...,
                    lambda _, v: v["__bbox"]["result"]["data"]["xig_polaris_media"],
                    "__bbox",
                    "result",
                    "data",
                    "xig_polaris_media",
                    {dict},
                    any,
                ),
            )
            product_info = traverse_obj(media, ("if_not_gated_logged_out", {dict}))
            if product_info:
                fallback_id = resolved_id or hashlib.blake2s(
                    url.encode("utf-8"), digest_size=8
                ).hexdigest()
                parsed = _parse_polaris_product_info(
                    product_info, fallback_post_id=fallback_id
                )
                if parsed:
                    logging.info(
                        "Instagram Polaris fallback succeeded: post_id=%s items=%d",
                        parsed.id,
                        len(parsed.media_list),
                    )
                    return parsed
    except Exception as exc:
        logging.debug(
            "Instagram Polaris fallback skipped: url=%s error=%s", url, exc
        )
    return None


class InstagramMediaService(CobaltMediaService):
    def __init__(
        self,
        output_dir: str,
        *,
        cobalt_api_url: str,
        cobalt_api_key: str,
        fetch_cobalt_data_func: Callable[..., Awaitable[dict | None]],
        retry_async_operation_func: Callable[..., Awaitable[DownloadMetrics | None]],
    ) -> None:
        super().__init__(
            output_dir,
            source="instagram",
            cobalt_api_url=cobalt_api_url,
            cobalt_api_key=cobalt_api_key,
            fetch_cobalt_data_func=fetch_cobalt_data_func,
            retry_async_operation_func=retry_async_operation_func,
            logger=logging,
            download_error_message="Error downloading Instagram media: url=%s error=%s",
        )

    async def fetch_data(self, url: str, audio_only: bool = False) -> Optional[InstagramVideo]:
        payload = {
            "url": url,
            "videoQuality": "720",
            "downloadMode": "audio" if audio_only else "auto",
            "alwaysProxy": True,
            "localProcessing": "disabled",
        }
        data = await self._fetch_cobalt_json(payload)
        parsed = (
            parse_cobalt_media_response(data, audio_only=audio_only, source="instagram")
            if data
            else None
        )
        if not parsed:
            if not audio_only:
                fallback = await asyncio.to_thread(_fetch_polaris_fallback_sync, url)
                if (
                    fallback
                    and _is_instagram_reel_url(url)
                    and not any(item.type == "video" for item in fallback.media_list)
                ):
                    logging.warning(
                        "Instagram Polaris fallback returned photo-only payload for reel: url=%s",
                        url,
                    )
                    return None
                return fallback
            return None

        media_list = [
            InstagramMedia(url=media_url, type=media_type, thumb=thumb)
            for media_url, media_type, thumb in parsed.items
        ]

        if (
            not audio_only
            and _is_instagram_reel_url(url)
            and not any(item.type == "video" for item in media_list)
        ):
            logging.warning(
                "Cobalt returned photo-only payload for Instagram reel, trying Polaris fallback: url=%s",
                url,
            )
            fallback = await asyncio.to_thread(_fetch_polaris_fallback_sync, url)
            if fallback and any(item.type == "video" for item in fallback.media_list):
                return fallback
            logging.warning(
                "Refusing to serve cover photo for Instagram reel: url=%s",
                url,
            )
            return None

        description = ""
        author = ""
        if parsed.status in {"tunnel", "redirect"}:
            filename = data.get("filename", "")
            if isinstance(filename, str):
                description = _extract_cobalt_description(data, fallback_url=url)
            author = _extract_cobalt_author(data, filename)
        elif parsed.status == "picker":
            description = _extract_cobalt_description(data, fallback_url=url)
            author = _extract_cobalt_author(data, "")
        elif parsed.status == "local-processing":
            output = data.get("output") or {}
            description = _extract_cobalt_description(data, fallback_url=url)
            author = _extract_cobalt_author(data, output.get("filename", "") if isinstance(output, dict) else "")

        post_id = _extract_instagram_post_id(url) or hashlib.blake2s(
            url.encode("utf-8"), digest_size=8
        ).hexdigest()
        return InstagramVideo(
            id=post_id,
            description=description,
            author=author or "instagram_user",
            media_list=media_list,
        )
