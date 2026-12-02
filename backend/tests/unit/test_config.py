from __future__ import annotations

import pytest
from app.config import DEFAULT_ADMIN_KEY, Settings
from pydantic import ValidationError


def _production(**overrides: object) -> Settings:
    values = {
        "environment": "production",
        "admin_api_key": "a" * 24,
        "metrics_token": "m" * 24,
        "database_url": "postgresql+asyncpg://gateway:strong-db-password@db:5432/gateway",
        "seed_demo_data": False,
        "chaos_enabled": False,
        "chaos_api_key": None,
        "cors_origins": ["https://gateway.example.com"],
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_empty_metrics_token_is_treated_as_unset() -> None:
    settings = Settings(metrics_token="")
    assert settings.metrics_token is None


def test_empty_bootstrap_key_is_treated_as_unset() -> None:
    assert Settings(_env_file=None, bootstrap_api_key="").bootstrap_api_key is None
    assert _production(bootstrap_api_key="").bootstrap_api_key is None


def test_metrics_token_is_preserved() -> None:
    settings = Settings(metrics_token="secret")
    assert settings.metrics_token is not None
    assert settings.metrics_token.get_secret_value() == "secret"


def test_comma_separated_cors_origins_are_split(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHG_CORS_ORIGINS", "https://a.example,https://b.example")
    settings = Settings(_env_file=None)
    assert settings.cors_origins == ["https://a.example", "https://b.example"]


def test_production_profile_accepts_strong_values() -> None:
    settings = _production()
    assert settings.environment == "production"
    assert settings.metrics_token is not None


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"admin_api_key": DEFAULT_ADMIN_KEY}, "ADMIN_API_KEY"),
        ({"admin_api_key": "short"}, "at least 16"),
        ({"admin_api_key": "CHANGE_ME-admin-key-value"}, "non-placeholder"),
        ({"metrics_token": None}, "METRICS_TOKEN"),
        ({"metrics_token": "short"}, "METRICS_TOKEN"),
        ({"metrics_token": "CHANGE_ME-metrics-token"}, "non-placeholder"),
        ({"bootstrap_api_key": "CHANGE_ME-bootstrap-key-0123456789"}, "non-placeholder"),
        ({"cors_origins": ["*"]}, "CORS_ORIGINS"),
        ({"seed_demo_data": True}, "SEED_DEMO_DATA"),
        (
            {"database_url": "sqlite+aiosqlite:///gateway.db"},
            "must use PostgreSQL",
        ),
        (
            {"database_url": "postgresql+asyncpg://gateway:gateway@db:5432/gateway"},
            "known default",
        ),
        (
            {"database_url": "postgresql+asyncpg://gateway:short@db:5432/gateway"},
            "at least 12",
        ),
        ({"chaos_enabled": True, "chaos_api_key": None}, "CHAOS_API_KEY"),
        ({"chaos_enabled": True, "chaos_api_key": "short"}, "at least 16"),
        ({"chaos_enabled": True, "chaos_api_key": "CHANGE_ME-chaos-key"}, "non-placeholder"),
        (
            {"chaos_enabled": True, "chaos_api_key": "c" * 24, "admin_api_key": "c" * 24},
            "distinct",
        ),
        (
            {"chaos_enabled": True, "chaos_api_key": "c" * 24, "bootstrap_api_key": "c" * 24},
            "distinct",
        ),
        (
            {"database_url": "postgresql+asyncpg://gateway:CHANGE_ME-db-password@db:5432/gateway"},
            "known default",
        ),
        ({"metrics_token": "a" * 24}, "distinct"),
        (
            {"database_url": "postgresql+asyncpg://gateway:" + "a" * 24 + "@db:5432/gateway"},
            "distinct",
        ),
        ({"bootstrap_api_key": "a" * 24}, "distinct"),
        (
            {
                "bootstrap_api_key": "b" * 24,
                "database_url": "postgresql+asyncpg://gateway:" + "b" * 24 + "@db:5432/gateway",
            },
            "distinct",
        ),
    ],
)
def test_production_profile_rejects_unsafe_values(override: dict, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _production(**override)


def test_internal_tls_bundle_must_be_complete_for_database() -> None:
    with pytest.raises(ValidationError, match="must be set together"):
        Settings(_env_file=None, database_ssl_ca_cert="/certs/ca.crt")


def test_internal_tls_bundle_must_be_complete_for_redis() -> None:
    with pytest.raises(ValidationError, match="must be set together"):
        Settings(
            _env_file=None,
            redis_ssl_ca_cert="/certs/ca.crt",
            redis_ssl_client_cert="/certs/redis.crt",
        )


def test_redis_tls_requires_rediss_without_sentinel() -> None:
    with pytest.raises(ValidationError, match="rediss://"):
        Settings(
            _env_file=None,
            redis_url="redis://redis:6379/0",
            redis_ssl_ca_cert="/certs/ca.crt",
            redis_ssl_client_cert="/certs/redis.crt",
            redis_ssl_client_key="/certs/redis.key",
        )


def test_redis_tls_allows_sentinel_discovery_without_rediss_url() -> None:
    settings = Settings(
        _env_file=None,
        redis_url="redis://redis:6379/0",
        redis_sentinel_hosts="a:26379,b:26379,c:26379",
        redis_ssl_ca_cert="/certs/ca.crt",
        redis_ssl_client_cert="/certs/redis.crt",
        redis_ssl_client_key="/certs/redis.key",
    )
    assert settings.redis_sentinel_hosts == "a:26379,b:26379,c:26379"
