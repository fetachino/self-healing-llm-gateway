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

- 151 backend tests pass (`pytest -q`, 65.77 s on SQLite and 120.43 s against PostgreSQL 16 on the verification machine).
- Ruff lint and formatting pass; MyPy reports no issues across the backend application package.
- 4 frontend unit tests pass, and the React dashboard builds for production (465 modules; 667.30 kB JS).
- The Docker Compose stack builds and starts with PostgreSQL, Redis, backend, frontend, Prometheus, and Grafana; the frontend proxy, API, metrics target, and provisioned Grafana dashboard were exercised end to end.
- The benchmark numbers in section 20 come from the committed harness and raw result files, not estimates.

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
| Routing | Public model alias to ordered provider deployments; priority bands with weighted selection inside a band; server-owned request-class policies |
| Resilience | Bounded attempts, exponential backoff with full jitter, ordered failover, terminal-error short-circuiting, per-class attempt budgets |
| Circuit breaking | Redis-backed `closed` / `open` / `half_open` breaker with error-rate and p95 thresholds, minimum observations, rolling window, cooldown escalation, half-open probes, per-provider policy, manual reset |
| Health | Bounded Redis rolling samples per provider with exact p50/p95/p99, success/error rates, normalized error classes, expiry and multi-worker consistency |
| Attribution | Tenant, feature, and request-class dimensions persisted per call; provider/model/token/cost provenance survives retries and failover; cache savings shown separately |
| Cost control | Token accounting, provider-reported or gateway-estimated USD cost, provenance, daily/monthly tenant budgets, tenant/feature/class cost breakdowns |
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
    RT --> CL[Request-class policy]
    RT --> BR[Threshold breaker]
    RT --> HL[Rolling health]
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
| `backend/app/routing` | Class resolution, candidate selection, retries/backoff, rolling health, breaker client, streaming session, provider adapters |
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
4. **Resolve the request class.** The validated class name is read from the server-owned `request_classes` table. It supplies preferred providers, class-local priority/weight, and an optional attempt budget. An unknown class is rejected; a client cannot name a provider directly.
5. **Select a candidate.** Providers serving the requested public model are ordered by the class policy, then by priority with weighted randomization inside a band. The breaker must permit the provider before an attempt starts.
6. **Attempt and classify.** The adapter call is timed; failures are normalized into `timeout`, `rate_limit`, `server_error`, `unavailable`, `connection`, `auth`, `bad_request`, `context_length`, `content_policy`, and related classes. Only retryable classes continue. Every attempt appends a bounded health sample.
7. **Retry or fail over.** A retryable failure may be retried on the same provider or move to the next candidate, within the class/global attempt budget. The next candidate is selected from the ordered list, with open breakers skipped.
8. **Persist and report.** The request row, feature/class attribution, routing reason, routing events, breaker transitions, usage, cost, cache result, and metrics are written before the response is returned. The response carries attribution headers and a `gateway` extension with the full path.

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
    closed --> open: error-rate or p95 threshold crossed
    open --> half_open: cooldown elapsed
    half_open --> closed: required probes succeed
    half_open --> open: probe fails; cooldown escalates
```

- Rolling health is a bounded Redis list per provider (512 samples, 300 s window by default). Success/error rates and exact p50/p95/p99 are computed over the live window, with an explicit insufficient-sample state below 10 observations.
- A breaker opens when the error rate reaches 50% **or** p95 reaches the configured latency threshold, after the minimum observations. The latency threshold defaults to disabled (`0`); the legacy three-failure rule remains for deployments that disable both rolling thresholds.
- Opening sets a cooldown (default 10 s). Failed probes reopen it with an exponentially increasing cooldown, capped at 300 s.
- In `half_open`, a limited number of probes (default 2) are allowed. The configured number of probe successes (default 2) closes the breaker; any probe failure reopens it. Closing clears the pre-recovery health window.
- State transitions and probe permits are atomic Lua operations, so multiple gateway replicas share one breaker view and cannot over-admit probes.
- Provider rows can override the window, both thresholds, minimum observations, and cooldown. The admin/breakers payload exposes state, rates, percentiles, active thresholds, open reason, and probe results.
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
| `litellm-anthropic` | `smart-chat` | `anthropic/claude-3-5-haiku-latest` | 6 | — | yes |
| `litellm-gemini` | `smart-chat` | `gemini/gemini-2.0-flash` | 7 | — | yes |

All three LiteLLM rows are seeded **disabled** and use independent credentials: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, and `GEMINI_API_KEY`. Set the keys you want in `.env`, enable the rows, and restart the backend:

```sql
UPDATE providers SET enabled = true
WHERE name IN ('litellm-openai', 'litellm-anthropic', 'litellm-gemini');
```

Provider rows are configuration, not code: adapter kind, LiteLLM model identifier, credential environment-variable name, priority, weight, pricing per million tokens, context window, tool support, base latency, health window, and breaker policy live in PostgreSQL. The registry reloads the enabled set every few seconds. Startup validates every row and logs a secret-free readiness report; `/readyz` fails when an enabled provider is not configured, and `GET /api/admin/providers/{provider}/validate` returns the same report for a single row, including disabled placeholders. Provider management remains an operator/database action; the dashboard is read-only for provider configuration.

The live smoke path is opt-in and never runs in CI: `SHG_LIVE_PROVIDER_SMOKE=1 python scripts/live_provider_smoke.py` calls each enabled LiteLLM family and reports missing credentials as skipped. Unit tests use a local HTTP server to exercise authentication failures, 429s, timeouts, malformed responses, and outages without paid traffic.

The `mock` adapter is a real adapter in the routing path. It returns deterministic content, usage, and latency, and supports fault injection. This makes failover, breaker, cost, queue, and dashboard behavior reproducible without spending money or depending on an external service.

## 9. Request classes and attribution

`feature` and `request_class` are validated request fields. The feature is a tenant-defined product or application area (for example `checkout`); the class is a server-owned routing policy. Both are persisted on the request, returned in the `gateway` object and `X-Gateway-Feature` / `X-Gateway-Request-Class` headers, and preserved through retries, failover, and cache hits.

| Class | Intended use | Preferred order | Attempts |
| --- | --- | --- | ---: |
| `default` / `standard` | No class override; deployment priority and weight | normal fleet order | global |
| `interactive` | Latency-sensitive chat | primary, secondary, tertiary | 2 |
| `high_reliability` | Availability over latency | secondary, primary, tertiary | 4 |
| `batch` | Latency-tolerant work | tertiary, secondary, primary | global |
| `cost_sensitive` | Cheapest compatible service | tertiary, secondary, primary | 3 |

Preferences can carry class-local priority and weight. Providers that are compatible but unlisted stay available as fallbacks, so a class cannot accidentally disable failover. A provider that lacks the request capability is skipped; a preference naming a deleted provider fails closed with `503 request_class_misconfigured`. The breaker still gates every attempt, so a class cannot bypass provider health. Unknown class names return `400 unknown_request_class`; there is no client-supplied provider or routing-metadata override.

```bash
curl -sS http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $SHG_API_KEY" -H "Content-Type: application/json" \
  -d '{"model":"smart-chat","feature":"checkout","request_class":"interactive",\
       "messages":[{"role":"user","content":"Where is order 123?"}]}'
```

Attribution is queryable per tenant at `GET /v1/usage` with filters for `feature`, `request_class`, `model`, and `status`; the admin cost endpoint adds tenant filters and the same dimensions. Each breakdown reports request volume, tokens, billable cost, and cache savings. Cost provenance distinguishes `provider_reported`, `gateway_estimate`, and `unavailable` pricing. Prometheus intentionally does not label metrics with feature or class: those are unbounded tenant dimensions and belong in PostgreSQL-backed dashboard queries, not metric cardinality.

Configuration and operational details are in [`docs/reliability.md`](docs/reliability.md).

## 10. Quick start with Docker Compose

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

## 11. Local development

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

## 12. Configuration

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
| `SHG_BREAKER_FAILURE_THRESHOLD` | `3` | Legacy failure count, used only when both rolling thresholds are disabled |
| `SHG_BREAKER_ERROR_RATE_THRESHOLD` | `0.5` | Rolling error-rate threshold; `0` leaves it disabled |
| `SHG_BREAKER_P95_LATENCY_MS` | `0` | Rolling p95 latency threshold; `0` leaves it disabled |
| `SHG_BREAKER_MIN_OBSERVATIONS` | `10` | Minimum samples before thresholds are evaluated |
| `SHG_HEALTH_WINDOW_SECONDS` | `300` | Rolling health window; keys expire after at least 60 s |
| `SHG_HEALTH_MAX_SAMPLES` | `512` | Maximum samples retained per provider |
| `SHG_HEALTH_MIN_SAMPLES` | `10` | Minimum samples before rates/percentiles are trusted |
| `SHG_BREAKER_WINDOW_SECONDS` | `60` | Rolling breaker failure window |
| `SHG_BREAKER_COOLDOWN_SECONDS` | `10` | Initial open cooldown |
| `SHG_BREAKER_COOLDOWN_MULTIPLIER` | `2` | Multiplier applied to repeated opens |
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

`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, and `GEMINI_API_KEY` are read only when their corresponding LiteLLM row is enabled. `POSTGRES_PASSWORD`, `GRAFANA_ADMIN_USER`, `GRAFANA_ADMIN_PASSWORD`, `SHG_FRONTEND_PORT`, `SHG_BACKEND_PORT`, `SHG_PROMETHEUS_PORT`, and `SHG_GRAFANA_PORT` are Compose-level settings in `.env.example`. The backend, Prometheus, and Grafana host ports bind to loopback by default.

## 13. OpenAI-compatible API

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
    "cost": {"usd": 0.0000287, "source": "gateway_estimate", "note": "Estimated cost, not a provider invoice." },
    "feature": "default",
    "request_class": "default",
    "routing_reason": "class=default; selected=mock-primary; base-priority=10; candidate_rank=1"
  }
}
```

Gateway response headers include `X-Request-Id`, `X-Gateway-Provider`, `X-Gateway-Model`, `X-Gateway-Attempts`, `X-Gateway-Failovers`, `X-Gateway-Cache`, `X-Gateway-Cost-USD`, `X-Gateway-Cost-Source`, `X-Gateway-Feature`, `X-Gateway-Request-Class`, `X-Gateway-Routing-Reason`, and rate-limit headers.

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

## 14. Streaming, idempotency, and deferred work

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

## 15. Caching

The cache is exact-match and tenant-isolated. It is deliberately conservative: a cache hit is only possible when the result should be reproducible.

**Eligible when all are true:**

- Gateway cache and tenant cache are enabled.
- The request does not set `cache: false`.
- `stream` and `deferred` are false.
- The request has no tools (tool calls can have side effects).
- `temperature` is explicitly `0`, or `temperature` is omitted and a `seed` is supplied. Non-zero temperatures bypass the cache even when a seed is present.
- The canonical parameter payload is at most 64 KiB.

A hit is served from Redis, records a routing event with provider `cache`, returns `X-Gateway-Cache: hit`, and contributes to `shg_cache_events_total{result="hit"}` and estimated cache savings. The cache key covers model, messages, temperature, top_p, max_tokens, stop, tools, tool_choice, response_format, penalties, logit_bias, and seed. Entries expire after 300 seconds by default.

## 16. Cost accounting and budgets

Each successful attempt yields normalized input/output token usage. Cost is recorded with explicit provenance:

- `provider_reported` when the upstream supplies a cost;
- `gateway_estimate` when configured per-million-token prices are applied;
- `unavailable` when no price exists.

Costs are estimates, not invoices. The request row, response `gateway.cost`, `X-Gateway-Cost-USD`, dashboard, and `/api/admin/costs` expose the same provenance. Cache hits retain the original cost metadata and add estimated savings.

The admin cost view supports `window_minutes`, `tenant_id`, `feature`, and `request_class` filters and returns breakdowns by tenant, feature, class, provider, and model. Each row carries request volume, tokens, billable cost, and cache savings; the request ledger is one click away with the same filters. The tenant-facing `GET /v1/usage` exposes the same attribution without crossing tenant boundaries.

Tenant budgets default to $5/day and $50/month. Admission works against the PostgreSQL request ledger rather than Redis counters:

1. A per-tenant advisory lock serializes concurrent admissions (a process-local lock on SQLite).
2. Expired holds are removed, committed request cost in the current day/month window is summed, and unexpired `budget_holds` are added.
3. A conservative upper bound for this request (request bytes plus `max_tokens`/context window at the highest eligible price) is reserved in `budget_holds`.
4. The request record and hold release commit in the same transaction; the recorded cost is the spend.

When a limit is reached the gateway returns `402 budget_exceeded` with scope, limit, spend, and active reservations. Cache hits do not spend. Budgets are per tenant, not per API key. Flushing Redis cannot reset spend or limits.

**Limits of the guarantee.** This is an admission guard, not a hard financial cap. A provider can report more tokens or a higher cost than the price bound used for the reservation, and a crash after the provider call but before the ledger commit can lose that individual spend. Active requests renew their holds every third of `SHG_BUDGET_HOLD_SECONDS` (default 600); abandoned work expires after that base lifetime and cannot reserve capacity forever. Renewal refuses to resurrect a hold that has already expired, so a late heartbeat cannot erase capacity another admission has already reused. Concurrent admissions for one tenant are serialized; admissions across tenants intentionally proceed in parallel.

## 17. Observability

| Signal | Where |
| --- | --- |
| Request, provider, model, status, streamed, tenant | `shg_requests_total` |
| End-to-end latency histogram | `shg_request_duration_seconds` |
| Provider attempt latency | `shg_provider_latency_seconds` |
| Failovers and retries | `shg_failover_total`, `shg_retries_total` |
| Breaker state and transitions | `shg_circuit_breaker_state`, `shg_circuit_breaker_transitions_total` |
| Provider health | `shg_provider_healthy` |
| Attribution volume/tokens/cost | PostgreSQL-backed dashboard and `/v1/usage`; deliberately not Prometheus labels |
| Cache results and savings | `shg_cache_events_total`, `shg_cache_savings_usd_estimated` |
| Queue depth and enqueue count | `shg_queue_depth`, `shg_queue_enqueued_total` |
| Tokens, estimated cost | `shg_tokens_total`, `shg_estimated_cost_usd_total` (cache hits are counted as savings, not spend) |
| Inflight, rate-limited, budget-rejected | `shg_inflight_requests`, `shg_rate_limited_total`, `shg_budget_rejected_total` |

`/metrics` is scraped by the provisioned Prometheus service. It exposes aggregate counters, bounded labels, and latency histograms, never prompts, API keys, or response bodies. Feature and request-class dimensions are not Prometheus labels because they are tenant-defined and can grow without bound; the dashboard queries them from PostgreSQL. Set `SHG_METRICS_TOKEN` to require `Authorization: Bearer <token>` or `X-Metrics-Token: <token>`; either valid credential is accepted. The Compose Prometheus entrypoint renders the token into a protected `credentials_file`, so the scrape continues to work when the token is set. When it is unset, the endpoint is unauthenticated for the single-host Compose reference. nginx does not proxy `/metrics`, and the backend, Prometheus, and Grafana host ports bind to `127.0.0.1`; any multi-host or public deployment should still set the token or restrict the scrape path. Grafana is provisioned with the `Self-Healing LLM Gateway` dashboard (datasource `prometheus`, dashboard UID `shg-overview`), covering traffic, error ratio, p50/p95/p99 latency, breaker state, failovers/retries, cache events, queue depth, tokens, and estimated cost.

![Grafana dashboard](docs/screenshots/13-grafana.png)

Logs are structured JSON by default, include `request_id`, and redact secrets. Optional OpenTelemetry spans and Langfuse traces are off unless explicitly configured.

## 18. Security model

- Client keys use the format `shg_live_<8 hex prefix>_<secret>`. Only a SHA-256 hash is stored; the prefix enables an indexed lookup and the hash comparison uses `secrets.compare_digest`.
- Keys are tenant-scoped, can be revoked with `revoked_at`, and are rate-limited per key. Tenant isolation is enforced in request, queue, cache, usage, and attribution lookups; tests prove one tenant cannot read another tenant's feature rows through `/v1/usage`, request lookup, or cache.
- Admin and chaos access require separate keys (`X-Admin-Key`, `X-Chaos-Key`); chaos is disabled by default and cannot be enabled in production without a chaos key. Both are compared in constant time.
- Request bodies are limited to 256 KiB, unknown JSON fields are rejected, and responses set `X-Content-Type-Options`, `Referrer-Policy`, and `X-Frame-Options`.
- CORS is an explicit allowlist. The Compose stack serves the SPA and API same-origin through nginx.
- Provider credentials are environment variables, never database rows or repository files. The committed `.env.example` contains placeholders only; `.env` is gitignored. Provider validation reports only credential presence and environment-variable names, never values.
- Production deployments should terminate TLS at a trusted proxy, restrict admin/chaos endpoints, rotate keys, back up PostgreSQL, and run Redis with authentication and persistence.

This project is a data-plane gateway, not a prompt firewall. It does not claim to detect prompt injection, enforce content policy beyond provider errors, or provide per-user RBAC. Review those requirements for your deployment.

## 19. Testing and quality gates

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
npm test
npm run build

cd ..
docker compose config --quiet
docker compose build
```

Current verification results:

- `151 passed in 65.77s` on SQLite (local Redis DB 15 for shared gateway state).
- `151 passed in 120.43s` against PostgreSQL 16 with the same suite (`SHG_TEST_DATABASE_URL` pointed at the dedicated test database).
- `ruff check app tests`: all checks passed; `ruff format --check`: clean.
- `mypy app`: success, no issues.
- 4 frontend tests pass (`vitest run`). React production build: 465 modules transformed; 667.30 kB JS.
- Compose: config valid, both images build, all six services start, backend `/readyz` healthy at version `1.1.0`. With a token configured, unauthenticated `/metrics` returns `401`, a bearer/`X-Metrics-Token` request returns `200`, and the Prometheus target is `up`; nginx returns `404` for `/metrics`. The backend, Prometheus, and Grafana host ports bind to loopback; the dashboard returns `200` after its `/dashboard/` redirect and Grafana is healthy with the provisioned dashboard.
- Alembic: the v1.0.1 schema upgrades, downgrades, and re-upgrades in a populated migration test; `alembic check` reports no drift against a live PostgreSQL database.
- Provider validation returns distinct `openai`, `anthropic`, and `gemini` families for the three LiteLLM rows and reports missing credentials without leaking values. Mocked adapter tests cover auth failure, 429, timeout, malformed output, and outage.

The suite covers rolling-health percentile/expiry/concurrency/multi-worker behavior, threshold and per-provider breaker policy, half-open probes and recovery, class-aware ordering and retries, attribution/cache savings/tenant isolation, retries and failover, cache eligibility, atomic budget admission, streaming cancellation cleanup, idempotency, deferred queue success/dead-letter/retry/lease fencing/depth races, API validation and error envelopes, chaos injection/clearing, authentication, admin analytics, provider configuration, and the populated v1.0.1 migration path. CI runs Ruff, MyPy, the full backend suite on SQLite and PostgreSQL 16, frontend tests, the frontend production build, and a Compose configuration check. The live provider smoke test is opt-in and is never run in CI.

## 20. Benchmarks

Measured with [`benchmarks/bench.py`](benchmarks/bench.py) against the v1.1.0 Docker Compose stack with two backend workers, dockerized PostgreSQL 16 and Redis 7, and the seeded mock fleet. Client latency includes HTTP, gateway processing, PostgreSQL persistence, Redis rolling-health writes, and the mock provider's simulated latency. These are two-worker development-workstation numbers, not a cloud capacity claim.

| Scenario | Requests | Concurrency | Throughput | p50 | p95 | p99 | Success |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Normal | 120 | 16 | 29.34 req/s | 467.98 ms | 931.10 ms | 1124.67 ms | 100% |
| Degraded primary (50% server errors) | 120 | 16 | 29.95 req/s | 481.32 ms | 780.47 ms | 910.08 ms | 100% |
| Primary hard-down (100% server errors) | 80 | 16 | 27.41 req/s | 458.90 ms | 809.40 ms | 935.03 ms | 100% |
| Healthy recovery (breaker closed) | 12 | 4 | 22.43 req/s | 155.60 ms | 209.22 ms | 224.18 ms | 100% |
| Cache, 40 identical deterministic requests | 40 | 1 | 47.90 req/s | 17.44 ms | 22.86 ms | 137.32 ms | 39/40 hits |

Scenario evidence from the same run:

- **Error-rate breaker:** opened after 10 observations with a 100% opened error rate and open reason `error_rate_threshold`; all client requests still succeeded through failover.
- **Latency breaker:** opened on `latency_p95_threshold` with p95 892.00 ms against a 400 ms threshold and 10 required observations.
- **Half-open recovery:** the first successful probe left the breaker `half_open` at 1/2 probes; the second closed it. Cooldown measured 6.92 s.
- **Classes:** `interactive` selected primary, `high_reliability` secondary, `batch` and `cost_sensitive` tertiary, and `standard` primary, all at 100% success with selection reasons preserved.
- **Attribution:** response and filtered-ledger attribution accuracy were both 1.0 across three features and four classes. Cache savings were $0.001462 against $0.000037 billable cost for the isolated cache feature.
- **Multi-worker consistency:** two workers returned the same usage total (1055 in that database state) and the same 25 rolling-health samples for `mock-primary` (delta 0).

The historical v1.0.1 baseline used a single-process host server without rolling-health writes (65.88 req/s normal). It is retained in [`benchmark-20261128T214542Z.json`](benchmarks/results/benchmark-20261128T214542Z.json), but its wall-clock numbers are not directly comparable to the two-worker v1.1.0 run; only behavioral outcomes are compared. Raw v1.1.0 output: [`benchmark-20261129T043400Z.json`](benchmarks/results/benchmark-20261129T043400Z.json). Full method, hardware, scenario notes and caveats: [`benchmarks/RESULTS.md`](benchmarks/RESULTS.md).

## 21. Operations, limitations, and license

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

**Recovery drill** (1:33)

The separate recovery drill is recorded against the running v1.1.0 stack, not mocked for the video: healthy preferred provider, injected primary failure, threshold crossing, breaker open, secondary failover, cooldown, one `half_open` probe, a second successful probe, breaker close, traffic returning to primary, the request trace, and Grafana evidence. The recording and its live snapshots were produced together.

[![Recovery drill: open breaker with error-rate threshold and failover](docs/demo-recovery-poster.jpg)](https://github.com/fetachino/self-healing-llm-gateway/releases/download/v1.1.0/demo-recovery.mp4)

[MP4](https://github.com/fetachino/self-healing-llm-gateway/releases/download/v1.1.0/demo-recovery.mp4) · [WebM](https://github.com/fetachino/self-healing-llm-gateway/releases/download/v1.1.0/demo-recovery.webm) · [Timestamped transcript](docs/demo-recovery-transcript.md) · [Live evidence JSON](docs/demo-recovery-evidence.json)

**Full narrated walkthrough** (5:18)

<video controls src="https://github.com/user-attachments/assets/f0bab601-eee9-4584-bfd2-b5f345fbf9a7" width="100%">
  Your browser does not support HTML video. <a href="https://github.com/user-attachments/assets/f0bab601-eee9-4584-bfd2-b5f345fbf9a7">Watch the walkthrough</a>.
</video>

[Chaptered transcript](docs/demo-transcript.md) · [GitHub-hosted MP4](https://github.com/user-attachments/assets/f0bab601-eee9-4584-bfd2-b5f345fbf9a7) · [WebM (jsDelivr)](https://cdn.jsdelivr.net/gh/fetachino/self-healing-llm-gateway@bbc6dc8/docs/demo-walkthrough.webm)

The recovery drill is deliberately separate from the longer walkthrough: it focuses only on the breaker lifecycle and recovery evidence.

**License**

Apache License 2.0. See [LICENSE](LICENSE).

Additional documentation: [architecture](docs/architecture.md), [API reference](docs/api.md), [security policy](SECURITY.md), [contributing](CONTRIBUTING.md), and [changelog](CHANGELOG.md).
