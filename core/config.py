import os
from pathlib import Path

# Base directory of the project
BASE_DIR = Path(__file__).resolve().parent.parent

class Settings:
    PROJECT_NAME: str = "Rhythm Backend"
    API_V1_STR: str = "/api/v1"

    # Server Port & Environment (Render injects PORT and sets RENDER=true)
    PORT: int = int(os.getenv("PORT", "8000"))
    IS_RENDER: bool = os.getenv("RENDER", "").lower() in ("true", "1")
    PUBLIC_BASE_URL: str | None = os.getenv("PUBLIC_BASE_URL")


    # JioSaavn API Configuration
    SAAVN_BASE_URL: str = os.getenv("SAAVN_BASE_URL", "https://saavn.sumit.co")

    # Cache Configuration (1 day = 86400s for home, 5 minutes = 300s for stream URLs, 15 minutes = 900s for media files)
    HOME_CACHE_TTL_SECONDS: int = int(os.getenv("HOME_CACHE_TTL_SECONDS", "86400"))
    STREAM_CACHE_TTL_SECONDS: int = int(os.getenv("STREAM_CACHE_TTL_SECONDS", "300"))
    MEDIA_DIR: Path = Path(os.getenv("MEDIA_DIR", str(BASE_DIR / "media")))
    MEDIA_TTL_SECONDS: int = int(os.getenv("MEDIA_TTL_SECONDS", "900"))

    # Firebase Configuration
    FIREBASE_CREDENTIALS_PATH: str = os.getenv(
        "FIREBASE_CREDENTIALS_PATH",
        str(BASE_DIR / "credentials" / "firebase-service-account.json")
    )

# Ensure native resolver for gRPC before any gRPC/Firebase imports
os.environ.setdefault("GRPC_DNS_RESOLVER", "native")

settings = Settings()

