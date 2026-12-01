"""Threshold-, latency- and probe-aware breaker behavior on shared Redis state."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from app.redis_state import get_store
from app.routing.breaker import CLOSED, HALF_OPEN, OPEN, BreakerPolicy, CircuitBreaker, policy_for


def _policy(**overrides: float | int) -> BreakerPolicy:
    values: dict[str, float | int] = {
        "error_rate_threshold": 0.5,
        "latency_p95_threshold_ms": 0.0,
        "latency_min_error_rate": 0.05,
        "latency_hard_multiplier": 2.0,
        "min_observations": 10,
        "window_seconds": 60.0,
        "cooldown_seconds": 1.0,
        "max_cooldown_seconds": 5.0,
        "cooldown_multiplier": 2.0,
        "half_open_probes": 2,
        "failure_threshold": 100,
    }
    values.update(overrides)
    return BreakerPolicy(**values)  # type: ignore[arg-type]


def _health(*, samples: int, error_rate: float, p95: float = 20.0) -> dict[str, float | int]:
    return {
        "sample_count": samples,
        "error_rate": error_rate,
        "p95_ms": p95,
        "success_rate": 1.0 - error_rate,
        "sufficient_samples": samples >= 10,
    }


async def test_error_rate_threshold_waits_for_minimum_observations(client) -> None:
    breaker = CircuitBreaker()
    policy = _policy(min_observations=10)
    await breaker.record_failure(
        "threshold-min",
        error_class="server_error",
        policy=policy,
        health=_health(samples=9, error_rate=0.9),
    )
    assert (await breaker.snapshot("threshold-min", policy=policy)).state == CLOSED
    await breaker.record_failure(
        "threshold-min",
        error_class="server_error",
        policy=policy,
        health=_health(samples=10, error_rate=0.6),
    )
    snapshot = await breaker.snapshot("threshold-min", policy=policy)
    assert snapshot.state == OPEN
    assert snapshot.open_reason == "error_rate_threshold"
    assert snapshot.opened_error_rate == pytest.approx(0.6)
    assert snapshot.opened_samples == 10
    assert snapshot.required_probes == 2
    assert snapshot.error_rate_threshold == 0.5


async def test_latency_p95_threshold_opens_with_reason(client) -> None:
    breaker = CircuitBreaker()
    policy = _policy(error_rate_threshold=0.9, latency_p95_threshold_ms=500.0, min_observations=5)
    await breaker.record_failure(
        "latency-open",
        error_class="timeout",
        policy=policy,
        health=_health(samples=5, error_rate=0.2, p95=650.0),
    )
    snapshot = await breaker.snapshot("latency-open", policy=policy)
    assert snapshot.state == OPEN
    assert snapshot.open_reason == "latency_p95_threshold"
    assert snapshot.opened_p95_ms == pytest.approx(650.0)
    assert snapshot.latency_p95_threshold_ms == 500.0


async def test_slow_successful_provider_is_guarded_but_extreme_latency_opens(client) -> None:
    breaker = CircuitBreaker()
    policy = _policy(error_rate_threshold=0.9, latency_p95_threshold_ms=500.0, min_observations=5)
    await breaker.record_success(
        "latency-guard",
        policy=policy,
        health=_health(samples=5, error_rate=0.0, p95=650.0),
    )
    guarded = await breaker.snapshot("latency-guard", policy=policy)
    assert guarded.state == CLOSED
    assert guarded.open_reason is None
    await breaker.record_success(
        "latency-guard",
        policy=policy,
        health=_health(samples=6, error_rate=0.0, p95=1_050.0),
    )
    severe = await breaker.snapshot("latency-guard", policy=policy)
    assert severe.state == OPEN
    assert severe.open_reason == "latency_p95_threshold"


async def test_slow_provider_with_errors_still_opens(client) -> None:
    breaker = CircuitBreaker()
    policy = _policy(error_rate_threshold=0.9, latency_p95_threshold_ms=500.0, min_observations=5)
    await breaker.record_success(
        "latency-with-errors",
        policy=policy,
        health=_health(samples=5, error_rate=0.1, p95=650.0),
    )
    snapshot = await breaker.snapshot("latency-with-errors", policy=policy)
    assert snapshot.state == OPEN
    assert snapshot.open_reason == "latency_p95_threshold"


async def test_healthy_window_does_not_open(client) -> None:
    breaker = CircuitBreaker()
    policy = _policy()
    for _ in range(3):
        await breaker.record_failure(
            "healthy-window",
            error_class="server_error",
            policy=policy,
            health=_health(samples=20, error_rate=0.1),
        )
    assert (await breaker.snapshot("healthy-window", policy=policy)).state == CLOSED


async def test_second_worker_sees_open_state_and_thresholds(client) -> None:
    first = CircuitBreaker()
    second = CircuitBreaker()
    policy = _policy(min_observations=10)
    await first.record_failure(
        "shared",
        error_class="server_error",
        policy=policy,
        health=_health(samples=10, error_rate=0.8),
    )
    observed = await second.snapshot("shared", policy=policy)
    assert observed.state == OPEN
    assert observed.open_reason == "error_rate_threshold"
    assert (await second.permit("shared", policy=policy)).allowed is False


async def test_half_open_requires_both_successful_probes(client) -> None:
    breaker = CircuitBreaker()
    policy = _policy(half_open_probes=2)
    await breaker.record_failure(
        "probes",
        error_class="server_error",
        policy=policy,
        health=_health(samples=10, error_rate=0.9),
    )
    await get_store().client.hset("shg:cb:probes", "opened_at", int(time.time() * 1000) - 2_000)
    assert (await breaker.permit("probes", policy=policy)).state == HALF_OPEN
    assert (await breaker.permit("probes", policy=policy)).allowed is True
    await breaker.record_success("probes", policy=policy)
    halfway = await breaker.snapshot("probes", policy=policy)
    assert halfway.state == HALF_OPEN
    assert halfway.probe_successes == 1
    assert halfway.last_probe_result == "success"
    await breaker.record_success("probes", policy=policy)
    closed = await breaker.snapshot("probes", policy=policy)
    assert closed.state == CLOSED
    assert closed.open_reason is None
    assert closed.opened_error_rate is None
    assert closed.cooldown_ms == 0
    assert closed.probe_successes == 0


async def test_failed_half_open_probe_reopens_with_detail(client) -> None:
    breaker = CircuitBreaker()
    policy = _policy(half_open_probes=1)
    await breaker.record_failure(
        "probe-fail",
        error_class="server_error",
        policy=policy,
        health=_health(samples=10, error_rate=0.9),
    )
    await get_store().client.hset("shg:cb:probe-fail", "opened_at", int(time.time() * 1000) - 2_000)
    assert (await breaker.permit("probe-fail", policy=policy)).allowed is True
    await breaker.record_failure(
        "probe-fail", error_class="timeout", policy=policy, health=_health(samples=11, error_rate=0.9)
    )
    snapshot = await breaker.snapshot("probe-fail", policy=policy)
    assert snapshot.state == OPEN
    assert snapshot.open_reason == "recovery_probe_failed:timeout"
    assert snapshot.last_probe_result == "failure"


def test_per_provider_policy_overrides_global_defaults(monkeypatch) -> None:
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "breaker_error_rate_threshold", 0.5)
    deployment = SimpleNamespace(
        breaker_error_rate_threshold=0.8,
        breaker_p95_latency_ms=750.0,
        breaker_min_observations=25,
        health_window_seconds=120.0,
        breaker_cooldown_seconds=3.0,
    )
    policy = policy_for(deployment)
    assert policy.error_rate_threshold == 0.8
    assert policy.latency_p95_threshold_ms == 750.0
    assert policy.min_observations == 25
    assert policy.window_seconds == 120.0
    assert policy.cooldown_seconds == 3.0


async def test_concurrent_failures_produce_one_transition(client) -> None:
    breaker = CircuitBreaker()
    policy = _policy(min_observations=10)
    await asyncio.gather(
        *[
            breaker.record_failure(
                "concurrent-open",
                error_class="server_error",
                policy=policy,
                health=_health(samples=10, error_rate=0.8),
            )
            for _ in range(8)
        ]
    )
    snapshot = await breaker.snapshot("concurrent-open", policy=policy)
    assert snapshot.state == OPEN
    assert snapshot.escalations == 1
