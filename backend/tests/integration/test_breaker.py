from __future__ import annotations

import asyncio
import time

from app.config import get_settings
from app.redis_state import get_store
from app.routing.breaker import CLOSED, HALF_OPEN, OPEN, CircuitBreaker

ADMIN_HEADERS = {"X-Admin-Key": "test-admin-key"}


async def test_breaker_trips_half_opens_and_recovers(client, monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "breaker_failure_threshold", 2)
    monkeypatch.setattr(settings, "breaker_error_rate_threshold", 0.0)
    monkeypatch.setattr(settings, "breaker_p95_latency_ms", 0.0)
    monkeypatch.setattr(settings, "breaker_cooldown_seconds", 2.0)
    monkeypatch.setattr(settings, "breaker_max_cooldown_seconds", 10.0)
    monkeypatch.setattr(settings, "breaker_half_open_probes", 2)
    breaker = CircuitBreaker()
    provider = "unit-breaker"
    assert (await breaker.permit(provider)).allowed is True
    await breaker.record_failure(provider, error_class="timeout")
    await breaker.record_failure(provider, error_class="timeout")
    assert (await breaker.snapshot(provider)).state == OPEN
    assert (await breaker.permit(provider)).allowed is False
    await get_store().client.hset(f"shg:cb:{provider}", "opened_at", int(time.time() * 1000) - 3_000)
    probe = await breaker.permit(provider)
    assert probe.allowed is True
    assert probe.state == HALF_OPEN
    assert (await breaker.permit(provider)).allowed is True
    assert (await breaker.permit(provider)).allowed is False
    await breaker.record_success(provider)
    await breaker.record_success(provider)
    assert (await breaker.snapshot(provider)).state == CLOSED


async def test_operator_health_reset_clears_window_and_breaker(client, monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "breaker_failure_threshold", 1)
    monkeypatch.setattr(settings, "breaker_error_rate_threshold", 0.0)
    monkeypatch.setattr(settings, "breaker_p95_latency_ms", 0.0)
    breaker = CircuitBreaker()
    provider = "mock-primary"
    await get_store().record_health(provider, ok=False, latency_ms=900.0, error_class="timeout")
    await breaker.record_failure(provider, error_class="timeout")
    assert (await breaker.snapshot(provider)).state == OPEN

    response = await client.post(f"/api/admin/providers/{provider}/health/reset", headers=ADMIN_HEADERS)

    assert response.status_code == 200
    assert response.json()["health"] == "cleared"
    assert (await breaker.snapshot(provider)).state == CLOSED
    health = await get_store().health_snapshot(provider)
    assert health["sample_count"] == 0


async def test_rapid_failures_are_distinct_observations(client, monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "breaker_failure_threshold", 2)
    monkeypatch.setattr(settings, "breaker_error_rate_threshold", 0.0)
    monkeypatch.setattr(settings, "breaker_p95_latency_ms", 0.0)
    # A coarse clock must not collapse two observations into one sorted-set member.
    monkeypatch.setattr(time, "time_ns", lambda: 1_700_000_000_000_000_000)
    breaker = CircuitBreaker()
    provider = "unit-breaker-rapid"
    await breaker.record_failure(provider, error_class="timeout")
    await breaker.record_failure(provider, error_class="timeout")
    snapshot = await breaker.snapshot(provider)
    assert snapshot.failures_in_window == 2
    assert snapshot.state == OPEN


async def test_success_keeps_failures_inside_the_rolling_window(client, monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "breaker_failure_threshold", 3)
    monkeypatch.setattr(settings, "breaker_error_rate_threshold", 0.0)
    monkeypatch.setattr(settings, "breaker_p95_latency_ms", 0.0)
    breaker = CircuitBreaker()
    provider = "unit-breaker-window"
    await breaker.record_failure(provider, error_class="timeout")
    await breaker.record_failure(provider, error_class="timeout")
    await breaker.record_success(provider)
    snapshot = await breaker.snapshot(provider)
    assert snapshot.state == CLOSED
    assert snapshot.failures_in_window == 2
    assert snapshot.cooldown_ms == 0
    await breaker.record_failure(provider, error_class="timeout")
    assert (await breaker.snapshot(provider)).state == OPEN


async def test_stale_success_does_not_clear_evidence_while_open(client, monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "breaker_failure_threshold", 1)
    monkeypatch.setattr(settings, "breaker_error_rate_threshold", 0.0)
    monkeypatch.setattr(settings, "breaker_p95_latency_ms", 0.0)
    breaker = CircuitBreaker()
    provider = "unit-breaker-stale-success"
    await breaker.record_failure(provider, error_class="server_error")
    await breaker.record_success(provider)
    snapshot = await breaker.snapshot(provider)
    assert snapshot.state == OPEN
    assert snapshot.failures_in_window == 1


async def test_half_open_failure_reopens_with_longer_cooldown(client, monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "breaker_failure_threshold", 1)
    monkeypatch.setattr(settings, "breaker_error_rate_threshold", 0.0)
    monkeypatch.setattr(settings, "breaker_p95_latency_ms", 0.0)
    monkeypatch.setattr(settings, "breaker_cooldown_seconds", 0.05)
    monkeypatch.setattr(settings, "breaker_max_cooldown_seconds", 5.0)
    breaker = CircuitBreaker()
    provider = "unit-breaker-escalation"
    await breaker.record_failure(provider, error_class="server_error")
    first = await breaker.snapshot(provider)
    assert first.state == OPEN
    await asyncio.sleep(0.08)
    assert (await breaker.permit(provider)).state == HALF_OPEN
    await breaker.record_failure(provider, error_class="server_error")
    second = await breaker.snapshot(provider)
    assert second.state == OPEN
    assert second.escalations >= 1
    assert second.cooldown_ms > first.cooldown_ms
    await breaker.reset(provider)
    assert (await breaker.snapshot(provider)).state == CLOSED
