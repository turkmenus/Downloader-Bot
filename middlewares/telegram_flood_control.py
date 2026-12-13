from __future__ import annotations

import asyncio
import time
from typing import Any

from aiogram import Bot
from aiogram.client.session.middlewares.base import (
    BaseRequestMiddleware,
    NextRequestMiddlewareType,
)
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import TelegramMethod
from aiogram.methods.base import TelegramType

from services.logger import logger as logging

logging = logging.bind(service="telegram_flood_control")

# Low-priority UI/ephemeral calls: never stall the bot waiting out FloodWait for these,
# and fail fast when the target chat is already inside an active FloodWait window.
_NON_CRITICAL_METHODS = frozenset(
    {
        "sendChatAction",
        "setMessageReaction",
        "editMessageText",
        "editMessageCaption",
        "editMessageReplyMarkup",
    }
)

# Long-polling has its own built-in RetryAfter backoff inside aiogram Dispatcher.
_PASSTHROUGH_METHODS = frozenset({"getUpdates"})

_GLOBAL_BUCKET = "__global__"
_MAX_TRACKED_BUCKETS = 512
_monotonic = time.monotonic


def _extract_chat_bucket(method: TelegramMethod[Any]) -> str:
    chat_id = getattr(method, "chat_id", None)
    if chat_id is None:
        return _GLOBAL_BUCKET
    return str(chat_id)


class TelegramFloodControlMiddleware(BaseRequestMiddleware):
    """Automatically waits out Telegram 429 FloodWait (RetryAfter) across all Bot API calls.

    - Coordinates concurrent requests targeting the same chat so they wait for the
      shared ``blocked_until`` deadline instead of piling on and extending the ban.
    - Fails fast on low-priority UI calls (``sendChatAction``, ``editMessageText``,
      ``setMessageReaction``) when a chat is already rate-limited.
    - Automatically retries delivery/message methods (``sendAudio``, ``sendVideo``,
      ``sendDocument``, ``sendMessage``, etc.) after ``retry_after + buffer`` seconds.
    """

    def __init__(
        self,
        *,
        max_retries: int = 3,
        max_wait_seconds: float = 120.0,
        extra_buffer_seconds: float = 1.0,
    ) -> None:
        self.max_retries = max(0, int(max_retries))
        self.max_wait_seconds = max(1.0, float(max_wait_seconds))
        self.extra_buffer_seconds = max(0.0, float(extra_buffer_seconds))
        self._blocked_until: dict[str, float] = {}

    def _prune_expired(self, now: float) -> None:
        if len(self._blocked_until) <= _MAX_TRACKED_BUCKETS:
            return
        expired = [k for k, deadline in self._blocked_until.items() if deadline <= now]
        for key in expired:
            self._blocked_until.pop(key, None)

    def _remaining_block(self, bucket: str, now: float) -> float:
        chat_deadline = self._blocked_until.get(bucket, 0.0)
        global_deadline = self._blocked_until.get(_GLOBAL_BUCKET, 0.0)
        deadline = max(chat_deadline, global_deadline)
        return max(0.0, deadline - now)

    def _record_block(self, bucket: str, wait_seconds: float) -> None:
        now = _monotonic()
        self._prune_expired(now)
        deadline = now + wait_seconds
        existing = self._blocked_until.get(bucket, 0.0)
        if deadline > existing:
            self._blocked_until[bucket] = deadline

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[TelegramType],
        bot: Bot,
        method: TelegramMethod[TelegramType],
    ) -> TelegramType:
        api_method = getattr(method, "__api_method__", "")
        if api_method in _PASSTHROUGH_METHODS:
            return await make_request(bot, method)

        bucket = _extract_chat_bucket(method)
        is_non_critical = api_method in _NON_CRITICAL_METHODS

        for attempt in range(self.max_retries + 1):
            remaining = self._remaining_block(bucket, _monotonic())
            if remaining > 0:
                if is_non_critical:
                    raise TelegramRetryAfter(
                        method=method,
                        message=f"Chat {bucket} is in active FloodWait ({remaining:.1f}s remaining)",
                        retry_after=max(1, int(remaining)),
                    )
                sleep_for = min(remaining, self.max_wait_seconds)
                if attempt == 0:
                    logging.info(
                        "Waiting %.1fs for active FloodWait window before %s (chat=%s)",
                        sleep_for,
                        api_method,
                        bucket,
                    )
                await asyncio.sleep(sleep_for)

            try:
                return await make_request(bot, method)
            except TelegramRetryAfter as exc:
                raw_retry = max(1.0, float(getattr(exc, "retry_after", 1) or 1))
                wait_seconds = min(raw_retry + self.extra_buffer_seconds, self.max_wait_seconds)
                self._record_block(bucket, wait_seconds)

                if is_non_critical or attempt >= self.max_retries or raw_retry > self.max_wait_seconds:
                    raise

                logging.warning(
                    "Telegram FloodWait on %s (chat=%s): retry_after=%ss, sleeping %.1fs (attempt %d/%d)",
                    api_method,
                    bucket,
                    int(raw_retry),
                    wait_seconds,
                    attempt + 1,
                    self.max_retries,
                )

        # Unreachable, kept for type checkers
        return await make_request(bot, method)
