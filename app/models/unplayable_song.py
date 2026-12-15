from pydantic import BaseModel, Field


class UnplayableSongRequest(BaseModel):
    user_id: str | None = Field(
        default=None,
        description="Firebase User ID (optional; if provided, must match the authenticated Bearer token user)",
        example="user_12345",
    )
    song_id: str | None = Field(
        default=None,
        description="Song or YouTube video ID that failed playback",
        example="iHsObIWkM-s",
    )
    reason: str | None = Field(
        default=None,
        description="Failure reason reported by client (e.g. '403', 'YoutubeExplodeException', 'stream_unavailable')",
        example="YoutubeExplodeException: Video returned 403",
    )
    title: str | None = Field(
        default=None,
        max_length=300,
        description="Optional song title",
    )
    artist: str | None = Field(
        default=None,
        max_length=300,
        description="Optional artist name",
    )
    error_message: str | None = Field(
        default=None,
        max_length=1000,
        description="Optional detailed error message from client",
    )
    platform: str | None = Field(
        default=None,
        max_length=50,
        description="Optional client platform (e.g. 'android', 'ios')",
    )


class UnplayableSongData(BaseModel):
    song_id: str
    user_id: str
    reason: str
    reported_at: str
    updated_at: str | None = None
    title: str | None = None
    artist: str | None = None
    error_message: str | None = None
    platform: str | None = None


class UnplayableSongResponse(BaseModel):
    success: bool = True
    duplicate: bool = False
    message: str = "Unplayable song reported successfully"
    data: UnplayableSongData


class UnplayableSongsListResponse(BaseModel):
    success: bool = True
    total: int
    data: list[UnplayableSongData]
