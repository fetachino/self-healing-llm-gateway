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
GATEWAY_PHASE_DURATION = Histogram(
    "shg_gateway_phase_seconds",
    "Server-side request phase latency, one observation per completed phase.",
    ["phase"],
    buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 30),
    registry=REGISTRY,
)
GATEWAY_PHASE_CPU_DURATION = Histogram(
    "shg_gateway_phase_cpu_seconds",
    "Current-thread CPU time consumed by each server-side request phase.",
    ["phase"],
    buckets=(0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2),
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
BREAKER_LATENCY_GUARDED = Counter(
    "shg_circuit_breaker_latency_guarded_total",
    "Slow-but-successful observations that did not open a breaker.",
    ["provider"],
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
HTTP_ACTIVE = Gauge(
    "shg_http_requests_active",
    "HTTP requests currently inside the application middleware.",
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
DB_POOL_CHECKOUT_SECONDS = Histogram(
    "shg_db_pool_checkout_seconds",
    "Time to acquire a database connection, including pool wait and physical connect.",
    buckets=(0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30),
    registry=REGISTRY,
)
DB_POOL_WAIT_SECONDS = Histogram(
    "shg_db_pool_wait_seconds",
    "Pure time waiting for a free pool slot, excluding physical connection creation.",
    buckets=(
        0.0001,
        0.00025,
        0.0005,
        0.001,
        0.0025,
        0.005,
        0.01,
        0.025,
        0.05,
        0.1,
        0.25,
        0.5,
        1,
        2,
        5,
        10,
        30,
    ),
    registry=REGISTRY,
)
DB_POOL_CONNECTION_CREATE_SECONDS = Histogram(
    "shg_db_pool_connection_create_seconds",
    "Time to create a physical database connection inside the pool.",
    buckets=(0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30),
    registry=REGISTRY,
)
DB_POOL_CHECKOUT_TIMEOUTS = Counter(
    "shg_db_pool_checkout_timeouts_total",
    "Database pool acquisitions that exceeded the configured checkout timeout.",
    registry=REGISTRY,
)

DB_POOL_CONNECTIONS_CREATED = Counter(
    "shg_db_pool_connections_created_total",
    "Physical database connections created by the pool.",
    registry=REGISTRY,
)
DB_POOL_INVALIDATED = Counter(
    "shg_db_pool_connections_invalidated_total",
    "Pooled database connections invalidated after failure or pre-ping.",
    registry=REGISTRY,
)

STATE_TO_VALUE = {"closed": 0, "half_open": 1, "open": 2}


def observe_breaker_state(provider: str, state: str) -> None:
    BREAKER_STATE.labels(provider=provider).set(STATE_TO_VALUE.get(state, 0))
    PROVIDER_HEALTHY.labels(provider=provider).set(0 if state == "open" else 1)


def render_metrics() -> tuple[bytes, str]:
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
