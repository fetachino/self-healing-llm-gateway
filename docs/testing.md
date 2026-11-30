# Testing, browser checks and demo evidence

## Backend

```bash
cd backend
pytest -q                         # SQLite; requires the test Redis or a local Redis
ruff check app tests
ruff format --check app tests
mypy app
```

PostgreSQL path (the schema and concurrent queue paths are exercised by the
same suite):

```bash
SHG_TEST_DATABASE_URL=postgresql+asyncpg://gateway:gateway@localhost:55432/gateway_test \
  pytest -q
```

Redis integration and multi-worker tests use `SHG_TEST_REDIS_URL` when set.
The default test database is a throwaway SQLite file; no developer database is
modified.

Coverage relevant to this release:

- request-class file parsing, validation, replace/no-replace, restart and
  fresh-worker reads;
- hedge opt-in, first-valid-response, loser accounting, detail trace and
  both-fail behavior;
- these queue behaviors: durable enqueue, Redis due index, atomic claim,
  fallback claim during a Redis outage, retry/backoff scheduling, dead-letter
  after the attempt budget, and two concurrent workers producing one winner;
- populated v1.1.0 migration to head, downgrade and re-upgrade;
- per-attempt accounting for success, failure, streaming success, streaming
  cancellation, retries and hedges;
- tenant and feature budget admission, concurrent feature isolation, worst-case
  attempt reservation and same-scope holds;
- production secret/CORS validation, provider credential presence and Compose
  hardening assets;
- SQLAlchemy pool checkout timing/timeout counters and live checked-out/size/
  overflow gauges, including a saturated fake pool;
- tenant creation initializing both budget-rejection label series at zero, so
  the first real rejection is observable through increase()/rate();
- existing rolling-health, breaker, class ordering, attribution, streaming,
  cache, idempotency and tenant-isolation suites.

The v1.5.1 final run recorded `250 passed in 149.37s` on SQLite and
`250 passed in 230.92s` against PostgreSQL 16. Ruff check/format pass and MyPy
reports no issues in the CI scope. The suite includes the pool-instrumentation
and budget-series tests added in this pass.

## Frontend

```bash
cd frontend
npm ci
npm test                 # Vitest component tests
npm run test:e2e:install # once, installs Chromium
npm run test:e2e         # Playwright dashboard interactions
npm run build
```

The Playwright suite starts the Vite dev server itself. It mocks the backend
HTTP API with Playwright routes; it does not need PostgreSQL, Redis or a
commercial provider key. It covers:

- login rejection and successful entry;
- dashboard load and navigation;
- provider, request-class and tenant filters;
- request search, drill-down and the detail drawer;
- cost/usage windows and feature/tenant filters;
- loading skeleton, empty state, error state and retry;
- unauthorized fail-closed behavior;
- tenant isolation in the rendered request list.

The mocks are a UI contract test, not evidence that the live backend is
healthy. CI installs Chromium and runs the suite; a failure uploads the
Playwright traces/screenshots.

## Live provider smoke

`scripts/live_provider_smoke.py` is opt-in and makes real billable calls. It is
never part of pull-request CI. See
[`live-provider-smoke.md`](live-provider-smoke.md) for the exact variables,
assertions, cost bound and outcome classification. The envelope validation is
also covered without credentials by `tests/unit/test_live_smoke_validation.py`.
This release records **BLOCKED/NOT RUN** because no provider credential was
present. No live model response, latency or invoice is claimed. The three
LiteLLM configurations are structurally tested only; the mock suite is not a
live-provider pass.

## Compose and monitoring

```bash
docker compose config --quiet
docker compose build backend frontend
docker compose up -d postgres redis backend
# register and enable a provider before readiness, then:
docker compose up -d frontend prometheus grafana
curl -fsS http://localhost:8000/readyz
curl -fsS http://localhost:8000/metrics -H "Authorization: Bearer $SHG_METRICS_TOKEN"
node scripts/verify_grafana_panels.mjs
```

The development Compose stack seeds mock providers and can use `up --wait`.
The production profile deliberately has no provider on a fresh database, so
`/readyz` remains `503` until one is registered; do not use `up --wait` for
that first boot. See [`production-deployment.md`](production-deployment.md).

The Grafana verifier queries every panel through Grafana's API and fails if a
panel returns an error or no frames. Rate panels need at least two scrape
intervals, and the failover/retry panels use `vector(0)` so they render zero
before the first event. See [`grafana.md`](grafana.md).

## Reliability measurement drills

These write raw JSON under `docs/evidence/` and are not part of the fast unit
suite. Run them against a deliberate Compose stack, never production.

```powershell
# Real Prometheus rule -> Alertmanager -> receiver -> resolved
& backend\.venv\Scripts\python.exe scripts\alert_lifecycle.py

# Closed-loop service capacity, normal and 50% provider degradation
& backend\.venv\Scripts\python.exe benchmarks\service_capacity.py --duration 10

# Direct PostgreSQL commit floor and WAL attribution
& backend\.venv\Scripts\python.exe scripts\db_commit_probe.py
& backend\.venv\Scripts\python.exe scripts\db_wal_probe.py --requests 30

# Single-request overhead, with Server-Timing phases
& backend\.venv\Scripts\python.exe scripts\gateway_overhead_probe.py --requests 60
```

Map `SHG_API_KEY` (or `SHG_BOOTSTRAP_API_KEY`), `SHG_ADMIN_API_KEY` and
`SHG_CHAOS_API_KEY` from the local `.env`; never paste keys into a command that
is captured in evidence. The alert drill waits for real Prometheus
pending/firing and cleanup. The capacity drill creates and deactivates a
temporary unbudgeted tenant and disables cache. The commit/WAL probes run inside
the backend container because PostgreSQL is not published to the host. See
[`alerting.md`](alerting.md), [`service-capacity-v1.5.md`](service-capacity-v1.5.md)
and [`performance-overhead-v1.5.md`](performance-overhead-v1.5.md) for the
method and limitations.

## Recovery demo

The short interactive recovery demo is the primary demonstration. It is built
with Playwright against the running stack, with a visible pointer/click
indicator and real dashboard clicks. It shows healthy traffic, chaos-induced
primary degradation, breaker opening, failover, dashboard change, half-open
probes, breaker closing and traffic returning to the primary. The longer 5:18
walkthrough remains a separate, clearly labeled supplementary recording.
The transcript, poster and exact duration are in
[`demo-recovery-transcript.md`](demo-recovery-transcript.md) and the release
notes.

A static screenshot or a post-hoc slideshow is not a substitute for the
interactive recording. If the environment cannot record one, the repository
must mark it unrecorded and provide the reproduction script rather than claim
a video exists.
