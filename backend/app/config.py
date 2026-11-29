"""Application configuration loaded from the environment (never from committed files)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_ADMIN_KEY = "dev-admin-key-change-me"


class Settings(BaseSettings):
    """Runtime configuration. Every value can be supplied through SHG_* variables."""

    model_config = SettingsConfigDict(
        env_prefix="SHG_", env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    # --- identity -------------------------------------------------------
    app_name: str = "Self-Healing LLM Gateway"
    version: str = "1.2.0"
    environment: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    log_json: bool = True

    # --- persistence ----------------------------------------------------
    database_url: str = "postgresql+asyncpg://gateway:gateway@localhost:5432/gateway"
    redis_url: str = "redis://localhost:6379/0"
    db_echo: bool = False

    # --- security -------------------------------------------------------
    admin_api_key: SecretStr = SecretStr(DEFAULT_ADMIN_KEY)
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://localhost:8080"]
    )
    max_request_bytes: int = 256 * 1024
    default_public_model: str = "smart-chat"
    trust_proxy_headers: bool = False
    # When set, /metrics requires "Authorization: Bearer <token>" or
    # "X-Metrics-Token: <token>". Left unset for local Compose: the endpoint must
    # then be protected by network policy and is documented as such.
    metrics_token: SecretStr | None = None

    # --- routing & resilience -------------------------------------------
    request_timeout_seconds: float = 30.0
    max_attempts_per_request: int = 4
    retry_base_delay_seconds: float = 0.15
    retry_max_delay_seconds: float = 3.0
    breaker_failure_threshold: int = Field(default=3, ge=1)
    breaker_window_seconds: float = Field(default=60.0, gt=0.0)
    breaker_cooldown_seconds: float = Field(default=10.0, gt=0.0)
    breaker_max_cooldown_seconds: float = Field(default=300.0, gt=0.0)
    breaker_cooldown_multiplier: float = Field(default=2.0, ge=1.0)
    breaker_half_open_probes: int = Field(default=2, ge=1)
    # Rolling-provider-health and threshold policy defaults. A provider row may
    # override any of these; zero disables a threshold. The legacy absolute
    # failure count is only used when both rolling thresholds are disabled.
    breaker_error_rate_threshold: float = Field(default=0.5, ge=0.0, le=1.0)
    breaker_p95_latency_ms: float = Field(default=0.0, ge=0.0)
    breaker_min_observations: int = Field(default=10, ge=1)
    health_window_seconds: float = Field(default=300.0, gt=0.0)
    health_max_samples: int = Field(default=512, ge=1, le=100000)
    health_min_samples: int = Field(default=10, ge=1)
    health_ewma_alpha: float = 0.3

    # --- rate limits & budget -------------------------------------------
    default_rate_limit_rpm: int = 120
    default_daily_budget_usd: float = 5.0
    default_monthly_budget_usd: float = 50.0
    # Base lifetime for admission holds. Active requests renew at one third of
    # this interval; abandoned holds expire so a crashed worker cannot reserve
    # capacity indefinitely. The default is longer than the worst-case provider
    # timeout (30s * 4 attempts).
    budget_hold_seconds: int = 600

    # --- cache ----------------------------------------------------------
    cache_enabled: bool = True
    cache_ttl_seconds: int = 300
    cache_max_payload_bytes: int = 64 * 1024

    # --- deferred queue -------------------------------------------------
    queue_enabled: bool = True
    queue_max_depth: int = 1000
    queue_max_depth_per_tenant: int = 200
    queue_max_attempts: int = 5
    queue_base_backoff_seconds: float = 1.0
    queue_max_backoff_seconds: float = 60.0
    queue_poll_interval_seconds: float = 1.0
    queue_worker_concurrency: int = 2
    # Long enough for a 30s provider timeout plus four attempts. Workers renew
    # at one third of this interval; recovery only touches expired leases.
    queue_lease_seconds: int = 300
    # Redis queue index/claim set. PostgreSQL remains the durable job store and
    # the Redis index is rebuilt from it after a Redis restart.
    queue_redis_key: str = "shg:queue:due"
    queue_redis_reconcile_seconds: float = 5.0

    # --- request classes ------------------------------------------------
    # Optional JSON file loaded at startup and upserted into request_classes.
    # Relative paths are resolved from the process working directory.
    request_classes_file: str | None = None

    # --- chaos ----------------------------------------------------------
    chaos_enabled: bool = False
    chaos_api_key: SecretStr | None = None

    # --- observability --------------------------------------------------
    otel_enabled: bool = False
    otel_endpoint: str = "http://localhost:4318"
    otel_service_name: str = "self-healing-llm-gateway"
    langfuse_enabled: bool = False
    langfuse_public_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_host: str = "https://cloud.langfuse.com"

    # --- demo / bootstrap -----------------------------------------------
    seed_demo_data: bool = False
    bootstrap_api_key: SecretStr | None = None
    bootstrap_tenant_name: str = "Development tenant"

    @field_validator("metrics_token", mode="before")
    @classmethod
    def _empty_metrics_token_is_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip().startswith("["):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @model_validator(mode="after")
    def _guard_production(self) -> Settings:
        if self.environment == "production":
            if self.admin_api_key.get_secret_value() == DEFAULT_ADMIN_KEY:
                raise ValueError("SHG_ADMIN_API_KEY must be set to a unique value in production")
            if self.chaos_enabled and self.chaos_api_key is None:
                raise ValueError("SHG_CHAOS_API_KEY is required when chaos is enabled")
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
