import asyncio
import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from firebase_admin import auth
from firebase_admin.exceptions import FirebaseError

from app.models.unplayable_song import (
    UnplayableSongData,
    UnplayableSongRequest,
    UnplayableSongResponse,
    UnplayableSongsListResponse,
)
from app.services.unplayable_song_service import unplayable_song_service
from core.firebase import verify_firebase_token

logger = logging.getLogger(__name__)

router = APIRouter()


async def get_authenticated_firebase_user(
    authorization: str | None = Header(default=None, description="Firebase ID token as 'Bearer <token>'"),
) -> str:
    """
    Validates the Authorization Bearer token using Firebase Admin SDK and returns the user's UID.
    Never logs raw tokens or Authorization headers.
    """
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization Bearer token is required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    parts = authorization.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Authorization header format. Expected 'Bearer <token>'",
            headers={"WWW-Authenticate": "Bearer"},
        )

    id_token = parts[1].strip()
    try:
        decoded_token = await asyncio.to_thread(verify_firebase_token, id_token)
    except FileNotFoundError as exc:
        logger.error("Firebase credentials missing during token verification")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Authentication service is not configured",
        ) from exc
    except (
        auth.InvalidIdTokenError,
        auth.ExpiredIdTokenError,
        auth.RevokedIdTokenError,
        auth.CertificateFetchError,
        FirebaseError,
        ValueError,
    ) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired Firebase authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except Exception as exc:
        logger.error("Unexpected error verifying Firebase authentication token: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to verify authentication token",
        ) from exc

    uid = decoded_token.get("uid") or decoded_token.get("user_id")
    if not uid or not isinstance(uid, str):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authenticated Firebase token does not contain a valid user ID",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return uid


@router.post(
    "",
    response_model=UnplayableSongResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        400: {"description": "Invalid request fields (song_id, reason, or user_id)"},
        401: {"description": "Missing, invalid, or mismatched Firebase Bearer token"},
        404: {"description": "Authenticated user not found in Firebase"},
        500: {"description": "Internal server error while storing report"},
    },
    summary="Report an unplayable song",
)
async def report_unplayable_song(
    payload: UnplayableSongRequest,
    response: Response,
    authenticated_user_id: str = Depends(get_authenticated_firebase_user),
):
    """
    Reports a song that failed playback on the client:
    - Authenticates the Firebase Bearer token.
    - Validates `user_id` (if provided) against the authenticated Firebase user.
    - Validates `song_id` and `reason` fields.
    - Prevents duplicate reports per user and song (returns 200 with `duplicate=true` if already reported).
    - Stores failure reason and server timestamp in Firebase Firestore.
    """
    record, is_duplicate = await unplayable_song_service.report_unplayable_song(
        authenticated_user_id=authenticated_user_id,
        payload=payload,
    )

    if is_duplicate:
        response.status_code = status.HTTP_200_OK
        message = "Unplayable song has already been reported"
    else:
        response.status_code = status.HTTP_201_CREATED
        message = "Unplayable song reported successfully"

    return UnplayableSongResponse(
        success=True,
        duplicate=is_duplicate,
        message=message,
        data=UnplayableSongData(**record),
    )


@router.get(
    "",
    response_model=UnplayableSongsListResponse,
    responses={
        401: {"description": "Missing or invalid Firebase Bearer token"},
        404: {"description": "Authenticated user not found in Firebase"},
        500: {"description": "Internal server error"},
    },
    summary="List user's reported unplayable songs",
)
async def list_unplayable_songs(
    limit: int = Query(50, ge=1, le=100, description="Max number of reported songs to return (1-100)"),
    authenticated_user_id: str = Depends(get_authenticated_firebase_user),
):
    """
    Retrieves the authenticated user's reported unplayable songs from Firestore.
    """
    records = await unplayable_song_service.list_unplayable_songs(
        authenticated_user_id=authenticated_user_id,
        limit=limit,
    )
    return UnplayableSongsListResponse(
        success=True,
        total=len(records),
        data=[UnplayableSongData(**r) for r in records],
    )
