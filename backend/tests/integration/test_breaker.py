from __future__ import annotations

import asyncio

from app.config import get_settings
from app.routing.breaker import CLOSED, HALF_OPEN, OPEN, CircuitBreaker


async def test_breaker_trips_half_opens_and_recovers(client, monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "breaker_failure_threshold", 2)
    monkeypatch.setattr(settings, "breaker_cooldown_seconds", 0.05)
    monkeypatch.setattr(settings, "breaker_max_cooldown_seconds", 0.2)
    monkeypatch.setattr(settings, "breaker_half_open_probes", 2)
    breaker = CircuitBreaker()
    provider = "unit-breaker"
    assert (await breaker.permit(provider)).allowed is True
    await breaker.record_failure(provider, error_class="timeout")
    await breaker.record_failure(provider, error_class="timeout")
    assert (await breaker.snapshot(provider)).state == OPEN
    assert (await breaker.permit(provider)).allowed is False
    await asyncio.sleep(0.08)
    probe = await breaker.permit(provider)
    assert probe.allowed is True
    assert probe.state == HALF_OPEN
    assert (await breaker.permit(provider)).allowed is True
    assert (await breaker.permit(provider)).allowed is False
    await breaker.record_success(provider)
    await breaker.record_success(provider)
    assert (await breaker.snapshot(provider)).state == CLOSED


async def test_half_open_failure_reopens_with_longer_cooldown(client, monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "breaker_failure_threshold", 1)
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
