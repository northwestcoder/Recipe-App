import os


class Settings:
    """Application configuration loaded from environment variables."""

    GCP_PROJECT: str = os.environ.get("GCP_PROJECT", "")
    GCP_LOCATION: str = os.environ.get("GCP_LOCATION", "global")
    BUCKET_NAME: str = os.environ.get("BUCKET_NAME", "")
    LOCAL_STORAGE_DIR: str = os.environ.get("LOCAL_STORAGE_DIR", "")
    GEMINI_MODEL: str = os.environ.get("GEMINI_MODEL", "gemini-3-flash-preview")
    APP_TITLE: str = os.environ.get("APP_TITLE", "Family Recipes")
    MAX_UPLOAD_MB: int = int(os.environ.get("MAX_UPLOAD_MB", "50"))


settings = Settings()
