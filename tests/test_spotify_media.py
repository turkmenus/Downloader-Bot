import pytest

from services.platforms import spotify_media


class _FakeResponse:
    def __init__(self, text: str, *, status: int = 200):
        self._text = text
        self.status = status
        self.headers = {"Content-Type": "application/json"}

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class _FakeSpotifySession:
    def get(self, url, **_kwargs):
        if url == "https://open.spotify.com/oembed":
            return _FakeResponse(
                '{"title":"Never Gonna Give You Up",'
                '"thumbnail_url":"https://i.scdn.co/image/cover"}'
            )
        return _FakeResponse(
            '<meta property="og:description" '
            'content="Rick Astley · Whenever You Need Somebody · 1987">'
        )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://open.spotify.com/track/abc123?si=demo", ("track", "abc123")),
        ("https://open.spotify.com/intl-ua/track/abc123", ("track", "abc123")),
        ("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=demo", ("playlist", "37i9dQZF1DXcBWIGoYBM5M")),
        ("https://open.spotify.com/intl-tr/album/4aawyAB9vmqN3uQ7FjRGTy", ("album", "4aawyAB9vmqN3uQ7FjRGTy")),
        ("spotify:track:abc123", ("track", "abc123")),
        ("https://example.com/track/abc123", None),
    ],
)
def test_parse_spotify_url(url, expected):
    assert spotify_media.parse_spotify_url(url) == expected


def test_parse_spotify_description_extracts_track_metadata():
    assert spotify_media.parse_spotify_description(
        "Artist Name · Track Name · 2026", "Fallback"
    ) == {
        "artists": "Artist Name",
        "title": "Track Name",
        "date": "2026",
    }


def test_parse_spotify_description_deduplicates_repeated_artist():
    assert spotify_media.parse_spotify_description(
        "SUDNO, sudno, SUDNO, Sudno, SUDNO · Тону · 2023",
        "Fallback",
    )["artists"] == "SUDNO"


def test_spotify_oembed_cover_is_upgraded_to_640_pixels():
    original = "https://i.scdn.co/image/ab67616d00001e02abcdef"

    assert spotify_media.get_high_resolution_spotify_image_url(original) == (
        "https://i.scdn.co/image/ab67616d0000b273abcdef"
    )


@pytest.mark.asyncio
async def test_oembed_track_keeps_track_title_when_page_description_names_album():
    track = await spotify_media._get_oembed_track(
        _FakeSpotifySession(),
        "https://open.spotify.com/track/4PTG3Z6ehGkBFwjybzWkR8",
        "4PTG3Z6ehGkBFwjybzWkR8",
    )

    assert track["title"] == "Never Gonna Give You Up"
    assert track["artists"] == "Rick Astley"


@pytest.mark.asyncio
async def test_embed_collection_parses_playlist_tracks():
    class _FakeEmbedSession:
        def get(self, url, **_kwargs):
            assert url == "https://open.spotify.com/embed/playlist/PL123"
            html_page = (
                '<script id="__NEXT_DATA__" type="application/json">'
                '{"props":{"pageProps":{"state":{"data":{"entity":{'
                '"type":"playlist","name":"My Hits",'
                '"coverArt":{"sources":[{"url":"https://i.scdn.co/image/ab67616d00001e02abcdef"}]},'
                '"trackList":['
                '{"uri":"spotify:track:TRK1","title":"Song One","subtitle":"Artist A,\\u00a0Artist B","duration":185000},'
                '{"uri":"spotify:track:TRK2","title":"Song Two","subtitle":"Artist C","duration":210400}'
                ']}}}}}}'
                "</script>"
            )
            return _FakeResponse(html_page)

    playlist = await spotify_media._get_embed_collection(_FakeEmbedSession(), "playlist", "PL123", 10)
    assert playlist["title"] == "My Hits"
    assert playlist["total_count"] == 2
    assert len(playlist["tracks"]) == 2
    assert playlist["tracks"][0]["spotify_id"] == "TRK1"
    assert playlist["tracks"][0]["title"] == "Song One"
    assert playlist["tracks"][0]["artists"] == "Artist A, Artist B"
    assert playlist["tracks"][0]["duration"] == 185
    assert playlist["tracks"][0]["url"] == "https://open.spotify.com/track/TRK1"
    assert playlist["tracks"][0]["thumbnail"] == "https://i.scdn.co/image/ab67616d0000b273abcdef"


@pytest.mark.asyncio
async def test_parse_and_embed_episode_extracts_direct_audio_urls():
    assert spotify_media.parse_spotify_url(
        "https://open.spotify.com/intl-tr/episode/7p1yx8SBLwt35YXkFU3uW9?si=abc"
    ) == ("episode", "7p1yx8SBLwt35YXkFU3uW9")
    assert spotify_media.parse_spotify_url(
        "https://open.spotify.com/show/2MAi0BvDc6GTFvKFPXnkCL"
    ) == ("show", "2MAi0BvDc6GTFvKFPXnkCL")

    class _FakeEpisodeSession:
        def get(self, url, **_kwargs):
            assert url == "https://open.spotify.com/embed/episode/EP123"
            html_page = (
                '<script id="__NEXT_DATA__" type="application/json">'
                '{"props":{"pageProps":{"state":{"data":{'
                '"entity":{'
                '"type":"episode","title":"Nutuk Bölüm 1","subtitle":"Her Gün 10 Dakika Nutuk",'
                '"duration":612000,"releaseDate":{"isoString":"2025-10-29T00:00:00Z"},'
                '"relatedEntityCoverArt":[{"url":"https://image-cdn.spotifycdn.com/cover640","maxWidth":640,"maxHeight":640}]'
                '},'
                '"defaultAudioFileObject":{'
                '"passthroughUrl":"https://cdn.example.com/nutuk1.mp3",'
                '"url":["https://audio4-fa.scdn.co/audio/abc123"]'
                '}'
                '}}}}}'
                "</script>"
            )
            return _FakeResponse(html_page)

    ep = await spotify_media._get_embed_episode(_FakeEpisodeSession(), "EP123")
    assert ep["kind"] == "episode"
    assert ep["title"] == "Nutuk Bölüm 1"
    assert ep["artists"] == "Her Gün 10 Dakika Nutuk"
    assert ep["duration"] == 612
    assert ep["thumbnail"] == "https://image-cdn.spotifycdn.com/cover640"
    assert ep["direct_audio_urls"] == [
        "https://cdn.example.com/nutuk1.mp3",
        "https://audio4-fa.scdn.co/audio/abc123",
    ]
