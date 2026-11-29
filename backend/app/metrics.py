"""Prometheus metrics. A dedicated registry keeps test runs free of duplicate collectors."""

from __future__ import annotations

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

REGISTRY = CollectorRegistry()

REQUESTS_TOTAL = Counter(
    "shg_requests_total",
    "Completed client requests by outcome.",
    ["tenant", "provider", "model", "status", "streamed"],
    registry=REGISTRY,
)
REQUEST_DURATION = Histogram(
    "shg_request_duration_seconds",
    "End-to-end gateway latency.",
    ["provider", "model", "streamed"],
    buckets=(0.02, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30, 60),
    registry=REGISTRY,
)
UPSTREAM_ATTEMPTS = Counter(
    "shg_provider_attempts_total",
    "Upstream provider attempts.",
    ["provider", "outcome", "error_class"],
    registry=REGISTRY,
)
PROVIDER_ERRORS = Counter(
    "shg_provider_errors_total",
    "Upstream failures by normalized class.",
    ["provider", "error_class"],
    registry=REGISTRY,
)
FAILOVERS = Counter(
    "shg_failover_total",
    "Failovers between providers.",
    ["from_provider", "to_provider"],
    registry=REGISTRY,
)
RETRIES = Counter(
    "shg_retries_total",
    "Retry attempts, including retries on the same provider.",
    ["provider", "reason"],
    registry=REGISTRY,
)
BREAKER_STATE = Gauge(
    "shg_circuit_breaker_state",
    "Circuit breaker state (0 closed, 1 half-open, 2 open).",
    ["provider"],
    registry=REGISTRY,
)
BREAKER_TRANSITIONS = Counter(
    "shg_circuit_breaker_transitions_total",
    "Circuit breaker state transitions.",
    ["provider", "from_state", "to_state"],
    registry=REGISTRY,
)
PROVIDER_HEALTHY = Gauge(
    "shg_provider_healthy",
    "Whether a provider is currently eligible for traffic (1) or excluded (0).",
    ["provider"],
    registry=REGISTRY,
)
PROVIDER_LATENCY = Histogram(
    "shg_provider_latency_seconds",
    "Upstream attempt latency.",
    ["provider", "outcome"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60),
    registry=REGISTRY,
)
CACHE_EVENTS = Counter(
    "shg_cache_events_total",
    "Cache lookups, stores and bypasses.",
    ["result"],
    registry=REGISTRY,
)
QUEUE_DEPTH = Gauge(
    "shg_queue_depth",
    "Deferred jobs by state.",
    ["state"],
    registry=REGISTRY,
)
QUEUE_ENQUEUED = Counter(
    "shg_queue_enqueued_total",
    "Deferred jobs accepted into the queue.",
    registry=REGISTRY,
)
QUEUE_RETRIES = Counter(
    "shg_queue_retries_total",
    "Deferred jobs rescheduled after a failure or expired lease.",
    registry=REGISTRY,
)
QUEUE_REDIS_DUE = Gauge(
    "shg_queue_redis_due",
    "Pending jobs currently indexed in the Redis due set.",
    registry=REGISTRY,
)
TOKENS_TOTAL = Counter(
    "shg_tokens_total",
    "Tokens processed by direction.",
    ["provider", "model", "direction"],
    registry=REGISTRY,
)
ESTIMATED_COST = Counter(
    "shg_estimated_cost_usd",
    "Estimated cost in USD. Not a billing statement.",
    ["provider", "model", "tenant"],
    registry=REGISTRY,
)
CACHE_SAVINGS = Counter(
    "shg_cache_savings_usd_estimated",
    "Estimated cost avoided by cache hits.",
    registry=REGISTRY,
)
INFLIGHT = Gauge(
    "shg_inflight_requests",
    "Requests currently being routed.",
    registry=REGISTRY,
)
RATE_LIMITED = Counter(
    "shg_rate_limited_total",
    "Requests rejected by the per-tenant rate limiter.",
    ["tenant"],
    registry=REGISTRY,
)
BUDGET_REJECTED = Counter(
    "shg_budget_rejected_total",
    "Requests rejected because a spending limit was reached.",
    ["tenant", "scope"],
    registry=REGISTRY,
)

STATE_TO_VALUE = {"closed": 0, "half_open": 1, "open": 2}


def observe_breaker_state(provider: str, state: str) -> None:
    BREAKER_STATE.labels(provider=provider).set(STATE_TO_VALUE.get(state, 0))
    PROVIDER_HEALTHY.labels(provider=provider).set(0 if state == "open" else 1)


def render_metrics() -> tuple[bytes, str]:
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
