
import os
from dataclasses import dataclass


@dataclass
class Settings:
    telegram_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    database_url: str = os.getenv("DATABASE_URL", "")
    openai_api_key: str = os.getenv("OPENAI_API_KEY", "")
    openai_model: str = os.getenv("OPENAI_MODEL", "gpt-4.1-mini")
    youtube_cookies_base64: str = os.getenv("YOUTUBE_COOKIES_BASE64", "")
    work_dir: str = os.getenv("WORK_DIR", "/tmp/tohaplay")
    max_source_minutes: int = int(os.getenv("MAX_SOURCE_MINUTES", "180"))
    max_clip_seconds: int = int(os.getenv("MAX_CLIP_SECONDS", "60"))
    youtube_client_id: str = os.getenv("YOUTUBE_CLIENT_ID", "")
    youtube_client_secret: str = os.getenv("YOUTUBE_CLIENT_SECRET", "")
    youtube_redirect_uri: str = os.getenv("YOUTUBE_REDIRECT_URI", "")
    youtube_token_path: str = os.getenv("YOUTUBE_TOKEN_PATH", "/data/youtube_token.json")
    youtube_http_port: int = int(os.getenv("PORT", "8080"))
    youtube_made_for_kids: bool = os.getenv("YOUTUBE_MADE_FOR_KIDS", "true").strip().lower() in ("1", "true", "yes", "да")


settings = Settings()
