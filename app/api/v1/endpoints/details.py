from typing import Any

from fastapi import APIRouter, HTTPException, Path, Query, Request, status
from fastapi.responses import FileResponse

from app.api.v1.endpoints.home import extract_image_url, format_home_item
from app.models.details import StreamData, StreamResponse, UnifiedDetailsResponse
from app.services.cdn_stream_service import (
    build_mp3_endpoint_url,
    cdn_stream_service,
    extract_youtube_video_id,
    get_public_base_url,
)
from app.services.media_service import media_service
from app.services.ytmusic_service import ytmusic_service
from core.config import settings

router = APIRouter()

SUPPORTED_TYPES = {"song", "playlist", "artist", "album"}
TYPE_ALIASES = {
    "song": "song",
    "songs": "song",
    "playlist": "playlist",
    "playlists": "playlist",
    "artist": "artist",
    "artists": "artist",
    "album": "album",
    "albums": "album",
}


def normalize_type(raw_type: str) -> str:
    cleaned = raw_type.strip().lower()
    canonical = TYPE_ALIASES.get(cleaned)
    if not canonical:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid details type '{raw_type}'. Supported types are: {sorted(SUPPORTED_TYPES)}"
        )
    return canonical


def format_details_response(
    entity_type: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    """
    Enriches entity data with top-level high-res image_url and formats nested song lists.
    """
    result = dict(data)
    if "image" in result:
        result["image_url"] = extract_image_url(result["image"])

    # For songs: format suggested_songs into clean HomeItem cards (without stream/mp3 URLs)
    if entity_type == "song" and "suggested_songs" in result:
        formatted_suggestions = [
            format_home_item(s, "song").model_dump(exclude={"mp3", "stream_url", "download_url"})
            for s in result.get("suggested_songs", [])
        ]
        result["suggested_songs"] = formatted_suggestions

    # For playlists and albums: enrich embedded tracks with image_url
    if "songs" in result and isinstance(result["songs"], list):
        formatted_songs = []
        for s in result["songs"]:
            if isinstance(s, dict):
                item = dict(s)
                item["image_url"] = extract_image_url(item.get("image") or item.get("thumbnails"))
                formatted_songs.append(item)
            else:
                formatted_songs.append(s)
        result["songs"] = formatted_songs

    # For artists: enrich topSongs with image_url
    if "topSongs" in result and isinstance(result["topSongs"], list):
        formatted_top_songs = []
        for s in result["topSongs"]:
            if isinstance(s, dict):
                item = dict(s)
                item["image_url"] = extract_image_url(item.get("image") or item.get("thumbnails"))
                formatted_top_songs.append(item)
            else:
                formatted_top_songs.append(s)
        result["topSongs"] = formatted_top_songs
        result["top_songs"] = formatted_top_songs

    return result


async def fetch_details(
    entity_type: str,
    entity_id: str,
    user_id: str | None = None,
    limit: int = 10,
    song_count: int = 10,
    album_count: int = 10,
) -> dict[str, Any]:
    canonical_type = normalize_type(entity_type)

    if canonical_type == "song":
        data = await ytmusic_service.get_song_details_with_suggestions(entity_id, limit=limit, user_id=user_id)
        if not data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Song with ID '{entity_id}' not found on YouTube Music"
            )
        return format_details_response(canonical_type, data)

    elif canonical_type == "playlist":
        if (entity_id == "favorites" or entity_id.startswith("pl_")) and user_id:
            from app.services.playlist_service import playlist_service
            data = await playlist_service.get_playlist_details(user_id=user_id, playlist_id=entity_id, limit=limit)
            return format_details_response(canonical_type, data)

        data = await ytmusic_service.get_playlist_by_id(entity_id, limit=limit)
        if not data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Playlist with ID '{entity_id}' not found on YouTube Music"
            )
        return format_details_response(canonical_type, data)

    elif canonical_type == "artist":
        data = await ytmusic_service.get_artist_by_id(entity_id, song_count=song_count, album_count=album_count)
        if not data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Artist with ID '{entity_id}' not found on YouTube Music"
            )
        return format_details_response(canonical_type, data)

    elif canonical_type == "album":
        data = await ytmusic_service.get_album_by_id(entity_id)
        if not data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Album with ID '{entity_id}' not found on YouTube Music"
            )
        return format_details_response(canonical_type, data)

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f"Unsupported type: {entity_type}"
    )


async def serve_local_mp3_file(
    song_id: str,
    title: str | None = None,
    artist: str | None = None,
) -> FileResponse:
    """
    Ensures the YouTube audio is downloaded in `media/{song_id}.mp3` (15-minute TTL)
    and serves it directly with HTTP Range support.
    """
    clean_id = media_service.sanitize_song_id(song_id)
    file_path = await media_service.get_or_download_media(
        song_id=clean_id,
        title=title,
        artist=artist,
    )
    media_type = media_service.detect_media_type(file_path)
    return FileResponse(
        path=str(file_path),
        media_type=media_type,
        headers={
            "Content-Disposition": f'inline; filename="{clean_id}.mp3"',
            "Cache-Control": f"public, max-age={settings.MEDIA_TTL_SECONDS}",
        },
    )


@router.get(
    "",
    response_model=UnifiedDetailsResponse,
    summary="Get Details by Type (song, playlist, artist, album)"
)
async def get_details(
    type: str = Query(..., description="Entity type: 'song', 'playlist', 'artist', 'album'"),
    id: str = Query(..., description="Unique entity ID on YouTube Music or user playlist ID"),
    user_id: str | None = Query(None, description="Optional Firebase User ID (required for user-specific playlists like 'favorites')"),
    limit: int = Query(10, ge=1, le=50, description="Limit for suggestions or tracks (1-50)"),
    song_count: int = Query(10, ge=1, le=50, description="Artist top songs count (1-50)"),
    album_count: int = Query(10, ge=1, le=50, description="Artist top albums count (1-50)")
):
    """
    Single unified API endpoint to fetch detailed metadata by type:
    - **song**: Returns full song details + `suggested_songs` recommendation list.
    - **playlist**: Returns full playlist details with track list and artwork (supports both YouTube Music playlists and user Firestore playlists).
    - **artist**: Returns full artist details with `top_songs`, `topAlbums`, and bio.
    - **album**: Returns full album details with track list and metadata.
    """
    canonical_type = normalize_type(type)
    data = await fetch_details(
        entity_type=canonical_type,
        entity_id=id,
        user_id=user_id,
        limit=limit,
        song_count=song_count,
        album_count=album_count,
    )
    return UnifiedDetailsResponse(success=True, type=canonical_type, data=data)


@router.get(
    "/{type}/{id}",
    response_model=UnifiedDetailsResponse,
    summary="Get Details by Path Type and ID"
)
async def get_details_by_path(
    type: str = Path(..., description="Entity type: 'song', 'playlist', 'artist', 'album'"),
    id: str = Path(..., description="Unique entity ID on YouTube Music or user playlist ID"),
    user_id: str | None = Query(None, description="Optional Firebase User ID (required for user-specific playlists like 'favorites')"),
    limit: int = Query(10, ge=1, le=50, description="Limit for suggestions or tracks (1-50)"),
    song_count: int = Query(10, ge=1, le=50, description="Artist top songs count (1-50)"),
    album_count: int = Query(10, ge=1, le=50, description="Artist top albums count (1-50)")
):
    """
    Path-based alias for the unified details API.
    """
    canonical_type = normalize_type(type)
    data = await fetch_details(
        entity_type=canonical_type,
        entity_id=id,
        user_id=user_id,
        limit=limit,
        song_count=song_count,
        album_count=album_count,
    )
    return UnifiedDetailsResponse(success=True, type=canonical_type, data=data)


# Dedicated routers for convenient direct resource access
songs_router = APIRouter()
playlists_router = APIRouter()
artists_router = APIRouter()
albums_router = APIRouter()


@songs_router.get("/{id}.mp3", summary="Stream Song Audio (.mp3)")
@songs_router.head("/{id}.mp3", include_in_schema=False)
async def stream_song_mp3(
    id: str = Path(..., description="Unique Song ID or YouTube Video ID"),
):
    """
    Downloads (if not cached) and serves the local 15-minute `media/{id}.mp3` file.
    """
    return await serve_local_mp3_file(song_id=id)


@songs_router.get("/{id}", summary="Get Song Details with Suggested Songs")
async def get_song_by_id(
    id: str = Path(..., description="Unique Song ID on YouTube Music"),
    user_id: str | None = Query(None, description="Optional Firebase User ID to exclude user's recently played tracks from suggestions"),
    limit: int = Query(10, ge=1, le=50, description="Limit for suggested songs (1-50)")
):
    """
    Returns full song details along with a suggested songs list.
    Suggested songs exclude the current song and any tracks the user recently played.
    """
    data = await fetch_details(entity_type="song", entity_id=id, user_id=user_id, limit=limit)
    return UnifiedDetailsResponse(success=True, type="song", data=data)


@songs_router.get("/{id}/stream", response_model=StreamResponse, summary="Get Backend MP3 Media URL for Song")
async def get_song_stream(
    request: Request,
    id: str = Path(..., description="Unique Song ID or YouTube Video ID"),
    title: str | None = Query(None, description="Optional song title"),
    artist: str | None = Query(None, description="Optional song artist"),
):
    """
    Downloads the YouTube song into the local `media/` folder (valid for 15 minutes
    and auto-deleted afterwards) and returns its `.mp3` URL on our server base URL.
    """
    clean_id = extract_youtube_video_id(id.removesuffix(".mp3"))
    await media_service.get_or_download_media(song_id=clean_id, title=title, artist=artist)
    cdn_info = await cdn_stream_service.resolve_cdn_stream(song_id=clean_id, title=title, artist=artist) or {}

    base_url = get_public_base_url(request)
    mp3_url = build_mp3_endpoint_url(clean_id, base_url=base_url)
    return StreamResponse(
        success=True,
        data=StreamData(
            id=cdn_info.get("id", clean_id),
            title=cdn_info.get("title", title or ""),
            artist=cdn_info.get("artist") or artist,
            mp3=mp3_url,
            direct_url=mp3_url,
            stream_url=mp3_url,
            download_url=mp3_url,
            download_urls=[{"quality": cdn_info.get("quality", "128kbps"), "url": mp3_url}],
            quality=cdn_info.get("quality", "128kbps"),
            format=cdn_info.get("format", "m4a"),
            source=cdn_info.get("source", "youtube_audio"),
            is_direct_cdn=True,
            expires_in_seconds=media_service.ttl_seconds,
        )
    )


stream_router = APIRouter()


@stream_router.get("", response_model=StreamResponse, summary="Resolve YouTube URL or ID to MP3 Audio Stream")
async def get_direct_stream_by_url(
    request: Request,
    url: str | None = Query(None, description="Full YouTube / YouTube Music watch URL"),
    id: str | None = Query(None, description="Unique Song ID or YouTube Video ID"),
    title: str | None = Query(None, description="Optional song title"),
    artist: str | None = Query(None, description="Optional song artist"),
):
    """
    Resolves a YouTube URL or Song ID into a backend `.mp3` stream URL
    using a 5-minute in-memory cache without storing audio files on the server.
    """
    target = (url or id or "").strip()
    if not target:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Either 'url' or 'id' query parameter is required",
        )
    return await get_song_stream(request=request, id=target, title=title, artist=artist)


@stream_router.get("/{id}.mp3", summary="Stream YouTube Audio as .mp3")
@stream_router.head("/{id}.mp3", include_in_schema=False)
async def stream_audio_mp3(
    id: str = Path(..., description="Unique Song ID or YouTube Video ID"),
):
    """
    Downloads (if not cached) and serves the local 15-minute `media/{id}.mp3` file.
    """
    return await serve_local_mp3_file(song_id=id)


@stream_router.get("/{id:path}", response_model=StreamResponse, summary="Get Backend MP3 Audio Stream Metadata")
async def get_direct_stream_by_id(
    request: Request,
    id: str = Path(..., description="Unique Song ID, YouTube Video ID, or YouTube URL"),
    v: str | None = Query(None, description="Optional YouTube video ID if full watch URL was passed in path"),
    title: str | None = Query(None, description="Optional song title"),
    artist: str | None = Query(None, description="Optional song artist"),
):
    """
    Direct alias endpoint to retrieve backend `.mp3` stream URL metadata.
    """
    target = f"{id}?v={v}" if v and id.startswith(("http://", "https://")) and "v=" not in id else id
    return await get_song_stream(request=request, id=target, title=title, artist=artist)


@playlists_router.get("/{id}", summary="Get Playlist Details")
async def get_playlist_by_id(
    id: str = Path(..., description="Unique Playlist ID on YouTube Music")
):
    """
    Returns full playlist details with track list and artwork.
    """
    data = await fetch_details(entity_type="playlist", entity_id=id)
    return UnifiedDetailsResponse(success=True, type="playlist", data=data)


@artists_router.get("/{id}", summary="Get Artist Details")
async def get_artist_by_id(
    id: str = Path(..., description="Unique Artist ID on YouTube Music"),
    song_count: int = Query(10, ge=1, le=50, description="Artist top songs count (1-50)"),
    album_count: int = Query(10, ge=1, le=50, description="Artist top albums count (1-50)")
):
    """
    Returns full artist details with topSongs, topAlbums, and bio.
    """
    data = await fetch_details(
        entity_type="artist",
        entity_id=id,
        song_count=song_count,
        album_count=album_count,
    )
    return UnifiedDetailsResponse(success=True, type="artist", data=data)


@albums_router.get("/{id}", summary="Get Album Details")
async def get_album_by_id(
    id: str = Path(..., description="Unique Album ID on YouTube Music")
):
    """
    Returns full album details with tracks and artwork.
    """
    data = await fetch_details(entity_type="album", entity_id=id)
    return UnifiedDetailsResponse(success=True, type="album", data=data)
