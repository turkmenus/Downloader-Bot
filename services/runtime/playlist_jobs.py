from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from typing import Any, Optional

from aiogram import types

import messages as bm

_GROUP_CHAT_TYPES = frozenset({"group", "supergroup", "channel"})
GROUP_PLAYLIST_MIN_INTERVAL_SECONDS = 3.2
PRIVATE_PLAYLIST_MIN_INTERVAL_SECONDS = 0.35


@dataclass(slots=True)
class PlaylistJob:
    job_id: str
    user_id: int
    chat_id: int
    cancelled: bool = False

    def cancel(self) -> None:
        self.cancelled = True


_active_playlist_jobs: dict[str, PlaylistJob] = {}


def create_playlist_job(user_id: int, chat_id: int) -> PlaylistJob:
    job_id = uuid.uuid4().hex[:12]
    job = PlaylistJob(job_id=job_id, user_id=int(user_id or 0), chat_id=int(chat_id or 0))
    _active_playlist_jobs[job_id] = job
    return job


def get_playlist_job(job_id: str) -> Optional[PlaylistJob]:
    return _active_playlist_jobs.get(job_id)


def cancel_playlist_job(job_id: str) -> Optional[PlaylistJob]:
    job = _active_playlist_jobs.get(job_id)
    if job is not None:
        job.cancel()
    return job


def remove_playlist_job(job_id: str) -> None:
    _active_playlist_jobs.pop(job_id, None)


def playlist_stop_keyboard(job_id: str) -> types.InlineKeyboardMarkup:
    return types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=bm.playlist_stop_button(),
                    callback_data=f"playlist_stop:{job_id}",
                )
            ]
        ]
    )


def is_group_like_chat(message: Any) -> bool:
    chat = getattr(message, "chat", None)
    chat_type = getattr(chat, "type", None)
    if hasattr(chat_type, "value"):
        chat_type = chat_type.value
    return str(chat_type or "").lower() in _GROUP_CHAT_TYPES


def should_update_playlist_status(message: Any, index: int, total_items: int) -> bool:
    """In group chats, throttle playlist progress edits to conserve the 20 msg/min quota."""
    if not is_group_like_chat(message):
        return True
    return index == 1 or index == total_items or index % 3 == 0


async def pace_playlist_item(
    message: Any,
    job: PlaylistJob,
    *,
    item_started_at: float,
    has_more: bool,
) -> None:
    """Keep playlist bursts safely below Telegram's per-chat rate limits.

    Only sleeps the *remaining* time needed to hit the target interval since
    ``item_started_at`` — slow downloads pay zero extra delay, while fast/cached
    tracks in a group chat stay under Telegram's 20 messages/minute cap.
    """
    if not has_more or job.cancelled:
        return
    target_interval = (
        GROUP_PLAYLIST_MIN_INTERVAL_SECONDS
        if is_group_like_chat(message)
        else PRIVATE_PLAYLIST_MIN_INTERVAL_SECONDS
    )
    remaining = target_interval - (time.monotonic() - item_started_at)
    while remaining > 0 and not job.cancelled:
        step = min(0.25, remaining)
        await asyncio.sleep(step)
        remaining -= step

