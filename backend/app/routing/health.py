"""Provider health derived from bounded rolling Redis observations plus breaker state."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.routing.breaker import OPEN, BreakerSnapshot

HEALTHY = "healthy"
DEGRADED = "degraded"
UNHEALTHY = "unhealthy"
RECOVERING = "recovering"


@dataclass(frozen=True, slots=True)
class ProviderHealth:
    provider: str
    status: str
    success_rate: float
    error_rate: float
    ewma_latency_ms: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    sample_count: int
    sufficient_samples: bool
    consecutive_failures: int
    timeouts: int
    rate_limits: int
    error_classes: dict[str, int]
    last_success_at: str | None
    last_failure_at: str | None
    last_error_class: str | None
    breaker: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "status": self.status,
            "success_rate": self.success_rate,
            "error_rate": self.error_rate,
            "ewma_latency_ms": self.ewma_latency_ms,
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "p99_ms": self.p99_ms,
            "sample_count": self.sample_count,
            "sufficient_samples": self.sufficient_samples,
            "consecutive_failures": self.consecutive_failures,
            "timeouts": self.timeouts,
            "rate_limits": self.rate_limits,
            "error_classes": self.error_classes,
            "last_success_at": self.last_success_at,
            "last_failure_at": self.last_failure_at,
            "last_error_class": self.last_error_class,
            "breaker": self.breaker,
        }


def evaluate(provider: str, health: dict[str, Any], breaker: BreakerSnapshot) -> ProviderHealth:
    successes = int(health.get("successes", 0) or 0)
    failures = int(health.get("failures", 0) or 0)
    attempts = successes + failures
    sample_count = int(health.get("sample_count", attempts) or 0)
    success_rate = float(health.get("success_rate", (successes / attempts) if attempts else 1.0))
    error_rate = float(health.get("error_rate", (failures / attempts) if attempts else 0.0))
    sufficient = bool(health.get("sufficient_samples", sample_count >= 3))
    consecutive = int(health.get("consecutive_failures", 0) or 0)
    if breaker.state == OPEN:
        status = UNHEALTHY
    elif breaker.state == "half_open":
        status = RECOVERING
    elif (sample_count >= 3 and error_rate >= 0.2) or consecutive >= 2:
        status = DEGRADED
    else:
        status = HEALTHY
    error_classes = health.get("error_classes") or {}
    return ProviderHealth(
        provider=provider,
        status=status,
        success_rate=round(success_rate, 4),
        error_rate=round(error_rate, 4),
        ewma_latency_ms=float(health.get("ewma_latency_ms", 0.0) or 0.0),
        p50_ms=float(health.get("p50_ms", 0.0) or 0.0),
        p95_ms=float(health.get("p95_ms", 0.0) or 0.0),
        p99_ms=float(health.get("p99_ms", 0.0) or 0.0),
        sample_count=sample_count,
        sufficient_samples=sufficient,
        consecutive_failures=consecutive,
        timeouts=int(health.get("timeouts", 0) or 0),
        rate_limits=int(health.get("rate_limits", 0) or 0),
        error_classes={str(key): int(value) for key, value in error_classes.items()},
        last_success_at=health.get("last_success_at"),
        last_failure_at=health.get("last_failure_at"),
        last_error_class=health.get("last_error_class"),
        breaker=breaker.to_dict(),
    )
