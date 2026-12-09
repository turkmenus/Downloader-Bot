import asyncio
import datetime
import re
from typing import Optional

from aiogram import F, Router, types
from aiogram.types import FSInputFile

import keyboards as kb
import messages as bm
from app_context import bot, db, send_analytics
from config import CHANNEL_ID, COBALT_API_KEY, COBALT_API_URL, MAX_FILE_SIZE, OUTPUT_DIR
from handlers.deps import build_handler_dependencies
from handlers.pinterest_inline import handle_pinterest_inline_query, send_inline_pinterest_media
from handlers.request_dedupe import claim_message_request
from handlers.user import update_info
from handlers.utils import (
    build_queue_busy_text,
    build_rate_limit_text,
    get_bot_avatar_thumbnail,
    get_bot_url,
    get_message_text,
    handle_download_backpressure_error,
    handle_download_error,
    load_user_settings,
    make_retry_status_notifier,
    make_status_text_progress_updater,
    maybe_delete_user_message,
    react_to_message,
    register_inline_send_handlers,
    remove_file,
    retry_async_operation,
    safe_answer_inline_query,
    safe_delete_message,
    safe_edit_inline_media,
    safe_edit_inline_text,
    safe_edit_text,
    send_chat_action_if_needed,
    should_skip_duplicate_business_message,
    with_inline_query_logging,
    with_inline_send_logging,
    with_message_logging,
)
from services.inline.service_icons import get_inline_service_icon
from services.logger import logger as logging, summarize_text_for_log, summarize_url_for_log
from services.media.audio_flow import run_audio_flow
from services.media.audio_metadata import build_audio_filename, prepare_mp3_metadata
from services.media.delivery import (
    AUDIO_CACHE_VARIANT,
    make_video_or_document_senders,
    send_audio_with_thumbnail,
    try_deliver_prefetched_cached_media,
)
from services.media.orchestration import (
    make_message_backpressure_handler,
    run_single_media_flow,
)
from services.platforms.vk_media import (
    VK_URL_REGEX,
    DownloadError,
    VkMediaService,
    VkPost,
    get_vk_preview_url,
    parse_vk_post,
    parse_vk_url,
    strip_vk_url,
)
from utils.cobalt_client import fetch_cobalt_data
from utils.download_manager import (
    DownloadMetrics,
    DownloadQueueBusyError,
    DownloadRateLimitError,
    DownloadTooLargeError,
    log_download_metrics,
)
from utils.media_cache import build_media_cache_key

logging = logging.bind(service="vk")

router = Router()

__all__ = [
    "DownloadError",
    "VK_URL_REGEX",
    "get_inline_service_icon",
    "parse_vk_post",
]


class VkService(VkMediaService):
    def __init__(self, output_dir: str) -> None:
        super().__init__(
            output_dir,
            cobalt_api_url=COBALT_API_URL,
            cobalt_api_key=COBALT_API_KEY,
            fetch_cobalt_data_func=fetch_cobalt_data,
            retry_async_operation_func=retry_async_operation,
        )


vk_service = VkService(OUTPUT_DIR)


def _audio_callback_for_url(url: str) -> Optional[str]:
    parsed = parse_vk_url(url)
    if not parsed:
        return None
    kind, vk_id, access_key = parsed
    base = f"audio:vk:{kind}:{vk_id}"
    if access_key:
        with_key = f"{base}:{access_key}"
        if len(with_key.encode("utf-8")) <= 64:
            return with_key
    if len(base.encode("utf-8")) <= 64:
        return base
    return None


@router.message(
    F.text.regexp(VK_URL_REGEX, mode="search") | F.caption.regexp(VK_URL_REGEX, mode="search")
)
@router.business_message(
    F.text.regexp(VK_URL_REGEX, mode="search") | F.caption.regexp(VK_URL_REGEX, mode="search")
)
@with_message_logging("vk", "message")
async def process_vk(message: types.Message, direct_url: Optional[str] = None):
    request_lease = None
    try:
        business_id = message.business_connection_id
        text = get_message_text(message)
        bot_url = await get_bot_url(bot)
        if await should_skip_duplicate_business_message(message, bot, service_name="VK", logger=logging):
            return

        if direct_url:
            source_url = strip_vk_url(direct_url)
        else:
            url_match = re.search(VK_URL_REGEX, text or "", re.IGNORECASE)
            if not url_match:
                return
            source_url = strip_vk_url(url_match.group(0))

        if parse_vk_url(source_url) is None:
            return

        request_lease = await claim_message_request(message, service="vk", url=source_url)
        if request_lease is None:
            return

        logging.debug("VK request: user_id=%s url=%s", message.from_user.id, summarize_url_for_log(source_url))
        await send_analytics(user_id=message.from_user.id, chat_type=message.chat.type, action_name="vk_video")
        await react_to_message(message, "\U0001F47E", business_id=business_id)
        user_settings = await load_user_settings(db, message)
        as_document = user_settings.get("as_document") == "on"
        audio_cb = _audio_callback_for_url(source_url)

        prefetched = await try_deliver_prefetched_cached_media(
            message,
            db_service=db,
            base_url=source_url,
            service="vk",
            caption=bm.captions(user_settings["captions"], None, bot_url),
            reply_markup_fn=lambda: kb.return_video_info_keyboard(
                None, None, None, None, None, source_url, user_settings,
                audio_callback_data=audio_cb,
            ),
            as_document=as_document,
            on_after_send=lambda: maybe_delete_user_message(message, user_settings["delete_message"]),
        )
        if prefetched:
            request_lease.mark_success()
            return

        post = await vk_service.fetch_post(
            source_url,
            video_quality=user_settings.get("video_quality"),
        )
        if not post or not post.media_list:
            await handle_download_error(message, business_id=business_id)
            return

        if await process_vk_single_video(
            message, post, source_url, bot_url, user_settings, business_id
        ):
            request_lease.mark_success()
    except Exception as exc:
        logging.exception(
            "Error processing VK message: user_id=%s text=%s error=%s",
            message.from_user.id,
            summarize_text_for_log(get_message_text(message)),
            exc,
        )
        await handle_download_error(message)
    finally:
        if request_lease is not None:
            request_lease.finish()
        await update_info(message)


async def process_vk_url(message: types.Message, url: Optional[str] = None):
    await process_vk(message, direct_url=url)


async def process_vk_single_video(
    message: types.Message,
    post: VkPost,
    source_url: str,
    bot_url: str,
    user_settings: dict,
    business_id: Optional[int],
) -> bool:
    media = post.media_list[0]
    status_message: Optional[types.Message] = None
    if business_id is None:
        status_message = await message.answer(bm.downloading_video_status())

    as_document = user_settings.get("as_document") == "on"
    cache_file_type = "document" if as_document else "video"
    cache_key = f"{source_url}#document" if as_document else source_url
    timestamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    filename = f"{post.id}_{timestamp}_vk_video.mp4"
    audio_cb = _audio_callback_for_url(source_url)

    async def _edit_status(text: str) -> None:
        await safe_edit_text(status_message, text)

    on_progress = make_status_text_progress_updater("VK video", _edit_status)
    on_retry = make_retry_status_notifier(_edit_status, enabled=business_id is None)

    def _reply_markup():
        return kb.return_video_info_keyboard(
            None, None, None, None, None, source_url, user_settings,
            audio_callback_data=audio_cb,
        )

    async def _download_media():
        metrics = await asyncio.wait_for(
            vk_service.download_media(
                media.url,
                filename,
                headers=media.headers,
                user_id=message.from_user.id,
                chat_id=message.chat.id,
                on_progress=on_progress,
                on_retry=on_retry,
            ),
            timeout=7200.0,
        )
        if not metrics and not post.use_ytdlp:
            logging.info("VK direct/Cobalt download failed, falling back to yt-dlp: url=%s", summarize_url_for_log(source_url))
            metrics = await asyncio.wait_for(
                vk_service.download_with_ytdlp(source_url, filename, on_progress=on_progress),
                timeout=7200.0,
            )
        return metrics

    _send_cached, _send_downloaded, _extract_file_id = make_video_or_document_senders(
        message,
        caption=bm.captions(user_settings["captions"], post.description, bot_url),
        reply_markup_fn=_reply_markup,
        as_document=as_document,
        cached_log_label="VK video",
        cached_log_url=source_url,
    )

    async def _inspect_metrics(metrics: DownloadMetrics) -> bool:
        log_download_metrics("vk_video", metrics)
        if metrics.size >= MAX_FILE_SIZE:
            await handle_download_error(message, business_id=business_id, text=bm.video_too_large())
            return False
        return True

    _handle_backpressure = make_message_backpressure_handler(
        message,
        business_id,
        build_rate_limit_text=build_rate_limit_text,
        build_queue_busy_text=build_queue_busy_text,
        handle_download_error=handle_download_error,
    )

    sent_message = await run_single_media_flow(
        cache_key=cache_key,
        cache_file_type=cache_file_type,
        db_service=db,
        upload_status_text=bm.uploading_status(),
        upload_action="upload_document" if as_document else "upload_video",
        update_status=_edit_status,
        send_chat_action=lambda action: send_chat_action_if_needed(bot, message.chat.id, action, business_id),
        send_cached=_send_cached,
        download_media=_download_media,
        send_downloaded=_send_downloaded,
        extract_file_id=_extract_file_id,
        cleanup_path=remove_file,
        delete_status_message=lambda: safe_delete_message(status_message),
        on_missing_media=lambda: handle_download_error(message, business_id=business_id),
        on_after_send=lambda: maybe_delete_user_message(message, user_settings["delete_message"]),
        inspect_metrics=_inspect_metrics,
        on_rate_limit=_handle_backpressure,
        on_queue_busy=_handle_backpressure,
        user_id=message.from_user.id if message.from_user else None,
        chat_id=message.chat.id,
        chat_type=getattr(message.chat, "type", None),
        service="vk",
        url=source_url,
    )
    return sent_message is not None


@router.callback_query(F.data.startswith("audio:vk:"))
async def download_vk_mp3_callback(call: types.CallbackQuery):
    if not call.message:
        await call.answer(bm.open_bot_for_audio(), show_alert=True)
        return

    await call.answer()
    business_id = call.message.business_connection_id
    show_service_status = business_id is None
    status_message: Optional[types.Message] = None
    if show_service_status:
        status_message = await call.message.answer(bm.downloading_audio_status())

    parts = (call.data or "").split(":")
    kind = parts[2] if len(parts) >= 3 and parts[2] in {"video", "clip"} else "video"
    vk_id = parts[3] if len(parts) >= 4 else ""
    access_key = parts[4] if len(parts) >= 5 else None
    source_url = (
        f"https://vkvideo.ru/{kind}{vk_id}?list={access_key}"
        if access_key
        else f"https://vkvideo.ru/{kind}{vk_id}"
    )

    try:
        bot_url = await get_bot_url(bot)
        bot_avatar = await get_bot_avatar_thumbnail(bot)
        info = await vk_service.extract_info(source_url) or {}
        title = str(info.get("title") or "").strip() or f"VK {vk_id}"
        artist = str(info.get("uploader") or "").strip() or "VK Video"
        raw_duration = info.get("duration")
        duration = int(raw_duration) if isinstance(raw_duration, (int, float)) and raw_duration > 0 else None
        thumb_url = info.get("thumbnail") if isinstance(info.get("thumbnail"), str) else None
        cache_key = build_media_cache_key(source_url, variant=AUDIO_CACHE_VARIANT)
        base_name = f"{kind}{vk_id}_vk_audio"

        async def _send_cached(file_id: str):
            await safe_edit_text(status_message, bm.uploading_status())
            await send_chat_action_if_needed(bot, call.message.chat.id, "upload_audio", business_id)
            return await send_audio_with_thumbnail(
                call.message.reply_audio,
                audio=file_id,
                title=title,
                performer=artist,
                caption=bm.captions(None, None, bot_url),
                bot_url=bot_url,
                duration=duration,
                parse_mode="HTML",
            )

        async def _download_audio():
            return await retry_async_operation(
                lambda: vk_service.download_audio_with_ytdlp(
                    source_url,
                    base_name,
                    max_filesize=MAX_FILE_SIZE - 1,
                ),
                attempts=2,
                delay_seconds=2.0,
                should_retry_result=lambda result: result is None,
            )

        async def _prepare_metadata(path: str):
            return await prepare_mp3_metadata(
                path,
                {
                    "title": title,
                    "artists": artist,
                    "thumbnail": thumb_url,
                    "source_url": source_url,
                },
            )

        async def _send_downloaded(path: str, prepared_metadata):
            await safe_edit_text(status_message, bm.uploading_status())
            await send_chat_action_if_needed(bot, call.message.chat.id, "upload_audio", business_id)
            thumb = (
                FSInputFile(str(prepared_metadata.thumbnail_path), filename="cover.jpg")
                if prepared_metadata.thumbnail_path
                else bot_avatar
            )
            return await send_audio_with_thumbnail(
                call.message.reply_audio,
                audio=FSInputFile(path, filename=build_audio_filename(title)),
                title=title,
                performer=artist,
                caption=bm.captions(None, None, bot_url),
                audio_path=path,
                bot_avatar=thumb,
                bot_url=bot_url,
                duration=duration,
                embed_thumbnail=False,
                parse_mode="HTML",
            )

        await run_audio_flow(
            cache_key=cache_key,
            db_service=db,
            send_cached=_send_cached,
            download_audio=_download_audio,
            on_missing_audio=lambda: handle_download_error(call.message, business_id=business_id),
            max_file_size=MAX_FILE_SIZE,
            on_too_large=lambda: call.message.reply(bm.audio_too_large()),
            prepare_metadata=_prepare_metadata,
            send_downloaded=_send_downloaded,
            cleanup_path=remove_file,
            user_id=call.from_user.id if call.from_user else None,
            chat_id=call.message.chat.id,
            chat_type=getattr(call.message.chat, "type", None),
            service="vk",
            url=source_url,
            title=title,
        )
    except (DownloadRateLimitError, DownloadQueueBusyError, DownloadTooLargeError) as exc:
        await handle_download_backpressure_error(
            exc,
            message=call.message,
            show_service_status=show_service_status,
            too_large_text=bm.audio_too_large(),
        )
    except Exception as exc:
        logging.exception("Error downloading VK MP3: url=%s error=%s", summarize_url_for_log(source_url), exc)
        await handle_download_error(call.message, business_id=business_id)
    finally:
        await safe_delete_message(status_message)


@router.inline_query(F.query.regexp(VK_URL_REGEX, mode="search"))
@with_inline_query_logging("vk", "inline_query")
async def inline_vk_query(query: types.InlineQuery):
    deps = build_handler_dependencies(bot=bot, db=db, send_analytics=send_analytics)
    await handle_pinterest_inline_query(
        query,
        deps=deps,
        pinterest_service=vk_service,
        pinterest_url_regex=VK_URL_REGEX,
        strip_pinterest_url=strip_vk_url,
        channel_id=CHANNEL_ID,
        service_key="vk",
        service_name="VK Video",
        analytics_action="inline_vk_video",
        get_preview_url=get_vk_preview_url,
        get_bot_url_fn=get_bot_url,
        safe_answer_inline_query_fn=safe_answer_inline_query,
    )


@with_inline_send_logging("vk", "inline_send")
async def _send_inline_vk_video(
    *,
    token: str,
    inline_message_id: str,
    actor_name: str,
    actor_user_id: int,
    request_event_id: str,
    duplicate_handler: str,
) -> None:
    deps = build_handler_dependencies(bot=bot, db=db, send_analytics=send_analytics)
    await send_inline_pinterest_media(
        token=token,
        inline_message_id=inline_message_id,
        actor_name=actor_name,
        actor_user_id=actor_user_id,
        request_event_id=request_event_id,
        duplicate_handler=duplicate_handler,
        deps=deps,
        pinterest_service=vk_service,
        channel_id=CHANNEL_ID,
        max_file_size=MAX_FILE_SIZE,
        service_key="vk",
        service_name="VK Video",
        get_bot_url_fn=get_bot_url,
        safe_edit_inline_media_fn=safe_edit_inline_media,
        safe_edit_inline_text_fn=safe_edit_inline_text,
    )


chosen_inline_vk_result, send_inline_vk_video_callback = (
    register_inline_send_handlers(
        router,
        service="vk",
        result_prefix="vk_inline:",
        callback_prefix="inline:vk:",
        send_fn=_send_inline_vk_video,
        missing_inline_message_warning=(
            "Chosen inline VK result is missing inline_message_id"
        ),
        chosen_handler_name="chosen_inline_vk_result",
        callback_handler_name="send_inline_vk_video_callback",
    )
)
