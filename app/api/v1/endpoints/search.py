from typing import Any

from fastapi import APIRouter, Query, Request

from app.api.v1.endpoints.home import format_home_item
from app.models.home import HomeItem
from app.models.search import PlaylistsListResponse, SearchResponse, SearchResults, SongsListResponse
from app.services.cdn_stream_service import get_public_base_url
from app.services.ytmusic_service import ytmusic_service

router = APIRouter()


def _section_to_items(section: Any, default_type: str, base_url: str | None = None) -> list[HomeItem]:
    """Extracts and formats results from a search section dict or list."""
    if isinstance(section, dict):
        results = section.get("results", [])
    elif isinstance(section, list):
        results = section
    else:
        return []
    return [format_home_item(r, default_type, base_url=base_url) for r in results if isinstance(r, dict)]


@router.get("", response_model=SearchResponse, summary="Universal Search")
async def universal_search(
    request: Request,
    query: str = Query(..., min_length=1, description="Search term"),
    limit: int = Query(10, ge=1, le=50, description="Max results per section (1-50)"),
    include_streams: bool = Query(True, description="Include backend .mp3 stream URLs on song items"),
):
    """
    Performs a universal search across **songs, albums, artists, and playlists**
    in a single request using the YouTube Music API.

    Returns structured results grouped by category:
    - **songs** – matching song tracks
    - **albums** – matching albums
    - **artists** – matching artists
    - **playlists** – matching playlists
    - **top_query** – top query result (if available)
    """
    raw = await ytmusic_service.universal_search(query=query, limit=limit)
    base_url = get_public_base_url(request) if include_streams else None
    raw_songs = raw.get("songs") or []

    results = SearchResults(
        songs=_section_to_items(raw_songs, "song", base_url=base_url),
        albums=_section_to_items(raw.get("albums"), "album"),
        artists=_section_to_items(raw.get("artists"), "artist"),
        playlists=_section_to_items(raw.get("playlists"), "playlist"),
        top_query=_section_to_items(raw_songs[:1] if raw_songs else raw.get("topQuery"), "song", base_url=base_url),
    )

    return SearchResponse(success=True, query=query, data=results)


@router.get("/songs", response_model=SongsListResponse, summary="Search Songs")
async def search_songs(
    request: Request,
    query: str = Query(..., min_length=1, description="Search term"),
    limit: int = Query(10, ge=1, le=50, description="Max number of songs to return (1-50)"),
    language: str | None = Query(None, description="Optional language filter (e.g. 'hindi', 'english')"),
    include_streams: bool = Query(True, description="Include backend .mp3 stream URLs on song items"),
):
    """
    Returns a flat list of **songs** matching the search query from YouTube Music.

    - Use `language` to narrow results to a specific language.
    - Each song includes a backend `.mp3` stream URL backed by a 5-minute in-memory cache when `include_streams=true`.
    """
    raw = await ytmusic_service.search_songs(query=query, limit=limit, language=language)
    base_url = get_public_base_url(request) if include_streams else None
    songs = [format_home_item(item, "song", base_url=base_url) for item in raw]
    return SongsListResponse(
        success=True,
        query=query,
        limit=limit,
        total=len(songs),
        songs=songs,
    )


@router.get("/playlists", response_model=PlaylistsListResponse, summary="Search Playlists")
async def search_playlists(
    query: str = Query(..., min_length=1, description="Search term"),
    limit: int = Query(10, ge=1, le=50, description="Max number of playlists to return (1-50)"),
    language: str | None = Query(None, description="Optional language filter (e.g. 'hindi', 'english')"),
):
    """
    Returns a flat list of **playlists** matching the search query from YouTube Music.

    - Use `language` to narrow results to a specific language.
    - Results are cached for 1 day.
    """
    raw = await ytmusic_service.search_playlists(query=query, limit=limit, language=language)
    playlists = [format_home_item(item, "playlist") for item in raw]
    return PlaylistsListResponse(
        success=True,
        query=query,
        limit=limit,
        total=len(playlists),
        playlists=playlists,
    )
