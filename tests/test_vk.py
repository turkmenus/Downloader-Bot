from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from handlers import guest, vk
from services.links.detection import extract_supported_link
from services.platforms import vk_media
from services.storage.analytics_repository import AnalyticsRepositoryMixin
from utils.media_cache import build_cache_key_aliases


@pytest.mark.parametrize(
    ("raw_url", "expected_parsed", "expected_canonical"),
    [
        (
            "https://vkvideo.ru/video-180046619_456240323",
            ("video", "-180046619_456240323", None),
            "https://vkvideo.ru/video-180046619_456240323",
        ),
        (
            "https://www.vkvideo.ru/video-180046619_456240323?t=12s",
            ("video", "-180046619_456240323", None),
            "https://vkvideo.ru/video-180046619_456240323",
        ),
        (
            "https://m.vkvideo.ru/clip-180046619_456240323",
            ("clip", "-180046619_456240323", None),
            "https://vkvideo.ru/clip-180046619_456240323",
        ),
        (
            "https://vkvideo.ru/playlist/-51890028_-2/video-180046619_456240323",
            ("video", "-180046619_456240323", None),
            "https://vkvideo.ru/video-180046619_456240323",
        ),
        (
            "https://vk.com/video-180046619_456240323",
            ("video", "-180046619_456240323", None),
            "https://vkvideo.ru/video-180046619_456240323",
        ),
        (
            "https://vk.ru/clip12345_67890",
            ("clip", "12345_67890", None),
            "https://vkvideo.ru/clip12345_67890",
        ),
        (
            "https://vk.com/video_ext.php?oid=-180046619&id=456240323&hash=abcdef1234",
            ("video", "-180046619_456240323", "abcdef1234"),
            "https://vkvideo.ru/video-180046619_456240323?list=abcdef1234",
        ),
        (
            "https://vk.com/wall-180046619_1234?z=video-180046619_456240323%2Fabcdef1234",
            ("video", "-180046619_456240323", "abcdef1234"),
            "https://vkvideo.ru/video-180046619_456240323?list=abcdef1234",
        ),
    ],
)
def test_vk_url_parsing_and_normalization(raw_url, expected_parsed, expected_canonical):
    assert vk_media.parse_vk_url(raw_url) == expected_parsed
    assert vk_media.strip_vk_url(raw_url) == expected_canonical


@pytest.mark.parametrize(
    "non_video_url",
    [
        "https://vk.com/durov",
        "https://vk.com/wall-180046619_1234",
        "https://vkvideo.ru/",
        "https://vk.ru/feed",
    ],
)
def test_vk_non_video_urls_are_ignored(non_video_url):
    assert vk_media.parse_vk_url(non_video_url) is None
    assert extract_supported_link(non_video_url) is None


def test_link_detection_and_cache_aliases_for_vk():
    detected = extract_supported_link("Watch this: https://vk.com/video-180046619_456240323!")
    assert detected == ("vk", "https://vkvideo.ru/video-180046619_456240323")

    detected_clip = extract_supported_link("Clip: https://vkvideo.ru/clip-180046619_456240323")
    assert detected_clip == ("vk", "https://vkvideo.ru/clip-180046619_456240323")

    aliases = build_cache_key_aliases("https://vk.com/video-180046619_456240323")
    assert "https://vkvideo.ru/video-180046619_456240323" in aliases
    assert "https://vk.com/video-180046619_456240323" in aliases
    assert "https://vk.ru/video-180046619_456240323" in aliases


def test_vk_audio_callback_and_analytics_mapping():
    cb = vk._audio_callback_for_url("https://vkvideo.ru/video-180046619_456240323")
    assert cb == "audio:vk:video:-180046619_456240323"
    assert len(cb.encode("utf-8")) <= 64

    assert AnalyticsRepositoryMixin._map_action_to_service("vk_video") == "VK"
    assert AnalyticsRepositoryMixin._map_action_to_service("inline_vk_video") == "VK"


@pytest.mark.asyncio
async def test_vk_fetch_post_uses_cobalt_primary_and_ytdlp_fallback(tmp_path):
    cobalt_fetch = AsyncMock(
        return_value={
            "status": "redirect",
            "url": "https://cs1234.vkuservideo.net/path/video.mp4",
            "output": {"metadata": {"title": "Demo VK Video"}},
        }
    )
    svc = vk_media.VkMediaService(
        str(tmp_path),
        cobalt_api_url="http://cobalt:9000",
        cobalt_api_key="key",
        fetch_cobalt_data_func=cobalt_fetch,
        retry_async_operation_func=AsyncMock(),
    )

    post = await svc.fetch_post("https://vk.com/video-180046619_456240323")
    assert post is not None
    assert post.id == "video-180046619_456240323"
    assert post.description == "Demo VK Video"
    assert post.use_ytdlp is False
    assert post.media_list[0].url == "https://cs1234.vkuservideo.net/path/video.mp4"

    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            assert url == "https://vkvideo.ru/video-180046619_456240323"
            assert self.opts["http_headers"]["Referer"] == "https://vkvideo.ru/"
            return {
                "id": "-180046619_456240323",
                "title": "Fallback VK Title",
                "uploader": "VK Channel",
                "duration": 95,
                "thumbnail": "https://sun9-1.userapi.com/thumb.jpg",
            }

    svc_fallback = vk_media.VkMediaService(
        str(tmp_path),
        cobalt_api_url="http://cobalt:9000",
        cobalt_api_key="key",
        fetch_cobalt_data_func=AsyncMock(return_value=None),
        retry_async_operation_func=AsyncMock(),
        youtube_dl_factory=_FakeYDL,
    )
    post2 = await svc_fallback.fetch_post("https://vkvideo.ru/video-180046619_456240323")
    assert post2 is not None
    assert post2.use_ytdlp is True
    assert post2.description == "Fallback VK Title"
    assert post2.author == "VK Channel"
    assert post2.duration == 95
    assert post2.media_list[0].thumb == "https://sun9-1.userapi.com/thumb.jpg"


@pytest.mark.asyncio
async def test_process_vk_uses_prefetched_cache_without_calling_fetch(monkeypatch):
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=7, username="tester", full_name="Tester"),
        business_connection_id=None,
        chat=SimpleNamespace(id=99, type="private"),
        text="https://vkvideo.ru/video-180046619_456240323",
        caption=None,
        reply_video=AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="cached-vk-id"))),
        reply=AsyncMock(),
        answer=AsyncMock(),
    )

    monkeypatch.setattr(vk, "should_skip_duplicate_business_message", AsyncMock(return_value=False))
    monkeypatch.setattr(vk, "react_to_message", AsyncMock())
    monkeypatch.setattr(vk, "send_analytics", AsyncMock())
    monkeypatch.setattr(
        vk,
        "load_user_settings",
        AsyncMock(
            return_value={
                "captions": "off",
                "delete_message": "off",
                "info_buttons": "off",
                "url_button": "on",
                "audio_button": "on",
                "as_document": "off",
            }
        ),
    )
    monkeypatch.setattr(vk, "get_bot_url", AsyncMock(return_value="https://t.me/wideougratbot"))
    monkeypatch.setattr(vk.db, "get_file_id", AsyncMock(return_value="cached-vk-id"))
    monkeypatch.setattr(
        vk.vk_service,
        "fetch_post",
        AsyncMock(side_effect=AssertionError("fetch_post must not be called on cache hit")),
    )
    monkeypatch.setattr(vk, "update_info", AsyncMock())

    await vk.process_vk(message)

    message.reply_video.assert_awaited_once()
    assert message.reply_video.await_args.kwargs["video"] == "cached-vk-id"
    assert guest._get_service_sender("vk") is vk._send_inline_vk_video
