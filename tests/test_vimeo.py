from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from handlers import guest, vimeo
from services.links.detection import extract_supported_link
from services.platforms import vimeo_media
from utils.media_cache import build_cache_key_aliases


@pytest.mark.parametrize(
    ("raw_url", "expected_parsed", "expected_canonical", "expected_player"),
    [
        (
            "https://vimeo.com/76979871",
            ("76979871", None),
            "https://vimeo.com/76979871",
            "https://player.vimeo.com/video/76979871",
        ),
        (
            "https://www.vimeo.com/76979871/abcdef1234?share=copy",
            ("76979871", "abcdef1234"),
            "https://vimeo.com/76979871/abcdef1234",
            "https://player.vimeo.com/video/76979871?h=abcdef1234",
        ),
        (
            "https://vimeo.com/channels/staffpicks/76979871",
            ("76979871", None),
            "https://vimeo.com/76979871",
            "https://player.vimeo.com/video/76979871",
        ),
        (
            "https://player.vimeo.com/video/76979871?h=abcdef1234&badge=0",
            ("76979871", "abcdef1234"),
            "https://vimeo.com/76979871/abcdef1234",
            "https://player.vimeo.com/video/76979871?h=abcdef1234",
        ),
    ],
)
def test_vimeo_url_parsing_and_normalization(
    raw_url, expected_parsed, expected_canonical, expected_player
):
    assert vimeo_media.parse_vimeo_url(raw_url) == expected_parsed
    assert vimeo_media.strip_vimeo_url(raw_url) == expected_canonical
    assert vimeo_media.build_vimeo_player_url(raw_url) == expected_player


def test_vimeo_progressive_redirect_is_not_treated_as_page_url():
    redirect_url = (
        "https://player.vimeo.com/progressive_redirect/playback/76979871/container/abc/file.mp4"
    )
    assert vimeo_media.parse_vimeo_url(redirect_url) is None


def test_link_detection_and_cache_aliases_for_vimeo():
    detected = extract_supported_link("Check this out: https://vimeo.com/channels/staffpicks/76979871!")
    assert detected == ("vimeo", "https://vimeo.com/76979871")

    aliases = build_cache_key_aliases("https://player.vimeo.com/video/76979871")
    assert "https://vimeo.com/76979871" in aliases
    assert "https://www.vimeo.com/76979871" in aliases
    assert "https://player.vimeo.com/video/76979871" in aliases


@pytest.mark.asyncio
async def test_vimeo_fetch_post_uses_cobalt_primary_and_ytdlp_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(
        vimeo_media,
        "fetch_vimeo_oembed",
        AsyncMock(
            return_value={
                "title": "Demo Vimeo Film",
                "author_name": "Creator",
                "duration": 62,
                "thumbnail_url": "https://i.vimeocdn.com/video/thumb.jpg",
            }
        ),
    )

    cobalt_fetch = AsyncMock(
        return_value={
            "status": "redirect",
            "url": "https://player.vimeo.com/progressive_redirect/playback/76979871/file.mp4",
        }
    )
    svc = vimeo_media.VimeoMediaService(
        str(tmp_path),
        cobalt_api_url="http://cobalt:9000",
        cobalt_api_key="key",
        fetch_cobalt_data_func=cobalt_fetch,
        retry_async_operation_func=AsyncMock(),
    )

    post = await svc.fetch_post("https://vimeo.com/76979871")
    assert post is not None
    assert post.id == "76979871"
    assert post.description == "Demo Vimeo Film"
    assert post.use_ytdlp is False
    assert post.media_list[0].url.startswith("https://player.vimeo.com/progressive_redirect/")
    assert post.media_list[0].thumb == "https://i.vimeocdn.com/video/thumb.jpg"

    # Fallback to player.vimeo.com yt-dlp when Cobalt returns None
    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            assert url == "https://player.vimeo.com/video/76979871"
            assert self.opts["http_headers"]["Referer"] == "https://vimeo.com/"
            return {"id": "76979871", "title": "Fallback Title", "thumbnail": "https://t/1.jpg"}

    svc_fallback = vimeo_media.VimeoMediaService(
        str(tmp_path),
        cobalt_api_url="http://cobalt:9000",
        cobalt_api_key="key",
        fetch_cobalt_data_func=AsyncMock(return_value=None),
        retry_async_operation_func=AsyncMock(),
        youtube_dl_factory=_FakeYDL,
    )
    post2 = await svc_fallback.fetch_post("https://vimeo.com/76979871")
    assert post2 is not None
    assert post2.use_ytdlp is True
    assert post2.description == "Fallback Title"


@pytest.mark.asyncio
async def test_process_vimeo_uses_prefetched_cache_without_calling_fetch(monkeypatch):
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=7, username="tester", full_name="Tester"),
        business_connection_id=None,
        chat=SimpleNamespace(id=99, type="private"),
        text="https://vimeo.com/76979871",
        caption=None,
        reply_video=AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="cached-vimeo-id"))),
        reply=AsyncMock(),
        answer=AsyncMock(),
    )

    monkeypatch.setattr(vimeo, "should_skip_duplicate_business_message", AsyncMock(return_value=False))
    monkeypatch.setattr(vimeo, "react_to_message", AsyncMock())
    monkeypatch.setattr(vimeo, "send_analytics", AsyncMock())
    monkeypatch.setattr(
        vimeo,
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
    monkeypatch.setattr(vimeo, "get_bot_url", AsyncMock(return_value="https://t.me/wideougratbot"))
    monkeypatch.setattr(vimeo.db, "get_file_id", AsyncMock(return_value="cached-vimeo-id"))
    monkeypatch.setattr(
        vimeo.vimeo_service,
        "fetch_post",
        AsyncMock(side_effect=AssertionError("fetch_post must not be called on cache hit")),
    )
    monkeypatch.setattr(vimeo, "update_info", AsyncMock())

    await vimeo.process_vimeo(message)

    message.reply_video.assert_awaited_once()
    assert message.reply_video.await_args.kwargs["video"] == "cached-vimeo-id"
    assert guest._get_service_sender("vimeo") is vimeo._send_inline_vimeo_video


@pytest.mark.asyncio
async def test_process_vimeo_single_video_builds_senders_and_delivers(monkeypatch, tmp_path):
    video_file = tmp_path / "vimeo_test.mp4"
    video_file.write_bytes(b"\x00" * 64)
    status_msg = SimpleNamespace(delete=AsyncMock())
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=7, username="tester", full_name="Tester"),
        business_connection_id=None,
        chat=SimpleNamespace(id=99, type="private"),
        answer=AsyncMock(return_value=status_msg),
        reply_video=AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="new-vimeo-fid"))),
        reply=AsyncMock(),
    )
    post = vimeo_media.VimeoPost(
        id="76979871",
        description="Vimeo Demo",
        media_list=[vimeo_media.VimeoMedia(url="https://vimeo.com/76979871", type="video")],
        source_url="https://vimeo.com/76979871",
        use_ytdlp=True,
    )
    metrics = SimpleNamespace(
        url=post.source_url,
        path=str(video_file),
        size=64,
        elapsed=0.2,
        used_multipart=False,
        resumed=False,
    )

    monkeypatch.setattr(vimeo.db, "get_file_id", AsyncMock(return_value=None))
    monkeypatch.setattr(vimeo.db, "add_file", AsyncMock())
    monkeypatch.setattr(vimeo.vimeo_service, "download_media", AsyncMock(return_value=metrics))
    monkeypatch.setattr(vimeo, "send_chat_action_if_needed", AsyncMock())
    monkeypatch.setattr(vimeo, "safe_edit_text", AsyncMock())
    monkeypatch.setattr(vimeo, "safe_delete_message", AsyncMock())
    monkeypatch.setattr(vimeo, "remove_file", AsyncMock())
    monkeypatch.setattr(vimeo, "maybe_delete_user_message", AsyncMock())
    monkeypatch.setattr("services.media.delivery.build_video_send_kwargs", AsyncMock(return_value={}))

    ok = await vimeo.process_vimeo_single_video(
        message,
        post,
        post.source_url,
        "https://t.me/wideougratbot",
        {"captions": "off", "delete_message": "off", "info_buttons": "off", "url_button": "off", "audio_button": "off", "as_document": "off"},
        None,
    )

    assert ok is True
    message.reply_video.assert_awaited_once()
