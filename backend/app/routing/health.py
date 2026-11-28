"""Provider health derived from live Redis counters plus circuit breaker state."""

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
    ewma_latency_ms: float
    consecutive_failures: int
    timeouts: int
    rate_limits: int
    last_success_at: str | None
    last_failure_at: str | None
    last_error_class: str | None
    breaker: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "status": self.status,
            "success_rate": self.success_rate,
            "ewma_latency_ms": self.ewma_latency_ms,
            "consecutive_failures": self.consecutive_failures,
            "timeouts": self.timeouts,
            "rate_limits": self.rate_limits,
            "last_success_at": self.last_success_at,
            "last_failure_at": self.last_failure_at,
            "last_error_class": self.last_error_class,
            "breaker": self.breaker,
        }


def evaluate(provider: str, health: dict[str, Any], breaker: BreakerSnapshot) -> ProviderHealth:
    successes = int(health.get("successes", 0) or 0)
    failures = int(health.get("failures", 0) or 0)
    attempts = successes + failures
    success_rate = (successes / attempts) if attempts else 1.0
    consecutive = int(health.get("consecutive_failures", 0) or 0)
    if breaker.state == OPEN:
        status = UNHEALTHY
    elif breaker.state == "half_open":
        status = RECOVERING
    elif (attempts >= 3 and success_rate < 0.8) or consecutive >= 2:
        status = DEGRADED
    else:
        status = HEALTHY
    return ProviderHealth(
        provider=provider,
        status=status,
        success_rate=round(success_rate, 4),
        ewma_latency_ms=float(health.get("ewma_latency_ms", 0.0) or 0.0),
        consecutive_failures=consecutive,
        timeouts=int(health.get("timeouts", 0) or 0),
        rate_limits=int(health.get("rate_limits", 0) or 0),
        last_success_at=health.get("last_success_at"),
        last_failure_at=health.get("last_failure_at"),
        last_error_class=health.get("last_error_class"),
        breaker=breaker.to_dict(),
    )
