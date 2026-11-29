"""Upgrade populated v1.0.1 and v1.1.0 schemas, downgrade and re-upgrade them."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic import command
from alembic.config import Config
from app.config import get_settings

V101_REVISION = "7b2f9c4d1a6e"
V110_REVISION = "8d4b2f1c9a70"


def _config(tmp_path: Path) -> Config:
    backend = Path(__file__).resolve().parents[1]
    config = Config(str(backend / "alembic.ini"))
    config.set_main_option("script_location", str(backend / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{tmp_path / 'migration.db'}")
    return config


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _insert_v11_rows(connection: sqlite3.Connection) -> None:
    connection.execute(
        """INSERT INTO tenants
        (id, name, is_active, rate_limit_rpm, daily_budget_usd, monthly_budget_usd,
         cache_enabled, created_at, updated_at)
        VALUES (?, ?, 1, 60, NULL, NULL, 1, ?, ?)""",
        ("tenant-v110", "v1.1.0 tenant", "2026-01-01 00:00:00", "2026-01-01 00:00:00"),
    )
    connection.execute(
        """INSERT INTO providers
        (id, name, kind, public_model, model, litellm_model, api_base, api_key_env,
         priority, weight, enabled, timeout_seconds, input_price_per_mtok,
         output_price_per_mtok, context_window, supports_streaming, supports_tools,
         base_latency_ms, created_at, updated_at, health_window_seconds,
         breaker_error_rate_threshold, breaker_p95_latency_ms,
         breaker_min_observations, breaker_cooldown_seconds)
        VALUES (?, ?, 'mock', 'legacy-chat', 'legacy-v1', NULL, NULL, NULL, 1, 1.0, 1,
        NULL, 0.1, 0.2, 8192, 1, 1, 40, ?, ?, 300, 0.5, 0, 10, 10)""",
        (
            "provider-v110",
            "legacy-provider-v110",
            "2026-01-01 00:00:00",
            "2026-01-01 00:00:00",
        ),
    )
    connection.execute(
        """INSERT INTO requests
        (id, tenant_id, api_key_id, provider, public_model, model, started_at,
         completed_at, latency_ms, status, input_tokens, output_tokens, total_tokens,
         usage_estimated, cost_usd, cost_source, routing_outcome, retry_count,
         failover_count, error_class, error_message, cache_hit, streamed, deferred,
         source, idempotency_key, request_hash, trace_id, client_fingerprint,
         request_preview, response_preview, feature, request_class, routing_reason)
        VALUES (?, ?, NULL, ?, 'legacy-chat', 'legacy-v1', ?, ?, 42.0, 'success',
         3, 5, 8, 0, 0.25, 'provider_reported', 'primary', 0, 0, NULL, NULL,
         0, 0, 0, 'live', NULL, NULL, NULL, NULL, 'legacy', 'legacy response',
         'checkout', 'interactive', 'legacy class order')""",
        (
            "request-v110",
            "tenant-v110",
            "legacy-provider-v110",
            "2026-01-01 00:00:00",
            "2026-01-01 00:00:01",
        ),
    )
    connection.execute(
        """INSERT INTO request_classes
        (name, description, enabled, preferences, max_attempts, updated_at)
        VALUES ('interactive', 'legacy interactive class', 1, '[]', 2, ?)""",
        ("2026-01-01 00:00:00",),
    )
    connection.commit()


def test_populated_v101_schema_upgrades_downgrades_and_reupgrades(tmp_path, monkeypatch) -> None:
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'migration.db'}"
    monkeypatch.setattr(get_settings(), "database_url", database_url)
    config = _config(tmp_path)
    command.upgrade(config, V101_REVISION)

    database = tmp_path / "migration.db"
    with sqlite3.connect(database) as connection:
        assert "feature" not in _columns(connection, "requests")
        assert "health_window_seconds" not in _columns(connection, "providers")
        connection.execute(
            """INSERT INTO tenants
            (id, name, is_active, rate_limit_rpm, daily_budget_usd, monthly_budget_usd,
             cache_enabled, created_at, updated_at)
            VALUES (?, ?, 1, 60, NULL, NULL, 1, ?, ?)""",
            ("tenant-v101", "v1.0.1 tenant", "2026-01-01 00:00:00", "2026-01-01 00:00:00"),
        )
        connection.execute(
            """INSERT INTO providers
            (id, name, kind, public_model, model, litellm_model, api_base, api_key_env,
             priority, weight, enabled, timeout_seconds, input_price_per_mtok,
             output_price_per_mtok, context_window, supports_streaming, supports_tools,
             base_latency_ms, created_at, updated_at)
            VALUES (?, ?, 'mock', 'legacy-chat', 'legacy-v1', NULL, NULL, NULL, 1, 1.0, 1,
            NULL, 0.1, 0.2, 8192, 1, 1, 40, ?, ?)""",
            (
                "provider-v101",
                "legacy-provider",
                "2026-01-01 00:00:00",
                "2026-01-01 00:00:00",
            ),
        )
        connection.execute(
            """INSERT INTO requests
            (id, tenant_id, api_key_id, provider, public_model, model, started_at,
             completed_at, latency_ms, status, input_tokens, output_tokens, total_tokens,
             usage_estimated, cost_usd, cost_source, routing_outcome, retry_count,
             failover_count, error_class, error_message, cache_hit, streamed, deferred,
             source, idempotency_key, request_hash, trace_id, client_fingerprint,
             request_preview, response_preview)
            VALUES (?, ?, NULL, ?, 'legacy-chat', 'legacy-v1', ?, ?, 42.0, 'success',
             3, 5, 8, 0, 0.25, 'provider_reported', 'primary', 0, 0, NULL, NULL,
             0, 0, 0, 'live', NULL, NULL, NULL, NULL, 'legacy', 'legacy response')""",
            (
                "request-v101",
                "tenant-v101",
                "legacy-provider",
                "2026-01-01 00:00:00",
                "2026-01-01 00:00:01",
            ),
        )
        connection.commit()

    command.upgrade(config, "head")
    with sqlite3.connect(database) as connection:
        request_columns = _columns(connection, "requests")
        provider_columns = _columns(connection, "providers")
        assert {"feature", "request_class", "routing_reason"} <= request_columns
        assert {
            "health_window_seconds",
            "breaker_error_rate_threshold",
            "breaker_p95_latency_ms",
            "breaker_min_observations",
            "breaker_cooldown_seconds",
        } <= provider_columns
        assert "request_classes" in _tables(connection)
        row = connection.execute(
            "SELECT public_model, total_tokens, cost_usd, feature, request_class, routing_reason"
            " FROM requests WHERE id = 'request-v101'"
        ).fetchone()
        assert row == ("legacy-chat", 8, 0.25, None, None, None)
        indexes = {record[1] for record in connection.execute("PRAGMA index_list(requests)").fetchall()}
        assert {
            "ix_requests_tenant_feature_started",
            "ix_requests_feature",
            "ix_requests_request_class",
        } <= indexes

    command.downgrade(config, V101_REVISION)
    with sqlite3.connect(database) as connection:
        assert "feature" not in _columns(connection, "requests")
        assert "request_classes" not in _tables(connection)
        indexes = {record[1] for record in connection.execute("PRAGMA index_list(requests)").fetchall()}
        assert "ix_requests_feature" not in indexes
        assert "ix_requests_request_class" not in indexes
        row = connection.execute(
            "SELECT public_model, total_tokens, cost_usd FROM requests WHERE id = 'request-v101'"
        ).fetchone()
        assert row == ("legacy-chat", 8, 0.25)

    command.upgrade(config, "head")
    with sqlite3.connect(database) as connection:
        assert "feature" in _columns(connection, "requests")
        row = connection.execute(
            "SELECT public_model, feature, request_class FROM requests WHERE id = 'request-v101'"
        ).fetchone()
        assert row == ("legacy-chat", None, None)


def test_populated_v110_schema_upgrades_hedging_and_preserves_rows(tmp_path, monkeypatch) -> None:
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'migration-v110.db'}"
    monkeypatch.setattr(get_settings(), "database_url", database_url)
    config = _config(tmp_path)
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, V110_REVISION)

    database = tmp_path / "migration-v110.db"
    with sqlite3.connect(database) as connection:
        assert "hedge_provider" not in _columns(connection, "requests")
        assert "hedge_enabled" not in _columns(connection, "request_classes")
        assert "is_hedge" not in _columns(connection, "routing_events")
        _insert_v11_rows(connection)

    command.upgrade(config, "head")
    with sqlite3.connect(database) as connection:
        assert {
            "hedge_provider",
            "hedge_outcome",
            "hedge_latency_ms",
            "hedge_cost_usd",
            "hedge_input_tokens",
            "hedge_output_tokens",
            "hedge_total_tokens",
            "hedge_cost_source",
            "retry_cost_usd",
            "retry_provider",
            "retry_input_tokens",
            "retry_output_tokens",
            "retry_total_tokens",
            "cached_input_tokens",
            "pricing_version",
            "budget_reserved_usd",
        } <= _columns(connection, "requests")
        assert {"scope", "feature"} <= _columns(connection, "budget_holds")
        assert {"hedge_enabled", "hedge_delay_ms"} <= _columns(connection, "request_classes")
        assert "is_hedge" in _columns(connection, "routing_events")
        assert {"feature_budgets", "provider_attempts"} <= _tables(connection)
        request = connection.execute(
            "SELECT feature, request_class, hedge_provider, hedge_cost_usd FROM requests"
            " WHERE id = 'request-v110'"
        ).fetchone()
        assert request == ("checkout", "interactive", None, 0.0)
        request_class = connection.execute(
            "SELECT enabled, max_attempts, hedge_enabled, hedge_delay_ms"
            " FROM request_classes WHERE name = 'interactive'"
        ).fetchone()
        assert request_class == (1, 2, 0, 250)

    command.downgrade(config, V110_REVISION)
    with sqlite3.connect(database) as connection:
        assert "hedge_provider" not in _columns(connection, "requests")
        assert "retry_cost_usd" not in _columns(connection, "requests")
        assert "scope" not in _columns(connection, "budget_holds")
        assert "hedge_enabled" not in _columns(connection, "request_classes")
        assert "is_hedge" not in _columns(connection, "routing_events")
        assert "feature_budgets" not in _tables(connection)
        assert "provider_attempts" not in _tables(connection)
        assert connection.execute(
            "SELECT feature, request_class FROM requests WHERE id = 'request-v110'"
        ).fetchone() == ("checkout", "interactive")

    command.upgrade(config, "head")
    with sqlite3.connect(database) as connection:
        assert "hedge_provider" in _columns(connection, "requests")
        assert connection.execute(
            "SELECT feature, request_class FROM requests WHERE id = 'request-v110'"
        ).fetchone() == ("checkout", "interactive")
