import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Path
from fastapi.middleware.cors import CORSMiddleware

from app.api import api_v1_router
from app.api.v1.endpoints.details import serve_local_mp3_file
from app.services.media_service import media_service
from core.config import settings


async def _periodic_media_cleanup():
    while True:
        await asyncio.sleep(60)
        media_service.cleanup_expired_files()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    media_service.ensure_media_dir()
    media_service.cleanup_expired_files()
    cleanup_task = asyncio.create_task(_periodic_media_cleanup())
    try:
        yield
    finally:
        cleanup_task.cancel()
        try:
            await cleanup_task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title=settings.PROJECT_NAME,
    version="1.0.0",
    description="Rhythm Backend API - YouTube Music, Local 15-Min Media Cache & Firebase Firestore",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

# CORS Middleware for cross-origin client apps
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register v1 router under /api/v1
app.include_router(api_v1_router, prefix=settings.API_V1_STR)


@app.get("/media/{song_id}.mp3", tags=["Media"], summary="Serve cached local .mp3 media file")
@app.head("/media/{song_id}.mp3", include_in_schema=False)
async def get_media_file(
    song_id: str = Path(..., description="Song ID or YouTube Video ID"),
):
    """
    Serves the downloaded local `.mp3` file from `media/` (valid for 15 minutes
    before automatic deletion). Downloads on demand if not yet cached.
    """
    return await serve_local_mp3_file(song_id=song_id)


@app.get("/health", tags=["Health"], summary="Health check endpoint")
async def health_check():
    return {
        "status": "healthy",
        "service": settings.PROJECT_NAME,
        "api_version": "v1",
        "port": settings.PORT,
        "is_render": settings.IS_RENDER,
    }
