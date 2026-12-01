from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from handlers import spotify
from utils.download_manager import DownloadMetrics


@pytest.mark.asyncio
async def test_process_spotify_downloads_matching_track_with_metadata(monkeypatch, tmp_path):
    audio_path = tmp_path / "spotify.mp3"
    audio_path.write_bytes(b"audio")
    metrics = DownloadMetrics(
        url="https://youtube.com/watch?v=abcdefghijk",
        path=str(audio_path),
        size=audio_path.stat().st_size,
        elapsed=0.1,
        used_multipart=False,
        resumed=False,
    )
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=7, username="tester", full_name="Tester"),
        business_connection_id=None,
        chat=SimpleNamespace(id=99, type="private"),
        answer=AsyncMock(return_value=SimpleNamespace(delete=AsyncMock())),
        reply_audio=AsyncMock(
            return_value=SimpleNamespace(audio=SimpleNamespace(file_id="telegram-audio-id"))
        ),
        reply=AsyncMock(),
    )
    track = {
        "spotify_id": "abc123",
        "title": "Track Name",
        "artists": "Artist Name",
        "thumbnail": "https://i.scdn.co/image/cover",
        "duration": 201,
        "source_url": "https://open.spotify.com/track/abc123",
    }

    monkeypatch.setattr(spotify, "should_skip_duplicate_business_message", AsyncMock(return_value=False))
    monkeypatch.setattr(spotify, "react_to_message", AsyncMock())
    monkeypatch.setattr(spotify, "send_analytics", AsyncMock())
    monkeypatch.setattr(spotify, "load_user_settings", AsyncMock(return_value={"captions": "off", "delete_message": "off"}))
    monkeypatch.setattr(spotify, "get_bot_url", AsyncMock(return_value="https://t.me/maxloadbot"))
    monkeypatch.setattr(spotify, "get_bot_avatar_thumbnail", AsyncMock(return_value=None))
    monkeypatch.setattr(spotify.db, "get_file_id", AsyncMock(return_value=None))
    monkeypatch.setattr(spotify.db, "add_file", AsyncMock())
    monkeypatch.setattr(spotify, "get_spotify_track", AsyncMock(return_value=track))
    monkeypatch.setattr(spotify, "search_youtube_track", lambda _query: {"webpage_url": metrics.url})
    monkeypatch.setattr(spotify, "download_mp3_with_ytdlp_metrics", AsyncMock(return_value=metrics))
    prepared_metadata = SimpleNamespace(thumbnail_path=None, cleanup=Mock())
    monkeypatch.setattr(
        spotify,
        "prepare_mp3_metadata",
        AsyncMock(return_value=prepared_metadata),
    )
    monkeypatch.setattr(spotify, "send_chat_action_if_needed", AsyncMock())
    monkeypatch.setattr(spotify, "safe_edit_text", AsyncMock(return_value=True))
    monkeypatch.setattr(spotify, "safe_delete_message", AsyncMock())
    monkeypatch.setattr(spotify, "remove_file", AsyncMock())
    monkeypatch.setattr(spotify, "update_info", AsyncMock())

    await spotify.process_spotify(
        message, direct_url="https://open.spotify.com/track/abc123?si=demo"
    )

    spotify.download_mp3_with_ytdlp_metrics.assert_awaited_once()
    spotify.prepare_mp3_metadata.assert_awaited_once_with(str(audio_path), track)
    prepared_metadata.cleanup.assert_called_once_with()
    kwargs = message.reply_audio.await_args.kwargs
    assert kwargs["audio"].filename == "Track Name.mp3"
    assert kwargs["title"] == "Track Name"
    assert kwargs["performer"] == "Artist Name"
    assert kwargs["duration"] == 201
    spotify.db.add_file.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_spotify_playlist_downloads_and_uses_cache_for_tracks(monkeypatch):
    status_msg = SimpleNamespace(delete=AsyncMock())
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=7, username="tester", full_name="Tester"),
        business_connection_id=None,
        chat=SimpleNamespace(id=99, type="private"),
        answer=AsyncMock(return_value=status_msg),
        reply_audio=AsyncMock(
            return_value=SimpleNamespace(audio=SimpleNamespace(file_id="cached-track-id"))
        ),
        reply=AsyncMock(),
    )
    playlist_data = {
        "id": "spotify:playlist:PL123",
        "spotify_id": "PL123",
        "kind": "playlist",
        "title": "Test Playlist",
        "total_count": 2,
        "tracks": [
            {
                "spotify_id": "T1",
                "title": "Track 1",
                "artists": "Artist 1",
                "duration": 180,
                "url": "https://open.spotify.com/track/T1",
                "source_url": "https://open.spotify.com/track/T1",
            },
            {
                "spotify_id": "T2",
                "title": "Track 2",
                "artists": "Artist 2",
                "duration": 200,
                "url": "https://open.spotify.com/track/T2",
                "source_url": "https://open.spotify.com/track/T2",
            },
        ],
    }

    monkeypatch.setattr(spotify, "should_skip_duplicate_business_message", AsyncMock(return_value=False))
    monkeypatch.setattr(spotify, "react_to_message", AsyncMock())
    monkeypatch.setattr(spotify, "send_analytics", AsyncMock())
    monkeypatch.setattr(spotify, "load_user_settings", AsyncMock(return_value={"captions": "off", "delete_message": "off"}))
    monkeypatch.setattr(spotify, "get_bot_url", AsyncMock(return_value="https://t.me/maxloadbot"))
    monkeypatch.setattr(spotify, "get_spotify_playlist", AsyncMock(return_value=playlist_data))
    monkeypatch.setattr(spotify.db, "get_file_id", AsyncMock(side_effect=lambda key: f"cached-{key}"))
    monkeypatch.setattr(spotify, "download_mp3_with_ytdlp_metrics", AsyncMock())
    monkeypatch.setattr(spotify, "send_chat_action_if_needed", AsyncMock())
    monkeypatch.setattr(spotify, "safe_edit_text", AsyncMock(return_value=True))
    monkeypatch.setattr(spotify, "safe_delete_message", AsyncMock())
    monkeypatch.setattr(spotify, "update_info", AsyncMock())
    monkeypatch.setattr(spotify.asyncio, "sleep", AsyncMock())

    await spotify.process_spotify(
        message, direct_url="https://open.spotify.com/playlist/PL123?si=abc"
    )

    assert message.reply_audio.await_count == 2
    spotify.download_mp3_with_ytdlp_metrics.assert_not_awaited()
    assert message.reply_audio.await_args_list[0].kwargs["title"] == "Track 1"
    assert message.reply_audio.await_args_list[1].kwargs["title"] == "Track 2"


@pytest.mark.asyncio
async def test_process_spotify_playlist_batches_waves_and_supports_stop(monkeypatch):
    status_msg = SimpleNamespace(delete=AsyncMock())
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=7, username="tester", full_name="Tester"),
        business_connection_id=None,
        chat=SimpleNamespace(id=99, type="private"),
        answer=AsyncMock(return_value=status_msg),
        reply_audio=AsyncMock(
            return_value=SimpleNamespace(audio=SimpleNamespace(file_id="cached-track-id"))
        ),
        reply=AsyncMock(),
    )
    playlist_data = {
        "id": "spotify:playlist:PLWAVE",
        "spotify_id": "PLWAVE",
        "kind": "playlist",
        "title": "Wave Playlist",
        "total_count": 3,
        "tracks": [
            {
                "spotify_id": f"T{i}",
                "title": f"Track {i}",
                "artists": f"Artist {i}",
                "duration": 180,
                "url": f"https://open.spotify.com/track/T{i}",
                "source_url": f"https://open.spotify.com/track/T{i}",
            }
            for i in range(1, 4)
        ],
    }

    monkeypatch.setattr(spotify, "PLAYLIST_BATCH_SIZE", 2)
    monkeypatch.setattr(spotify, "should_skip_duplicate_business_message", AsyncMock(return_value=False))
    monkeypatch.setattr(spotify, "react_to_message", AsyncMock())
    monkeypatch.setattr(spotify, "send_analytics", AsyncMock())
    monkeypatch.setattr(spotify, "load_user_settings", AsyncMock(return_value={"captions": "off", "delete_message": "off"}))
    monkeypatch.setattr(spotify, "get_bot_url", AsyncMock(return_value="https://t.me/maxloadbot"))
    monkeypatch.setattr(spotify, "get_spotify_playlist", AsyncMock(return_value=playlist_data))
    monkeypatch.setattr(spotify.db, "get_file_id", AsyncMock(side_effect=lambda key: f"cached-{key}"))
    monkeypatch.setattr(spotify, "download_mp3_with_ytdlp_metrics", AsyncMock())
    monkeypatch.setattr(spotify, "send_chat_action_if_needed", AsyncMock())
    safe_edit_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(spotify, "safe_edit_text", safe_edit_mock)
    monkeypatch.setattr(spotify, "safe_delete_message", AsyncMock())
    monkeypatch.setattr(spotify, "update_info", AsyncMock())
    monkeypatch.setattr(spotify.asyncio, "sleep", AsyncMock())

    await spotify.process_spotify_playlist(
        message, direct_url="https://open.spotify.com/playlist/PLWAVE"
    )

    assert message.reply_audio.await_count == 3
    edited_texts = [call.args[1] for call in safe_edit_mock.await_args_list]
    assert any("⏸" in text and "1/2" in text for text in edited_texts)


@pytest.mark.asyncio
async def test_process_spotify_episode_uses_direct_audio_without_youtube_search(monkeypatch, tmp_path):
    mp3_file = tmp_path / "nutuk_ep.mp3"
    mp3_file.write_bytes(b"ID3" + b"\x00" * 128)
    status_msg = SimpleNamespace(delete=AsyncMock())
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=7, username="tester", full_name="Tester"),
        business_connection_id=None,
        chat=SimpleNamespace(id=99, type="private"),
        answer=AsyncMock(return_value=status_msg),
        reply_audio=AsyncMock(
            return_value=SimpleNamespace(audio=SimpleNamespace(file_id="ep-file-id"))
        ),
        reply=AsyncMock(),
    )
    episode_meta = {
        "id": "spotify:episode:EPNUTUK1",
        "spotify_id": "EPNUTUK1",
        "kind": "episode",
        "title": "Nutuk Bölüm 1",
        "artists": "Her Gün 10 Dakika Nutuk",
        "album": "Her Gün 10 Dakika Nutuk",
        "duration": 600,
        "thumbnail": None,
        "url": "https://open.spotify.com/episode/EPNUTUK1",
        "source_url": "https://open.spotify.com/episode/EPNUTUK1",
        "direct_audio_urls": ["https://audio4-fa.scdn.co/audio/nutuk1"],
    }
    direct_metrics = SimpleNamespace(path=str(mp3_file), size=131, elapsed=0.5)

    monkeypatch.setattr(spotify, "should_skip_duplicate_business_message", AsyncMock(return_value=False))
    monkeypatch.setattr(spotify, "react_to_message", AsyncMock())
    monkeypatch.setattr(spotify, "send_analytics", AsyncMock())
    monkeypatch.setattr(spotify, "load_user_settings", AsyncMock(return_value={"captions": "off", "delete_message": "off"}))
    monkeypatch.setattr(spotify, "get_bot_url", AsyncMock(return_value="https://t.me/wideougratbot"))
    monkeypatch.setattr(spotify, "get_bot_avatar_thumbnail", AsyncMock(return_value=None))
    monkeypatch.setattr(spotify.db, "get_file_id", AsyncMock(return_value=None))
    monkeypatch.setattr(spotify.db, "add_file", AsyncMock())
    monkeypatch.setattr(spotify, "get_spotify_track", AsyncMock(return_value=episode_meta))
    monkeypatch.setattr(spotify, "download_direct_audio_as_mp3", AsyncMock(return_value=direct_metrics))
    yt_search_mock = AsyncMock(side_effect=AssertionError("YouTube search should not run when direct episode audio works"))
    monkeypatch.setattr(spotify, "search_youtube_track", yt_search_mock)
    monkeypatch.setattr(
        spotify,
        "prepare_mp3_metadata",
        AsyncMock(return_value=SimpleNamespace(thumbnail_path=None, cleanup=lambda: None)),
    )
    monkeypatch.setattr(spotify, "send_chat_action_if_needed", AsyncMock())
    monkeypatch.setattr(spotify, "safe_edit_text", AsyncMock(return_value=True))
    monkeypatch.setattr(spotify, "safe_delete_message", AsyncMock())
    monkeypatch.setattr(spotify, "remove_file", AsyncMock())
    monkeypatch.setattr(spotify, "update_info", AsyncMock())

    await spotify.process_spotify(
        message, direct_url="https://open.spotify.com/episode/EPNUTUK1?si=xyz"
    )

    spotify.download_direct_audio_as_mp3.assert_awaited_once()
    message.reply_audio.assert_awaited_once()
    assert message.reply_audio.await_args.kwargs["title"] == "Nutuk Bölüm 1"
