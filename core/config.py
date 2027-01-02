"""Environment-driven application configuration."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from core.constants import (
    ADMIN_IDLE_TIMEOUT_MINUTES,
    ADMIN_LOCKOUT_MINUTES,
    ADMIN_MAX_FAILED_ATTEMPTS,
    ADMIN_SESSION_TTL_MINUTES,
    CUSTOMER_SESSION_TTL_MINUTES,
)


class Settings(BaseSettings):
    """Central settings loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_ENV: str = "local"
    APP_NAME: str = "AetherTech Backend"
    APP_VERSION: str = "1.0.0"

    WEB_ORIGIN: str = ""
    API_ORIGIN: str = ""
    CORS_ORIGINS: str = ""
    COOKIE_DOMAIN: str = ""
    COOKIE_SECURE: bool = False
    TRUST_PROXY_HEADERS: bool = False

    DATABASE_URL: str = Field(..., min_length=1)

    JWT_CUSTOMER_SECRET: str = Field(..., min_length=16)
    JWT_ADMIN_SECRET: str = Field(..., min_length=16)
    CSRF_SECRET: str = Field(..., min_length=16)

    CUSTOMER_SESSION_TTL_MINUTES: int = CUSTOMER_SESSION_TTL_MINUTES
    ADMIN_SESSION_TTL_MINUTES: int = ADMIN_SESSION_TTL_MINUTES
    ADMIN_IDLE_TIMEOUT_MINUTES: int = ADMIN_IDLE_TIMEOUT_MINUTES
    ADMIN_MAX_FAILED_ATTEMPTS: int = ADMIN_MAX_FAILED_ATTEMPTS
    ADMIN_LOCKOUT_MINUTES: int = ADMIN_LOCKOUT_MINUTES

    FIRST_SUPER_ADMIN_NAME: str = ""
    FIRST_SUPER_ADMIN_EMAIL: str = ""
    FIRST_SUPER_ADMIN_PASSWORD: str = ""

    SEED_ON_STARTUP: bool = True

    STORAGE_ENDPOINT_URL: str = ""
    STORAGE_REGION: str = "auto"
    STORAGE_BUCKET: str = ""
    STORAGE_ACCESS_KEY_ID: str = ""
    STORAGE_SECRET_ACCESS_KEY: str = ""
    STORAGE_PUBLIC_BASE_URL: str = ""
    IMAGE_MAX_BYTES: int = 5_242_880
    IMAGE_TARGET_SIZE: int = 1000
    IMAGE_WEBP_QUALITY: int = 82

    NEW_ARRIVALS_DAYS: int = 30
    BEST_SELLING_WINDOW_DAYS: int = 30
    BEST_SELLING_COUNT: int = 12

    STEADFAST_BASE_URL: str = ""
    STEADFAST_API_KEY: str = ""
    STEADFAST_SECRET_KEY: str = ""
    STEADFAST_WEBHOOK_SECRET: str = ""
    STEADFAST_TIMEOUT_SECONDS: float = 10.0

    FRAUD_PROVIDER_BASE_URL: str = ""
    FRAUD_API_KEY: str = ""
    FRAUD_TIMEOUT_SECONDS: float = 5.0
    FRAUD_CACHE_TTL_SECONDS: int = 86400

    META_CAPI_ACCESS_TOKEN: str = ""
    META_CAPI_API_VERSION: str = "v21.0"
    META_CAPI_TIMEOUT_SECONDS: float = 5.0

    VAPID_PUBLIC_KEY: str = ""
    VAPID_PRIVATE_KEY: str = ""
    VAPID_SUBJECT: str = "mailto:admin@aethertech.local"
    WEB_PUSH_TIMEOUT_SECONDS: float = 5.0

    BACKUP_ENDPOINT_URL: str = ""
    BACKUP_REGION: str = "auto"
    BACKUP_BUCKET: str = ""
    BACKUP_ACCESS_KEY_ID: str = ""
    BACKUP_SECRET_ACCESS_KEY: str = ""
    BACKUP_PREFIX: str = "aethertech"
    BACKUP_PG_DUMP_BIN: str = "pg_dump"

    @property
    def async_database_url(self) -> str:
        """Return an asyncpg-compatible database URL (or sqlite+aiosqlite for tests)."""
        url = self.DATABASE_URL.strip()
        if url.startswith("postgresql+psycopg2://"):
            return url.replace("postgresql+psycopg2://", "postgresql+asyncpg://", 1)
        if url.startswith("postgresql://"):
            return url.replace("postgresql://", "postgresql+asyncpg://", 1)
        if url.startswith("postgres://"):
            return url.replace("postgres://", "postgresql+asyncpg://", 1)
        return url

    @property
    def cors_origins_list(self) -> list[str]:
        """Return parsed list of allowed CORS origins."""
        origins = [item.strip() for item in self.CORS_ORIGINS.split(",") if item.strip()]
        if self.WEB_ORIGIN and self.WEB_ORIGIN not in origins:
            origins.append(self.WEB_ORIGIN)
        return origins

    @property
    def normalized_cookie_domain(self) -> str | None:
        """Return cookie domain or None when blank (host-only cookie)."""
        domain = self.COOKIE_DOMAIN.strip()
        return domain or None


@lru_cache
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()  # type: ignore[call-arg]
