# Self-Healing LLM Gateway

**Every request finds a way.**

A production-oriented, OpenAI-compatible gateway that routes across multiple LLM providers, contains failures with circuit breakers, fails over in priority order, and makes routing, cost, and reliability visible to operators.

[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-3776ab.svg)](https://www.python.org/)
[![React 18](https://img.shields.io/badge/react-18-61dafb.svg)](https://react.dev/)

![The actual operations homepage, with a healthy provider fleet and populated traffic](docs/screenshots/02-overview.png)

*The real landing page at `/dashboard/` after the recovery drill: 624 live requests, 99 failovers, 100% success, all four providers healthy, and every breaker closed. Captured at 1600×900 from the running stack.*

## Watch the 86.6-second recovery drill

https://github.com/user-attachments/assets/df3ba4f5-1d72-4ac6-aa85-58f14bdb9aa4

The player is embedded above; no download is required. It starts on the operations homepage and follows one real breaker drill through failure, failover, probes, close, attribution, and metrics. The linked poster is the open-breaker frame at 00:26, intentionally different from the homepage image above.

[Open the poster](https://cdn.jsdelivr.net/gh/fetachino/self-healing-llm-gateway@65251f4bb384dc0a27cb5523df9c3ab6eacedf74/docs/demo-recovery-poster.jpg) · [MP4](https://raw.githubusercontent.com/fetachino/self-healing-llm-gateway/65251f4bb384dc0a27cb5523df9c3ab6eacedf74/docs/demo-recovery.mp4) · [WebM](https://raw.githubusercontent.com/fetachino/self-healing-llm-gateway/65251f4bb384dc0a27cb5523df9c3ab6eacedf74/docs/demo-recovery.webm) · [Timestamped transcript](docs/demo-recovery-transcript.md) · [Live evidence JSON](docs/demo-recovery-evidence.json) · **86.600 s MP4 / 86.608 s WebM**

### What the drill shows

The primary demo opens on the homepage, not a login screen or a feature page. It then follows one real incident through the complete recovery loop, with visible pointer movement and dashboard clicks throughout:

1. **Normal operation.** The overview shows real traffic, a ranked provider fleet, closed breakers, and every provider healthy.
2. **Provider degradation.** The primary is injected with 100% server errors. Requests fail over to the secondary while the rolling health window records the failures.
3. **Breaker open.** At 10 samples and a 100% error rate, the breaker opens with reason `error_rate_threshold`. The open breaker removes the primary from the candidate list.
4. **Automatic failover.** The secondary serves the traffic; the client still receives a normal `200` completion, and the ledger records one failover and its routing reason.
5. **Half-open probe.** The fault is cleared and the 8-second cooldown expires. The first probe succeeds, but the breaker stays `half_open` at 1 of 2 required probes.
6. **Breaker close.** The second probe succeeds and the breaker closes; the close clears the stale health window. Restored primary traffic then confirms 54 successes, so the final homepage is genuinely healthy.
7. **Attribution and evidence.** The request detail preserves the failed primary attempt, the serving secondary, and the failover reason. Grafana shows the same request, error, and latency signals live.
8. **Normal service.** The closing homepage shows 624 requests, 99 failovers, 100% success, the breaker closed, and all providers healthy.

The interactive pass uses ten real dashboard clicks and deliberate full-page scrolls: Refresh overview, open Breakers, open Requests, return to Breakers, return to Requests, filter to the secondary provider, drill into the failover request, open Grafana's time-range picker, select the last hour, and refresh the recovered overview. Each visited page is panned to its lower content and held before the next action, then returned to its top.

### Selected views

| | |
| --- | --- |
| **Request ledger** — every request, route, provider, latency, tokens, cost, and failover count | **Circuit breakers** — the shared breaker state, thresholds, cooldown, and probe requirements |
| ![Request ledger](docs/screenshots/03-requests.png) | ![Circuit breakers](docs/screenshots/12-breakers.png) |
| **Failover trace** — the failed primary attempt and the successful secondary attempt on one request | **Costs** — spend, token, feature, and request-class attribution |
| ![Failover request trace](docs/screenshots/04-request-detail.png) | ![Costs](docs/screenshots/06-costs.png) |
| **Deferred queue** — durable work, retries, leases, and dead-letter state | **Playground** — the live OpenAI-compatible request surface |
| ![Deferred queue](docs/screenshots/08-queue.png) | ![Playground](docs/screenshots/09-playground.png) |

> The screenshots and videos in this repository were captured from the running application. The demo fleet uses deterministic mock providers; responses are test data, not output from a commercial model. No provider API keys are required to run the demo.

<details>
<summary><strong>Extended narrated walkthrough (5:18.588, supplementary)</strong></summary>

The longer walkthrough is retained for full dashboard context. It is **supplementary material**, not the primary demo; the 86.6-second recovery drill above is the demonstration to watch first.

- [MP4](https://github.com/fetachino/self-healing-llm-gateway/blob/main/docs/demo-walkthrough.mp4)
- [WebM](https://github.com/fetachino/self-healing-llm-gateway/blob/main/docs/demo-walkthrough.webm)
- [Chaptered transcript](docs/demo-transcript.md)

</details>

## 1. Overview

Self-Healing LLM Gateway sits between applications and model providers. Clients keep using the OpenAI Chat Completions shape while the gateway decides which provider serves each request, retries transient failures, opens a circuit breaker for unhealthy providers, routes around outages, and records what happened.

It is built as a real service rather than a routing demo: PostgreSQL stores tenants, requests, routing traces, queue jobs, and audit records; Redis holds distributed breaker state, rate-limit windows, idempotency reservations, health samples, and the exact-match cache; Prometheus and Grafana expose the operational picture; and a React dashboard gives operators a working control surface.

**What is verified in this repository**

- **250 backend tests pass** on SQLite with Redis DB 15; the same suite passes against PostgreSQL 16.
- Ruff lint and formatting pass; MyPy reports no issues across the backend source scope.
- 4 frontend unit tests pass; the React dashboard builds for production. The committed 6-test Playwright dashboard suite passes against a running stack. `npm audit` reports 0 vulnerabilities.
- The **production profile** is built and started from a fresh Compose project and empty volumes in the v1.5 verification: migrations ran to head, the API became ready only after an enabled provider was registered, the nginx API path and request ledger worked, and services ran with `no-new-privileges` and memory/CPU limits. The backend and unprivileged frontend run non-root. See [Production deployment and verification](docs/production-deployment.md).
- All 14 Grafana panels are queried through Grafana's API; the two cost/hour panels read PostgreSQL attribution rows.
- The **24-entry v1.5 benchmark** in section 20 was run with one worker, PostgreSQL, Redis and the mock fleet; 23 entries executed and `multi_worker_consistency` was skipped for the single-worker run. It is a separate run from the retained v1.4.0 table. Raw JSON and methodology are committed under [`benchmarks/RESULTS-v1.5.md`](benchmarks/RESULTS-v1.5.md).
- The connection ramp opened and completed **5,000 simultaneous TCP connections** with 5,000 HTTP 200 responses and peak active 5,001; see [connection ramp](docs/connection-ramp-v1.5.md). This is a connection-attainment result, not request throughput or a low-latency claim. The separate [service-capacity benchmark](docs/service-capacity-v1.5.md) run 4 measured 100% success at concurrency 1/4/16/32/64 and at c16 with 50% primary errors; SQLAlchemy checkout p95 reached 626.19 ms with 30 checked out + 20 overflow at c64 and no timeout. A c32 degradation variant failed at 55.68% because fallback latency breakers also opened; that failed run is retained. Throughput was host-contended, not a production capacity result.
- All six Prometheus alert rules were driven through real condition, pending, `for:`, firing, delivery, clear, inactive and resolved states; grouping and a separate repeat/silence-expiry drill are recorded in [alerting](docs/alerting.md).
- Tenant administration, hashed API-key issuance/revocation, six Prometheus alert rules, executable PostgreSQL/Redis restore drills and restart drills are included. See [API](docs/api.md), [production deployment](docs/production-deployment.md) and [v1.5.1 traceability](docs/v1.5.0-requirements-traceability.md).
- Three real LiteLLM provider configurations (OpenAI, Anthropic, Gemini) are seeded disabled, with independent credential variables and structural validation. **Live commercial-provider verification was BLOCKED/NOT RUN** because no provider credentials were present; no live model response is claimed.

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
| Routing | Public model alias to ordered provider deployments; priority bands with weighted selection inside a band; server-owned request classes configurable from a validated file or the admin API |
| Resilience | Bounded attempts, exponential backoff with full jitter, ordered failover, terminal-error short-circuiting, per-class attempt budgets, opt-in hedging for latency-sensitive classes |
| Circuit breaking | Redis-backed `closed` / `open` / `half_open` breaker with error-rate and p95 thresholds, minimum observations, rolling window, cooldown escalation, half-open probes, per-provider policy, manual reset |
| Health | Bounded Redis rolling samples per provider with exact p50/p95/p99, success/error rates, normalized error classes, expiry and multi-worker consistency |
| Attribution | Tenant, feature, and request-class dimensions persisted per call; a per-attempt ledger preserves provider/model/token/cost provenance through retries, hedges and failover; cache savings shown separately |
| Cost control | Per-attempt token accounting, provider-reported or gateway-estimated USD cost, provenance, daily/monthly tenant and feature budgets, tenant/feature/class cost breakdowns |
| Caching | Tenant-isolated exact-match cache for deterministic requests, with explicit eligibility rules and `X-Gateway-Cache` |
| Deferred work | Durable PostgreSQL ledger, Redis due-work index and atomic claim path with PostgreSQL fallback, retry/backoff, dead-letter state, tenant-scoped idempotent enqueue, global and per-tenant depth bounds |
| Observability | Prometheus metrics, provisioned 14-panel Grafana dashboard with PostgreSQL cost breakdowns, structured logs with request IDs, optional OpenTelemetry and Langfuse |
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

**Production configuration.** Set `SHG_REQUEST_CLASSES_FILE` to a JSON document to configure classes at startup. The file is validated against existing provider rows before any row is written; an invalid file fails startup without partially applying changes. Without the file, the built-in defaults are inserted only when missing, so operator changes and API edits survive restarts.

```json
{
  "replace": false,
  "classes": [
    {
      "name": "interactive",
      "description": "Latency-sensitive customer chat",
      "enabled": true,
      "preferences": [
        {"provider": "mock-primary", "priority": 1, "weight": 2.0},
        {"provider": "mock-secondary", "priority": 2}
      ],
      "max_attempts": 2,
      "hedging": {"enabled": true, "delay_ms": 250}
    }
  ]
}
```

`replace: true` deletes classes that are not present in the file, so review it before enabling replacement. The same fields are available through `GET/PUT /api/admin/request-classes` and `DELETE /api/admin/request-classes/{name}`. Configuration is stored in PostgreSQL and cached for five seconds per process; admin writes invalidate the local cache, and each worker refreshes its own cache within that window.

**Hedging.** Hedging is opt-in per class. When `hedging.enabled` is true and the class permits at least two attempts, the gateway starts the first provider immediately and starts a second candidate after `delay_ms` if the first is still in flight. The first valid completion wins; the other attempt is cancelled where the adapter supports it and its tokens/cost are still recorded on the request as `hedge_*` fields and a `routing_events` row with `is_hedge: true`. Streaming requests bypass hedging. The response's `gateway.billable_cost_usd` and `billable_tokens` include both calls, so dashboards and budget accounting do not understate the spend.

Hedging can nearly double provider spend and load during the overlap window; it is off by default and intended only for latency-sensitive classes with a deliberate delay. It cannot be enabled per request.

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

This path is the **development/demo** stack: it seeds deterministic mock providers and demo history. For a real deployment, follow [Production deployment and verification](docs/production-deployment.md), use `.env.production.example`, and leave `SHG_SEED_DEMO_DATA=false`.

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
| `SHG_ENVIRONMENT` | `development` (Compose defaults to `production`) | `development`, `test`, or `production`; production rejects placeholder/default/short/shared secrets and requires a metrics token. `.env.example` sets `development`; `.env.production.example` sets `production` |
| `SHG_DATABASE_URL` | local PostgreSQL | Async SQLAlchemy URL (`postgresql+asyncpg://...` or `sqlite+aiosqlite:///...`) |
| `SHG_REDIS_URL` | `redis://localhost:6379/0` | Shared breaker, cache, rate limit, idempotency, health and queue state |
| `SHG_REDIS_SENTINEL_HOSTS` | empty | Comma-separated `host:port` Sentinel endpoints; when set, the gateway discovers the current master instead of using `SHG_REDIS_URL` directly |
| `SHG_REDIS_SENTINEL_MASTER` | `shg-master` | Sentinel master set name |
| `SHG_REDIS_SENTINEL_PASSWORD` | empty | Optional Sentinel authentication password |
| `SHG_REDIS_SENTINEL_SOCKET_TIMEOUT_SECONDS` | `1.0` | Sentinel connection/failover lookup timeout |
| `SHG_ADMIN_API_KEY` | dev placeholder | Admin/operator key; must be unique in production |
| `SHG_CHAOS_ENABLED` | `false` | Enables the fault-injection control plane |
| `SHG_CHAOS_API_KEY` | unset | Separate chaos key; required when chaos is enabled in production |
| `SHG_BOOTSTRAP_API_KEY` | unset | One client key created on first boot |
| `SHG_BOOTSTRAP_TENANT_NAME` | `Development tenant` | Tenant that owns the bootstrap key |
| `SHG_SEED_DEMO_DATA` | `false` | Seeds mock providers and, when enabled, demo request history |
| `SHG_DEFAULT_RATE_LIMIT_RPM` | `120` | Default per-tenant rate limit applied when a tenant is created |
| `SHG_REQUEST_CLASSES_FILE` | unset | Optional JSON file that upserts production request classes at startup; `replace: true` removes classes not listed |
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
| `SHG_METRICS_TOKEN` | unset | Bearer token for `/metrics`; optional in development, required by the production profile and Compose reference |
| `SHG_QUEUE_MAX_DEPTH` | `1000` | Maximum pending + running deferred jobs |
| `SHG_QUEUE_MAX_ATTEMPTS` | `5` | Deferred delivery attempts before dead-letter |
| `SHG_QUEUE_REDIS_RECONCILE_SECONDS` | `5.0` | How often the worker rebuilds the Redis due index from PostgreSQL |
| `SHG_QUEUE_WORKER_CONCURRENCY` | `2` | Concurrent queue workers per process |
| `SHG_QUEUE_LEASE_SECONDS` | `300` | Queue lease length; workers renew at one third of it |
| `SHG_QUEUE_STALE_RECOVERY_SECONDS` | `30.0` | How often a worker sweeps expired queue leases, in addition to startup |
| `SHG_CORS_ORIGINS` | local Vite/8080 origins | Comma-separated allowed browser origins; production rejects wildcards |
| `SHG_WEB_WORKERS` | `1` | Uvicorn worker count in the Compose backend; startup seeding is serialised across workers |
| `SHG_LOG_JSON` | `true` | JSON structured logs; redaction is applied to secrets |
| `SHG_OTEL_ENABLED` | `false` | Enable OpenTelemetry export |
| `SHG_LANGFUSE_ENABLED` | `false` | Enable optional Langfuse export |

`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, and `GEMINI_API_KEY` are read only when their corresponding LiteLLM row is enabled. `POSTGRES_PASSWORD`, `GRAFANA_ADMIN_USER`, `GRAFANA_ADMIN_PASSWORD`, `SHG_FRONTEND_PORT`, `SHG_BACKEND_PORT`, `SHG_PROMETHEUS_PORT`, and `SHG_GRAFANA_PORT` are Compose-level settings in `.env.example`. The backend, Prometheus, and Grafana host ports bind to loopback by default. The production profile additionally requires unique non-placeholder admin, metrics, Grafana and database credentials; `.env.example` is intentionally a development template.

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

- Jobs are committed to PostgreSQL before `202` is returned. PostgreSQL is the durable ledger; Redis holds the due-work index and claim path.
- Enqueue adds the job ID to a Redis sorted set scored by its due timestamp. Workers atomically pop due IDs and then conditionally claim the matching PostgreSQL row, so two workers cannot both own the same live job. The index is rebuilt from PostgreSQL at startup, reconciled periodically, and bypassed by a PostgreSQL `FOR UPDATE SKIP LOCKED` scan when Redis is unavailable. The SQLite fallback uses a compare-and-swap claim.
- Interactive (non-deferred) requests never enter this queue; a Redis outage therefore cannot turn an interactive request into deferred work. Deferrable work remains enqueueable while PostgreSQL is available and is claimed through the fallback path.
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

Every provider call — not only the winner — yields a normalized attempt row with provider, model, attempt number, hedge flag, outcome, latency, input/output/cached tokens, usage-estimated flag, cost, cost source, and `pricing_version` (`2026-12-01`). Failed and cancelled attempts are retained so retries and hedges are visible and spend attributable.

Cost is recorded with explicit provenance:

- `provider_reported` when the upstream supplies a cost;
- `gateway_estimate` when configured per-million-token prices are applied;
- `unavailable` when no price exists.

Provider-reported USD is preserved as reported and clears the gateway pricing version; gateway estimates always carry the version. Cached input tokens are a subset of input tokens and are billed at the full input rate — the gateway does not invent a discount the provider did not report. Costs are estimates, not invoices. The request row, its attempt ledger, response `gateway.cost`, `X-Gateway-Cost-USD`, dashboard, and `/api/admin/costs` expose the same provenance. A cache hit retains the would-be provider cost for savings display but is billable at $0 and has no provider attempt.

The admin cost view supports `window_minutes`, `tenant_id`, `feature`, and `request_class` filters and returns breakdowns by tenant, feature, class, provider, and model. Each row carries request volume, tokens, billable cost, and cache savings; the request ledger is one click away with the same filters. The tenant-facing `GET /v1/usage` exposes the same attribution without crossing tenant boundaries.

Tenant budgets default to $5/day and $50/month. Admission works against the PostgreSQL request ledger rather than Redis counters:

1. A per-tenant advisory lock serializes concurrent admissions (a per-event-loop async lock on SQLite).
2. Expired holds are removed, committed request cost in the current day/month window is summed, and unexpired `budget_holds` for the **same scope** are added.
3. A conservative worst-case bound is reserved before the first upstream call: request bytes plus `max_tokens`/context window at the highest eligible price, multiplied by the maximum possible attempts plus the two sides of a possible hedge.
4. The parent request is flushed before attempt rows are written, then holds are released and the request/attempt rows commit together; the recorded cost is the spend.

Budgets can be set for the tenant and independently for a feature through `PATCH /api/admin/tenants/{tenant_id}` and `PUT /api/admin/tenants/{tenant_id}/features/{feature}` (delete the feature row with `DELETE` to fall back to the tenant budget). Feature holds are filtered by feature, so one feature cannot consume another feature's reservation capacity. An omitted `feature` is normalized to `default`, so a budget on `default` consistently covers unattributed traffic at both admission and spend time. Both scopes use the same PostgreSQL tenant lock, so concurrent admissions cannot both pass the last unit of headroom. Billable totals include winner, retry and hedge usage, not just the winning attempt.

When a limit is reached the gateway returns `402 budget_exceeded` with scope, feature, limit, spend, and active reservations. Cache hits do not spend. Budgets are per tenant/feature, not per API key. Flushing Redis cannot reset spend or limits. The admission decision happens before upstream admission, but it is a gateway guard, not a provider-side financial cap.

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
| Queue depth, retries and Redis-index depth | `shg_queue_depth`, `shg_queue_enqueued_total`, `shg_queue_retries_total`, `shg_queue_redis_due` |
| Tokens, estimated cost | `shg_tokens_total`, `shg_estimated_cost_usd_total` (cache hits are counted as savings, not spend) |
| Inflight, rate-limited, budget-rejected | `shg_inflight_requests`, `shg_rate_limited_total`, `shg_budget_rejected_total` |

`/metrics` is scraped by the provisioned Prometheus service. It exposes aggregate counters, bounded labels, and latency histograms, never prompts, API keys, or response bodies. Feature and request-class dimensions are not Prometheus labels because they are tenant-defined and can grow without bound; the dashboard queries them from PostgreSQL. Set `SHG_METRICS_TOKEN` to require `Authorization: Bearer <token>` or `X-Metrics-Token: <token>`; either valid credential is accepted. The Compose Prometheus entrypoint renders the token into a protected `credentials_file`, so the scrape continues to work when the token is set. The Compose reference **requires** a non-empty metrics token; a standalone development process treats an unset token as unauthenticated, which is not a production configuration. nginx does not proxy `/metrics`, and the backend, Prometheus, and Grafana host ports bind to `127.0.0.1`; any multi-host or public deployment must set the token and restrict the scrape path. Grafana is provisioned with the `Self-Healing LLM Gateway` dashboard (dashboard UID `shg-overview`) and two datasources: Prometheus for request rate by provider, error ratio, p50/p95/p99 latency, breaker state, failovers/retries, cache events, queue depth, tokens and estimated cost, plus PostgreSQL for cost per hour by tenant and by feature. The PostgreSQL `requests` ledger is the source of truth for tenant/feature attribution; feature is coalesced to `default` when empty. All 14 panels are queried through the Grafana datasource API by `node scripts/verify_grafana_panels.mjs`; the latest frame counts are recorded in `docs/grafana-panel-verification.json`.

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
# Tests need Redis for shared state; SQLite is the default test database.
docker run --rm -d --name shg-test-redis -p 6379:6379 redis:7-alpine

cd backend
pytest -q
ruff check app tests
ruff format --check app tests
mypy app

cd ../frontend
npm ci
npm test
npm run test:e2e:install
npm run test:e2e
npm run build

cd ..
docker compose config --quiet
docker compose build
```

Current verification results:

- `250 passed in 149.37s` on SQLite with Redis DB 15 for shared gateway state.
- `250 passed in 230.92s` against PostgreSQL 16 with the same suite and a dedicated test database.
- `ruff check app tests`: all checks passed; `ruff format --check app tests` passes.
- `mypy app`: success, no issues in the CI scope.
- 4 frontend unit tests pass (`vitest run`); the committed 6-test Playwright suite passes. The production build succeeds. `npm audit` reports 0 vulnerabilities.
- Compose: config valid, both images build. The isolated **v1.5.0 production profile** started on fresh volumes, applied every migration through `c2a4e6f8b901`, returned `/healthz: 200` with version `1.5.0` and `/readyz: 503` before provider registration, then `/readyz: 200` after an enabled provider was added. The API worked through nginx, the ledger returned the request with `pricing_version=2026-12-01`, unauthenticated `/metrics` returned `401` and a token request `200`, nginx `/metrics` returned `404`, Prometheus was `up`, Grafana was healthy and all 14 panels returned data. The backend ran non-root `gateway` and the frontend used the unprivileged nginx image (UID 101); all services used `no-new-privileges`, memory/CPU limits and `unless-stopped`. See `docs/evidence/production-profile-20261130T041239Z.json`.
- Alembic: a fresh PostgreSQL database upgrades through `c2a4e6f8b901` (head) and `alembic check` reports `No new upgrade operations detected`; the populated migration tests upgrade, downgrade, and re-upgrade while preserving rows.
- Grafana: all 14 panels returned data through `/api/ds/query`; panel 13 (cost/hour by tenant) and panel 14 (cost/hour by feature) returned PostgreSQL attribution rows. The verifier is `scripts/verify_grafana_panels.mjs`; retained v1.4 production result: `docs/evidence/grafana-production-20261129T234645Z.json`. The v1.5 production-profile smoke re-checked Grafana health, not every panel.
- Provider validation returns distinct `openai`, `anthropic`, and `gemini` families for the three LiteLLM rows and reports missing credentials without leaking values. Mocked adapter tests cover auth failure, 429, timeout, malformed output, and outage. **Live commercial-provider verification was BLOCKED/NOT RUN**: no `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `GEMINI_API_KEY` was available, and no mock result is presented as a live pass. See [`docs/live-provider-smoke.md`](docs/live-provider-smoke.md).

The suite covers rolling-health percentile/expiry/concurrency/multi-worker behavior, threshold and per-provider breaker policy, half-open probes and recovery, request-class file validation/persistence/cache behavior, class-aware ordering and retries, opt-in hedging and loser accounting, attribution/cache savings/tenant isolation, retries and failover, cache eligibility, atomic tenant/feature budget admission, concurrent feature isolation, per-attempt accounting for success/failure/streaming/cancellation, streaming success usage/cost, idempotency, PostgreSQL-backed deferred queue success/dead-letter/retry/lease fencing/depth races, Redis due-index claims by two concurrent workers, API validation and error envelopes, chaos injection/clearing, authentication, admin analytics, provider configuration and credential-presence validation, CORS env parsing, production secret rejection, and populated v1.0.1/v1.1.0 migration paths. CI runs Ruff, MyPy, the full backend suite on SQLite and PostgreSQL 16, frontend unit tests, Playwright browser interaction tests, the frontend production build, and Compose configuration checks. The live provider smoke test is opt-in/manual and is never a substitute for the mock suite. See [`docs/testing.md`](docs/testing.md) for exact commands and mock-versus-live boundaries.

## 20. Benchmarks

### v1.5.0 measurements

One Windows 11 workstation (Intel i7-13700F, 16 cores / 24 threads, 31.7 GiB RAM),
one Uvicorn worker, PostgreSQL 16, Redis 7 and the deterministic mock fleet.
Canonical run: `workstation-v1.5.0-isolated`,
`benchmarks/results-v2/loadtest-20261130T033606Z.json`. The host was not quiet;
the v1.4.0 table below is retained as historical context and is not a clean A/B.

| Scenario | Requests | Concurrency | RPS | p50 | p95 | Success |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Normal | 180 | 16 | 15.99 | 906.68 ms | 1,107.71 ms | 100% |
| Degraded primary (50% errors) | 180 | 16 | 15.88 | 922.97 ms | 1,200.76 ms | 100% (4 failovers) |
| Primary hard-down (100% errors) | 100 | 16 | 15.02 | 918.23 ms | 1,220.84 ms | 100% (7 failovers) |
| Upstream rate-limit failover | 60 | 8 | 16.88 | 445.42 ms | 594.07 ms | 100% |
| Timeout failover | 40 | 4 | 11.81 | 240.64 ms | 687.73 ms | 100% |
| All providers down | 20 | 4 | 10.80 | 218.79 ms | 928.93 ms | Expected 8×500, 12×503 |
| SSE streaming | 40 | 8 | 15.58 | 458.85 ms | 614.39 ms | 100%; TTFT p50 205.14 ms |
| Error-rate breaker | 20 | n/a | n/a | n/a | n/a | Opened; 20/20 served by secondary |
| p95-latency breaker | 20 | n/a | n/a | 881.20 ms | 911.60 ms | Opened at p95 792.19 ms |
| Half-open recovery | 2 probes | n/a | n/a | n/a | n/a | Probe 1 half-open, probe 2 closed |
| Hedged (100 ms) vs sequential | 8 each | n/a | n/a | 348.70 / 1,106.73 ms | 363.51 / 1,128.85 ms | 100% |
| Request-class routing | 30 (6/class) | sequential | n/a | n/a | n/a | 100%, intended provider |
| Attribution/cost filters | 5 | 1 | n/a | n/a | n/a | Accuracy 1.0 |
| Cache (39 identical) | 40 | 1 | 42.55 | 19.75 ms | 22.10 ms | 97.5% hits |
| Deferred queue | 30 | 30 accepted | 48.14 accept | n/a | n/a | 30/30 drained, 0 dead |
| Deferred recovery | 12 | 12 accepted | n/a | n/a | n/a | 12/12 drained, 0 dead |
| Idempotency | 2 concurrent + replay | n/a | n/a | n/a | n/a | 200/409, replay 200, mismatch 422 |
| Tenant RPM (5) | 20 | 20 | n/a | n/a | n/a | 5×200, 15×429 |
| Concurrent tenant budget | 20 | 20 | n/a | n/a | n/a | 2×200, 18×402 |
| Two tenants | 40 each | 40 total | 11.94 / 27.71 | n/a | n/a | 100%, no leak |
| Healthy recovery | 40 | 8 | 13.61 | 522.65 ms | 623.49 ms | 100% |

Sustained: **5,000/5,000** succeeded at concurrency 64 over 326.938 s
(15.29 rps; p50 4,168.13 ms, p95 4,642.85 ms). This is a sustained total, **not**
5,000 simultaneous connections. A replicate under heavier host contention
(`loadtest-20261130T042432Z.json`) also returned 5,000/5,000 at 12.73 rps and
p50 5,005.45 ms; it is retained, not hidden. The earlier v1.4.0 run reached
23.16 rps in a quieter window, so this table does not support a regression or
improvement claim.

The separate connection ramp opened 5,000 raw TCP sockets before sending and
completed 5,000/5,000 HTTP 200 with peak active 5,001; p50 TTFB was 64.90 s at
5,000. It used a 6,000 limit, 60/20 pool, 180 s pool timeout, disabled latency
breaker and an unbudgeted tenant. See
[`docs/connection-ramp-v1.5.md`](docs/connection-ramp-v1.5.md).

The separate gateway-overhead probe measured client-visible overhead at p50
**58.99 ms**, p95 **77.58 ms**, with server thread CPU p50 **19.22 ms** and
PostgreSQL commit p50 **31.91 ms** wall / 2.56 ms CPU. The sub-10 ms target is
**not met**; the durability tradeoff is explicit. See
[`docs/performance-overhead-v1.5.md`](docs/performance-overhead-v1.5.md).

Raw 24-entry output: [`loadtest-20261130T033606Z.json`](benchmarks/results-v2/loadtest-20261130T033606Z.json);
full method and per-scenario caveats: [`benchmarks/RESULTS-v1.5.md`](benchmarks/RESULTS-v1.5.md).

### v1.5.1 reliability measurements

- **A10 overhead investigation:** the v1.5.1 baseline was p50 54.49/54.48 ms and
  p95 71.54/68.25 ms, only a few milliseconds below the v1.5.0 canonical 58.99/77.58
  ms under different host contention; the final post-revert runs were p50
  51.88-55.21 ms. A UUID/index experiment produced one 35.61 ms run but did not
  reproduce over six runs and was reverted; disabling the queue did not help. The
  direct PostgreSQL commit floor was 1.687 ms p50, while the gateway's durable
  commit remained ~20-40 ms. The sub-10 ms target is still **unmet**. See
  [`docs/performance-overhead-v1.5.md`](docs/performance-overhead-v1.5.md).
- **A9 service capacity:** run 4 completed 100% of requests at concurrency
  1/4/16/32/64 and at c16 with 50% primary errors. SQLAlchemy checkout p95 rose
  from 2.49 ms at c1 to 55.28 ms at c16, 442.00 ms at c32 and 626.19 ms at c64,
  where the pool reached 30 checked out + 20 overflow with no checkout timeout.
  A separate c32 degradation level failed at 55.68% because fallback latency
  breakers also opened; that failed run is retained. Throughput was host-
  contended and is not production capacity. See
  [`docs/service-capacity-v1.5.md`](docs/service-capacity-v1.5.md).
- **A14 alerting:** all six real rules were driven through condition, pending,
  `for:`, firing, delivery, clear, inactive and resolved; the critical rule used
  `/critical`, the others `/alerts`, and a four-alert circuit group exercised
  grouping. A separate direct API probe proved silence expiry and repeat, then
  restored the 1 h config. Live paging/escalation remains external. See
  [`docs/alerting.md`](docs/alerting.md).
- **A13 HA:** three VirtualBox guests now exercise automatic Patroni promotion,
  Redis Sentinel quorum loss, dual HAProxy/keepalived, etcd mTLS, host-API
  fencing of an unreachable primary, encrypted off-host PITR and gateway mTLS
  rotation. A13 remains **PARTIAL**: all guests share one physical Windows host,
  the fence is not managed power/STONITH, and the archive is not off-site. See
  [`docs/independent-host-validation.md`](docs/independent-host-validation.md).
- **A12 live providers:** still **BLOCKED BY EXTERNAL PREREQUISITE**; no funded
  OpenAI/Anthropic/Gemini credential is present. Mocked adapter tests cover auth,
  timeout, rate limit, server error, malformed output and usage provenance, but
  they are not a live pass. See
  [`docs/live-provider-smoke.md`](docs/live-provider-smoke.md).

### v1.4.0 measurements (historical)

These are **v1.4.0 measurements** from the same workstation and mock fleet. They use the committed [`benchmarks/loadtest.py`](benchmarks/loadtest.py) harness. The v1.3.0 table used two workers, so throughput is **not directly comparable**; behavior is.

| Scenario | Requests | Concurrency | RPS | p50 | p95 | Success |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Normal | 180 | 16 | 26.08 | 498.98 ms | 1,133.55 ms | 100% |
| Degraded primary (50% errors) | 180 | 16 | 27.31 | 538.66 ms | 799.80 ms | 100% |
| Primary hard-down (100% errors) | 100 | 16 | 23.60 | 592.70 ms | 945.56 ms | 100% |
| Upstream rate-limit failover | 60 | 8 | 28.46 | 233.59 ms | 466.20 ms | 100% |
| Timeout failover | 40 | 4 | 12.96 | 204.07 ms | 671.43 ms | 100% |
| All providers down | 20 | 4 | 15.94 | 110.30 ms | 640.02 ms | 0% (8 x 500, 12 x 503) |
| SSE streaming | 40 | 8 | 14.35 | 481.21 ms | 839.44 ms | 100% |
| Error-rate breaker | 20 | n/a | n/a | n/a | n/a | 100% |
| p95-latency breaker | 20 | n/a | n/a | 844.85 ms | 882.92 ms | 100% |
| Half-open recovery | 2 probes | n/a | n/a | n/a | n/a | 100% |
| Hedged (100 ms) vs sequential | 8 each | n/a | n/a | 327.31 / 1,068.76 ms | 354.76 / 1,086.12 ms | 100% |
| Request-class routing | 30 (6/class) | sequential | n/a | n/a | n/a | 100% |
| Attribution/cost filters | 5 | 1 | n/a | n/a | n/a | 100% |
| Cache (39 identical) | 40 | 1 | 37.18 | 18.57 ms | 56.29 ms | 97.5% hits |
| Deferred queue | 30 | 30 accepted | 44.37 accept | n/a | n/a | 30/30 drained |
| Deferred recovery | 12 | 12 accepted | n/a | n/a | n/a | 12/12 drained |
| Idempotency | 2 concurrent + replay | n/a | n/a | n/a | n/a | 200/409, replay 200, mismatch 422 |
| Tenant RPM (5) | 20 | 20 | n/a | n/a | n/a | 5 x 200, 15 x 429 |
| Concurrent tenant budget | 20 | 20 | n/a | n/a | n/a | 3 x 200, 17 x 402 |
| Two tenants | 40 each | 40 total | 15.37 / 20.32 | n/a | n/a | 100%, no leak |
| Healthy recovery | 40 | 8 | 26.63 | 269.55 ms | 373.42 ms | 100% |

Sustained: **5,000/5,000** succeeded at concurrency 64 over 215.852 s (23.16 rps; p50 2,696.89 ms, p95 3,377.83 ms). This is a sustained total, **not** 5,000 simultaneous connections. The concurrency ramp peaked near 22–23 rps and queued latency rose with concurrency (c64 p50 2,637 ms); one backend process was CPU-saturated. A separate idle probe measured gateway overhead (client wall minus winning attempt) at p50 62.56 ms and p95 110.26 ms; the sub-10 ms target was **not met**. A separate two-process probe succeeded 80/80 with identical primary health sample counts (135/135, delta 0), proving same-host shared state, not multi-host HA.

The hedge run cut p50 by 741.45 ms but cost **less** than the slow primary in that pricing/cancellation case because the cheaper secondary won and the cancelled primary was charged input-only; the harness records this rather than claiming a fixed cost multiple.

Raw 24-entry output: [`loadtest-20261129T233820Z.json`](benchmarks/results-v2/loadtest-20261129T233820Z.json); full method, per-scenario caveats and reproduction: [`benchmarks/RESULTS-v2.md`](benchmarks/RESULTS-v2.md). Historical v1.0.1, v1.1.0, v1.2.0 and v1.3.0 results remain under `benchmarks/results/` and `benchmarks/RESULTS.md` for behavioral comparison only.

## 21. Operations, limitations, and license

**Operator actions**

- Inspect providers, breaker state, recent requests, errors, and queue depth in the dashboard or admin API.
- Reset a breaker only after confirming the provider recovered: `POST /api/admin/breakers/{provider}/reset`.
- Retry a dead queue job after fixing the cause: `POST /api/admin/queue/{job_id}/retry`.
- Clear injected chaos with `DELETE /internal/chaos/{provider}`; chaos is test-only and authenticated.
- Run `alembic upgrade head` before deploying a new backend version. The Compose command does this automatically.
- Scale the backend horizontally: Redis shares breaker/rate-limit/cache state and the queue due index, while PostgreSQL leases/fencing and `SKIP LOCKED` remain the durable source of truth.

**Known limitations**

- The demo fleet uses deterministic mock providers. No commercial model output is claimed, and costs are estimates.
- Live commercial-provider verification is **BLOCKED/NOT RUN**: no OpenAI, Anthropic, or Gemini credential was available on the verification machine. The three LiteLLM rows are real configurations but were only structurally validated and exercised through mocked HTTP tests. A live smoke run needs credentials in the backend environment and, for the manual workflow, repository secrets.
- A fresh production database has no providers. `/readyz` stays `503` until one is registered, so the first Compose boot must register a provider before starting the edge; use [the production guide](docs/production-deployment.md) rather than `docker compose up --wait`.
- Provider configuration is database/seed-driven plus `POST /api/admin/providers` and `PATCH /api/admin/providers/{name}`; the dashboard remains read-only for providers and there is no provider CRUD form yet.
- The cache is exact-match only. There is no semantic cache, and requests with unspecified temperature are deliberately bypassed.
- Streaming has no cross-provider replay once bytes have been sent; failover is decided before the stream commits. Streaming requests reject idempotency keys because a partially delivered stream cannot be replayed safely.
- Deferred delivery is at-least-once. A worker paused past its lease can repeat an upstream call even though token fencing prevents it from overwriting the newer database result. Provider-side idempotency is not available for every adapter.
- Budgets are admission guards, not hard financial caps. A provider can report more tokens or a higher cost than the reserved bound, and an individual crash between the provider call and the ledger commit can lose that spend.
- A standalone development process leaves `/metrics` unauthenticated when `SHG_METRICS_TOKEN` is unset. The production profile and Compose reference require the token and keep `/metrics` off nginx; any other deployment must do the same.
- Prompt-injection/content controls and per-user RBAC are out of scope; use a dedicated policy layer if required.
- The dashboard stores the admin key in browser `sessionStorage` for the session; it is not a full SSO/RBAC console.
- Local benchmark numbers reflect one machine and the mock fleet; they should not be extrapolated to provider throughput.
- A cache hit reports `provider=cache` for the serving path. The original upstream provider/model remains in the ledger but is not returned as the current provider.
- The Compose demo seeds a high demo-tenant rate limit (`100000`/min) so recordings and benchmarks can generate traffic; production defaults remain `SHG_DEFAULT_RATE_LIMIT_RPM`.
- Hedging is opt-in per request class and can add a second billable call. Both calls are accounted, but a provider charge already made cannot be recovered.
- Another worker can use a request-class policy for up to five seconds after an update; see [`docs/limitations.md`](docs/limitations.md) for these and other boundaries.

**License**

Apache License 2.0. See [LICENSE](LICENSE).

Additional documentation: [production deployment](docs/production-deployment.md), [architecture](docs/architecture.md), [API reference](docs/api.md), [request classes and hedging](docs/request-classes-and-hedging.md), [deferred queue](docs/deferred-queue.md), [Grafana](docs/grafana.md), [testing](docs/testing.md), [limitations](docs/limitations.md), [live provider smoke](docs/live-provider-smoke.md), [connection ramp](docs/connection-ramp-v1.5.md), [gateway overhead](docs/performance-overhead-v1.5.md), [HA/TLS/recovery](docs/ha-tls-recovery.md), [alerting](docs/alerting.md), [v1.3.0 requirements audit](docs/v1.3.0-requirements-audit.md), [v1.5.1 traceability](docs/v1.5.0-requirements-traceability.md), [v1.5.1 evidence provenance](docs/evidence/v1.5.1-provenance.md), [historical v1.4.0 traceability](docs/v1.4.0-requirements-traceability.md), [security policy](SECURITY.md), [contributing](CONTRIBUTING.md), and [changelog](CHANGELOG.md).
