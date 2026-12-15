import asyncio
import logging
from typing import Any

from fastapi import HTTPException, status

from app.models.unplayable_song import UnplayableSongRequest
from app.services.ytmusic_service import ytmusic_service
from core.firebase import (
    get_unplayable_songs,
    save_unplayable_song_report,
    verify_user_exists,
)

logger = logging.getLogger(__name__)

MAX_SONG_ID_LENGTH = 128
MAX_REASON_LENGTH = 500


def _validate_non_empty_text(value: str | None, field_name: str, max_length: int) -> str:
    """Validates a required string field and raises 400 Bad Request on failure."""
    if value is None or not isinstance(value, str) or not value.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"'{field_name}' is required and must be a non-empty string",
        )
    cleaned = value.strip()
    if len(cleaned) > max_length:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"'{field_name}' must not exceed {max_length} characters",
        )
    return cleaned


def validate_unplayable_payload(
    authenticated_user_id: str,
    payload: UnplayableSongRequest,
) -> tuple[str, str]:
    """
    Validates user_id against authenticated Firebase UID and validates song_id and reason fields.
    """
    if payload.user_id is not None:
        if not payload.user_id.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="'user_id' must not be empty when provided",
            )
        if payload.user_id.strip() != authenticated_user_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="user_id does not match the authenticated Firebase user",
            )

    clean_song_id = _validate_non_empty_text(payload.song_id, "song_id", MAX_SONG_ID_LENGTH)
    if "/" in clean_song_id or ".." in clean_song_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="'song_id' contains invalid path characters",
        )

    clean_reason = _validate_non_empty_text(payload.reason, "reason", MAX_REASON_LENGTH)
    return clean_song_id, clean_reason


class UnplayableSongService:
    async def report_unplayable_song(
        self,
        authenticated_user_id: str,
        payload: UnplayableSongRequest,
    ) -> tuple[dict[str, Any], bool]:
        """
        Validates and stores an unplayable song report in Firestore.
        Prevents duplicate reports per user and song.
        """
        clean_song_id, clean_reason = validate_unplayable_payload(authenticated_user_id, payload)

        try:
            user_exists = await asyncio.to_thread(verify_user_exists, authenticated_user_id)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("Failed to verify Firebase user for unplayable song report: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to verify user in Firebase",
            ) from exc

        if not user_exists:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"User '{authenticated_user_id}' not found in Firebase",
            )

        title = payload.title.strip() if isinstance(payload.title, str) and payload.title.strip() else None
        artist = payload.artist.strip() if isinstance(payload.artist, str) and payload.artist.strip() else None

        # Best-effort metadata enrichment; never fail reporting if upstream song lookup fails.
        if not title:
            try:
                song_meta = await ytmusic_service.get_song_by_id(clean_song_id)
                if song_meta:
                    title = song_meta.get("name") or song_meta.get("title") or title
                    artist = artist or song_meta.get("artist") or song_meta.get("subtitle")
            except Exception:
                pass

        try:
            record, is_duplicate = await asyncio.to_thread(
                save_unplayable_song_report,
                user_id=authenticated_user_id,
                song_id=clean_song_id,
                reason=clean_reason,
                title=title,
                artist=artist,
                error_message=payload.error_message.strip() if payload.error_message else None,
                platform=payload.platform.strip() if payload.platform else None,
            )
            return record, is_duplicate
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("Failed to persist unplayable song report for song '%s': %s", clean_song_id, exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to store unplayable song report",
            ) from exc

    async def list_unplayable_songs(
        self,
        authenticated_user_id: str,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """
        Lists unplayable song reports for the authenticated Firebase user.
        """
        try:
            user_exists = await asyncio.to_thread(verify_user_exists, authenticated_user_id)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("Failed to verify Firebase user while listing unplayable songs: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to verify user in Firebase",
            ) from exc

        if not user_exists:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"User '{authenticated_user_id}' not found in Firebase",
            )

        try:
            return await asyncio.to_thread(get_unplayable_songs, authenticated_user_id, limit)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("Failed to fetch unplayable songs: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to retrieve unplayable songs",
            ) from exc


unplayable_song_service = UnplayableSongService()
