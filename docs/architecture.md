# Architecture

This document describes the runtime architecture, the failure model, and the data boundaries of the Self-Healing LLM Gateway. The goal is not to hide provider failure, but to make it bounded, observable, and recoverable.

## System context

```mermaid
flowchart TB
    subgraph Clients
        APP[Application]
        OPS[Operator browser]
    end

    subgraph Edge
        NGINX[nginx: SPA + reverse proxy]
    end

    subgraph Gateway
        API[FastAPI API]
        AUTH[Key auth + rate limit]
        ROUTER[Routing engine]
        CACHE[Exact-match cache]
        BREAKER[Breaker client]
        QUEUE[Deferred queue worker]
        METRICS[Prometheus collector]
    end

    subgraph Providers
        MOCK[Mock adapter]
        LITELLM[LiteLLM adapter]
        UP[Upstream APIs]
    end

    subgraph State
        PG[(PostgreSQL)]
        REDIS[(Redis)]
    end

    subgraph Observability
        PROM[Prometheus]
        GRAF[Grafana]
    end

    APP -->|HTTPS| NGINX
    OPS -->|HTTPS| NGINX
    NGINX --> API
    API --> AUTH --> ROUTER
    ROUTER --> CACHE
    ROUTER --> BREAKER
    ROUTER --> MOCK
    ROUTER --> LITELLM --> UP
    ROUTER --> PG
    ROUTER --> REDIS
    API --> QUEUE --> ROUTER
    API --> METRICS --> PROM --> GRAF
```

## Responsibilities

| Layer | Owns | Does not own |
| --- | --- | --- |
| nginx | TLS boundary in production, static SPA, request proxying, streaming-friendly buffering | Routing or retries |
| FastAPI API | Authentication, validation, rate limits, response contract, streaming, queue admission | Provider-specific protocol details |
| Routing engine | Candidate order, breaker permit, attempts, failover, persistence, usage/cost | Provider credentials |
| Breaker | Rolling failure accounting, open/half-open transitions, cooldown escalation | Request retry policy |
| Redis | Shared ephemeral coordination: breaker state, rate windows, cache, idempotency, health, chaos, queue wake-up | System of record |
| PostgreSQL | Tenants, keys, providers, requests, routing events, queue jobs, breakers transitions, audit log, seed rows | Hot-path synchronization |
| Queue worker | Durable deferred delivery, leases, backoff, dead-letter transitions | Client-facing HTTP response |
| Provider adapter | Protocol translation and normalized usage/errors | Candidate selection |

## Request path

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant A as FastAPI
    participant R as Router
    participant B as Breaker
    participant P as Provider
    participant D as PostgreSQL
    participant X as Redis

    C->>A: POST /v1/chat/completions
    A->>X: rate limit check (Lua)
    A->>A: authenticate key, load tenant
    alt idempotency key present
        A->>X: reserve key + fingerprint
    end
    A->>R: complete(request)
    R->>R: select candidates by model, priority, weight
    R->>X: cache lookup (if eligible)
    alt cache hit
        R-->>A: cached outcome
    else cache miss
        R->>R: budget check
        loop bounded attempts
            R->>B: permit(provider)
            B->>X: atomic state read
            B-->>R: allowed / denied
            alt allowed
                R->>P: adapter.complete()
                alt success
                    P-->>R: content + usage
                    R->>B: record success
                    R->>X: record health sample
                else retryable failure
                    P-->>R: normalized error
                    R->>B: record failure
                    R->>R: backoff, next candidate
                end
            end
        end
        R->>D: request + routing events + usage/cost
    end
    R-->>A: outcome
    A-->>C: JSON or SSE + routing headers
```

## Failure model

### Retry classification

Errors are normalized into a small class set. Retryable classes are `timeout`, `rate_limit`, `server_error`, `unavailable`, and `connection`. `bad_request`, `context_length`, and `content_policy` are terminal: retrying them on another provider does not fix the input and can duplicate cost. Authentication/configuration errors are surfaced without treating them as a transient outage.

### Bounded retries

`max_attempts_per_request` bounds total provider calls, not just retries. Backoff uses `min(base * 2^(attempt-1), cap)` with full jitter. Candidate rotation starts after the last selected provider so repeated failures walk the ordered fleet instead of hammering one endpoint.

### Breaker

```mermaid
stateDiagram-v2
    [*] --> closed
    closed --> open: failures >= threshold within window
    open --> half_open: cooldown expires
    half_open --> closed: probes succeed
    half_open --> open: probe fails; cooldown *= multiplier (capped)
    open --> closed: operator reset
```

The breaker is keyed by provider name and stored in Redis. Failure timestamps live in a sorted set trimmed to the rolling window. State transitions and probe permits run as Lua scripts so replicas cannot both over-admit probes. On success in half-open, the breaker closes; on failure, it reopens with an escalated cooldown.

### Health telemetry

Each attempt records success/latency into a Redis EWMA and persists periodic provider health snapshots. The dashboard and admin API expose these signals for humans. Routing eligibility itself is governed by the breaker; health is advisory rather than a second, conflicting routing authority.

### Queue failure path

```mermaid
stateDiagram-v2
    [*] --> pending: 202 accepted + committed
    pending --> running: worker claim (SKIP LOCKED)
    running --> succeeded: router success
    running --> pending: retryable failure + backoff
    running --> dead: attempts exhausted or terminal failure
    dead --> pending: operator retry
    pending --> cancelled: operator cancel (model supports state)
```

Queue jobs are durable rows. Redis is a latency optimization: if the wake-up is lost, the worker's poll loop still finds due jobs. Claims use `FOR UPDATE SKIP LOCKED` and a stale-running recovery path so a crashed worker does not strand work.

## Data model

| Table | Purpose |
| --- | --- |
| `tenants` | Rate limit, cache toggle, daily/monthly budget, active flag |
| `api_keys` | Prefix + SHA-256 hash, tenant, revocation and last-use timestamps |
| `providers` | Deployment config: kind, model alias, priority, weight, prices, context, tools, enabled |
| `requests` | One row per gateway request: status, provider, latency, tokens, cost/provenance, cache, source, client fingerprint |
| `routing_events` | Ordered attempt trace including breaker skips and chaos flags |
| `breaker_transitions` | Durable audit of state changes and reasons |
| `queue_jobs` | Payload, state, attempts, next attempt, lease, response, last error |
| `fault_injections` | Chaos rules and their lifecycle |
| `audit_log` | Operator actions such as breaker reset and queue retry |
| `provider_health_snapshots` | Periodic health/EWMA history |

PostgreSQL is the system of record. Redis is treated as rebuildable coordination state; losing it can reset rate windows, caches, and breaker windows, but cannot lose a committed request or queue job.

## Consistency and concurrency

- **Idempotency:** Redis reservations prevent concurrent duplicate work; the final response is stored after success. PostgreSQL queue enqueue also checks a tenant-scoped idempotency key.
- **Rate limiting:** a single Lua script increments and expires the window, returning a retry-after value when denied.
- **Breaker:** state and probe permits are updated atomically in Redis; PostgreSQL records transitions for history.
- **Queue:** row locks plus `SKIP LOCKED` allow multiple workers; a lease timestamp prevents duplicate delivery of a running job.
- **Cache:** tenant ID is part of the key, and cached entries are re-checked against the tenant before use.

## Streaming

Streaming is handled by `StreamingSession`. The router chooses and attempts a provider before committing the response; once the SSE body starts, bytes are relayed to the client. If the upstream fails before the first delta, normal failover can still occur. After bytes have been sent, the stream terminates with a structured error rather than silently replaying a partial answer.

## Observability

The application exports a dedicated Prometheus registry at `/metrics`. Grafana is provisioned with a dashboard for traffic, errors, latency percentiles, breaker state, failover/retry rates, cache results, queue depth, tokens, and estimated cost. Logs are JSON with request IDs and secret redaction. OpenTelemetry and Langfuse exporters are optional and disabled by default.

## Deployment topology

The Compose topology is a single-host reference deployment:

```text
postgres 16 ──┐
redis 7 ──────┼── backend (Uvicorn) ── frontend (nginx + SPA)
              │        │
              │        └── /metrics ── prometheus ── grafana
              └── internal network only
```

For production, put the frontend behind a TLS-terminating proxy, use managed PostgreSQL/Redis with backups and authentication, run multiple backend replicas, pin images by digest, and restrict admin/chaos access at the network layer. The application already uses stateless request handling; shared state is in PostgreSQL and Redis.

## Deliberate trade-offs

- **Exact-match cache** over semantic cache: predictable correctness and tenant isolation, at the cost of lower hit rates.
- **Priority + weight** over learned routing: explainable, reproducible behavior; no training data or opaque scoring.
- **Breaker-gated routing** over EWMA-only selection: one clear eligibility authority, with health retained for operators.
- **PostgreSQL queue** over Redis-only queue: durable accepted work and dead-letter inspection; Redis remains the wake-up path.
- **Bounded attempts** over unlimited retries: predictable tail latency and cost during an outage.
