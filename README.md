# Self-Healing LLM Gateway

**Every request finds a way.**

A production-oriented, OpenAI-compatible gateway that routes across multiple LLM providers, contains failures with circuit breakers, fails over in priority order, and makes routing, cost, and reliability visible to operators.

[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776ab.svg)](https://www.python.org/)
[![React 18](https://img.shields.io/badge/react-18-61dafb.svg)](https://react.dev/)

![Gateway overview](docs/screenshots/02-overview.png)

> The screenshots and video in this repository were captured from the running application. The demo fleet uses deterministic mock providers; responses are test data, not output from a commercial model. No provider API keys are required to run the demo.

## 1. Overview

Self-Healing LLM Gateway sits between applications and model providers. Clients keep using the OpenAI Chat Completions shape while the gateway decides which provider serves each request, retries transient failures, opens a circuit breaker for unhealthy providers, routes around outages, and records what happened.

It is built as a real service rather than a routing demo: PostgreSQL stores tenants, requests, routing traces, queue jobs, and audit records; Redis holds distributed breaker state, rate-limit windows, idempotency reservations, health samples, and the exact-match cache; Prometheus and Grafana expose the operational picture; and a React dashboard gives operators a working control surface.

**What is verified in this repository**

- 41 backend tests pass (`pytest -q`, 16.70 s on the verification machine).
- Ruff lint and formatting pass; MyPy reports no issues in 32 source files.
- The React dashboard builds for production (465 modules; 658.70 kB JS, 187.00 kB gzip).
- The Docker Compose stack builds and starts with PostgreSQL, Redis, backend, frontend, Prometheus, and Grafana; the frontend proxy, API, metrics target, and provisioned Grafana dashboard were exercised end to end.
- The benchmark numbers in section 19 come from the committed harness and raw result files, not estimates.

## 2. The problem

LLM providers fail in ordinary, repetitive ways: timeouts, 429s, 5xx responses, connection resets, and short outages. A naive integration retries inside every service, which multiplies load during an incident. It also has no shared view of provider health, no consistent fallback order, and no answer to basic operator questions:

- Which provider is failing right now, and for which model?
- Did this request fail over, and how many attempts did it take?
- How much did this tenant spend today, and which requests drove it?
- Are cache hits real, or just a dashboard guess?
- What happens to accepted work when every provider is down?

This gateway centralizes those concerns. Failure handling becomes a property of the platform instead of every caller, and the evidence is stored per request.

## 3. Capabilities

| Area | Implementation |
| --- | --- |
| API compatibility | `POST /v1/chat/completions`, `GET /v1/models`, OpenAI-style response envelope and SSE streaming |
| Routing | Public model alias to ordered provider deployments; priority bands with weighted selection inside a band |
| Resilience | Bounded attempts, exponential backoff with full jitter, ordered failover, terminal-error short-circuiting |
| Circuit breaking | Redis-backed `closed` / `open` / `half_open` breaker, failure window, cooldown escalation, half-open probes, manual reset |
| Health | Per-provider success/latency EWMA snapshots, recent request outcomes, breaker state, and adapter readiness |
| Cost control | Token accounting, provider-reported or gateway-estimated USD cost, provenance, daily/monthly tenant budgets |
| Caching | Tenant-isolated exact-match cache for deterministic requests, with explicit eligibility rules and `X-Gateway-Cache` |
| Deferred work | Durable PostgreSQL queue, Redis wake-ups, retry/backoff, dead-letter state, tenant-scoped idempotent enqueue, global and per-tenant depth bounds |
| Observability | Prometheus metrics, provisioned Grafana dashboard, structured logs with request IDs, optional OpenTelemetry and Langfuse |
| Operations | React dashboard for traffic, requests, providers, breakers, queue, costs, errors, config, audit, and a live playground |
| Fault testing | Authenticated chaos control plane for timeout, rate-limit, server-error, unavailable, slow, and connection faults |
| Packaging | Multi-stage Dockerfiles, Compose stack, nginx SPA/proxy, health checks, Prometheus and Grafana provisioning |

## 4. Architecture

```mermaid
flowchart LR
    C[Client application] -->|OpenAI-compatible HTTPS| N[nginx / React SPA]
    N -->|/v1, /api| A[FastAPI gateway]
    A --> AU[Authentication and rate limit]
    AU --> RT[Router]
    RT --> BR[Circuit breaker]
    RT --> CA[Exact-match cache]
    RT --> P1[Provider: priority 10]
    RT --> P2[Provider: priority 20]
    RT --> P3[Provider: priority 30]
    RT --> DB[(PostgreSQL)]
    RT --> RD[(Redis)]
    A --> Q[Deferred queue worker]
    Q --> RT
    A --> M[/Prometheus metrics/]
    M --> PR[Prometheus]
    PR --> G[Grafana]
    A --> D[Operator dashboard]
```

| Component | Responsibility |
| --- | --- |
| `backend/app/api` | Public OpenAI-compatible endpoints, admin/analytics endpoints, chaos control plane |
| `backend/app/routing` | Candidate selection, retries/backoff, breaker client, streaming session, provider adapters |
| `backend/app/providers` | `mock` and LiteLLM-backed adapters with normalized usage and error classes |
| `backend/app/queue_service.py` | Durable deferred queue, claim/lease, backoff, dead-letter transitions |
| `backend/app/budget.py` | Durable PostgreSQL budget reservations and ledger-based spend checks |
| `backend/app/redis_state.py` | Lua-backed breaker, rate limit, idempotency, cache, health and chaos state |
| `frontend/` | React + TypeScript operator dashboard built into the backend image |
| `docker/` | Multi-stage images, nginx config, Prometheus scrape config, Grafana datasource and dashboard |

**Repository layout**

```text
backend/          FastAPI app, Alembic migrations, pytest suite
frontend/         React 18 + TypeScript + Vite + Recharts dashboard
docker/           Dockerfiles, nginx, Prometheus, Grafana provisioning
benchmarks/       Measured load harness and raw JSON results
scripts/          Demo traffic, screenshot/video capture, demo helpers
docs/             Architecture, API reference, screenshots, walkthrough video
docker-compose.yml
```

### Software and tech stack

**Backend:** Python 3.12, FastAPI, Pydantic 2, async SQLAlchemy 2 with asyncpg/aiosqlite, Alembic, Redis 7, PostgreSQL 16, LiteLLM, Prometheus client, optional OpenTelemetry and Langfuse.

**Frontend:** React 18, TypeScript, Vite, React Router, Recharts, nginx for the production SPA and API proxy.

**Infrastructure and tools:** Docker Compose, Prometheus, Grafana, GitHub Actions, pytest, Ruff, MyPy, and a small Python load harness for the benchmark results below.

## 5. Request lifecycle

1. **Authenticate and limit.** The bearer key is looked up by its public prefix, compared with a SHA-256 hash in constant time, and charged against the key's Redis rate-limit window. The tenant's cache and budget settings are loaded with it.
2. **Deduplicate.** When `Idempotency-Key` (or the request body's `idempotency_key`) is supplied, Redis reserves the key and fingerprints the request. A completed replay returns the stored envelope.
3. **Cache and budget.** Deterministic requests may be served from the tenant-scoped cache. Otherwise the gateway takes a per-tenant PostgreSQL advisory lock, sums committed spend plus active reservations, and commits a durable `budget_holds` reservation before calling a provider.
4. **Select a candidate.** Providers serving the requested public model are ordered by priority, with weighted randomization inside a priority band. The breaker must permit the provider before an attempt starts.
5. **Attempt and classify.** The adapter call is timed; failures are normalized into `timeout`, `rate_limit`, `server_error`, `unavailable`, `connection`, `auth`, `bad_request`, `context_length`, `content_policy`, and related classes. Only retryable classes continue.
6. **Retry or fail over.** A retryable failure may be retried on the same provider or move to the next candidate, up to four attempts. The next candidate is selected from the ordered list, with open breakers skipped.
7. **Persist and report.** The request row, routing events, breaker transitions, usage, cost, cache result, and metrics are written before the response is returned. The response carries routing headers and a `gateway` extension with the full path.

Terminal failures (`bad_request`, `context_length`, `content_policy`) stop immediately: replaying the same invalid prompt on another provider wastes time and money. Authentication/configuration failures are not treated as transient provider failures either.

## 6. Routing, retries, and failover

Routing is intentionally deterministic at the configuration level and flexible inside a priority band:

- A requested model must match an enabled provider's `public_model` (or explicit provider name).
- Candidates are sorted by `priority`, then chosen by configured `weight` within each equal-priority band.
- A provider whose breaker is `open` is skipped; `half_open` providers may receive only probe-permitted attempts.
- Every switch to a different provider increments the failover count and writes a routing event.

Retry policy defaults:

| Setting | Default |
| --- | --- |
| Maximum attempts per request | 4 |
| Base delay | 150 ms |
| Maximum delay | 3 s |
| Jitter | Full jitter, randomized over the computed delay |
| Retryable classes | timeout, rate limit, server error, unavailable, connection |
| Terminal classes | bad request, context length, content policy |

The attempt trace is stored per request and shown in the dashboard. Response headers (`X-Gateway-Attempts`, `X-Gateway-Failovers`, `X-Gateway-Provider`) and the JSON `gateway` object make the behavior auditable without opening the database.

## 7. Circuit breakers and recovery

```mermaid
stateDiagram-v2
    [*] --> closed
    closed --> open: failure threshold reached
    open --> half_open: cooldown elapsed
    half_open --> closed: probes succeed
    half_open --> open: probe fails; cooldown escalates
```

- Failure observations are kept in a Redis sorted set over a rolling window (default 60 s); the threshold is three failures.
- Opening a breaker sets a cooldown (default 10 s). Repeated failed probes reopen it with an exponentially increasing cooldown, capped at 300 s.
- In `half_open`, a limited number of probes (default 2) are allowed. The configured number of probe successes (default 2) closes the breaker; any probe failure reopens it.
- State transitions are atomic Lua operations, so multiple gateway replicas share the same breaker view.
- `POST /api/admin/breakers/{provider}/reset` is an explicit operator action and is audit-logged.

The breaker is per provider, not per model. A provider that is failing for one model is not trusted for another model until it demonstrates recovery.

## 8. Providers and models

The seed fleet is deliberately self-contained and deterministic:

| Provider | Public model | Upstream model | Priority | Simulated latency | Tools |
| --- | --- | --- | ---: | ---: | --- |
| `mock-primary` | `smart-chat` | `mock-primary-v1` | 10 | 90 ms | yes |
| `mock-secondary` | `smart-chat` | `mock-secondary-v1` | 20 | 140 ms | yes |
| `mock-tertiary` | `smart-chat` | `mock-tertiary-v1` | 30 | 210 ms | no |
| `mock-fast` | `fast-chat` | `mock-fast-v1` | 10 | 35 ms | no |
| `litellm-openai` | `smart-chat` | `openai/gpt-4o-mini` | 5 | — | yes |

`litellm-openai` is seeded **disabled**. To use a real provider, set `OPENAI_API_KEY` in `.env`, enable the provider row, and restart the backend:

```sql
UPDATE providers SET enabled = true WHERE name = 'litellm-openai';
```

Provider rows are configuration, not code: `priority`, `weight`, pricing per million tokens, context window, tool support, base latency, and the LiteLLM model identifier live in PostgreSQL. The registry reloads the enabled set every few seconds. Provider management is intentionally an operator/database action in this release; the dashboard is read-only for provider configuration.

The `mock` adapter is a real adapter in the routing path. It returns deterministic content, usage, and latency, and supports fault injection. This makes failover, breaker, cost, queue, and dashboard behavior reproducible without spending money or depending on an external service.

## 9. Quick start with Docker Compose

**Prerequisites:** Docker Engine with Compose v2. No local Python or Node installation is required.

```bash
git clone https://github.com/fetachino/self-healing-llm-gateway.git
cd self-healing-llm-gateway
cp .env.example .env
```

Edit `.env` and replace the placeholders. Generate strong values:

```bash
python -c "import secrets; print(secrets.token_hex(32))"                         # admin key
python -c "import secrets; print(secrets.token_hex(32))"                         # chaos key
python -c "import secrets; print('shg_live_' + secrets.token_hex(4) + '_' + secrets.token_urlsafe(32))"  # client key
```

Keep `SHG_BOOTSTRAP_API_KEY` in the `shg_live_<8 hex>_<secret>` format; it is created once on first boot. Then:

```bash
docker compose up --build -d
docker compose ps
curl -fsS http://localhost:8000/readyz
```

| Surface | Default URL |
| --- | --- |
| Dashboard | `http://localhost:3000/dashboard/` |
| API | `http://localhost:8000/v1` |
| API through nginx | `http://localhost:3000/v1` |
| Prometheus | `http://localhost:9090` |
| Grafana | `http://localhost:3001` (credentials from `.env`) |

Sign in to the dashboard with `SHG_ADMIN_API_KEY`. If port 3000 is occupied, set `SHG_FRONTEND_PORT` in `.env` (for example `3002`) and use that port instead. The backend port, database, and Redis are not published by Compose except for the backend's API port.

Set `SHG_BOOTSTRAP_API_KEY` in your shell to the value you put in `.env`, then make a first request:

```bash
curl -sS http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $SHG_BOOTSTRAP_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"smart-chat","messages":[{"role":"user","content":"Hello"}],"max_tokens":64}'
```

Stop the stack with `docker compose down`. Use `docker compose down -v` only when you intend to delete PostgreSQL, Redis, Prometheus, and Grafana data.

## 10. Local development

**Backend**

```bash
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
pip install -e ".[dev]"
alembic upgrade head
uvicorn app.main:app --reload --port 8000
```

PostgreSQL and Redis can be started with `docker compose up -d postgres redis`, or with any local installations. Set `SHG_DATABASE_URL` and `SHG_REDIS_URL` accordingly. For a quick SQLite run, set `SHG_DATABASE_URL=sqlite+aiosqlite:///./gateway.db`; SQLite creates its schema automatically and is intended for development and tests, not production.

**Dashboard**

```bash
cd frontend
npm ci
npm run dev
```

Vite serves `http://localhost:5173/dashboard/` and proxies `/api`, `/v1`, and `/internal` to `http://127.0.0.1:8000`. A production build writes into `backend/app/static`, which is served by FastAPI at `/dashboard/`:

```bash
npm run build
```

## 11. Configuration

All backend settings use the `SHG_` prefix and can be supplied as environment variables or in a local `.env`. Secrets are never committed.

| Variable | Default | Purpose |
| --- | --- | --- |
| `SHG_ENVIRONMENT` | `development` | `development`, `test`, or `production`; production enforces a non-default admin key and a chaos key when chaos is enabled |
| `SHG_DATABASE_URL` | local PostgreSQL | Async SQLAlchemy URL (`postgresql+asyncpg://...` or `sqlite+aiosqlite:///...`) |
| `SHG_REDIS_URL` | `redis://localhost:6379/0` | Shared breaker, cache, rate limit, idempotency, health and queue state |
| `SHG_ADMIN_API_KEY` | dev placeholder | Admin/operator key; must be unique in production |
| `SHG_CHAOS_ENABLED` | `false` | Enables the fault-injection control plane |
| `SHG_CHAOS_API_KEY` | unset | Separate chaos key; required when chaos is enabled in production |
| `SHG_BOOTSTRAP_API_KEY` | unset | One client key created on first boot |
| `SHG_BOOTSTRAP_TENANT_NAME` | `Development tenant` | Tenant that owns the bootstrap key |
| `SHG_SEED_DEMO_DATA` | `false` | Seeds mock providers and, when enabled, demo request history |
| `SHG_DEFAULT_RATE_LIMIT_RPM` | `120` | Default per-tenant rate limit applied when a tenant is created |
| `SHG_REQUEST_TIMEOUT_SECONDS` | `30` | Per-attempt upstream deadline |
| `SHG_MAX_ATTEMPTS_PER_REQUEST` | `4` | Total attempts across providers |
| `SHG_RETRY_BASE_DELAY_SECONDS` | `0.15` | Base exponential backoff |
| `SHG_RETRY_MAX_DELAY_SECONDS` | `3.0` | Backoff cap |
| `SHG_BREAKER_FAILURE_THRESHOLD` | `3` | Failures in the window required to open |
| `SHG_BREAKER_WINDOW_SECONDS` | `60` | Rolling failure window |
| `SHG_BREAKER_COOLDOWN_SECONDS` | `10` | Initial open cooldown |
| `SHG_BREAKER_MAX_COOLDOWN_SECONDS` | `300` | Escalated cooldown cap |
| `SHG_BREAKER_HALF_OPEN_PROBES` | `2` | Probe permits while half-open |
| `SHG_CACHE_ENABLED` | `true` | Gateway-wide cache switch |
| `SHG_CACHE_TTL_SECONDS` | `300` | Cache entry lifetime |
| `SHG_BUDGET_HOLD_SECONDS` | `600` | Base budget reservation lifetime; active requests renew, abandoned holds expire |
| `SHG_METRICS_TOKEN` | unset | Optional bearer token for `/metrics`; empty means unauthenticated |
| `SHG_QUEUE_MAX_DEPTH` | `1000` | Maximum pending + running deferred jobs |
| `SHG_QUEUE_MAX_ATTEMPTS` | `5` | Deferred delivery attempts before dead-letter |
| `SHG_QUEUE_WORKER_CONCURRENCY` | `2` | Concurrent queue workers per process |
| `SHG_QUEUE_LEASE_SECONDS` | `300` | Queue lease length; workers renew at one third of it |
| `SHG_CORS_ORIGINS` | local Vite/8080 origins | Comma-separated allowed browser origins |
| `SHG_LOG_JSON` | `true` | JSON structured logs; redaction is applied to secrets |
| `SHG_OTEL_ENABLED` | `false` | Enable OpenTelemetry export |
| `SHG_LANGFUSE_ENABLED` | `false` | Enable optional Langfuse export |

`POSTGRES_PASSWORD`, `GRAFANA_ADMIN_USER`, `GRAFANA_ADMIN_PASSWORD`, `SHG_FRONTEND_PORT`, `SHG_BACKEND_PORT`, `SHG_PROMETHEUS_PORT`, and `SHG_GRAFANA_PORT` are Compose-level settings in `.env.example`. The backend, Prometheus, and Grafana host ports bind to loopback by default.

## 12. OpenAI-compatible API

Authenticate with either header:

```http
Authorization: Bearer shg_live_<prefix>_<secret>
# or
X-API-Key: shg_live_<prefix>_<secret>
```

### Chat completion

```bash
curl -sS http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $SHG_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "smart-chat",
    "messages": [{"role": "user", "content": "Explain circuit breakers in one paragraph."}],
    "temperature": 0.2,
    "max_tokens": 120
  }'
```

```json
{
  "id": "chatcmpl-...",
  "object": "chat.completion",
  "created": 1795900000,
  "model": "smart-chat",
  "choices": [{"index": 0, "message": {"role": "assistant", "content": "..."}, "finish_reason": "stop"}],
  "usage": {"prompt_tokens": 14, "completion_tokens": 42, "total_tokens": 56},
  "gateway": {
    "request_id": "...",
    "provider": "mock-primary",
    "served_model": "mock-primary-v1",
    "attempts": 1,
    "failovers": 0,
    "latency_ms": 91.4,
    "cache_hit": false,
    "deferred": false,
    "routing_outcome": "success",
    "cost": {"usd": 0.0000287, "source": "gateway_estimate", "note": "Estimated cost, not a provider invoice." }
  }
}
```

Gateway response headers include `X-Request-Id`, `X-Gateway-Provider`, `X-Gateway-Model`, `X-Gateway-Attempts`, `X-Gateway-Failovers`, `X-Gateway-Cache`, `X-Gateway-Cost-USD`, `X-Gateway-Cost-Source`, and rate-limit headers.

### Models, request lookup, and errors

```bash
curl -sS http://localhost:8000/v1/models -H "Authorization: Bearer $SHG_API_KEY"
curl -sS http://localhost:8000/v1/requests/<request_id> -H "Authorization: Bearer $SHG_API_KEY"
```

Errors use a stable envelope:

```json
{
  "error": {
    "message": "No enabled provider serves model 'missing-model'",
    "type": "model_not_found",
    "code": "model_not_found",
    "class": "bad_request",
    "retryable": false,
    "request_id": "...",
    "details": {"requested_model": "missing-model", "available_models": ["fast-chat", "smart-chat"]}
  }
}
```

Admin endpoints under `/api/admin` require `X-Admin-Key`. They are documented in [docs/api.md](docs/api.md); interactive OpenAPI documentation is available at `/docs`, and the schema at `/openapi.json`.

## 13. Streaming, idempotency, and deferred work

**Streaming.** Set `"stream": true` to receive OpenAI-style `chat.completion.chunk` events ending in `data: [DONE]`. The final chunk carries usage and gateway routing metadata. Streaming bypasses the response cache and cannot be combined with `deferred` or `idempotency_key`.

**Idempotency.** Send `Idempotency-Key: <value>` (or `idempotency_key` in the body). A completed replay returns the stored response with `Idempotency-Replayed: true`. Reusing a key with a different payload returns `422 idempotency_key_reused`; an in-flight duplicate returns `409 idempotency_in_progress`. Keys are tenant-scoped and stored in Redis.

**Deferred work.** Set `"deferred": true` to accept durable work instead of holding the HTTP connection:

```bash
curl -sS http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $SHG_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"smart-chat","messages":[{"role":"user","content":"Summarize this later"}],"deferred":true}'
```

The gateway returns `202` with a job `id`, `status`, `poll_url`, `attempts`, and `max_attempts`. Poll `GET /v1/deferred/{id}`. Pending/running/dead responses include an `X-Deferred-Status` header; a succeeded job returns the stored completion envelope plus `X-Deferred-Status: succeeded`.

Queue guarantees:

- Jobs are committed to PostgreSQL before `202` is returned; Redis only wakes the worker.
- PostgreSQL `FOR UPDATE SKIP LOCKED` claims work safely across replicas; the SQLite fallback uses a compare-and-swap claim.
- A claim carries a renewable lease and a random token. Completion and retry updates are fenced by that token, so a stale worker cannot overwrite a newer owner's result. Live leases are renewed; only expired leases are recovered.
- Delivery is at-least-once. If a worker is paused past its lease and recovery starts the same job elsewhere, the provider call can happen twice; fencing protects database state, not the upstream side effect. See `docs/architecture.md` for the exact guarantee.
- Retryable failures use jittered exponential backoff; exhausted jobs become `dead` and can be retried by an operator. A job that exhausts its attempts while a worker is lost is dead-lettered on recovery rather than retried again.
- Enqueue is idempotent by explicit key or derived request fingerprint. Keys are scoped to a tenant, and reusing a key with a different payload returns `422 idempotency_key_reused`.
- The depth check and insert are serialized with a PostgreSQL transaction advisory lock (process-local lock on SQLite), so concurrent enqueues cannot both pass the last slot. Queue depth is bounded globally and per tenant; a full queue returns `429 queue_full`.
- Deferred requests cannot stream or call tools.

## 14. Caching

The cache is exact-match and tenant-isolated. It is deliberately conservative: a cache hit is only possible when the result should be reproducible.

**Eligible when all are true:**

- Gateway cache and tenant cache are enabled.
- The request does not set `cache: false`.
- `stream` and `deferred` are false.
- The request has no tools (tool calls can have side effects).
- `temperature` is explicitly `0`, or `temperature` is omitted and a `seed` is supplied. Non-zero temperatures bypass the cache even when a seed is present.
- The canonical parameter payload is at most 64 KiB.

A hit is served from Redis, records a routing event with provider `cache`, returns `X-Gateway-Cache: hit`, and contributes to `shg_cache_events_total{result="hit"}` and estimated cache savings. The cache key covers model, messages, temperature, top_p, max_tokens, stop, tools, tool_choice, response_format, penalties, logit_bias, and seed. Entries expire after 300 seconds by default.

## 15. Cost accounting and budgets

Each successful attempt yields normalized input/output token usage. Cost is recorded with explicit provenance:

- `provider_reported` when the upstream supplies a cost;
- `gateway_estimate` when configured per-million-token prices are applied;
- `unavailable` when no price exists.

Costs are estimates, not invoices. The request row, response `gateway.cost`, `X-Gateway-Cost-USD`, dashboard, and `/api/admin/costs` expose the same provenance. Cache hits retain the original cost metadata and add estimated savings.

Tenant budgets default to $5/day and $50/month. Admission works against the PostgreSQL request ledger rather than Redis counters:

1. A per-tenant advisory lock serializes concurrent admissions (a process-local lock on SQLite).
2. Expired holds are removed, committed request cost in the current day/month window is summed, and unexpired `budget_holds` are added.
3. A conservative upper bound for this request (request bytes plus `max_tokens`/context window at the highest eligible price) is reserved in `budget_holds`.
4. The request record and hold release commit in the same transaction; the recorded cost is the spend.

When a limit is reached the gateway returns `402 budget_exceeded` with scope, limit, spend, and active reservations. Cache hits do not spend. Budgets are per tenant, not per API key. Flushing Redis cannot reset spend or limits.

**Limits of the guarantee.** This is an admission guard, not a hard financial cap. A provider can report more tokens or a higher cost than the price bound used for the reservation, and a crash after the provider call but before the ledger commit can lose that individual spend. Active requests renew their holds every third of `SHG_BUDGET_HOLD_SECONDS` (default 600); abandoned work expires after that base lifetime and cannot reserve capacity forever. Renewal refuses to resurrect a hold that has already expired, so a late heartbeat cannot erase capacity another admission has already reused. Concurrent admissions for one tenant are serialized; admissions across tenants intentionally proceed in parallel.

## 16. Observability

| Signal | Where |
| --- | --- |
| Request, provider, model, status, streamed, tenant | `shg_requests_total` |
| End-to-end latency histogram | `shg_request_duration_seconds` |
| Provider attempt latency | `shg_provider_latency_seconds` |
| Failovers and retries | `shg_failover_total`, `shg_retries_total` |
| Breaker state and transitions | `shg_circuit_breaker_state`, `shg_circuit_breaker_transitions_total` |
| Provider health | `shg_provider_healthy` |
| Cache results and savings | `shg_cache_events_total`, `shg_cache_savings_usd_estimated` |
| Queue depth and enqueue count | `shg_queue_depth`, `shg_queue_enqueued_total` |
| Tokens, estimated cost | `shg_tokens_total`, `shg_estimated_cost_usd_total` (cache hits are counted as savings, not spend) |
| Inflight, rate-limited, budget-rejected | `shg_inflight_requests`, `shg_rate_limited_total`, `shg_budget_rejected_total` |

`/metrics` is scraped by the provisioned Prometheus service. It exposes aggregate counters, labels, and latency histograms, never prompts, API keys, or response bodies. Set `SHG_METRICS_TOKEN` to require `Authorization: Bearer <token>` or `X-Metrics-Token: <token>`; either valid credential is accepted. The Compose Prometheus entrypoint renders the token into a protected `credentials_file`, so the scrape continues to work when the token is set. When it is unset, the endpoint is unauthenticated for the single-host Compose reference. nginx does not proxy `/metrics`, and the backend, Prometheus, and Grafana host ports bind to `127.0.0.1`; any multi-host or public deployment should still set the token or restrict the scrape path. Grafana is provisioned with the `Self-Healing LLM Gateway` dashboard (datasource `prometheus`, dashboard UID `shg-overview`), covering traffic, error ratio, p50/p95/p99 latency, breaker state, failovers/retries, cache events, queue depth, tokens, and estimated cost.

![Grafana dashboard](docs/screenshots/13-grafana.png)

Logs are structured JSON by default, include `request_id`, and redact secrets. Optional OpenTelemetry spans and Langfuse traces are off unless explicitly configured.

## 17. Security model

- Client keys use the format `shg_live_<8 hex prefix>_<secret>`. Only a SHA-256 hash is stored; the prefix enables an indexed lookup and the hash comparison uses `secrets.compare_digest`.
- Keys are tenant-scoped, can be revoked with `revoked_at`, and are rate-limited per key. Tenant isolation is enforced in request, queue, and cache lookups.
- Admin and chaos access require separate keys (`X-Admin-Key`, `X-Chaos-Key`); chaos is disabled by default and cannot be enabled in production without a chaos key. Both are compared in constant time.
- Request bodies are limited to 256 KiB, unknown JSON fields are rejected, and responses set `X-Content-Type-Options`, `Referrer-Policy`, and `X-Frame-Options`.
- CORS is an explicit allowlist. The Compose stack serves the SPA and API same-origin through nginx.
- Provider credentials are environment variables, never database rows or repository files. The committed `.env.example` contains placeholders only; `.env` is gitignored.
- Production deployments should terminate TLS at a trusted proxy, restrict admin/chaos endpoints, rotate keys, back up PostgreSQL, and run Redis with authentication and persistence.

This project is a data-plane gateway, not a prompt firewall. It does not claim to detect prompt injection, enforce content policy beyond provider errors, or provide per-user RBAC. Review those requirements for your deployment.

## 18. Testing and quality gates

```bash
# Tests need Redis for shared state; they do not need PostgreSQL.
docker run --rm -d --name shg-test-redis -p 6379:6379 redis:7-alpine

cd backend
pytest -q
ruff check app tests
ruff format --check app tests
mypy app

cd ../frontend
npm ci
npm run build

cd ..
docker compose config --quiet
docker compose build
```

Current verification results:

- `95 passed in 38.54s` on SQLite (local Redis DB 15 for shared gateway state).
- `95 passed in 68.25s` against PostgreSQL 16 with the same suite (`SHG_TEST_DATABASE_URL` pointed at the dedicated test database).
- `ruff check`: all checks passed.
- `ruff format --check`: 56 files already formatted.
- `mypy`: success, no issues in 33 source files.
- React production build: 465 modules transformed; 658.68 kB JS (187.00 kB gzip), 17.97 kB CSS.
- Compose: config valid, both images build, all six services start, backend `/readyz` healthy. With a token configured, unauthenticated `/metrics` returns `401`, a bearer/`X-Metrics-Token` request returns `200`, and the Prometheus target is `up`; nginx returns `404` for `/metrics`. The backend, Prometheus, and Grafana host ports bind to loopback; the dashboard returns `200` after its `/dashboard/` redirect and Grafana is healthy with the provisioned dashboard.

The suite covers breaker transitions, retry/failover behavior, cache eligibility and isolation, atomic budget admission, streaming cancellation cleanup, idempotency, deferred queue success/dead-letter/retry/lease fencing/depth races, API validation and error envelopes, chaos injection/clearing, authentication, and admin analytics. CI runs Ruff, MyPy, the full backend suite on SQLite and PostgreSQL 16, the frontend production build, and a Compose configuration check.

## 19. Benchmarks

Measured with [`benchmarks/bench.py`](benchmarks/bench.py) against a local Uvicorn process backed by dockerized PostgreSQL 16 and Redis 7 and the seeded mock fleet. Client latency includes HTTP, gateway processing, PostgreSQL persistence, and the mock provider's simulated latency. These are single-process local numbers, not a cloud capacity claim.

| Scenario | Requests | Concurrency | Throughput | p50 | p95 | p99 | Success |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Normal | 120 | 16 | 65.88 req/s | 224.94 ms | 376.55 ms | 409.14 ms | 100% |
| Degraded primary (50% server errors) | 120 | 16 | 60.53 req/s | 215.50 ms | 462.31 ms | 619.23 ms | 100% |
| Primary hard-down (100% server errors) | 80 | 16 | 64.94 req/s | 198.35 ms | 425.61 ms | 427.77 ms | 100% |
| Cache, 40 identical deterministic requests | 40 | 1 | 29.29 req/s | 32.76 ms | 46.68 ms | — | 39/40 hits |

In the degraded scenario 7 requests recorded an explicit failover; the remaining successful requests were served by the secondary provider after the breaker opened. In the hard-down scenario the breaker opened during the pre-scenario warm-up, so all 80 measured requests skipped the failed primary and succeeded on the secondary (zero additional failovers in the measured window).

Raw output: [`benchmarks/results/benchmark-20261128T214542Z.json`](benchmarks/results/benchmark-20261128T214542Z.json). Method and reproduction notes: [`benchmarks/RESULTS.md`](benchmarks/RESULTS.md).

## 20. Operations, limitations, and license

**Operator actions**

- Inspect providers, breaker state, recent requests, errors, and queue depth in the dashboard or admin API.
- Reset a breaker only after confirming the provider recovered: `POST /api/admin/breakers/{provider}/reset`.
- Retry a dead queue job after fixing the cause: `POST /api/admin/queue/{job_id}/retry`.
- Clear injected chaos with `DELETE /internal/chaos/{provider}`; chaos is test-only and authenticated.
- Run `alembic upgrade head` before deploying a new backend version. The Compose command does this automatically.
- Scale the backend horizontally: Redis shares breaker/rate-limit/cache state and PostgreSQL `SKIP LOCKED` shares queue work.

**Known limitations**

- The demo fleet uses deterministic mock providers. No commercial model output is claimed, and costs are estimates.
- Provider configuration is database/seed-driven; there is no provider CRUD form in the dashboard.
- The cache is exact-match only. There is no semantic cache, and requests with unspecified temperature are deliberately bypassed.
- Streaming has no cross-provider replay once bytes have been sent; failover is decided before the stream commits. Streaming requests reject idempotency keys because a partially delivered stream cannot be replayed safely.
- Deferred delivery is at-least-once. A worker paused past its lease can repeat an upstream call even though token fencing prevents it from overwriting the newer database result. Provider-side idempotency is not available for every adapter.
- Budgets are admission guards, not hard financial caps. A provider can report more tokens or a higher cost than the reserved bound, and an individual crash between the provider call and the ledger commit can lose that spend.
- When `SHG_METRICS_TOKEN` is unset, `/metrics` is unauthenticated. The Compose reference keeps it off nginx and binds the backend, Prometheus, and Grafana host ports to loopback; any other deployment must set the token or enforce a network policy.
- Prompt-injection/content controls and per-user RBAC are out of scope; use a dedicated policy layer if required.
- The dashboard stores the admin key in browser `sessionStorage` for the session; it is not a full SSO/RBAC console.
- Local benchmark numbers reflect one machine and the mock fleet; they should not be extrapolated to provider throughput.

**Screenshots and walkthrough**

| | |
| --- | --- |
| Overview | ![Overview](docs/screenshots/02-overview.png) |
| Breakers and chaos lab | ![Breakers](docs/screenshots/12-breakers.png) |
| Request trace | ![Request detail](docs/screenshots/04-request-detail.png) |
| Costs | ![Costs](docs/screenshots/06-costs.png) |
| Queue | ![Queue](docs/screenshots/08-queue.png) |
| Playground | ![Playground](docs/screenshots/09-playground.png) |

**Narrated walkthrough** (5:18)

<video controls src="https://github.com/user-attachments/assets/f0bab601-eee9-4584-bfd2-b5f345fbf9a7" width="100%">
  Your browser does not support HTML video. <a href="https://github.com/user-attachments/assets/f0bab601-eee9-4584-bfd2-b5f345fbf9a7">Watch the walkthrough</a>.
</video>

[Chaptered transcript](docs/demo-transcript.md) · [GitHub-hosted MP4](https://github.com/user-attachments/assets/f0bab601-eee9-4584-bfd2-b5f345fbf9a7) · [WebM (jsDelivr)](https://cdn.jsdelivr.net/gh/fetachino/self-healing-llm-gateway@bbc6dc8/docs/demo-walkthrough.webm)

**License**

Apache License 2.0. See [LICENSE](LICENSE).

Additional documentation: [architecture](docs/architecture.md), [API reference](docs/api.md), [security policy](SECURITY.md), [contributing](CONTRIBUTING.md), and [changelog](CHANGELOG.md).
