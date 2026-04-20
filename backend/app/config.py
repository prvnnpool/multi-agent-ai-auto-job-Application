"""
Configuration classes for the AutoJobApplication Flask application.

Three environments are supported:
  - DevelopmentConfig  (default for local work)
  - TestingConfig      (for pytest; uses SQLite in-memory)
  - ProductionConfig   (for deployed environments)

Usage::

    from app.config import config_by_name
    app.config.from_object(config_by_name["production"])
"""

import os
from datetime import timedelta

from dotenv import load_dotenv

load_dotenv()


def _require_env(name: str) -> str:
    """Return the value of an environment variable, raising if absent."""
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(
            f"Required environment variable '{name}' is not set. "
            "Check your .env file or deployment configuration."
        )
    return value


class BaseConfig:
    """Shared configuration for all environments."""

    # ------------------------------------------------------------------ #
    # Core Flask
    # ------------------------------------------------------------------ #
    SECRET_KEY: str = os.environ.get("SECRET_KEY", "change-me-in-production")
    DEBUG: bool = False
    TESTING: bool = False

    # ------------------------------------------------------------------ #
    # SQLAlchemy / PostgreSQL
    # ------------------------------------------------------------------ #
    SQLALCHEMY_DATABASE_URI: str = os.environ.get(
        "DATABASE_URL",
        "postgresql://postgres:postgres@localhost:5432/autojobapp",
    )
    SQLALCHEMY_TRACK_MODIFICATIONS: bool = False
    SQLALCHEMY_ENGINE_OPTIONS: dict = {
        "pool_size": 10,
        "pool_recycle": 3600,
        "pool_pre_ping": True,
        "max_overflow": 20,
    }
    SQLALCHEMY_RECORD_QUERIES: bool = False

    # ------------------------------------------------------------------ #
    # JWT (flask-jwt-extended)
    # ------------------------------------------------------------------ #
    JWT_SECRET_KEY: str = os.environ.get("JWT_SECRET_KEY", "jwt-secret-change-me")
    JWT_ACCESS_TOKEN_EXPIRES: timedelta = timedelta(minutes=15)
    JWT_REFRESH_TOKEN_EXPIRES: timedelta = timedelta(days=30)
    JWT_TOKEN_LOCATION: list = ["headers"]
    JWT_HEADER_NAME: str = "Authorization"
    JWT_HEADER_TYPE: str = "Bearer"
    JWT_BLOCKLIST_ENABLED: bool = True
    JWT_BLOCKLIST_TOKEN_CHECKS: list = ["access", "refresh"]

    # ------------------------------------------------------------------ #
    # Redis
    # ------------------------------------------------------------------ #
    REDIS_URL: str = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

    # ------------------------------------------------------------------ #
    # Celery
    # ------------------------------------------------------------------ #
    CELERY_BROKER_URL: str = os.environ.get("CELERY_BROKER_URL", "redis://localhost:6379/0")
    CELERY_RESULT_BACKEND: str = os.environ.get(
        "CELERY_RESULT_BACKEND", "redis://localhost:6379/1"
    )
    CELERY_TASK_SERIALIZER: str = "json"
    CELERY_RESULT_SERIALIZER: str = "json"
    CELERY_ACCEPT_CONTENT: list = ["json"]
    CELERY_TIMEZONE: str = "UTC"
    CELERY_ENABLE_UTC: bool = True
    CELERY_TASK_TRACK_STARTED: bool = True
    CELERY_TASK_ACKS_LATE: bool = True
    CELERY_WORKER_PREFETCH_MULTIPLIER: int = 1
    CELERY_WORKER_POOL: str = "solo"  # Python 3.13 compat — avoids billiard prefork issue

    # ------------------------------------------------------------------ #
    # Encryption
    # ------------------------------------------------------------------ #
    FERNET_KEY: str = os.environ.get("FERNET_KEY", "")

    # ------------------------------------------------------------------ #
    # External APIs
    # ------------------------------------------------------------------ #
    GROQ_API_KEY: str = os.environ.get("GROQ_API_KEY", "")
    GROQ_MODEL: str = os.environ.get("GROQ_MODEL", "llama-3.1-8b-instant")

    GEMINI_API_KEY: str = os.environ.get("GEMINI_API_KEY", "")
    GEMINI_MODEL: str = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash-lite")

    SENDGRID_API_KEY: str = os.environ.get("SENDGRID_API_KEY", "")
    SENDGRID_FROM_EMAIL: str = os.environ.get("SENDGRID_FROM_EMAIL", "noreply@autojobapp.com")
    SENDGRID_FROM_NAME: str = os.environ.get("SENDGRID_FROM_NAME", "AutoJobApp")

    GMAIL_ADDRESS: str = os.environ.get("GMAIL_ADDRESS", "")
    GMAIL_APP_PASSWORD: str = os.environ.get("GMAIL_APP_PASSWORD", "")
    EMAIL_FROM_NAME: str = os.environ.get("EMAIL_FROM_NAME", "AutoJobApp")

    TELEGRAM_BOT_TOKEN: str = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    TELEGRAM_WEBHOOK_SECRET: str = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")

    # ------------------------------------------------------------------ #
    # AWS / S3
    # ------------------------------------------------------------------ #
    AWS_ACCESS_KEY_ID: str = os.environ.get("AWS_ACCESS_KEY_ID", "")
    AWS_SECRET_ACCESS_KEY: str = os.environ.get("AWS_SECRET_ACCESS_KEY", "")
    AWS_REGION: str = os.environ.get("AWS_REGION", "us-east-1")
    AWS_S3_BUCKET: str = os.environ.get("AWS_S3_BUCKET", "autojobapp-resumes")

    # ------------------------------------------------------------------ #
    # Flask-Limiter (rate limiting)
    # ------------------------------------------------------------------ #
    RATELIMIT_ENABLED: bool = True
    RATELIMIT_STORAGE_URL: str = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    RATELIMIT_DEFAULT: str = "200 per day;50 per hour"
    RATELIMIT_HEADERS_ENABLED: bool = True

    # ------------------------------------------------------------------ #
    # Application settings
    # ------------------------------------------------------------------ #
    FRONTEND_URL: str = os.environ.get("FRONTEND_URL", "http://localhost:3000")
    CORS_ORIGINS: list = os.environ.get("CORS_ORIGINS", "http://localhost:3000,http://localhost:3001,http://192.168.88.16:3000").split(",")
    API_VERSION: str = "v1"
    MAX_CONTENT_LENGTH: int = 10 * 1024 * 1024  # 10 MB upload limit

    # ------------------------------------------------------------------ #
    # Logging
    # ------------------------------------------------------------------ #
    LOG_LEVEL: str = os.environ.get("LOG_LEVEL", "INFO")
    LOG_FORMAT: str = os.environ.get("LOG_FORMAT", "json")  # "json" | "console"


class DevelopmentConfig(BaseConfig):
    """Local development configuration."""

    DEBUG: bool = True
    LOG_LEVEL: str = "DEBUG"
    LOG_FORMAT: str = "console"
    SQLALCHEMY_RECORD_QUERIES: bool = True
    RATELIMIT_ENABLED: bool = False  # Disable rate limiting locally


class TestingConfig(BaseConfig):
    """Testing configuration — uses SQLite in-memory for speed."""

    TESTING: bool = True
    DEBUG: bool = True
    SQLALCHEMY_DATABASE_URI: str = "sqlite:///:memory:"
    SQLALCHEMY_ENGINE_OPTIONS: dict = {}  # SQLite doesn't support pool options
    JWT_ACCESS_TOKEN_EXPIRES: timedelta = timedelta(hours=1)
    JWT_REFRESH_TOKEN_EXPIRES: timedelta = timedelta(days=7)
    RATELIMIT_ENABLED: bool = False
    WTF_CSRF_ENABLED: bool = False
    FERNET_KEY: str = "c2VjcmV0LWtleS1mb3ItdGVzdGluZy0zMi1ieXRlcw=="  # test key
    LOG_LEVEL: str = "WARNING"
    LOG_FORMAT: str = "console"
    # Use fake/in-process backends for services
    CELERY_TASK_ALWAYS_EAGER: bool = True
    CELERY_TASK_EAGER_PROPAGATES: bool = True


class ProductionConfig(BaseConfig):
    """Production configuration — requires all env vars to be set."""

    DEBUG: bool = False
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "json"

    # In production these MUST come from environment variables
    @property
    def SQLALCHEMY_DATABASE_URI(self) -> str:  # type: ignore[override]
        return _require_env("DATABASE_URL")

    @property
    def JWT_SECRET_KEY(self) -> str:  # type: ignore[override]
        return _require_env("JWT_SECRET_KEY")

    @property
    def SECRET_KEY(self) -> str:  # type: ignore[override]
        return _require_env("SECRET_KEY")

    @property
    def FERNET_KEY(self) -> str:  # type: ignore[override]
        return _require_env("FERNET_KEY")


config_by_name: dict[str, type[BaseConfig]] = {
    "development": DevelopmentConfig,
    "testing": TestingConfig,
    "production": ProductionConfig,
    "default": DevelopmentConfig,
}
