from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    database_url: str = "postgresql+asyncpg://fintech:fintech_pass@localhost:5432/ledger_db"
    test_database_url: str = "postgresql+asyncpg://fintech:fintech_pass@localhost:5432/ledger_db"
    redis_url: str = "redis://localhost:6379/0"
    webhook_secret: str = "whsec_live_9f8e7d6c5b4a3210fedcba9876543210"
    rate_limit_per_minute: int = 120
    idempotency_lock_ttl_seconds: int = 30
    idempotency_cache_ttl_seconds: int = 86400


@lru_cache
def get_settings() -> Settings:
    return Settings()