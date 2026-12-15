import asyncio
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import requests
from fastapi import HTTPException, status

from app.services.cdn_stream_service import cdn_stream_service, extract_youtube_video_id
from core.cache import ttl_cache
from core.config import settings

logger = logging.getLogger(__name__)

SAFE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
IOS_STREAM_USER_AGENT = "com.google.ios.youtube/20.10.4 (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)"


class MediaService:
    """
    Downloads YouTube audio to the local `media/` directory using yt-dlp
    (with FFmpegExtractAudio to 192kbps MP3 when ffmpeg is available),
    serves it as `.mp3`, and automatically deletes each file after 15 minutes.
    """

    def __init__(self, media_dir: Path | None = None, ttl_seconds: int | None = None):
        self.media_dir = Path(media_dir or settings.MEDIA_DIR)
        self.ttl_seconds = ttl_seconds if ttl_seconds is not None else settings.MEDIA_TTL_SECONDS
        self._locks: dict[str, asyncio.Lock] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._timer_lock = threading.Lock()

    def ensure_media_dir(self) -> Path:
        self.media_dir.mkdir(parents=True, exist_ok=True)
        return self.media_dir

    def sanitize_song_id(self, raw_id: str) -> str:
        """Extracts and validates a safe song ID for local media filenames."""
        cleaned = extract_youtube_video_id(str(raw_id or "").strip().removesuffix(".mp3"))
        if not cleaned or not SAFE_ID_PATTERN.fullmatch(cleaned):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid song ID for media file",
            )
        return cleaned

    def get_media_path(self, song_id: str) -> Path:
        return self.media_dir / f"{song_id}.mp3"

    def is_expired(self, path: Path) -> bool:
        try:
            age = time.time() - path.stat().st_mtime
            return age >= self.ttl_seconds
        except FileNotFoundError:
            return True

    def delete_media_file(self, song_id: str) -> bool:
        """Deletes a cached media file if it exists."""
        path = self.get_media_path(song_id)
        deleted = False
        try:
            if path.exists():
                path.unlink()
                deleted = True
                logger.info("Deleted expired media file: %s", path.name)
        except Exception as exc:
            logger.warning("Failed to delete media file %s: %s", path, exc)
        with self._timer_lock:
            timer = self._timers.pop(song_id, None)
            if timer is not None:
                timer.cancel()
        return deleted

    def schedule_auto_delete(self, song_id: str) -> None:
        """Schedules automatic file deletion after ttl_seconds (default 15 minutes)."""
        with self._timer_lock:
            existing = self._timers.pop(song_id, None)
            if existing is not None:
                existing.cancel()

            timer = threading.Timer(self.ttl_seconds, self._auto_delete_if_expired, args=(song_id,))
            timer.daemon = True
            timer.start()
            self._timers[song_id] = timer

    def _auto_delete_if_expired(self, song_id: str) -> None:
        path = self.get_media_path(song_id)
        if path.exists() and self.is_expired(path):
            self.delete_media_file(song_id)

    def cleanup_expired_files(self) -> int:
        """Sweeps media_dir and deletes any .mp3 files older than ttl_seconds and stale temp files."""
        if not self.media_dir.exists():
            return 0

        removed = 0
        now = time.time()
        for entry in self.media_dir.iterdir():
            try:
                if not entry.is_file():
                    continue
                if entry.name.startswith(".tmp_"):
                    if (now - entry.stat().st_mtime) >= 120:
                        entry.unlink(missing_ok=True)
                        removed += 1
                    continue
                if entry.suffix == ".mp3" and (now - entry.stat().st_mtime) >= self.ttl_seconds:
                    entry.unlink(missing_ok=True)
                    removed += 1
            except Exception as exc:
                logger.warning("Failed during media cleanup for %s: %s", entry, exc)
        return removed

    def detect_media_type(self, path: Path) -> str:
        """Detects container MIME type from file magic bytes."""
        try:
            with path.open("rb") as fh:
                header = fh.read(16)
            if b"ftyp" in header:
                return "audio/mp4"
            if header.startswith(b"\x1a\x45\xdf\xa3"):
                return "audio/webm"
        except Exception:
            pass
        return "audio/mpeg"

    def _download_with_yt_dlp_sync(self, youtube_url: str, target_path: Path) -> int:
        """
        Downloads a YouTube URL into `target_path` using yt_dlp (`bestaudio/best`
        and FFmpegExtractAudio -> 192kbps mp3 when ffmpeg is available).
        """
        import yt_dlp

        self.ensure_media_dir()
        tmp_stem = f".tmp_{target_path.stem}_{uuid.uuid4().hex[:8]}"
        outtmpl = str(self.media_dir / f"{tmp_stem}.%(ext)s")

        options: dict[str, Any] = {
            "format": "bestaudio/best",
            "outtmpl": outtmpl,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
        }
        if shutil.which("ffmpeg"):
            options["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ]

        try:
            with yt_dlp.YoutubeDL(options) as downloader:
                downloader.extract_info(youtube_url, download=True)

            mp3_candidate = self.media_dir / f"{tmp_stem}.mp3"
            downloaded_file: Path | None = mp3_candidate if mp3_candidate.exists() else None
            if downloaded_file is None:
                matches = [
                    p for p in self.media_dir.glob(f"{tmp_stem}.*")
                    if p.is_file() and not p.name.endswith(".part")
                ]
                if matches:
                    downloaded_file = matches[0]

            if downloaded_file is None or downloaded_file.stat().st_size == 0:
                raise RuntimeError("yt-dlp download did not produce a non-empty audio file")

            os.replace(downloaded_file, target_path)
            return target_path.stat().st_size
        finally:
            for leftover in self.media_dir.glob(f"{tmp_stem}.*"):
                leftover.unlink(missing_ok=True)

    def _download_stream_to_file_sync(self, stream_url: str, target_path: Path) -> int:
        """Fallback direct HTTP download into a temp file and atomic move to target_path."""
        self.ensure_media_dir()
        tmp_download = self.media_dir / f".tmp_{target_path.stem}_{uuid.uuid4().hex[:8]}.part"
        tmp_converted = self.media_dir / f".tmp_{target_path.stem}_{uuid.uuid4().hex[:8]}.mp3"

        try:
            resp = requests.get(
                stream_url,
                headers={"User-Agent": IOS_STREAM_USER_AGENT},
                stream=True,
                timeout=(8.0, 30.0),
            )
            if resp.status_code in (403, 410):
                resp.close()
                raise PermissionError(f"Upstream stream returned {resp.status_code}")
            if resp.status_code >= 400:
                status_code = resp.status_code
                resp.close()
                raise RuntimeError(f"Upstream download failed with HTTP {status_code}")

            with tmp_download.open("wb") as out_file:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        out_file.write(chunk)
            resp.close()

            if not tmp_download.exists() or tmp_download.stat().st_size == 0:
                raise RuntimeError("Downloaded audio file is empty")

            ffmpeg_bin = shutil.which("ffmpeg")
            if ffmpeg_bin:
                proc = subprocess.run(
                    [
                        ffmpeg_bin,
                        "-y",
                        "-i",
                        str(tmp_download),
                        "-vn",
                        "-acodec",
                        "libmp3lame",
                        "-ab",
                        "192k",
                        str(tmp_converted),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if proc.returncode == 0 and tmp_converted.exists() and tmp_converted.stat().st_size > 0:
                    os.replace(tmp_converted, target_path)
                    return target_path.stat().st_size

            os.replace(tmp_download, target_path)
            return target_path.stat().st_size
        finally:
            tmp_download.unlink(missing_ok=True)
            tmp_converted.unlink(missing_ok=True)

    async def get_or_download_media(
        self,
        song_id: str,
        title: str | None = None,
        artist: str | None = None,
    ) -> Path:
        """
        Ensures a local `.mp3` file exists in `media/` for `song_id` (valid for 15 minutes).
        Primary download uses yt-dlp; falls back to InnerTube stream download if yt-dlp fails.
        """
        clean_id = self.sanitize_song_id(song_id)
        lock = self._locks.setdefault(clean_id, asyncio.Lock())

        async with lock:
            target_path = self.get_media_path(clean_id)
            if target_path.exists():
                if not self.is_expired(target_path) and target_path.stat().st_size > 0:
                    return target_path
                target_path.unlink(missing_ok=True)

            youtube_url = f"https://www.youtube.com/watch?v={clean_id}"
            try:
                await asyncio.to_thread(self._download_with_yt_dlp_sync, youtube_url, target_path)
                self.schedule_auto_delete(clean_id)
                return target_path
            except Exception as yt_err:
                logger.warning("yt-dlp download failed for '%s', trying InnerTube fallback: %s", clean_id, yt_err)

            stream_info = await cdn_stream_service.resolve_cdn_stream(
                song_id=clean_id,
                title=title,
                artist=artist,
            )
            if not stream_info or not stream_info.get("stream_url"):
                hint = ""
                if len(clean_id) == 10 and not clean_id.startswith("-"):
                    hint = (
                        f" (note: '{clean_id}' is 10 characters; "
                        f"check if a leading '-' was omitted, e.g. '-{clean_id}')"
                    )
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"YouTube audio stream not found for song '{clean_id}'{hint}",
                )

            try:
                await asyncio.to_thread(
                    self._download_stream_to_file_sync,
                    stream_info["stream_url"],
                    target_path,
                )
            except PermissionError:
                ttl_cache.delete(f"stream_mp3_v1:{clean_id}")
                stream_info = await cdn_stream_service.resolve_cdn_stream(
                    song_id=clean_id,
                    title=title,
                    artist=artist,
                )
                if not stream_info or not stream_info.get("stream_url"):
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"YouTube audio stream unavailable for song '{clean_id}'",
                    ) from None
                try:
                    await asyncio.to_thread(
                        self._download_stream_to_file_sync,
                        stream_info["stream_url"],
                        target_path,
                    )
                except Exception as exc:
                    logger.error("Failed to download audio for '%s' after retry: %s", clean_id, exc)
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=f"Failed to download audio for song '{clean_id}'",
                    ) from exc
            except HTTPException:
                raise
            except Exception as exc:
                logger.error("Failed to download audio for '%s': %s", clean_id, exc)
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Failed to download audio for song '{clean_id}'",
                ) from exc

            self.schedule_auto_delete(clean_id)
            return target_path


media_service = MediaService()
