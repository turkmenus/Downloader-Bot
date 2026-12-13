from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramRetryAfter

from middlewares.telegram_flood_control import TelegramFloodControlMiddleware
from services.runtime import playlist_jobs


@pytest.mark.asyncio
async def test_flood_control_retries_send_audio_after_retry_after(monkeypatch):
    sleeps: list[float] = []
    clock = {"now": 1000.0}

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr("middlewares.telegram_flood_control.asyncio.sleep", fake_sleep)
    monkeypatch.setattr("middlewares.telegram_flood_control._monotonic", lambda: clock["now"])

    mw = TelegramFloodControlMiddleware(max_retries=2, extra_buffer_seconds=1.0)
    method = SimpleNamespace(__api_method__="sendAudio", chat_id=-1005752394986)
    calls = {"count": 0}

    async def make_request(_bot, _method):
        calls["count"] += 1
        if calls["count"] == 1:
            raise TelegramRetryAfter(
                method=_method,
                message="Flood control exceeded",
                retry_after=39,
            )
        return "delivered"

    result = await mw(make_request, SimpleNamespace(), method)
    assert result == "delivered"
    assert calls["count"] == 2
    assert sleeps == [40.0]


@pytest.mark.asyncio
async def test_flood_control_fails_fast_on_non_critical_ui_calls_while_blocked(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("middlewares.telegram_flood_control.asyncio.sleep", fake_sleep)

    mw = TelegramFloodControlMiddleware(max_retries=2, extra_buffer_seconds=1.0)
    mw._record_block("-1005752394986", 30.0)

    called = {"count": 0}

    async def make_request(_bot, _method):
        called["count"] += 1
        return True

    edit_method = SimpleNamespace(__api_method__="editMessageText", chat_id=-1005752394986)
    with pytest.raises(TelegramRetryAfter):
        await mw(make_request, SimpleNamespace(), edit_method)

    assert called["count"] == 0
    assert sleeps == []


@pytest.mark.asyncio
async def test_flood_control_passes_get_updates_through_without_sleeping(monkeypatch):
    mw = TelegramFloodControlMiddleware(max_retries=2)
    method = SimpleNamespace(__api_method__="getUpdates")

    async def make_request(_bot, _method):
        raise TelegramRetryAfter(method=_method, message="Flood", retry_after=5)

    with pytest.raises(TelegramRetryAfter):
        await mw(make_request, SimpleNamespace(), method)


@pytest.mark.asyncio
async def test_group_playlist_pacing_and_status_throttling(monkeypatch):
    group_msg = SimpleNamespace(chat=SimpleNamespace(type="supergroup"))
    private_msg = SimpleNamespace(chat=SimpleNamespace(type="private"))

    assert playlist_jobs.is_group_like_chat(group_msg) is True
    assert playlist_jobs.is_group_like_chat(private_msg) is False

    assert playlist_jobs.should_update_playlist_status(group_msg, 1, 20) is True
    assert playlist_jobs.should_update_playlist_status(group_msg, 2, 20) is False
    assert playlist_jobs.should_update_playlist_status(group_msg, 3, 20) is True
    assert playlist_jobs.should_update_playlist_status(group_msg, 20, 20) is True
    assert playlist_jobs.should_update_playlist_status(private_msg, 2, 20) is True

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(playlist_jobs.asyncio, "sleep", fake_sleep)
    now = 100.0
    monkeypatch.setattr(playlist_jobs.time, "monotonic", lambda: now)

    job = playlist_jobs.PlaylistJob(job_id="abc", user_id=1, chat_id=-1001)
    # Fast cached item (0.2s elapsed) in group chat should sleep ~3.0s
    await playlist_jobs.pace_playlist_item(
        group_msg, job, item_started_at=99.8, has_more=True
    )
    assert round(sum(sleeps), 2) == 3.0

    # Slow item (5.0s elapsed) should not add any extra sleep
    sleeps.clear()
    await playlist_jobs.pace_playlist_item(
        group_msg, job, item_started_at=95.0, has_more=True
    )
    assert sleeps == []

    # Cancelled job should not sleep
    job.cancel()
    await playlist_jobs.pace_playlist_item(
        group_msg, job, item_started_at=100.0, has_more=True
    )
    assert sleeps == []
