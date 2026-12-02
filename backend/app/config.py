"""Application configuration loaded from the environment (never from committed files)."""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import make_url

DEFAULT_ADMIN_KEY = "dev-admin-key-change-me"


class Settings(BaseSettings):
    """Runtime configuration. Every value can be supplied through SHG_* variables."""

    model_config = SettingsConfigDict(
        env_prefix="SHG_", env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    # --- identity -------------------------------------------------------
    app_name: str = "Self-Healing LLM Gateway"
    version: str = "1.5.0"
    # Optional stable identity for this gateway process/pod. When set it is
    # returned as X-Gateway-Node so operators can attribute a request to the
    # instance chosen by a load balancer.
    node_name: str = ""
    environment: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    log_json: bool = True
    # Adds a Server-Timing response header with server-side phase durations.
    # Disabled by default because it exposes internal timing details.
    request_timing_enabled: bool = False

    # --- persistence ----------------------------------------------------
    database_url: str = "postgresql+asyncpg://gateway:gateway@localhost:5432/gateway"
    redis_url: str = "redis://localhost:6379/0"
    # Optional Redis Sentinel discovery. When hosts are set, redis_url is only
    # used for its database number and authentication defaults.
    redis_sentinel_hosts: str = ""
    redis_sentinel_master: str = "shg-master"
    redis_sentinel_password: str = ""
    redis_sentinel_socket_timeout_seconds: float = Field(default=1.0, gt=0.0)
    # Internal mTLS for Redis and Sentinel. As with PostgreSQL, all three
    # files are required together and hostname verification is not relaxed.
    redis_ssl_ca_cert: str = ""
    redis_ssl_client_cert: str = ""
    redis_ssl_client_key: str = ""
    db_echo: bool = False
    # Per-process SQLAlchemy pool. The default fits a small deployment; raise
    # both values together for high-concurrency workers, staying below the
    # PostgreSQL server's max_connections across all gateway processes.
    db_pool_size: int = 10
    db_max_overflow: int = 20
    # Seconds a request may wait for a pooled connection. Raise it only when a
    # burst is expected to exceed database write capacity for longer than 30s.
    db_pool_timeout: float = 30.0
    # Internal mTLS for the PostgreSQL connection. All three files are
    # required together; hostname verification is always enforced. The
    # deployment supplies short-lived certificates through mounted secrets,
    # never through the repository.
    database_ssl_ca_cert: str = ""
    database_ssl_client_cert: str = ""
    database_ssl_client_key: str = ""

    # --- security -------------------------------------------------------
    admin_api_key: SecretStr = SecretStr(DEFAULT_ADMIN_KEY)
    cors_origins: Annotated[list[str], NoDecode] = Field(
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
    # A latency-only breaker must not turn a slow-but-successful fleet into a
    # total outage under shared CPU pressure. Require either an error signal or
    # a severe latency excursion before opening on p95 alone. This preserves
    # fast-fail for real failures and still trips on extreme latency.
    breaker_latency_min_error_rate: float = Field(default=0.05, ge=0.0, le=1.0)
    breaker_latency_hard_multiplier: float = Field(default=2.0, ge=1.0)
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
    # A crashed worker must not strand a running job until process restart.
    # The sweep re-checks lease expiry under a conditional UPDATE.
    queue_stale_recovery_seconds: float = 30.0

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

    @field_validator("bootstrap_api_key", mode="before")
    @classmethod
    def _empty_bootstrap_key_is_none(cls, value: object) -> object:
        # Compose forwards an unset optional bootstrap key as an empty string.
        # Treat that exactly like an omitted key instead of a too-short secret.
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
        if self.environment != "production":
            return self
        admin_key = self.admin_api_key.get_secret_value()
        if admin_key == DEFAULT_ADMIN_KEY:
            raise ValueError("SHG_ADMIN_API_KEY must be set to a unique value in production")
        if len(admin_key) < 16 or admin_key.upper().startswith(("CHANGE_ME", "REPLACE_")):
            raise ValueError(
                "SHG_ADMIN_API_KEY must be a unique non-placeholder value of at least 16 characters"
            )
        metrics_token = self.metrics_token.get_secret_value() if self.metrics_token else ""
        if len(metrics_token) < 16 or metrics_token.upper().startswith(("CHANGE_ME", "REPLACE_")):
            raise ValueError(
                "SHG_METRICS_TOKEN must be a unique non-placeholder value of at least 16 characters"
            )
        if "*" in self.cors_origins:
            raise ValueError("SHG_CORS_ORIGINS must not contain '*' in production")
        if self.seed_demo_data:
            raise ValueError("SHG_SEED_DEMO_DATA must be false in production")
        if self.bootstrap_api_key is not None:
            bootstrap_key = self.bootstrap_api_key.get_secret_value()
            if len(bootstrap_key) < 24 or bootstrap_key.upper().startswith(("CHANGE_ME", "REPLACE_")):
                raise ValueError(
                    "SHG_BOOTSTRAP_API_KEY must be a non-placeholder value of at least 24 characters"
                )
        if self.chaos_enabled and self.chaos_api_key is None:
            raise ValueError("SHG_CHAOS_API_KEY is required when chaos is enabled")
        url = make_url(self.database_url)
        if url.get_backend_name() != "postgresql":
            raise ValueError("SHG_DATABASE_URL must use PostgreSQL in production")
        password = url.password or ""
        if (
            len(password) < 12
            or password.lower() in {"gateway", "postgres", "password", "changeme"}
            or password.upper().startswith(("CHANGE_ME", "REPLACE_"))
        ):
            raise ValueError("The database password must be at least 12 characters and not a known default")
        if metrics_token == admin_key:
            raise ValueError("SHG_METRICS_TOKEN must be distinct from SHG_ADMIN_API_KEY")
        operator_secrets = {"SHG_ADMIN_API_KEY": admin_key, "SHG_METRICS_TOKEN": metrics_token}
        if self.bootstrap_api_key is not None:
            bootstrap_key = self.bootstrap_api_key.get_secret_value()
            if bootstrap_key in operator_secrets.values():
                raise ValueError("SHG_BOOTSTRAP_API_KEY must be distinct from operator credentials")
            if bootstrap_key == password:
                raise ValueError("SHG_BOOTSTRAP_API_KEY must be distinct from the database password")
        if self.chaos_enabled and self.chaos_api_key is not None:
            chaos_key = self.chaos_api_key.get_secret_value()
            if len(chaos_key) < 16 or chaos_key.upper().startswith(("CHANGE_ME", "REPLACE_")):
                raise ValueError(
                    "SHG_CHAOS_API_KEY must be a non-placeholder value of at least 16 characters"
                )
            if chaos_key in operator_secrets.values():
                raise ValueError("SHG_CHAOS_API_KEY must be distinct from operator credentials")
            if chaos_key == password:
                raise ValueError("SHG_CHAOS_API_KEY must be distinct from the database password")
            if self.bootstrap_api_key is not None and chaos_key == self.bootstrap_api_key.get_secret_value():
                raise ValueError("SHG_CHAOS_API_KEY must be distinct from SHG_BOOTSTRAP_API_KEY")
        if password in operator_secrets.values():
            raise ValueError("The database password must be distinct from operator credentials")
        return self

    @model_validator(mode="after")
    def _guard_internal_tls(self) -> Settings:
        """Require a complete, verifying mTLS bundle or none at all."""
        database = (
            self.database_ssl_ca_cert,
            self.database_ssl_client_cert,
            self.database_ssl_client_key,
        )
        redis = (
            self.redis_ssl_ca_cert,
            self.redis_ssl_client_cert,
            self.redis_ssl_client_key,
        )
        for label, values in (("database", database), ("redis", redis)):
            if any(values) and not all(values):
                raise ValueError(
                    f"SHG_{label.upper()}_SSL_CA_CERT, SHG_{label.upper()}_SSL_CLIENT_CERT "
                    f"and SHG_{label.upper()}_SSL_CLIENT_KEY must be set together"
                )
        if (
            any(redis)
            and not self.redis_sentinel_hosts.strip()
            and not self.redis_url.startswith("rediss://")
        ):
            raise ValueError("SHG_REDIS_URL must use rediss:// when Redis mTLS is configured")
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
