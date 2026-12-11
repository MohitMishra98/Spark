"""Application configuration using Pydantic Settings."""

import os
from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic_settings import BaseSettings, SettingsConfigDict

_BACKEND_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"

_EXPORTED_ENV_KEYS = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "E2B_API_KEY",
    "E2B_TEMPLATE",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_REGION",
)


class Settings(BaseSettings):
    """Centralized configuration for Spark Phase 1 backend."""

    model_config = SettingsConfigDict(
        env_file=(str(_BACKEND_ENV_FILE), ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "Spark API"
    ENVIRONMENT: str = "development"
    DEBUG: bool = False

    # Database
    DATABASE_URL: str = "sqlite+aiosqlite:///./spark.db"
    DATABASE_POOL_SIZE: int = 20
    DATABASE_MAX_OVERFLOW: int = 10
    DATABASE_ECHO: bool = False

    # Redis (isolated command vs SSE pools)
    REDIS_URL: str = "redis://localhost:6379/0"
    USE_FAKEREDIS: Optional[bool] = None
    REDIS_CMD_MAX_CONNECTIONS: int = 100
    REDIS_SSE_MAX_CONNECTIONS: int = 2000
    REDIS_STREAM_MAXLEN: int = 5000
    REDIS_STREAM_TTL_SECONDS: int = 86400
    SSE_XREAD_BLOCK_MS: int = 5000
    SSE_PG_FALLBACK_IDLE_CYCLES: int = 6

    # Authentication & Security
    JWT_SECRET_KEY: str = "spark-dev-secret-change-me-in-production"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7

    # CORS
    CORS_ORIGINS: list[str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]

    # LLM / Model Tiers
    DEFAULT_MODEL: str = "anthropic:claude-sonnet-4-5"
    REASONING_MODEL: str = "anthropic:claude-sonnet-4-5"
    FAST_MODEL: str = "anthropic:claude-haiku-4-5"

    # LLM Provider API Keys (propagated to os.environ for pydantic-ai if set in .env)
    ANTHROPIC_API_KEY: Optional[str] = None
    OPENAI_API_KEY: Optional[str] = None
    GOOGLE_API_KEY: Optional[str] = None
    GEMINI_API_KEY: Optional[str] = None
    GROQ_API_KEY: Optional[str] = None

    # Run Circuit Breakers & Retry Policy
    RUN_MAX_TURNS: int = 50
    RUN_MAX_COST_USD: float = 5.0
    LLM_TRANSIENT_MAX_RETRIES: int = 10
    LLM_TRANSIENT_RETRY_DELAY_SECONDS: float = 10.0

    # Sandbox & Workspace Storage (Phase 1 E2B + S3)
    E2B_API_KEY: Optional[str] = None
    E2B_TEMPLATE: Optional[str] = None
    S3_BUCKET: str = "spark-workspaces"
    S3_ENDPOINT_URL: Optional[str] = None
    AWS_REGION: str = "us-east-1"
    AWS_ACCESS_KEY_ID: Optional[str] = None
    AWS_SECRET_ACCESS_KEY: Optional[str] = None

    def export_runtime_env(self) -> None:
        """
        Propagate non-empty provider/sandbox credentials loaded from `.env` into
        `os.environ` (without overwriting existing process environment variables)
        so libraries like pydantic-ai, e2b, and boto3 can discover them.
        """
        for key in _EXPORTED_ENV_KEYS:
            value = getattr(self, key, None)
            if isinstance(value, str) and value.strip():
                os.environ.setdefault(key, value)

    def get_model_for_tier(
        self,
        user_tier: str,
        model_tier: Optional[str] = "default",
    ) -> str:
        """Resolve concrete model identifier from user tier and requested model tier."""
        tier = (model_tier or "default").lower()
        if tier == "reasoning":
            return self.REASONING_MODEL
        if tier == "fast":
            return self.FAST_MODEL
        return self.DEFAULT_MODEL


@lru_cache
def get_settings() -> Settings:
    """Return cached settings instance and export `.env` provider keys."""
    cfg = Settings()
    cfg.export_runtime_env()
    return cfg


settings = get_settings()
