from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Optional

from aiogram import types

import messages as bm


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
