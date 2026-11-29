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
        ROUTER[Routing engine + class policy]
        CACHE[Exact-match cache]
        HEALTH[Rolling health]
        BREAKER[Threshold breaker]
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
    ROUTER --> HEALTH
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
| Routing engine | Class resolution, candidate order, breaker permit, attempts, failover, persistence, usage/cost attribution | Provider credentials |
| Rolling health | Bounded success/error/latency samples and exact p50/p95/p99 per provider | Breaker eligibility |
| Breaker | Error-rate/p95 threshold evaluation, open/half-open transitions, cooldown escalation, probe accounting | Request retry policy |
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
    R->>R: resolve server-owned request class
    R->>R: select candidates by model, class order, priority, weight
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
                    R->>X: bounded health sample (latency, class)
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

### Hedging

For a class with `hedging.enabled`, the router starts the primary candidate and, if that call is still running after `hedge_delay_ms`, starts the next healthy candidate. The first successful completion wins; the other call is cancelled where the adapter supports cancellation. Streaming requests bypass hedging because replaying a partial stream would duplicate output. The loser still incurs provider cost, so the request stores separate `hedge_*` usage and cost fields and a `routing_events` row with `is_hedge = true`; the public response reports billable cost/tokens as the sum of both calls. If both calls fail, the normal bounded failure path returns one error. Hedging is opt-in per class and there is no per-request override.

### Breaker

```mermaid
stateDiagram-v2
    [*] --> closed
    closed --> open: error rate or p95 threshold crossed (minimum samples)
    open --> half_open: cooldown expires
    half_open --> closed: probes succeed
    half_open --> open: probe fails; cooldown *= multiplier (capped)
    open --> closed: operator reset
```

The breaker is keyed by provider name and stored in Redis. Failure timestamps live in a sorted set trimmed to the rolling window, while rolling success and latency samples live in a bounded health list. A provider opens when either the configured error-rate threshold or p95 latency threshold is crossed after the minimum observation count; the legacy absolute failure count still works when both thresholds are disabled. State transitions and probe permits run as Lua scripts so replicas cannot both over-admit probes. After the configured number of probe successes (default 2), the breaker closes and clears the pre-recovery health window; any probe failure reopens it with an escalated cooldown. Per-provider rows can override thresholds, window, minimum observations, and cooldown.

### Health telemetry

Each attempt appends a success/failure and latency sample to a bounded Redis list per provider. Writes use one Lua script (`LPUSH`/`LTRIM`/`PEXPIRE`), so concurrent workers cannot grow memory without bound. Readers ignore expired samples and compute exact p50/p95/p99, success/error rates, normalized error classes, and timestamps; rates stay explicitly insufficient below the minimum sample count. A second worker sees the same window. The dashboard and admin API expose these signals for humans. Routing eligibility itself is governed by the breaker; health is advisory rather than a second, conflicting routing authority.

### Queue failure path

```mermaid
stateDiagram-v2
    [*] --> pending: 202 accepted + committed
    pending --> running: Redis due-ID claim or SKIP LOCKED fallback
    running --> succeeded: router success
    running --> pending: retryable failure + backoff
    running --> dead: attempts exhausted or terminal failure
    dead --> pending: operator retry
    pending --> cancelled: operator cancel (model supports state)
```

Queue jobs are durable PostgreSQL rows. Enqueue commits the row and adds its ID to a Redis sorted set scored by due time. Workers atomically pop due IDs, then issue a conditional PostgreSQL claim; the conditional update is the final authority, so a stale index entry cannot steal a running job. The index is rebuilt from PostgreSQL at startup, reconciled every `SHG_QUEUE_REDIS_RECONCILE_SECONDS`, and bypassed by a `FOR UPDATE SKIP LOCKED` scan when Redis is unavailable. A process that dies after popping IDs but before claiming loses only index hints until the next reconciliation. The SQLite fallback uses a compare-and-swap claim.

Each claim carries an owner, a random lease token, and an expiry. A heartbeat renews the lease at one third of the lease interval, and every completion/retry update is fenced by `(state=running, lease_token=token)`; a stale worker can no longer overwrite a newer owner's result. Fenced failures update the row to retry/dead only when the token still owns it, and only then add or remove the Redis index member.

Delivery is **at-least-once**, not exactly-once. If a worker is paused long enough for its lease to expire, recovery may hand the job to another worker while the first is still inside a provider call. Fencing prevents duplicate database transitions, but it cannot undo an upstream call that has already happened. Closing that hole requires provider-side idempotency keys, which are not available for every adapter. This limitation is explicit rather than hidden behind the lease.

## Data model

| Table | Purpose |
| --- | --- |
| `tenants` | Rate limit, cache toggle, daily/monthly budget, active flag |
| `api_keys` | Prefix + SHA-256 hash, tenant, revocation and last-use timestamps |
| `providers` | Deployment config: kind, model alias, priority, weight, prices, context, tools, enabled, health window and per-provider breaker policy |
| `requests` | One row per gateway request: status, provider, latency, tokens, cost/provenance, feature/class attribution, routing reason, cache, source, client fingerprint |
| `request_classes` | Server-owned class preferences, per-class attempt budget, hedge enabled/delay, enabled flag, audit timestamp |
| `routing_events` | Ordered attempt trace including breaker skips, chaos flags and hedge calls |
| `breaker_transitions` | Durable audit of state changes and reasons |
| `queue_jobs` | Payload, state, attempts, next attempt, owner/token/lease expiry, response, last error |
| `budget_holds` | Durable per-tenant admission reservations with period, amount, and expiry |
| `fault_injections` | Chaos rules and their lifecycle |
| `audit_log` | Operator actions such as breaker reset and queue retry |
| `provider_health_snapshots` | Periodic health/EWMA history |

PostgreSQL is the system of record. Redis is treated as rebuildable coordination state; losing it can reset rate windows, caches, and breaker windows, but cannot lose a committed request or queue job.

## Consistency and concurrency

- **Idempotency:** Redis reservations prevent concurrent duplicate work; the final response is stored after success. PostgreSQL queue enqueue also checks a tenant-scoped idempotency key.
- **Rate limiting:** a single Lua script increments and expires the window, returning a retry-after value when denied.
- **Breaker and health:** breaker state, probe permits, failure timestamps, and bounded rolling health samples are updated atomically in Redis; PostgreSQL records breaker transitions and request attribution for history.
- **Attribution:** feature and class are validated and persisted per request; retries and failovers preserve both dimensions, and cache hits retain the current request attribution while recording avoided cost.
- **Queue:** The Redis due index serializes due-ID delivery; PostgreSQL conditional claims plus row locks make the database state authoritative across workers. SQLite claims use a conditional update. Expired leases are recoverable, live leases are renewed, and terminal updates are token-fenced. Delivery is at-least-once, not exactly-once.
- **Cache:** tenant ID is part of the key, so a hit is only readable by the tenant that stored it.
- **Budgets:** admission takes a per-tenant PostgreSQL advisory lock, sums committed request cost plus unexpired `budget_holds`, and commits the hold before the provider call. The request record and hold release commit in one transaction. Redis is not in this path, so flushing Redis cannot reset spend or limits. SQLite uses a process-local lock and is a development/test fallback only.
- **Budget limits are admission guards, not hard financial caps.** The reservation is a conservative token/price bound, but a provider may report more tokens or a higher cost than that bound, and a process crash after the provider call but before the ledger commit can lose that spend. Active requests renew their holds at one third of `budget_hold_seconds` (default 600); abandoned holds expire after that base lifetime. Renewal only updates unexpired rows, so a delayed heartbeat cannot resurrect a hold that admission has already reused.

## Streaming

Streaming is handled by `StreamingSession`. The router chooses and attempts a provider before committing the response; once the SSE body starts, bytes are relayed to the client. If the upstream fails before the first delta, normal failover can still occur. After bytes have been sent, the stream terminates with a structured error rather than silently replaying a partial answer.

## Observability

The application exports a dedicated Prometheus registry at `/metrics`. Grafana is provisioned with a 14-panel dashboard for traffic, errors, latency percentiles, breaker state, failover/retry rates, cache results, queue depth/retries, tokens, estimated cost, and PostgreSQL-backed cost per hour by tenant and by feature. All panels are checked through Grafana's datasource API, not just parsed from JSON. Feature and request-class attribution live in PostgreSQL-backed admin/usage queries; they are deliberately not Prometheus labels because they are tenant-defined and unbounded. The endpoint contains aggregate counters, bounded labels, and latency histograms, never prompts, API keys, or response bodies.

Set `SHG_METRICS_TOKEN` to require `Authorization: Bearer <token>` or `X-Metrics-Token: <token>` on `/metrics`; either valid credential is accepted. The Compose Prometheus entrypoint renders the token into a `credentials_file`, so enabling protection does not break scraping. When it is unset, the endpoint is unauthenticated by design for the single-host Compose reference: Prometheus scrapes it over the internal network, nginx does not proxy the path, and the backend, Prometheus, and Grafana host ports bind to loopback. In any other topology, set the token or enforce a network policy that allows only the monitoring scraper. This is a deployment decision, not an application default that silently assumes isolation.

Logs are JSON with request IDs and secret redaction. OpenTelemetry and Langfuse exporters are optional and disabled by default.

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
- **PostgreSQL ledger plus Redis index** over a Redis-only queue: durable accepted work, dead-letter inspection and a rebuildable index; the cost is a reconciliation path and at-least-once delivery rather than a single-system exactly-once claim.
- **Bounded attempts** over unlimited retries: predictable tail latency and cost during an outage.
- **Opt-in hedging** over hedging every request: lower tail latency only where the class asks for it, at the cost of duplicated provider spend and load during the overlap window.
