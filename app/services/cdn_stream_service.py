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

PIPED_FALLBACK_INSTANCES = (
    "https://api.piped.private.coffee",
    "https://pipedapi.kavin.rocks",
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
    # Remove contents inside brackets/parentheses like (Official Video), [4K], (Lyrical)
    cleaned = re.sub(r"\[.*?\]|\(.*?\)", "", title)
    # Remove common video keywords
    cleaned = re.sub(
        r"\b(official video|video song|lyrical video|full song|audio song|4k video|remix|hd|visualizer)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    # Split by pipe or hyphen if common in YouTube titles
    parts = [p.strip() for p in re.split(r"[|•\-:]", cleaned) if p.strip()]
    if parts:
        # Prefer the first or second meaningful segment
        return parts[0]
    return cleaned.strip()


def extract_movie_or_album(title: str) -> str | None:
    """
    Extracts movie or soundtrack name from typical Indian song title patterns:
    E.g., 'Vellarathaaram (From "Sarvam Maya")' -> 'Sarvam Maya'
    or 'Vellarathaaram | Sarvam Maya | Nivin Pauly' -> 'Sarvam Maya'
    """
    if not title:
        return None
    # 1. Look for From "Movie" or From 'Movie' or From Movie
    m = re.search(r"(?:from|from\s+the\s+movie)\s*[\"']?([^\"'\]\)\|\-]+)[\"']?", title, re.IGNORECASE)
    if m:
        cand = m.group(1).strip()
        if len(cand) > 1:
            return cand
    # 2. Check parts separated by pipe or hyphen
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
    """
    Strips noise words and channel suffixes from YouTube channel names.
    E.g. 'Justin Prabhakaran - Topic' -> 'Justin Prabhakaran'
    """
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
    """
    Generates ordered, cascading search queries for JioSaavn API matching.
    """
    candidates = []
    clean_title = clean_song_title(title)
    movie = extract_movie_or_album(title)
    clean_art = clean_artist_for_search(artist)

    # 1. Clean Title + Movie (Highest precision for film songs: e.g. 'Vellarathaaram Sarvam Maya')
    if clean_title and movie and movie.lower() != clean_title.lower():
        candidates.append(f"{clean_title} {movie}")

    # 2. Clean Title + Clean Artist (e.g. 'Vellarathaaram Justin Prabhakaran')
    if clean_title and clean_art and clean_art.lower() != clean_title.lower():
        candidates.append(f"{clean_title} {clean_art}")

    # 3. Clean Title alone (e.g. 'Vellarathaaram')
    if clean_title:
        candidates.append(clean_title)

    # 4. Multi-part combination from raw title
    raw_parts = [p.strip() for p in re.split(r"[|•\-:]", title) if p.strip()]
    if len(raw_parts) >= 2:
        p0 = clean_song_title(raw_parts[0])
        p1 = clean_song_title(raw_parts[1])
        if p0 and p1:
            candidates.append(f"{p0} {p1}")

    # 5. Cleaned full title
    if title:
        candidates.append(re.sub(r"\[.*?\]|\(.*?\)", "", title).strip())

    # Deduplicate while preserving order
    seen = set()
    result = []
    for c in candidates:
        norm = re.sub(r"\s+", " ", c).strip()
        if norm and norm.lower() not in seen:
            seen.add(norm.lower())
            result.append(norm)

    return result


def extract_best_cdn_audio(download_data: Any) -> tuple[str, list[dict[str, str]], str]:
    """
    Extracts the highest bitrate direct audio CDN URL, list of all quality streams,
    and the quality label from JioSaavn downloadUrl payload.
    """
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

        # Find 320kbps first, fallback to 160kbps, or the last available item
        best = next((x for x in clean_list if "320" in x["quality"]), None)
        if not best:
            best = next((x for x in clean_list if "160" in x["quality"]), None)
        if not best:
            best = clean_list[-1]

        return best["url"], clean_list, best["quality"]

    return "", [], ""


class CDNStreamService:
    def __init__(self, base_url: str | None = None, timeout: float = 8.0):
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
        # Use thread-local session when executing concurrently in worker threads
        if threading.current_thread() is threading.main_thread():
            return self._session
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = self._create_session()
            self._thread_local.session = sess
        return sess

    def _get(self, endpoint: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        url = f"{self.base_url}{endpoint}"
        try:
            response = self._get_session().get(url, params=params, timeout=self.timeout)
            if response.status_code == 200:
                return response.json()
            logger.warning(f"JioSaavn API status {response.status_code} for {url}")
            return None
        except Exception as e:
            logger.error(f"Error calling JioSaavn API at {url}: {e}")
            return None

    def _fetch_youtube_audio_fallback_sync(self, video_id: str) -> dict[str, Any] | None:
        """
        Best-effort direct audio stream fallback via Piped API when JioSaavn has no match.
        Stores nothing on server disk; resolved URL is only cached briefly in memory.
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

                def _score(stream: dict[str, Any]) -> tuple[int, int]:
                    mime = str(stream.get("mimeType") or "").lower()
                    fmt_rank = 2 if ("mp4" in mime or "m4a" in mime or "mp3" in mime or "mpeg" in mime) else 1
                    bitrate = int(stream.get("bitrate") or 0)
                    return (fmt_rank, bitrate)

                best = max(candidates, key=_score)
                best_url = str(best["url"])
                mime = str(best.get("mimeType") or "").lower()
                audio_format = "mp3" if ("mp3" in mime or "mpeg" in mime) else "m4a"
                bitrate_kbps = f"{int(best['bitrate']) // 1000}kbps" if best.get("bitrate") else "128kbps"
                return {
                    "id": video_id,
                    "title": payload.get("title") or "",
                    "name": payload.get("title") or "",
                    "artist": payload.get("uploader") or "",
                    "mp3": best_url,
                    "stream_url": best_url,
                    "download_url": best_url,
                    "download_urls": [{"quality": bitrate_kbps, "url": best_url}],
                    "quality": bitrate_kbps,
                    "format": audio_format,
                    "duration": payload.get("duration"),
                    "source": "youtube_audio",
                    "is_direct_cdn": False,
                }
            except Exception:
                continue
        return None

    async def get_song_by_saavn_id(self, song_id: str) -> dict[str, Any] | None:
        """
        Direct lookup for JioSaavn Song ID.
        """
        def _fetch():
            data = self._get(f"/api/songs/{song_id}")
            if data and data.get("success") and data.get("data"):
                items = data.get("data")
                if isinstance(items, list) and len(items) > 0:
                    return items[0]
            return None

        return await asyncio.to_thread(_fetch)

    async def search_saavn_song(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        """
        Searches JioSaavn for songs matching query.
        """
        def _fetch():
            data = self._get("/api/search/songs", params={"query": query, "limit": limit})
            if data and data.get("success") and "data" in data:
                return data["data"].get("results", [])
            return []

        return await asyncio.to_thread(_fetch)

    async def resolve_cdn_stream(
        self,
        song_id: str,
        title: str | None = None,
        artist: str | None = None,
        allow_youtube_fallback: bool = True,
    ) -> dict[str, Any] | None:
        """
        Retrieves direct audio stream links (exposed as mp3 / stream_url / download_url).
        1. Extracts YouTube video ID if a full YouTube URL is provided.
        2. Checks 5-minute in-memory TTL cache (never persisted to disk or database).
        3. Tries direct JioSaavn ID lookup or metadata matching on JioSaavn CDN.
        4. Falls back to Piped audio stream API when JioSaavn has no match (if enabled).
        """
        clean_id = extract_youtube_video_id(song_id)
        if not clean_id:
            return None

        cache_key = f"stream_mp3_v1:{clean_id}"
        cached = ttl_cache.get(cache_key)
        if cached is not None:
            return cached

        saavn_song = None

        # 1. Try direct ID lookup if ID does not look like an 11-char YouTube ID
        if len(clean_id) != 11:
            saavn_song = await self.get_song_by_saavn_id(clean_id)

        # 2. If title is not passed and direct lookup was empty, resolve title/artist from YTMusic metadata
        if not saavn_song and (not title or len(title.strip()) == 0):
            from app.services.ytmusic_service import ytmusic_service
            try:
                yt_song = await ytmusic_service.get_song_by_id(clean_id)
                if yt_song:
                    title = yt_song.get("name") or yt_song.get("title")
                    artist = yt_song.get("artist") or yt_song.get("subtitle")
            except Exception as e:
                logger.warning(f"Error resolving YT song for {clean_id}: {e}")

            # If still missing and looks like an 11-char YouTube ID, use YouTube oEmbed directly
            if (not title or len(title.strip()) == 0) and len(clean_id) == 11:
                def _fetch_oe():
                    try:
                        resp = self._get_session().get(
                            f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={clean_id}&format=json",
                            timeout=4.0
                        )
                        if resp.status_code == 200:
                            return resp.json()
                    except Exception:
                        pass
                    return None

                oe_data = await asyncio.to_thread(_fetch_oe)
                if oe_data:
                    title = oe_data.get("title")
                    artist = oe_data.get("author_name")

        # 3. Match against JioSaavn search using generated candidates
        if not saavn_song and title:
            queries = generate_search_candidates(title, artist)
            for q in queries:
                if not q:
                    continue
                results = await self.search_saavn_song(query=q, limit=5)
                if results:
                    # Select the closest match
                    saavn_song = results[0]
                    break

        result: dict[str, Any] | None = None
        if saavn_song:
            # Extract direct CDN audio link
            best_url, quality_list, quality = extract_best_cdn_audio(saavn_song.get("downloadUrl"))
            if best_url:
                audio_format = "m4a"
                if ".mp3" in best_url.lower():
                    audio_format = "mp3"
                elif ".mp4" in best_url.lower():
                    audio_format = "m4a"

                result = {
                    "id": clean_id,
                    "saavn_id": str(saavn_song.get("id", "")),
                    "title": saavn_song.get("name") or title or "",
                    "name": saavn_song.get("name") or title or "",
                    "artist": saavn_song.get("artist") or artist or "",
                    "mp3": best_url,
                    "stream_url": best_url,
                    "download_url": best_url,
                    "download_urls": quality_list,
                    "quality": quality or "320kbps",
                    "format": audio_format,
                    "duration": int(saavn_song.get("duration", 0)) if saavn_song.get("duration") else None,
                    "source": "saavn_cdn",
                    "is_direct_cdn": True,
                }

        # 4. Fallback to direct YouTube audio stream resolution if JioSaavn did not match
        if result is None and allow_youtube_fallback and len(clean_id) == 11:
            result = await asyncio.to_thread(self._fetch_youtube_audio_fallback_sync, clean_id)

        if result is not None:
            ttl_cache.set(cache_key, result, ttl=settings.STREAM_CACHE_TTL_SECONDS)
        return result

    async def enrich_songs_with_streams(
        self,
        items: list[dict[str, Any]],
        max_concurrency: int = 8,
        per_item_timeout: float = 3.0,
    ) -> list[dict[str, Any]]:
        """
        Concurrently resolves temporary mp3/stream URLs for a list of song items,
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
