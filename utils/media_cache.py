from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse, urlunparse

_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
_TIKTOK_VIDEO_ID_RE = re.compile(r"tiktok\.com/(?:@[^/?#]+/(?:video|photo)|v)/(\d+)", re.IGNORECASE)
_INSTAGRAM_POST_RE = re.compile(
    r"instagram\.com/(?:share/)?(p|reels|reel|tv)/([^/?#&]+)",
    re.IGNORECASE,
)
_TWITTER_STATUS_RE = re.compile(
    r"(?:twitter|x)\.com/([^/?#]+)/(?:web|status(?:es)?)/(\d{1,25})",
    re.IGNORECASE,
)
_SPOTIFY_ENTITY_RE = re.compile(
    r"spotify\.com/(?:intl-[a-z]{2}/)?(track|episode|album|playlist|show)/([A-Za-z0-9]+)",
    re.IGNORECASE,
)


def build_media_cache_key(
    base_key: str,
    *,
    variant: str | None = None,
    item_index: int | None = None,
    item_kind: str | None = None,
) -> str:
    key = (base_key or "").strip()
    if not key:
        raise ValueError("base_key must not be empty")

    if item_index is not None:
        kind = (item_kind or "media").strip() or "media"
        key = f"{key}#item:{int(item_index)}:{kind}"

    if variant:
        key = f"{key}#{variant.strip()}"

    return key


def extract_youtube_video_id(url: str | None) -> str | None:
    raw = (url or "").strip()
    if not raw:
        return None
    base = raw.split("#", 1)[0]
    try:
        parsed = urlparse(base)
    except Exception:
        return None

    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = (parsed.path or "").strip("/")

    if host == "youtu.be":
        candidate = path.split("/", 1)[0].strip()
        if candidate and _YOUTUBE_ID_RE.fullmatch(candidate):
            return candidate
        return None

    if host == "youtube.com" or host.endswith(".youtube.com") or host == "youtube-nocookie.com" or host.endswith(".youtube-nocookie.com"):
        if path == "watch":
            query = parse_qs(parsed.query or "")
            candidate = ((query.get("v") or [""])[0]).strip()
            if candidate and _YOUTUBE_ID_RE.fullmatch(candidate):
                return candidate
            return None
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2 and parts[0].lower() in {"shorts", "embed", "live", "v"}:
            candidate = parts[1].strip()
            if candidate and _YOUTUBE_ID_RE.fullmatch(candidate):
                return candidate
    return None


def extract_twitter_status_id(url: str | None) -> tuple[str, str] | None:
    """Return (tweet_id, fragment_suffix) if *url* is a Twitter/X status key."""
    raw = (url or "").strip()
    if not raw:
        return None
    if raw.startswith("twitter#tweet:"):
        rest = raw.removeprefix("twitter#tweet:")
        tweet_id, sep, frag = rest.partition("#")
        if tweet_id.isdigit():
            return tweet_id, (f"#{frag}" if sep else "")
        return None
    base, sep, frag = raw.partition("#")
    match = _TWITTER_STATUS_RE.search(base)
    if not match:
        return None
    return match.group(2), (f"#{frag}" if sep else "")


def build_cache_key_aliases(key: str | None) -> list[str]:
    """Build deterministic canonical and legacy aliases for a media cache key."""
    raw = (key or "").strip()
    if not raw:
        return []

    aliases: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        if candidate and candidate not in seen:
            seen.add(candidate)
            aliases.append(candidate)

    _add(raw)

    if raw.startswith("tiktok#"):
        return aliases

    if raw.startswith("twitter#tweet:"):
        parsed_tw = extract_twitter_status_id(raw)
        if parsed_tw:
            tweet_id, suffix = parsed_tw
            _add(f"https://twitter.com/i/status/{tweet_id}{suffix}")
            _add(f"https://x.com/i/status/{tweet_id}{suffix}")
        return aliases

    base, sep, frag = raw.partition("#")
    suffix = f"#{frag}" if sep else ""

    # 1. YouTube
    yt_id = extract_youtube_video_id(base)
    if yt_id:
        _add(f"https://www.youtube.com/watch?v={yt_id}{suffix}")
        _add(f"https://youtube.com/watch?v={yt_id}{suffix}")
        _add(f"https://www.youtube.com/shorts/{yt_id}{suffix}")
        _add(f"https://youtu.be/{yt_id}{suffix}")
        _add(f"https://music.youtube.com/watch?v={yt_id}{suffix}")
        return aliases

    # 2. TikTok
    tt_match = _TIKTOK_VIDEO_ID_RE.search(base)
    if tt_match:
        tt_id = tt_match.group(1)
        if suffix == "":
            _add(f"tiktok#video:{tt_id}")
        elif suffix == "#document":
            _add(f"tiktok#doc:{tt_id}")
        stripped = base.rstrip("/")
        _add(f"{stripped}{suffix}")
        _add(f"{stripped}/{suffix}")
        return aliases

    # 3. Instagram
    ig_match = _INSTAGRAM_POST_RE.search(base)
    if ig_match:
        kind = ig_match.group(1).lower()
        code = ig_match.group(2)
        kinds = ("reel", "reels") if kind in {"reel", "reels"} else (kind,)
        for k in kinds:
            for host in ("www.instagram.com", "instagram.com"):
                _add(f"https://{host}/{k}/{code}{suffix}")
                _add(f"https://{host}/{k}/{code}/{suffix}")
        return aliases

    # 4. Twitter / X
    tw_match = _TWITTER_STATUS_RE.search(base)
    if tw_match:
        username, tweet_id = tw_match.group(1), tw_match.group(2)
        _add(f"https://twitter.com/{username}/status/{tweet_id}{suffix}")
        _add(f"https://x.com/{username}/status/{tweet_id}{suffix}")
        _add(f"twitter#tweet:{tweet_id}{suffix}")
        _add(f"https://twitter.com/i/status/{tweet_id}{suffix}")
        _add(f"https://x.com/i/status/{tweet_id}{suffix}")
        return aliases

    # 5. Spotify
    sp_match = _SPOTIFY_ENTITY_RE.search(base)
    if sp_match:
        sp_kind, sp_id = sp_match.group(1).lower(), sp_match.group(2)
        _add(f"https://open.spotify.com/{sp_kind}/{sp_id}{suffix}")
        return aliases

    # 6. Facebook / Threads / Pinterest / SoundCloud / generic HTTP URLs
    try:
        parsed = urlparse(base)
    except Exception:
        return aliases

    host = (parsed.netloc or "").lower()
    path = parsed.path or ""
    query = f"?{parsed.query}" if parsed.query else ""

    if "facebook.com" in host:
        norm_path = re.sub(r"^/reels/([^/?#]+)", r"/reel/\1", path).rstrip("/")
        if norm_path:
            _add(f"https://www.facebook.com{norm_path}{query}{suffix}")
            _add(f"https://www.facebook.com{norm_path}/{query}{suffix}")
            if norm_path.startswith("/reel/"):
                reels_path = "/reels/" + norm_path.removeprefix("/reel/")
                _add(f"https://www.facebook.com{reels_path}{query}{suffix}")
                _add(f"https://www.facebook.com{reels_path}/{query}{suffix}")
        return aliases

    if "threads.com" in host or "threads.net" in host:
        norm_path = path.rstrip("/")
        for th_host in ("www.threads.com", "threads.com", "www.threads.net", "threads.net"):
            _add(f"https://{th_host}{norm_path}{query}{suffix}")
        return aliases

    if host in {"vimeo.com", "www.vimeo.com", "m.vimeo.com", "player.vimeo.com"} and "progressive_redirect" not in path.lower():
        vm = re.search(r"/(?:video/|videos/)?(\d+)(?:/([a-fA-F0-9]{6,32}))?/?$", path)
        if vm:
            vid = vm.group(1)
            q_hash = ((parse_qs(parsed.query or "").get("h") or [""])[0]).strip()
            vhash = vm.group(2) or (q_hash if re.fullmatch(r"[a-fA-F0-9]{6,32}", q_hash) else "")
            if vhash:
                _add(f"https://vimeo.com/{vid}/{vhash}{suffix}")
                _add(f"https://www.vimeo.com/{vid}/{vhash}{suffix}")
                _add(f"https://player.vimeo.com/video/{vid}?h={vhash}{suffix}")
            else:
                _add(f"https://vimeo.com/{vid}{suffix}")
                _add(f"https://www.vimeo.com/{vid}{suffix}")
                _add(f"https://player.vimeo.com/video/{vid}{suffix}")
            return aliases

    if host in {
        "vkvideo.ru",
        "www.vkvideo.ru",
        "m.vkvideo.ru",
        "vk.com",
        "www.vk.com",
        "m.vk.com",
        "vk.ru",
        "www.vk.ru",
        "m.vk.ru",
    }:
        from services.platforms.vk_media import parse_vk_url

        parsed_vk = parse_vk_url(base)
        if parsed_vk:
            vk_kind, vk_id, vk_key = parsed_vk
            key_query = f"?list={vk_key}" if vk_key else ""
            _add(f"https://vkvideo.ru/{vk_kind}{vk_id}{key_query}{suffix}")
            _add(f"https://vk.com/{vk_kind}{vk_id}{key_query}{suffix}")
            _add(f"https://vk.ru/{vk_kind}{vk_id}{key_query}{suffix}")
            if vk_key:
                _add(f"https://vkvideo.ru/{vk_kind}{vk_id}{suffix}")
                _add(f"https://vk.com/{vk_kind}{vk_id}{suffix}")
                _add(f"https://vk.ru/{vk_kind}{vk_id}{suffix}")
            return aliases

    if host and path and path != "/":
        stripped_base = base.rstrip("/")
        _add(f"{stripped_base}{suffix}")
        _add(f"{stripped_base}/{suffix}")

    return aliases

