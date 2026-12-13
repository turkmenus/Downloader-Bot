from __future__ import annotations

import asyncio
import re
import time
from typing import Optional

from aiogram import F, Router, types
from aiogram.types import FSInputFile

import keyboards as kb
import messages as bm
from app_context import bot, db, send_analytics
from config import CHANNEL_ID, MAX_FILE_SIZE, PLAYLIST_BATCH_SIZE, PLAYLIST_MAX_ITEMS
from handlers.request_dedupe import claim_message_request
from services.inline.service_icons import get_inline_service_icon
from services.inline.video_requests import (
    claim_inline_video_request_for_send,
    complete_inline_video_request,
    create_inline_video_request,
    reset_inline_video_request,
)
from services.runtime.playlist_jobs import (
    create_playlist_job,
    pace_playlist_item,
    playlist_stop_keyboard,
    remove_playlist_job,
    should_update_playlist_status,
)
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
from handlers.youtube import download_mp3_with_ytdlp_metrics, search_youtube_track
from services.logger import logger as logging, summarize_text_for_log, summarize_url_for_log
from services.media.audio_flow import run_audio_flow
from services.media.audio_metadata import (
    build_audio_filename,
    prepare_mp3_metadata,
)
from services.media.delivery import (
    build_audio_cache_key,
    build_bot_audio_performer,
    coerce_audio_duration_seconds,
    send_audio_with_thumbnail,
)
from services.platforms.spotify_media import (
    SpotifyError,
    download_direct_audio_as_mp3,
    find_podcast_rss_audio_url,
    get_spotify_playlist,
    get_spotify_track,
    parse_spotify_url,
    strip_spotify_url,
)
from utils.download_manager import (
    DownloadQueueBusyError,
    DownloadRateLimitError,
    DownloadTooLargeError,
)

logging = logging.bind(service="spotify")

SPOTIFY_URL_REGEX = r"https?://(?:(?:open|www)\.)?spotify\.com/(?:intl-[a-z]{2}/)?(?:track|episode|playlist|album|show)/[A-Za-z0-9]+(?:\?\S*)?"

router = Router()


async def _download_spotify_audio_for_track(
    track: dict,
    *,
    base_name: str,
    metrics_source: str,
    youtube_track: dict | None = None,
):
    direct_urls = list(track.get("direct_audio_urls") or [])
    if direct_urls:
        metrics = await download_direct_audio_as_mp3(
            direct_urls,
            base_name,
            max_file_size=MAX_FILE_SIZE,
        )
        if metrics is not None:
            return metrics

    if track.get("kind") == "episode":
        rss_url = await find_podcast_rss_audio_url(
            track.get("album") or track.get("artists"),
            track.get("title"),
        )
        if rss_url:
            metrics = await download_direct_audio_as_mp3(
                [rss_url],
                base_name,
                max_file_size=MAX_FILE_SIZE,
            )
            if metrics is not None:
                return metrics

    resolved_yt = youtube_track
    if not resolved_yt or not resolved_yt.get("webpage_url"):
        query = " - ".join(
            value
            for value in (track.get("artists"), track.get("title"))
            if value and value != "Unknown artist"
        )
        resolved_yt = await asyncio.to_thread(search_youtube_track, query)
    if not resolved_yt or not resolved_yt.get("webpage_url"):
        return None

    return await retry_async_operation(
        lambda: download_mp3_with_ytdlp_metrics(
            resolved_yt["webpage_url"],
            base_name,
            metrics_source,
            max_filesize=MAX_FILE_SIZE - 1,
        ),
        attempts=3,
        delay_seconds=2.0,
        should_retry_result=lambda result: result is None,
    )


def _extract_spotify_url(text: str) -> str | None:
    match = re.search(SPOTIFY_URL_REGEX, text or "", re.IGNORECASE)
    if not match:
        return None
    return strip_spotify_url(match.group(0).rstrip(".,;:!?)]}>\"'"))


@router.message(
    F.text.regexp(SPOTIFY_URL_REGEX, mode="search")
    | F.caption.regexp(SPOTIFY_URL_REGEX, mode="search")
)
@router.business_message(
    F.text.regexp(SPOTIFY_URL_REGEX, mode="search")
    | F.caption.regexp(SPOTIFY_URL_REGEX, mode="search")
)
@with_message_logging("spotify", "message")
async def process_spotify(
    message: types.Message,
    direct_url: Optional[str] = None,
    *,
    preloaded_track: Optional[dict] = None,
    suppress_delete: bool = False,
    skip_dedupe: bool = False,
):
    source_url = strip_spotify_url(direct_url) if direct_url else _extract_spotify_url(
        get_message_text(message)
    )
    if not source_url:
        return

    parsed_entity = parse_spotify_url(source_url)
    if not skip_dedupe and parsed_entity and parsed_entity[0] in {"playlist", "album", "show"}:
        await process_spotify_playlist(message, direct_url=source_url)
        return

    business_id = message.business_connection_id
    show_service_status = business_id is None
    status_message: Optional[types.Message] = None
    request_lease = None
    try:
        if not skip_dedupe and await should_skip_duplicate_business_message(
            message, bot, service_name="Spotify", logger=logging
        ):
            return
        if not skip_dedupe:
            request_lease = await claim_message_request(
                message, service="spotify", url=source_url
            )
            if request_lease is None:
                return

        logging.debug(
            "Spotify track request: user_id=%s url=%s",
            message.from_user.id,
            summarize_url_for_log(source_url),
        )
        await send_analytics(
            user_id=message.from_user.id,
            chat_type=message.chat.type,
            action_name="spotify_audio",
        )
        if not skip_dedupe:
            await react_to_message(message, "👾", business_id=business_id)
        user_settings = await load_user_settings(db, message)
        bot_url = await get_bot_url(bot)

        cache_key = build_audio_cache_key(source_url)
        pre_cached_id = await db.get_file_id(cache_key)
        if show_service_status and not skip_dedupe:
            status_message = await message.answer(
                bm.uploading_status() if pre_cached_id else bm.downloading_audio_status()
            )

        track: dict | None = preloaded_track
        youtube_track: dict | None = None

        async def _send_cached(file_id: str):
            await safe_edit_text(status_message, bm.uploading_status())
            await send_chat_action_if_needed(
                bot, message.chat.id, "upload_audio", business_id
            )
            send_kwargs = {
                "audio": file_id,
                "caption": bm.captions(user_settings["captions"], None, bot_url),
                "parse_mode": "HTML",
            }
            if track:
                if track.get("title"):
                    send_kwargs["title"] = track["title"]
                if track.get("artists"):
                    send_kwargs["performer"] = track["artists"]
                if track.get("duration"):
                    send_kwargs["duration"] = track["duration"]
            return await message.reply_audio(**send_kwargs)

        async def _fetch_track() -> bool:
            nonlocal track, youtube_track
            if track is None or track.get("needs_fetch"):
                track = await get_spotify_track(source_url)
            if track.get("kind") == "episode" and track.get("direct_audio_urls"):
                return True
            query = " - ".join(
                value
                for value in (track.get("artists"), track.get("title"))
                if value and value != "Unknown artist"
            )
            youtube_track = await asyncio.to_thread(search_youtube_track, query)
            if track.get("kind") == "episode":
                # Episode still has podcast RSS fallback even if YouTube search misses.
                return True
            if not youtube_track or not youtube_track.get("webpage_url"):
                await message.reply(bm.spotify_source_not_found())
                return False
            return True

        async def _download_audio():
            base_name = f"{track['spotify_id']}_spotify_audio"
            return await _download_spotify_audio_for_track(
                track,
                base_name=base_name,
                metrics_source="spotify_audio_mp3",
                youtube_track=youtube_track,
            )

        async def _prepare_metadata(path: str):
            return await prepare_mp3_metadata(path, track)

        async def _send_downloaded(path: str, prepared_metadata):
            await safe_edit_text(status_message, bm.uploading_status())
            await send_chat_action_if_needed(
                bot, message.chat.id, "upload_audio", business_id
            )
            thumbnail = (
                FSInputFile(str(prepared_metadata.thumbnail_path), filename="cover.jpg")
                if prepared_metadata.thumbnail_path
                else await get_bot_avatar_thumbnail(bot)
            )
            return await send_audio_with_thumbnail(
                message.reply_audio,
                audio=FSInputFile(
                    path,
                    filename=build_audio_filename(track.get("title")),
                ),
                title=track.get("title"),
                performer=track.get("artists"),
                caption=bm.captions(user_settings["captions"], None, bot_url),
                audio_path=path,
                bot_avatar=thumbnail,
                bot_url=bot_url,
                duration=track.get("duration"),
                embed_thumbnail=False,
                parse_mode="HTML",
            )

        async def _after_send(_result):
            if not suppress_delete:
                await maybe_delete_user_message(message, user_settings["delete_message"])
            if request_lease is not None:
                request_lease.mark_success()

        async def _on_missing_audio():
            await handle_download_error(message, business_id=business_id)

        async def _on_too_large():
            await message.reply(bm.audio_too_large())

        result = await run_audio_flow(
            cache_key=cache_key,
            db_service=db,
            send_cached=_send_cached,
            fetch_metadata=_fetch_track,
            download_audio=_download_audio,
            on_missing_audio=_on_missing_audio,
            max_file_size=MAX_FILE_SIZE,
            on_too_large=_on_too_large,
            prepare_metadata=_prepare_metadata,
            send_downloaded=_send_downloaded,
            cleanup_path=remove_file,
            on_after_send=_after_send,
            user_id=message.from_user.id if message.from_user else None,
            chat_id=message.chat.id,
            chat_type=getattr(message.chat, "type", None),
            service="spotify",
            url=source_url,
            title=track.get("title") if track else None,
        )
        return result is not None
    except SpotifyError as exc:
        logging.warning("Spotify metadata error: url=%s error=%s", source_url, exc)
        await message.reply(bm.spotify_metadata_failed())
        return False
    except (DownloadRateLimitError, DownloadQueueBusyError, DownloadTooLargeError) as exc:
        await handle_download_backpressure_error(
            exc,
            message=message,
            show_service_status=show_service_status,
            too_large_text=bm.audio_too_large(),
        )
        return False
    except asyncio.TimeoutError:
        await handle_download_error(
            message, business_id=business_id, text=bm.timeout_error()
        )
        return False
    except Exception as exc:
        logging.exception("Spotify download failed: error=%s", exc)
        await handle_download_error(message, business_id=business_id)
        return False
    finally:
        if request_lease is not None:
            request_lease.finish()
        await safe_delete_message(status_message)
        if not skip_dedupe:
            await update_info(message)


async def process_spotify_playlist(
    message: types.Message,
    direct_url: Optional[str] = None,
) -> None:
    source_url = strip_spotify_url(direct_url) if direct_url else _extract_spotify_url(
        get_message_text(message)
    )
    if not source_url:
        return

    business_id = message.business_connection_id
    show_service_status = business_id is None
    status_message: Optional[types.Message] = None
    request_lease = None
    try:
        if await should_skip_duplicate_business_message(
            message, bot, service_name="Spotify playlist", logger=logging
        ):
            return
        request_lease = await claim_message_request(
            message, service="spotify_playlist", url=source_url
        )
        if request_lease is None:
            return

        await send_analytics(
            user_id=message.from_user.id,
            chat_type=message.chat.type,
            action_name="spotify_playlist",
        )
        await react_to_message(message, "👾", business_id=business_id)
        if show_service_status:
            status_message = await message.answer(bm.downloading_audio_status())

        playlist = await get_spotify_playlist(source_url, max_items=PLAYLIST_MAX_ITEMS)
        tracks = (playlist or {}).get("tracks") or []
        if not playlist or not tracks:
            await safe_delete_message(status_message)
            status_message = None
            await message.reply(bm.playlist_empty())
            return

        playlist_title = playlist.get("title") or "Spotify Playlist"
        total_detected = int(playlist.get("total_count") or len(tracks))
        total_items = len(tracks)
        batch_size = max(1, int(PLAYLIST_BATCH_SIZE or 20))
        total_waves = (total_items + batch_size - 1) // batch_size

        job = create_playlist_job(
            message.from_user.id if message.from_user else 0,
            message.chat.id,
        )
        stop_kb = playlist_stop_keyboard(job.job_id)

        try:
            await safe_delete_message(status_message)
            status_message = None
            if show_service_status:
                status_message = await message.answer(
                    bm.playlist_started(
                        playlist_title,
                        total_items,
                        total_detected,
                        batch_size=batch_size,
                    ),
                    parse_mode="HTML",
                    reply_markup=stop_kb,
                )

            delivered_count = 0
            for index, track in enumerate(tracks, start=1):
                if job.cancelled:
                    break
                track_url = track.get("url") or track.get("source_url")
                if not track_url:
                    continue
                item_started_at = time.monotonic()
                item_label = " - ".join(
                    v
                    for v in (track.get("artists"), track.get("title"))
                    if v and v != "Unknown artist"
                ) or track.get("title")
                if show_service_status and should_update_playlist_status(
                    message, index, total_items
                ):
                    await safe_edit_text(
                        status_message,
                        bm.playlist_item_progress(
                            index,
                            total_items,
                            item_label,
                            batch_size=batch_size,
                        ),
                        parse_mode="HTML",
                        reply_markup=stop_kb,
                    )
                ok = await process_spotify(
                    message,
                    direct_url=track_url,
                    preloaded_track=track,
                    suppress_delete=True,
                    skip_dedupe=True,
                )
                if ok is not False:
                    delivered_count += 1

                if job.cancelled:
                    break

                await pace_playlist_item(
                    message,
                    job,
                    item_started_at=item_started_at,
                    has_more=index < total_items,
                )

                if index % batch_size == 0 and index < total_items:
                    completed_wave = index // batch_size
                    next_start = index + 1
                    next_end = min(index + batch_size, total_items)
                    if show_service_status:
                        await safe_edit_text(
                            status_message,
                            bm.playlist_wave_pause(
                                completed_wave,
                                total_waves,
                                next_start,
                                next_end,
                                total_items,
                            ),
                            parse_mode="HTML",
                            reply_markup=stop_kb,
                        )
                    for _ in range(6):
                        if job.cancelled:
                            break
                        await asyncio.sleep(0.5)

            if delivered_count > 0:
                request_lease.mark_success()
                user_settings = await load_user_settings(db, message)
                await maybe_delete_user_message(
                    message, user_settings.get("delete_message")
                )

            await safe_delete_message(status_message)
            status_message = None
            if show_service_status:
                summary_text = (
                    bm.playlist_stopped(delivered_count, total_items)
                    if job.cancelled
                    else bm.playlist_finished(delivered_count, total_items)
                )
                finish_msg = await message.answer(
                    summary_text,
                    parse_mode="HTML",
                )
                await asyncio.sleep(3 if job.cancelled else 2)
                await safe_delete_message(finish_msg)
        finally:
            remove_playlist_job(job.job_id)
    except SpotifyError as exc:
        logging.warning("Spotify playlist metadata error: url=%s error=%s", source_url, exc)
        await safe_delete_message(status_message)
        status_message = None
        await message.reply(bm.playlist_empty())
    except asyncio.TimeoutError:
        await safe_delete_message(status_message)
        status_message = None
        await handle_download_error(
            message, business_id=business_id, text=bm.timeout_error()
        )
    except Exception as exc:
        logging.exception("Spotify playlist download failed: error=%s", exc)
        await safe_delete_message(status_message)
        status_message = None
        await handle_download_error(message, business_id=business_id)
    finally:
        if request_lease is not None:
            request_lease.finish()
        await safe_delete_message(status_message)
        await update_info(message)


async def process_spotify_url(message: types.Message, url: Optional[str] = None):
    await process_spotify(message, direct_url=url)


@router.inline_query(F.query.regexp(SPOTIFY_URL_REGEX, mode="search"))
@with_inline_query_logging("spotify", "inline_query")
async def inline_spotify_query(query: types.InlineQuery):
    try:
        await send_analytics(
            user_id=query.from_user.id,
            chat_type=query.chat_type,
            action_name="inline_spotify_audio",
        )
        source_url = _extract_spotify_url(query.query or "")
        if not source_url or not CHANNEL_ID:
            await query.answer([], cache_time=1, is_personal=True)
            return

        parsed = parse_spotify_url(source_url)
        if not parsed or parsed[0] not in {"track", "episode"}:
            await query.answer([], cache_time=1, is_personal=True)
            return

        user_settings = await db.user_settings(query.from_user.id)
        track = await get_spotify_track(source_url)
        token = create_inline_video_request(
            "spotify", source_url, query.from_user.id, user_settings
        )
        title_label = " - ".join(
            v for v in (track.get("artists"), track.get("title")) if v and v != "Unknown artist"
        ) or track.get("title") or "Spotify Audio"
        results = [
            types.InlineQueryResultArticle(
                id=f"spotify_inline:{token}",
                title="Spotify Episode" if parsed[0] == "episode" else "Spotify Audio",
                description=title_label,
                thumbnail_url=track.get("thumbnail") or get_inline_service_icon("spotify"),
                input_message_content=types.InputTextMessageContent(
                    message_text=bm.inline_send_audio_prompt("Spotify"),
                ),
                reply_markup=kb.inline_send_media_keyboard(
                    bm.inline_send_audio_button(),
                    f"inline:spotify:{token}",
                ),
            )
        ]
        await safe_answer_inline_query(query, results, cache_time=10, is_personal=True)
    except Exception as exc:
        logging.exception(
            "Error processing Spotify inline query: user_id=%s query=%s error=%s",
            query.from_user.id,
            summarize_text_for_log(query.query),
            exc,
        )
        await query.answer([], cache_time=1, is_personal=True)


@with_inline_send_logging("spotify", "inline_send")
async def _send_inline_spotify_audio(
    *,
    token: str,
    inline_message_id: str,
    actor_name: str,
    actor_user_id: int,
    request_event_id: str,
    duplicate_handler: str,
) -> None:
    request = claim_inline_video_request_for_send(
        token,
        duplicate_handler=duplicate_handler,
        actor_user_id=actor_user_id,
    )
    if request is None:
        return

    async def _edit_inline_status(
        text: str, *, with_retry_button: bool = False
    ) -> None:
        reply_markup = (
            kb.inline_send_media_keyboard(
                bm.inline_send_audio_button(), f"inline:spotify:{token}"
            )
            if with_retry_button
            else None
        )
        await safe_edit_inline_text(
            bot, inline_message_id, text, reply_markup=reply_markup
        )

    try:
        source_url = request.source_url
        parsed = parse_spotify_url(source_url)
        if not parsed or parsed[0] not in {"track", "episode"} or not CHANNEL_ID:
            reset_inline_video_request(token)
            await _edit_inline_status(bm.something_went_wrong(), with_retry_button=True)
            return

        cache_key = build_audio_cache_key(source_url)
        bot_url = await get_bot_url(bot)
        bot_avatar = await get_bot_avatar_thumbnail(bot)
        track: dict | None = None
        youtube_track: dict | None = None

        async def _send_cached(_file_id: str):
            await _edit_inline_status(bm.uploading_status())
            return None

        async def _fetch_track():
            nonlocal track, youtube_track
            track = await get_spotify_track(source_url)
            if track.get("kind") == "episode" and track.get("direct_audio_urls"):
                return track
            query_str = " - ".join(
                value for value in (track.get("artists"), track.get("title")) if value
            )
            youtube_track = await asyncio.wait_for(
                asyncio.to_thread(search_youtube_track, query_str),
                timeout=45.0,
            )
            if track.get("kind") == "episode":
                return track
            if not youtube_track or not youtube_track.get("webpage_url"):
                await _edit_inline_status(bm.spotify_source_not_found(), with_retry_button=True)
                return None
            return track

        async def _download_audio():
            await _edit_inline_status(bm.downloading_audio_status())
            base_name = f"{track['spotify_id']}_spotify_inline_audio"
            return await _download_spotify_audio_for_track(
                track,
                base_name=base_name,
                metrics_source="spotify_inline_audio_mp3",
                youtube_track=youtube_track,
            )

        async def _on_missing_audio():
            reset_inline_video_request(token)
            await _edit_inline_status(bm.something_went_wrong(), with_retry_button=True)

        async def _on_too_large():
            complete_inline_video_request(token)
            await _edit_inline_status(bm.audio_too_large())

        async def _prepare_metadata(path: str):
            return await prepare_mp3_metadata(path, track)

        async def _send_downloaded(path: str, prepared_metadata):
            await _edit_inline_status(bm.uploading_status())
            audio_thumbnail = (
                FSInputFile(str(prepared_metadata.thumbnail_path), filename="cover.jpg")
                if prepared_metadata.thumbnail_path
                else bot_avatar
            )
            return await send_audio_with_thumbnail(
                bot.send_audio,
                chat_id=CHANNEL_ID,
                audio=FSInputFile(
                    path,
                    filename=build_audio_filename((track or {}).get("title")),
                ),
                title=(track or {}).get("title"),
                performer=(track or {}).get("artists"),
                caption=f"Spotify Audio from {actor_name}",
                audio_path=path,
                bot_avatar=audio_thumbnail,
                bot_url=bot_url,
                duration=(track or {}).get("duration"),
                embed_thumbnail=False,
            )

        result = await run_audio_flow(
            cache_key=cache_key,
            db_service=db,
            send_cached=_send_cached,
            fetch_metadata=_fetch_track,
            download_audio=_download_audio,
            on_missing_audio=_on_missing_audio,
            max_file_size=MAX_FILE_SIZE,
            on_too_large=_on_too_large,
            prepare_metadata=_prepare_metadata,
            send_downloaded=_send_downloaded,
            cleanup_path=remove_file,
            user_id=actor_user_id,
            chat_id=None,
            chat_type="inline",
            service="spotify",
            url=source_url,
            title=(track or {}).get("title"),
        )
        if result is None:
            return

        edited = await safe_edit_inline_media(
            bot,
            inline_message_id,
            types.InputMediaAudio(
                media=result.file_id,
                caption=bm.captions(request.user_settings.get("captions"), None, bot_url),
                performer=(track or {}).get("artists") or build_bot_audio_performer(bot_url),
                title=(track or {}).get("title"),
                duration=coerce_audio_duration_seconds((track or {}).get("duration")),
                parse_mode="HTML",
            ),
        )
        if edited:
            complete_inline_video_request(token)
            return

        reset_inline_video_request(token)
        await _edit_inline_status(bm.something_went_wrong(), with_retry_button=True)
    except DownloadRateLimitError as exc:
        reset_inline_video_request(token)
        await _edit_inline_status(build_rate_limit_text(exc.retry_after), with_retry_button=True)
    except DownloadQueueBusyError as exc:
        reset_inline_video_request(token)
        await _edit_inline_status(build_queue_busy_text(exc.position), with_retry_button=True)
    except Exception as exc:
        logging.exception("Spotify inline send failed: error=%s", exc)
        reset_inline_video_request(token)
        await _edit_inline_status(bm.something_went_wrong(), with_retry_button=True)


chosen_inline_spotify_result, send_inline_spotify_audio_callback = (
    register_inline_send_handlers(
        router,
        service="spotify",
        result_prefix="spotify_inline:",
        callback_prefix="inline:spotify:",
        send_fn=_send_inline_spotify_audio,
        missing_inline_message_warning=(
            "Chosen inline Spotify result is missing inline_message_id"
        ),
        chosen_handler_name="chosen_inline_spotify_result",
        callback_handler_name="send_inline_spotify_audio_callback",
    )
)
