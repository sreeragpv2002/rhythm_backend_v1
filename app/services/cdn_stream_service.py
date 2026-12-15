import asyncio
import logging
import re
import threading
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests

from core.cache import ttl_cache
from core.config import settings

logger = logging.getLogger(__name__)

YOUTUBE_PLAYER_API_URL = "https://www.youtube.com/youtubei/v1/player?prettyPrint=false"

YOUTUBE_INNERTUBE_CLIENTS: tuple[dict[str, Any], ...] = (
    {
        "name": "IOS",
        "user_agent": "com.google.ios.youtube/20.10.4 (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)",
        "context": {
            "clientName": "IOS",
            "clientVersion": "20.10.4",
            "deviceMake": "Apple",
            "deviceModel": "iPhone16,2",
            "osName": "iPhone",
            "osVersion": "18.3.2.22D82",
            "hl": "en",
            "gl": "US",
        },
    },
    {
        "name": "ANDROID_VR",
        "user_agent": (
            "com.google.android.apps.youtube.vr.oculus/1.60.19 "
            "(Linux; U; Android 12L; eureka-user Build/SQ3A.220605.009.A1) gzip"
        ),
        "context": {
            "clientName": "ANDROID_VR",
            "clientVersion": "1.60.19",
            "deviceMake": "Oculus",
            "deviceModel": "Quest 3",
            "osName": "Android",
            "osVersion": "12L",
            "androidSdkVersion": 32,
            "hl": "en",
            "gl": "US",
        },
    },
    {
        "name": "TVHTML5_SIMPLY_EMBEDDED_PLAYER",
        "user_agent": "Mozilla/5.0 (SMART-TV; LINUX; Tizen 6.0) AppleWebKit/537.36",
        "context": {
            "clientName": "TVHTML5_SIMPLY_EMBEDDED_PLAYER",
            "clientVersion": "2.0",
            "hl": "en",
            "gl": "US",
        },
    },
)

PIPED_FALLBACK_INSTANCES = (
    "https://api.piped.private.coffee",
    "https://pipedapi.kavin.rocks",
)

INVIDIOUS_FALLBACK_INSTANCES = (
    "https://inv.nadeko.net",
    "https://invidious.nerdvpn.de",
    "https://yewtu.be",
)


def extract_youtube_video_id(value: str | None) -> str:
    """
    Extracts a YouTube video ID from a full YouTube / YouTube Music URL,
    or returns the stripped ID if already an ID.
    """
    if not value:
        return ""
    raw = str(value).strip()
    if not raw:
        return ""

    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        host = (parsed.netloc or "").lower()
        path_parts = [p for p in (parsed.path or "").split("/") if p]
        if "youtu.be" in host and path_parts:
            return path_parts[0]
        if "youtube.com" in host or "youtube-nocookie.com" in host:
            qs = parse_qs(parsed.query)
            if qs.get("v") and qs["v"][0]:
                return qs["v"][0].strip()
            if len(path_parts) >= 2 and path_parts[0] in ("shorts", "embed", "live", "v"):
                return path_parts[1]
    return raw


def clean_song_title(title: str) -> str:
    """
    Cleans song titles by stripping extraneous video metadata, brackets, and labels.
    Example: 'Premalu | Kuthanthram Video Song | Fahadh Faasil' -> 'Kuthanthram'
    """
    if not title:
        return ""
    cleaned = re.sub(r"\[.*?\]|\(.*?\)", "", title)
    cleaned = re.sub(
        r"\b(official video|video song|lyrical video|full song|audio song|4k video|remix|hd|visualizer)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    parts = [p.strip() for p in re.split(r"[|•\-:]", cleaned) if p.strip()]
    if parts:
        return parts[0]
    return cleaned.strip()


def extract_movie_or_album(title: str) -> str | None:
    """
    Extracts movie or soundtrack name from typical Indian song title patterns.
    """
    if not title:
        return None
    m = re.search(r"(?:from|from\s+the\s+movie)\s*[\"']?([^\"'\]\)\|\-]+)[\"']?", title, re.IGNORECASE)
    if m:
        cand = m.group(1).strip()
        if len(cand) > 1:
            return cand
    parts = [p.strip() for p in re.split(r"[|•\-:]", title) if p.strip()]
    if len(parts) >= 2:
        cand = parts[1]
        cand = re.sub(
            r"\b(official video|video song|lyrical video|full song|audio song|4k video|remix|hd|visualizer|teaser|trailer)\b",
            "",
            cand,
            flags=re.IGNORECASE,
        ).strip()
        if len(cand) > 1:
            return cand
    return None


def clean_artist_for_search(artist: str | None) -> str:
    """Strips noise words and channel suffixes from YouTube channel names."""
    if not artist:
        return ""
    cleaned = re.sub(r"\s*-\s*Topic\b", "", artist, flags=re.IGNORECASE).strip()
    cleaned = re.sub(
        r"\b(vevo|official channel|records|music|audio|media|entertainment|malayalam|tamil|telugu|hindi|kannada|south|india)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    primary = cleaned.split(",")[0].strip()
    return re.sub(r"\s+", " ", primary).strip()


def generate_search_candidates(title: str, artist: str | None = None) -> list[str]:
    """Generates ordered search query candidates from title and artist."""
    candidates = []
    clean_title = clean_song_title(title)
    movie = extract_movie_or_album(title)
    clean_art = clean_artist_for_search(artist)

    if clean_title and movie and movie.lower() != clean_title.lower():
        candidates.append(f"{clean_title} {movie}")
    if clean_title and clean_art and clean_art.lower() != clean_title.lower():
        candidates.append(f"{clean_title} {clean_art}")
    if clean_title:
        candidates.append(clean_title)

    raw_parts = [p.strip() for p in re.split(r"[|•\-:]", title) if p.strip()]
    if len(raw_parts) >= 2:
        p0 = clean_song_title(raw_parts[0])
        p1 = clean_song_title(raw_parts[1])
        if p0 and p1:
            candidates.append(f"{p0} {p1}")

    if title:
        candidates.append(re.sub(r"\[.*?\]|\(.*?\)", "", title).strip())

    seen = set()
    result = []
    for c in candidates:
        norm = re.sub(r"\s+", " ", c).strip()
        if norm and norm.lower() not in seen:
            seen.add(norm.lower())
            result.append(norm)
    return result


def extract_best_cdn_audio(download_data: Any) -> tuple[str, list[dict[str, str]], str]:
    """Extracts the highest bitrate direct audio URL and quality list."""
    if not download_data:
        return "", [], ""

    if isinstance(download_data, str):
        return download_data, [{"quality": "standard", "url": download_data}], "standard"

    if isinstance(download_data, list) and len(download_data) > 0:
        clean_list = []
        for item in download_data:
            if isinstance(item, dict) and item.get("url"):
                clean_list.append({"quality": str(item.get("quality", "unknown")), "url": str(item["url"])})

        if not clean_list:
            return "", [], ""

        best = next((x for x in clean_list if "320" in x["quality"]), None)
        if not best:
            best = next((x for x in clean_list if "160" in x["quality"]), None)
        if not best:
            best = clean_list[-1]
        return best["url"], clean_list, best["quality"]

    return "", [], ""


def _score_audio_format(mime: str, bitrate: int) -> tuple[int, int]:
    """Ranks audio/mp4 and audio/mpeg formats ahead of webm, then by highest bitrate."""
    lowered = mime.lower()
    fmt_rank = 2 if ("mp4" in lowered or "m4a" in lowered or "mp3" in lowered or "mpeg" in lowered) else 1
    return (fmt_rank, bitrate)


def _audio_format_from_mime(mime: str) -> str:
    lowered = mime.lower()
    if "mp3" in lowered or "mpeg" in lowered:
        return "mp3"
    if "webm" in lowered or "opus" in lowered:
        return "webm"
    return "m4a"


def get_public_base_url(request: Any | None = None) -> str:
    """
    Resolves the backend's public base URL (honoring PUBLIC_BASE_URL or proxy headers).
    """
    if settings.PUBLIC_BASE_URL:
        return settings.PUBLIC_BASE_URL.rstrip("/")
    if request is None:
        return ""
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https").split(",")[0].strip()
    host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or request.url.netloc
        or ""
    ).split(",")[0].strip()
    if host:
        return f"{proto}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


def build_mp3_endpoint_url(song_id: str, base_url: str | None = None) -> str:
    """
    Builds the backend-hosted local media `.mp3` URL for a song ID.
    Example: https://your-backend.onrender.com/media/-76FUKpIz_g.mp3
    """
    clean_id = extract_youtube_video_id(song_id)
    if not clean_id:
        return ""
    path = f"/media/{clean_id}.mp3"
    if base_url:
        return f"{base_url.rstrip('/')}{path}"
    return path


class CDNStreamService:
    """
    Resolves YouTube / YouTube Music video IDs and URLs directly into playable
    audio stream URLs without using JioSaavn or storing any files on the server.
    Resolved URLs are cached in memory for 5 minutes (STREAM_CACHE_TTL_SECONDS).
    """

    def __init__(self, base_url: str | None = None, timeout: float = 6.0):
        self.base_url = (base_url or settings.SAAVN_BASE_URL).rstrip("/")
        self.timeout = timeout
        self._thread_local = threading.local()
        self._session = self._create_session()

    def _create_session(self) -> requests.Session:
        session = requests.Session()
        session.headers.update({
            "User-Agent": "RhythmBackend/1.0",
            "Accept": "application/json",
        })
        return session

    def _get_session(self) -> requests.Session:
        if threading.current_thread() is threading.main_thread():
            return self._session
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = self._create_session()
            self._thread_local.session = sess
        return sess

    def _fetch_youtube_innertube_sync(
        self,
        video_id: str,
        title: str | None = None,
        artist: str | None = None,
    ) -> dict[str, Any] | None:
        """
        Extracts direct YouTube audio stream URLs via YouTube InnerTube player API.
        Uses iOS/Android/TV clients so no yt-dlp binary, cookies, or disk storage is needed.
        """
        session = self._get_session()
        for client_cfg in YOUTUBE_INNERTUBE_CLIENTS:
            try:
                body: dict[str, Any] = {
                    "videoId": video_id,
                    "context": {"client": client_cfg["context"]},
                    "contentCheckOk": True,
                    "racyCheckOk": True,
                }
                if client_cfg["name"] == "TVHTML5_SIMPLY_EMBEDDED_PLAYER":
                    body["context"]["thirdParty"] = {"embedUrl": "https://www.youtube.com/"}

                resp = session.post(
                    YOUTUBE_PLAYER_API_URL,
                    json=body,
                    headers={
                        "User-Agent": client_cfg["user_agent"],
                        "Content-Type": "application/json",
                    },
                    timeout=self.timeout,
                )
                if resp.status_code != 200:
                    continue

                data = resp.json()
                play_status = (data.get("playabilityStatus") or {}).get("status")
                if play_status not in ("OK", None):
                    continue

                streaming_data = data.get("streamingData") or {}
                adaptive = streaming_data.get("adaptiveFormats") or []
                audio_formats = [
                    fmt for fmt in adaptive
                    if isinstance(fmt, dict)
                    and fmt.get("url")
                    and str(fmt.get("mimeType") or "").lower().startswith("audio/")
                ]
                if not audio_formats:
                    continue

                # Build sorted quality list (best audio first)
                sorted_audio = sorted(
                    audio_formats,
                    key=lambda f: _score_audio_format(
                        str(f.get("mimeType") or ""),
                        int(f.get("bitrate") or 0),
                    ),
                    reverse=True,
                )
                best = sorted_audio[0]
                best_url = str(best["url"])
                best_mime = str(best.get("mimeType") or "")
                best_bitrate = int(best.get("bitrate") or 0)
                best_quality = f"{best_bitrate // 1000}kbps" if best_bitrate else "128kbps"

                quality_list = []
                for fmt in sorted_audio:
                    br = int(fmt.get("bitrate") or 0)
                    quality_list.append({
                        "quality": f"{br // 1000}kbps" if br else "standard",
                        "url": str(fmt["url"]),
                    })

                vd = data.get("videoDetails") or {}
                resolved_title = vd.get("title") or title or ""
                resolved_artist = vd.get("author") or artist or ""
                duration_val = vd.get("lengthSeconds")
                try:
                    duration_int = int(duration_val) if duration_val else None
                except (ValueError, TypeError):
                    duration_int = None

                return {
                    "id": video_id,
                    "title": resolved_title,
                    "name": resolved_title,
                    "artist": resolved_artist,
                    "mp3": best_url,
                    "direct_url": best_url,
                    "stream_url": best_url,
                    "download_url": best_url,
                    "download_urls": quality_list,
                    "quality": best_quality,
                    "format": _audio_format_from_mime(best_mime),
                    "duration": duration_int,
                    "source": "youtube_audio",
                    "is_direct_cdn": True,
                }
            except Exception as exc:
                logger.debug("YouTube InnerTube client %s failed for %s: %s", client_cfg["name"], video_id, exc)
                continue
        return None

    def _fetch_youtube_audio_fallback_sync(self, video_id: str) -> dict[str, Any] | None:
        """
        Secondary fallback via Piped and Invidious APIs if InnerTube is blocked.
        """
        if len(video_id) != 11:
            return None

        session = self._get_session()
        for instance in PIPED_FALLBACK_INSTANCES:
            try:
                resp = session.get(f"{instance}/streams/{video_id}", timeout=3.0)
                if resp.status_code != 200:
                    continue
                payload = resp.json()
                audio_streams = payload.get("audioStreams") or []
                candidates = [
                    s for s in audio_streams
                    if isinstance(s, dict) and s.get("url") and not s.get("videoOnly")
                ]
                if not candidates:
                    continue

                best = max(
                    candidates,
                    key=lambda s: _score_audio_format(str(s.get("mimeType") or ""), int(s.get("bitrate") or 0)),
                )
                best_url = str(best["url"])
                mime = str(best.get("mimeType") or "")
                bitrate_kbps = f"{int(best['bitrate']) // 1000}kbps" if best.get("bitrate") else "128kbps"
                return {
                    "id": video_id,
                    "title": payload.get("title") or "",
                    "name": payload.get("title") or "",
                    "artist": payload.get("uploader") or "",
                    "mp3": best_url,
                    "direct_url": best_url,
                    "stream_url": best_url,
                    "download_url": best_url,
                    "download_urls": [{"quality": bitrate_kbps, "url": best_url}],
                    "quality": bitrate_kbps,
                    "format": _audio_format_from_mime(mime),
                    "duration": payload.get("duration"),
                    "source": "youtube_audio",
                    "is_direct_cdn": True,
                }
            except Exception:
                continue

        for instance in INVIDIOUS_FALLBACK_INSTANCES:
            try:
                resp = session.get(f"{instance}/api/v1/videos/{video_id}", timeout=3.0)
                if resp.status_code != 200:
                    continue
                payload = resp.json()
                formats = payload.get("adaptiveFormats") or []
                candidates = [
                    f for f in formats
                    if isinstance(f, dict) and f.get("url") and str(f.get("type") or "").lower().startswith("audio/")
                ]
                if not candidates:
                    continue

                def _inv_bitrate(fmt: dict[str, Any]) -> int:
                    try:
                        return int(fmt.get("bitrate") or 0)
                    except (ValueError, TypeError):
                        return 0

                best = max(
                    candidates,
                    key=lambda f: _score_audio_format(str(f.get("type") or ""), _inv_bitrate(f)),
                )
                best_url = str(best["url"])
                mime = str(best.get("type") or "")
                bitrate_kbps = f"{_inv_bitrate(best) // 1000}kbps" if _inv_bitrate(best) else "128kbps"
                return {
                    "id": video_id,
                    "title": payload.get("title") or "",
                    "name": payload.get("title") or "",
                    "artist": payload.get("author") or "",
                    "mp3": best_url,
                    "direct_url": best_url,
                    "stream_url": best_url,
                    "download_url": best_url,
                    "download_urls": [{"quality": bitrate_kbps, "url": best_url}],
                    "quality": bitrate_kbps,
                    "format": _audio_format_from_mime(mime),
                    "duration": payload.get("lengthSeconds"),
                    "source": "youtube_audio",
                    "is_direct_cdn": True,
                }
            except Exception:
                continue
        return None

    async def resolve_cdn_stream(
        self,
        song_id: str,
        title: str | None = None,
        artist: str | None = None,
        allow_youtube_fallback: bool = True,
    ) -> dict[str, Any] | None:
        """
        Resolves a YouTube video ID or URL into a direct audio stream URL
        (exposed as mp3 / direct_url / stream_url / download_url).
        Caches the resolved URL in memory for 5 minutes (STREAM_CACHE_TTL_SECONDS)
        without storing any files on the server or database.
        """
        clean_id = extract_youtube_video_id(song_id)
        if not clean_id:
            return None

        cache_key = f"stream_mp3_v1:{clean_id}"
        cached = ttl_cache.get(cache_key)
        if cached is not None:
            return cached

        result = await asyncio.to_thread(
            self._fetch_youtube_innertube_sync,
            clean_id,
            title,
            artist,
        )

        if result is None and allow_youtube_fallback and len(clean_id) == 11:
            result = await asyncio.to_thread(self._fetch_youtube_audio_fallback_sync, clean_id)

        if result is not None:
            ttl_cache.set(cache_key, result, ttl=settings.STREAM_CACHE_TTL_SECONDS)
        return result

    async def enrich_songs_with_streams(
        self,
        items: list[dict[str, Any]],
        max_concurrency: int = 10,
        per_item_timeout: float = 5.0,
    ) -> list[dict[str, Any]]:
        """
        Concurrently resolves temporary YouTube mp3/stream URLs for a list of song items,
        storing resolved URLs only in the 5-minute in-memory TTL cache.
        """
        if not items:
            return items

        semaphore = asyncio.Semaphore(max_concurrency)

        async def _enrich_one(item: dict[str, Any]) -> dict[str, Any]:
            if not isinstance(item, dict):
                return item
            song_id = str(item.get("id") or item.get("videoId") or "")
            if not song_id:
                return item
            title = item.get("name") or item.get("title")
            artist = item.get("artist") or item.get("subtitle")
            enriched = dict(item)
            try:
                async with semaphore:
                    stream_info = await asyncio.wait_for(
                        self.resolve_cdn_stream(
                            song_id=song_id,
                            title=title,
                            artist=artist,
                            allow_youtube_fallback=False,
                        ),
                        timeout=per_item_timeout,
                    )
                if stream_info:
                    audio_url = stream_info.get("mp3") or stream_info.get("stream_url")
                    enriched["mp3"] = audio_url
                    enriched["stream_url"] = stream_info.get("stream_url") or audio_url
                    enriched["download_url"] = stream_info.get("download_url") or audio_url
            except Exception:
                pass
            return enriched

        return list(await asyncio.gather(*(_enrich_one(it) for it in items)))


cdn_stream_service = CDNStreamService()
