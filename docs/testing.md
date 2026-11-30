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
- existing rolling-health, breaker, class ordering, attribution, streaming,
  cache, idempotency and tenant-isolation suites.

The v1.5.0 final run recorded `243 passed in 144.77s` on SQLite and
`243 passed in 224.54s` against PostgreSQL 16. Ruff check/format pass and MyPy
reports no issues in the CI scope. The suite was run again after the operator
health-reset, auth-throttle and unbudgeted-transaction fixes; those tests are
part of the 243, not a separate manual check.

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
