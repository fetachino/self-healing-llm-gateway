# Changelog

All notable changes to this project are documented here. The format follows Keep a Changelog; versions use semantic versioning.

## [Unreleased]

### Added

- `scripts/alert_lifecycle.py` and `scripts/alert_six_rules.py`: real alert-lifecycle drills that drive gateway conditions through Prometheus pending/firing, the configured `for:` duration, Alertmanager delivery, recovery and a resolved notification. The six-rule drill records `direct_alertmanager_api_post: false`; the older direct API drill remains separate.
- `scripts/alert_repeat_probe.py`: a labelled direct Alertmanager v2 API probe for silence expiry and repeat delivery with a temporary 15 s repeat interval, followed by config restoration to 1 h.
- SQLAlchemy pool checkout telemetry: `shg_db_pool_checkout_seconds`, checkout timeouts, connection creation/invalidation, and checked-out/size/overflow gauges. The capacity benchmark now computes per-level quantiles from cumulative-bucket deltas.
- `benchmarks/service_capacity.py`: closed-loop staged-concurrency measurement with complete-request success, status/error distribution, p50/p95/p99, timeouts, transport failures, provider degradation, container CPU/memory, PostgreSQL activity/lock waits, Redis stats and queue depth. It deliberately does not reuse the 5,000-socket result as throughput evidence.
- `scripts/db_commit_probe.py` and `scripts/db_wal_probe.py`: direct PostgreSQL commit-floor and WAL-attribution probes for the A10 investigation. `scripts/gateway_overhead_probe.py` now records the short Git commit and a dirty marker.
- Provider adapter evidence for OpenAI cached tokens/provider-reported cost, Anthropic cache-read fallback and LiteLLM hidden `response_cost`, plus a bounded live-smoke preflight that rejects non-positive, over-$0.10 or worst-case-over-budget requests before any network call.

### Changed

- Documentation now distinguishes real rule lifecycle from direct Alertmanager v2 API posting, connection attainment from service capacity, and single-host HA simulation from multi-host failover. All six real rule lifecycles, grouping and a separate silence-expiry/repeat probe are recorded; the repeat probe bypasses Prometheus evaluation. The c32 degradation variant failed because fallback latency breakers opened and is retained as a failed experiment. No automatic PostgreSQL/Redis promotion, Sentinel, fencing or internal mTLS is claimed.
- The `Server-Timing` integration test now explicitly disables timing and restores the original setting, so a developer `.env` that enables timing cannot make the opt-in test order-dependent. This is test isolation, not a runtime behavior change.
- The alert lifecycle probe now measures resolved delivery from the condition-clear point, not from the later inactive observation. The earlier `183608Z` file is retained, and `194400Z` records separate `inactive_to_resolved_s` (0.03 s) and `clear_to_resolved_s` (60.22 s) fields.

### Not changed

- The A10 UUID/index experiment was reverted after it failed to reproduce; no accounting, idempotency, security or transaction-durability behavior was weakened, and sub-10 ms remains unmet.

### Verification

- Evidence is recorded under `docs/evidence/` for all six alert lifecycles, grouping, repeat/silence expiry, four service-capacity runs (including the failed c32 degradation), direct commit floor, WAL delta and all overhead runs. Base commit and SHA-256 manifest: `docs/evidence/v1.5.1-provenance.md`.
- SQLite: 250 passed in 149.37 s. PostgreSQL 16: 250 passed in 230.92 s. Ruff, MyPy, 4 Vitest tests, 6 Playwright tests, production build, npm audit (0), Alembic check, base/HA Compose validation, `promtool` (6 rules) and the 27-check application smoke pass.

## [1.5.0] - 2026-11-30

### Added

- Per-phase request timing through `Server-Timing` and the `shg_gateway_phase_*` Prometheus histograms, recording both wall time and thread CPU for auth, budget admission/accounting, provider time, persistence and serialization. Disabled by default with `SHG_REQUEST_TIMING_ENABLED`; the probe in `scripts/gateway_overhead_probe.py` documents the method and its upper-bound caveat.
- A local HA/TLS reference stack under `deploy/ha`: HAProxy active `/readyz` checks, a TLS listener, unprivileged frontend/backend containers, two independently named gateways, loopback-only stats, and an executable `scripts/ha_drill.py`. Responses can carry the optional `X-Gateway-Node` header from `SHG_NODE_NAME` for attribution; it is not an authorization input.
- Alertmanager and webhook receiver assets plus `scripts/alerting_e2e.py`, which delivers all six rules through the Alertmanager v2 API and verifies labels, severity routing, resolution, silence suppression and receiver-down failure counting.
- Raw-socket `benchmarks/connection_ramp.py` for genuine simultaneous-connection testing independent of the HTTPX 128-connection ceiling. Evidence records opened sockets, HTTP 200 count, peak active requests, TTFB and per-container samples.
- Operator endpoint `POST /api/admin/providers/{name}/health/reset` to clear both the rolling health window and the breaker state before a drill or benchmark. It is audited as `health.reset`.
- Optional `SHG_NODE_NAME` and `SHG_DB_POOL_TIMEOUT` settings, plus repeated health reset in the benchmark reset path and Git provenance in every raw benchmark file.

### Changed

- The v1.5 benchmark uses 32-128 request warmup at the target concurrency, records the short Git commit with a `-dirty` marker, and resets both health and breaker state between scenarios. The suite still has 24 entries; `multi_worker_consistency` remains skipped unless `SHG_WORKER_BASE_URLS` is supplied.
- Version bumped to 1.5.0 in the application, backend package, frontend package and lockfile.
- The README now leads with the v1.5.0 test, production, benchmark and connection-ramp results while retaining the v1.4.0 tables as historical context.

### Fixed

- The unbudgeted auth/budget path left an empty read transaction open while the upstream call was in flight, pinning a PostgreSQL connection and exhausting the pool during the 2,048- and 5,000-connection ramps. It now rolls the read transaction back before provider admission; a regression test covers the pool behavior.
- Auth last-used metadata was written on every request, producing avoidable database writes under load. Writes are throttled in-process for 300 seconds per key; the auth context is constructed before the rollback so request handling does not lose it.
- Readiness checks are bounded for both PostgreSQL and Redis, so a dead dependency returns 503 promptly instead of hanging. The 2,048- and 5,000-connection drills also exposed that the default 1,000-connection admission limit correctly rejects overload with 503; the passing runs explicitly raise it rather than treating the guard as a defect.
- The bootstrap-tenant integration test no longer assumes the development tenant name, and the deployment-asset tests assert the actual Alertmanager receiver and webhook URL.

### Verification

- SQLite: 243 passed in 144.77 s. PostgreSQL 16: 243 passed in 224.54 s. Alembic upgrades to `c2a4e6f8b901` with no schema drift.
- Ruff, MyPy, 4 Vitest tests, 6 Playwright tests, the production frontend build and `npm audit` (0 vulnerabilities) pass. Base and HA Compose configs validate.
- Production profile: PASS, including nginx chat and request ledger, metrics authentication, dashboard, Prometheus, Grafana, Alertmanager and non-root/no-new-privileges hardening (`docs/evidence/production-profile-20261130T041239Z.json`).
- HA/TLS drill: PASS, including plaintext rejection, 6/6 round robin, active removal, 10/10 failover, 6/6 recovery and 0 HTTP 5xx (`docs/evidence/ha-tls-drill-20261130T035000Z.json`).
- Alert delivery: PASS for all six alerts, critical/default routing, silence suppression and receiver-down counting (`docs/evidence/alert-delivery-20261130T035106Z.json`).
- Connection ramp: 7/7 levels attained; 5,000/5,000 HTTP 200 with peak active 5,001 (`docs/evidence/connection-ramp-v1.5-final.json`). Gateway overhead remains tens of milliseconds, not sub-10 ms; PostgreSQL commit dominates (`docs/performance-overhead-v1.5.md`).

### Upgrade notes

- No new database migration: the schema head remains `c2a4e6f8b901`. Run `alembic upgrade head` as usual.
- `SHG_NODE_NAME`, `SHG_REQUEST_TIMING_ENABLED` and `SHG_DB_POOL_TIMEOUT` are optional. Timing adds measurable overhead and is off by default; keep it off for normal production traffic unless diagnosing a latency incident.
- The HA Compose stack uses `SHG_ENVIRONMENT=development` to seed deterministic mock providers and a self-signed local certificate. It is a drill topology, not a production deployment recipe. Production must use real secrets, managed TLS, `SHG_ENVIRONMENT=production`, `SHG_SEED_DEMO_DATA=false`, and a managed PostgreSQL/Redis failover design.
- A9 and A10 remain bounded by the recorded evidence: the 5,000-connection run disables the latency breaker, raises the admission limit and pool, uses an unbudgeted tenant and loopback; the sub-10 ms overhead target was not met. A12 remains **BLOCKED BY EXTERNAL PREREQUISITE** because no live provider credential is present.
## [1.4.0] - 2026-11-29

### Added

- Tenant provisioning and API-key lifecycle: `POST /api/admin/tenants`, key issue/list/revoke endpoints, one-time plaintext key display, and one shared tenant rate-limit bucket so a second key cannot multiply the allowance.
- Prometheus alert rules for client error ratio, open provider breakers, p95 gateway latency, budget rejections, deferred-queue backlog and a traffic-with-no-success condition. Compose mounts and Prometheus loads `docker/prometheus/alerts.yml`; `promtool` validates all six rules.
- Executable PostgreSQL and Redis backup/restore drills under `scripts/`, with timestamped JSON evidence. The PostgreSQL drill restores into a disposable database and verifies every table row count and the Alembic head; the Redis drill restores an RDB snapshot and verifies a sentinel key.
- Single-host resilience drill harness (`scripts/resilience_drills.py`) covering backend restart, Redis interruption and PostgreSQL interruption, with bounded readiness checks and recorded recovery times.
- v1.4 benchmark harness (`benchmarks/loadtest.py`) with 24 scenario entries: normal/degraded/failure/failover, streaming, error-rate and p95 breakers, half-open recovery, hedging, class routing, attribution, cache, deferred queue and recovery, idempotency, tenant rate limits, concurrent budgets, multi-tenant isolation, multi-worker consistency, concurrency ramp, sustained traffic and healthy recovery.

### Changed

- Readiness checks are bounded to two seconds for PostgreSQL and Redis so a dead dependency returns `503` promptly instead of hanging in the connection pool.
- The frontend image now runs `nginxinc/nginx-unprivileged:1.27-alpine` on port 8080 (UID 101) instead of a root nginx master, with the Compose mapping and healthcheck updated.
- Version bumped to 1.4.0 across the application, backend package, frontend package and lockfile.
- CI validates the Prometheus rules with `promtool` and compiles the benchmark and resilience harnesses.

### Fixed

- Idempotency replay returned a cached `200` even when the same key was reused with a different payload. The reservation reason is now checked before replay, so a mismatched payload returns `422 idempotency_key_reused` with no `Idempotency-Replayed` header.
- The readiness endpoint could block indefinitely when PostgreSQL was unavailable; it now fails fast and the database/Redis checks each have an explicit deadline.
- Removed the metrics-auth assumption that `/metrics` is always unauthenticated in tests; the test now sends the configured bearer token when one is set.

## [1.3.0] - 2026-11-29

### Added

- Per-attempt accounting ledger (`provider_attempts`) for every provider call, including failed, cancelled, retry and hedge attempts. Each row records provider/model/attempt, hedge flag, outcome/error class, latency, input/output/cached tokens, estimated-usage flag, provider-reported and gateway-estimated USD, final cost source and `pricing_version`.
- Tenant/feature budgets backed by the PostgreSQL ledger. `PATCH /api/admin/tenants/{id}` updates tenant budgets; `PUT`/`DELETE /api/admin/tenants/{id}/features/{feature}` manages feature budgets; `GET /api/admin/tenants/{id}/budgets` returns tenant and feature spend/reserved/available values.
- Admin provider creation (`POST /api/admin/providers`) with duplicate rejection, credential-environment validation and audit logging. The three LiteLLM definitions for OpenAI, Anthropic and Gemini remain seeded disabled with independent key variables.
- A reproducible 12-scenario benchmark harness covering normal, degraded, hard-down, SSE streaming, error-rate and latency breakers, half-open recovery, request classes, attribution, cache, multi-worker consistency and healthy recovery. Raw JSON and a methodology/results report are committed under `benchmarks/`.
- `.env.production.example` and `docs/production-deployment.md`: strong-secret template, first-boot provider registration order, migration/readiness verification, metrics/Prometheus/Grafana checks, and hardening evidence.
- Production configuration guards reject placeholder/default/short/shared admin, metrics, bootstrap and database credentials; wildcard CORS is rejected. Compose adds required production secrets, `no-new-privileges`, CPU/memory limits, log rotation, a graceful backend stop period and explicit worker count.

### Changed

- Budget admission reserves the worst-case number of attempts plus a possible hedge before upstream admission, records billable winner+retry+hedge spend, and keeps tenant/feature holds separate. Feature holds no longer count against another feature.
- Cost provenance distinguishes `provider_reported`, `gateway_estimate` and `unavailable`; provider-reported USD preserves the reported value, gateway estimates carry `pricing_version=2026-12-01`, and cached input tokens are billed at the full input rate rather than an invented discount.
- Startup seeding is serialised across workers with a PostgreSQL session advisory lock, and the parent request is flushed before attempt/event rows so PostgreSQL foreign keys hold.
- Grafana failover/retry panels return zero instead of an empty frame before the first event.
- README now carries current 12-scenario measurements, production evidence, exact test counts and an explicit **BLOCKED/NOT RUN** live-provider status.
- README now opens with the actual operations homepage instead of the request ledger, followed by the primary recovery drill as an embedded player, the recovery explanation, and six selected feature views before the architecture sections.
- The primary recovery demo was rebuilt at 86.600 s (MP4) / 86.608 s (WebM). It opens on the homepage, shows a real 100% primary error injection, the breaker opening at 10 samples with reason `error_rate_threshold`, secondary failover, a half-open probe at 1/2, the closing probe, restored primary traffic, the failover trace, and Grafana evidence. Every visited page is panned to its lower content and held before returning to the top. The poster is the open-breaker frame, distinct from the homepage image.
- The closing homepage and the embedded player were recollected from the final run: 624 requests, 99 failovers, 100% success, all providers healthy, and every breaker closed.
- The extended 5:18.588 walkthrough remains clearly labelled as supplementary.
- Version bumped to 1.3.0 across the application, backend package, frontend package and documentation.

### Fixed

- Attempt-ledger rows could be inserted before their parent request on PostgreSQL, violating the request foreign key and crashing the backend during benchmark traffic. The request is now flushed first; the post-run integrity check found 540 request rows, 763 attempt rows and zero orphaned attempts.
- Two Uvicorn workers could race the demo seed and fail startup with a duplicate provider key. Startup now holds a PostgreSQL advisory lock, and both workers become ready.
- Concurrent SQLite budget admissions could bind a module-global lock to the wrong event loop. The lock is now per event loop; PostgreSQL continues to use a per-tenant advisory lock.
- Feature budget holds were summed without filtering by feature, so one feature could consume another feature's capacity. The hold query now filters scope/feature, with a regression test.
- Production CORS values supplied as a comma-separated string failed Pydantic's JSON decoding before the validator ran. `NoDecode` now preserves the documented comma-separated format.
- The recording pipeline now starts the drill from a fresh rolling-health window and covers the short browser black frame during route transitions with a still from the live UI, so no blank or loading frame is published.
- A primary failure that arrived before the hedge delay was labelled a hedge even though the secondary was a failover. The ledger now records the retry cost against the failing provider, marks the secondary as a failover, and leaves the winner-only base fields and cached-token count consistent.
- Admin overview/cost attribution could show a synthetic `multiple` provider when retries crossed provider families. The per-attempt ledger now supplies the exact providers, costs and tokens, and the API returns a provider list.
- Streaming admission reserved budget for one attempt, so a pre-first-token failover could exceed the tenant/feature hold. It now reserves the full streaming retry bound before returning HTTP 200.
- Production startup only checked that the `providers` table existed, so an old schema could start and fail later. It now requires all core accounting tables and fails closed with an `alembic upgrade head` instruction.
- Container startup now quotes `SHG_WEB_WORKERS` instead of expanding it as unquoted shell text, and the Grafana entrypoint rejects placeholder, default, short, or empty admin passwords before the service starts.

### Upgrade notes

- Run `alembic upgrade head`. Migration `c2a4e6f8b901` adds `provider_attempts`, request cost/pricing/retry columns, feature budgets and the feature-scoped budget hold columns. It is reversible and was verified from an empty PostgreSQL database and the populated migration path.
- Production now fails fast on weak values. Generate independent admin, metrics, database, Grafana and bootstrap secrets; do not reuse the development `.env.example` placeholders. Compose requires `SHG_METRICS_TOKEN` and uses `SHG_ENVIRONMENT=production` by default.
- A fresh production database has no enabled provider and `/readyz` stays `503` until one is registered. Follow the first-boot order in `docs/production-deployment.md`; do not use `docker compose up --wait` before provider registration.
- The committed benchmark is a mock-fleet, single-workstation capacity/reliability measurement, not commercial-provider latency. Live provider smoke remains opt-in/manual and was **BLOCKED/NOT RUN** here because credentials were absent.

## [1.2.0] - 2026-11-29

### Added

- Production request-class configuration through an optional `SHG_REQUEST_CLASSES_FILE` JSON document. Classes are validated against existing provider rows, support ordered provider preferences, class-local priority/weight, class attempt budgets and hedging, and are upserted at startup. `replace: true` removes classes absent from the file; the default classes are inserted when no file is supplied. Existing class rows and API overrides survive restarts.
- Opt-in hedging for latency-sensitive classes. A primary call starts immediately; a secondary starts after `hedge_delay_ms` if the primary is still running. The first valid response wins, the loser is cancelled where the adapter supports cancellation, streaming bypasses hedging, and both provider calls are cost/token attributed separately. This is disabled by default and requires `hedge_enabled` plus a delay on the class.
- Admin provider configuration endpoint `PATCH /api/admin/providers/{name}` for enablement, priority, weight and timeout. It rejects unknown fields, invalidates the routing cache and writes an audit event. `DELETE /api/admin/request-classes/{name}` removes a class with cache invalidation and audit.
- Redis-backed deferred-work scheduling. PostgreSQL remains the durable ledger; a Redis sorted set holds due job IDs and an atomic pop removes the IDs before a conditional database claim. The worker rebuilds the index from PostgreSQL after a Redis restart, reconciles it periodically, and falls back to a PostgreSQL scan when Redis is unavailable. Retry failures are re-indexed at their jittered due time, and dead-letter jobs leave the index.
- Observable queue retry and Redis-index depth metrics: `shg_queue_retries_total` and `shg_queue_redis_due`.
- `scripts/live_provider_smoke.py` now exercises the real gateway HTTP path instead of calling providers directly. It is opt-in, selects one credentialed LiteLLM provider, temporarily enables it through the admin PATCH endpoint and creates a temporary class, verifies authentication, response/model/usage/cost shape, headers, OpenAI-compatible errors and optional SSE streaming, enforces a cost budget, restores provider state and never prints credentials. A manual `workflow_dispatch` workflow runs it only when an operator supplies secrets; it is never part of pull-request CI.
- Playwright browser interaction tests for login acceptance/rejection, dashboard load, request filters, tenant isolation, empty/loading/error/unauthorized states, cost windows and filters, request drill-down and primary navigation. CI installs Chromium and runs the suite; no commercial provider credentials or backend services are required because the suite uses deterministic API mocks.
- Grafana cost-by-tenant and cost-by-feature panels backed by a provisioned PostgreSQL datasource. All 14 dashboard panels now return real data through Grafana's datasource query API; `scripts/verify_grafana_panels.mjs` checks every panel and records its frames in `docs/grafana-panel-verification.json`.
- Hedge accounting columns and per-attempt `routing_events.is_hedge`, plus class `hedge_enabled` / `hedge_delay_ms` persisted in migration `b7e4c2a9d1f0`.

### Changed

- Version bumped to 1.2.0 across the application, backend package, frontend package and documentation.
- Queue claiming now prefers the Redis due index and falls back to the existing PostgreSQL `SKIP LOCKED` path. The documented guarantee remains at-least-once delivery: fencing protects database state, not duplicate upstream side effects.
- The request-class docs distinguish server-owned defaults, file configuration and API overrides, and clarify that unlisted compatible providers remain failover candidates.
- The README's duplicate overview screenshot was removed; the top image shows the v1.2.0 request ledger and the overview is no longer repeated in the screenshot gallery.
- CI runs the Playwright browser suite and uploads Playwright failure artifacts. The live-provider workflow remains manual and secret-gated.
- The frontend toolchain moved to React Router 7.18.7, Vite 6.4.6 and Vitest 4.1.12; `npm audit` now reports 0 vulnerabilities. The 4 unit tests, 6 browser tests and production build pass on the upgraded toolchain.

### Fixed

- SQLite returns naive UTC queue timestamps; Redis scheduling now normalizes them to UTC instead of interpreting them as local time, which had pushed due jobs hours into the future.
- The Grafana cost SQL no longer adds a second `AS time` alias after `$__timeGroupAlias`, which caused a PostgreSQL syntax error and empty panels. It also sums winner plus hedge cost and excludes cache hits.
- The Grafana container now receives `POSTGRES_PASSWORD`, so the provisioned PostgreSQL datasource authenticates after a Compose recreate.
- Provider admin responses now include the `enabled` field that the PATCH contract returns; the frontend request-class cache is invalidated on updates.
- The Redis due index now pops one ID per claim. Popping a batch and claiming only the first could strand the other due jobs until the next reconciliation pass.
- A fresh production database now bootstraps valid request-class rows without the demo seed; the built-in `interactive` spec previously used an invalid hedge keyword.
- Admin cost/usage breakdowns, budget spend, public request status, deferred envelopes, the dashboard request detail and the Grafana tenant/feature cost panels now include the hedge call's cost and tokens. Cache hits remain excluded from billable cost.
- The README and release page now surface the 87.9-second recovery drill as the primary demo. The stale user-attachment player and jsDelivr link that pointed at the 5:18 walkthrough were removed; the longer walkthrough is a clearly labeled, supplementary link. All documentation screenshots were recaptured from the running v1.2.0 stack.
- The live smoke uses a unique temporary class name and restores provider state even when a check fails.
- Class/hedge persistence and accounting are covered by restart, invalid-file, opt-in, both-fail and fresh-session tests; queue retry/backoff/dead-letter, stranded-claim and concurrent Redis claims have regression tests.

### Upgrade notes

- Run `alembic upgrade head`. Migration `b7e4c2a9d1f0` adds request hedge accounting columns, class hedge configuration, and `routing_events.is_hedge`. It is reversible and is tested from a populated v1.1.0 schema.
- Hedging is opt-in per class and off by default. Enabling it can double provider spend for the hedged window; use it only for latency-sensitive classes and set `hedge_delay_ms` deliberately.
- `SHG_REQUEST_CLASSES_FILE` is optional. Without it, startup inserts the built-in classes only when they are missing. With `replace: true`, classes not present in the file are deleted; review the file before enabling replacement in production.
- Redis is still not the system of record for deferred work. Run PostgreSQL and Redis with their normal durability settings and expect possible duplicate provider calls after a worker crash; jobs are at-least-once, not exactly-once.

## [1.1.0] - 2026-11-29

### Added

- Genuine LiteLLM deployments for three independent provider families: OpenAI (`openai/gpt-4o-mini`), Anthropic (`anthropic/claude-3-5-haiku-latest`), and Gemini (`gemini/gemini-2.0-flash`). Each row has its own model, key environment variable, priority, capability set, and disabled-by-default seed state; startup validation and an opt-in live smoke test report missing credentials without exposing values.
- Request attribution for tenant, feature/application, and request class, with provider, model, token, cost-source, cache-savings, retry, and failover provenance persisted through the request ledger and exposed in `/v1/usage` and admin cost breakdowns.
- Bounded rolling provider health in Redis: success/error rates, p50/p95/p99 latency, normalized error classes, TTL expiry, a hard sample cap, atomic Lua writes, multi-worker reads, and a minimum-sample safety gate.
- Latency- and error-rate-aware circuit breakers with per-provider thresholds, minimum observations, rolling windows, cooldown escalation, half-open probes, required successful probes, shared Redis state, persisted transition reasons, and operator reset.
- Server-owned request classes (`interactive`, `standard`, `batch`, `high_reliability`, `cost_sensitive`) with ordered provider preferences, weights, model compatibility, class-specific attempt budgets, fallback preservation, breaker respect, and a recorded selection reason. Clients submit only a validated class name; arbitrary provider/routing metadata is rejected.
- Dashboard cost, volume, token, feature, class, and cache-savings breakdowns with filters and request drill-down; provider pages and breakers expose health, thresholds, open reason, and probe results.
- Expanded benchmark suite covering normal, degraded, complete primary failure, error-rate and p95 breaker opening, half-open recovery, class routing, attribution, cache savings, multi-worker consistency, and healthy recovery. The 2026-11-29 run measured 120 normal requests at 28.69 req/s, 100% success, p95 1164.93 ms on the two-worker Compose stack; the isolated error-rate breaker opened at 100% after 10 observations with reason `error_rate_threshold`, the p95 breaker opened at 893.61 ms, the first half-open probe stayed half-open at 1/2, the second closed it, and two workers reported identical 25-sample health windows.
- A separate 1:33 recovery-drill video built from the running v1.1.0 app, with timestamped narration, live breaker/health/request evidence JSON, MP4/WebM, and a poster. The longer walkthrough remains available.
- Regression tests for rolling-health percentiles, expiry, concurrency and multi-worker reads, threshold and per-provider breaker policy, half-open probes, class ordering/retries/bypass resistance, attribution, feature/class migration indexes, and the populated v1.0.1 upgrade/downgrade/re-upgrade path.

### Changed

- Version bumped to 1.1.0 across the application, backend package, frontend package, and documentation.
- The admin provider list exposes only enabled deployments; disabled LiteLLM seeds still validate at startup and report readiness without being routable.
- README, architecture, API, reliability, benchmark, and demo documentation cover rolling health, threshold breakers, request classes, attribution, cardinality limits, the three provider families, and the new metrics.
- CI now runs 154 backend tests on SQLite and PostgreSQL 16, 4 frontend tests, the production frontend build, Ruff/format/MyPy, Compose startup, metrics-auth checks, dashboard/Prometheus/Grafana readiness, and migration checks. Live paid-provider calls are never part of CI.

### Fixed

- Provider configuration validation reports disabled rows' missing credentials as warnings rather than failing startup, while enabled rows remain strict.
- Class routing cannot be bypassed with request metadata, cannot select incompatible models, and still yields to an open breaker.
- Filtered attribution benchmark queries are isolated from historical rows so repeated runs report exact feature/class counts.

### Upgrade notes

- Run `alembic upgrade head`. Migration `8d4b2f1c9a70` adds provider health/breaker policy columns, request attribution columns and indexes, and the `request_classes` table. Its downgrade removes them; the migration suite verifies upgrade from a populated v1.0.1 schema, downgrade, and re-upgrade.
- Request classes are seeded only when `SHG_SEED_DEMO_DATA=true`. Production deployments must create their class rows explicitly; an unknown class returns `400 unknown_request_class`.
- `SHG_BREAKER_ERROR_RATE_THRESHOLD`, `SHG_BREAKER_P95_LATENCY_MS`, `SHG_BREAKER_MIN_OBSERVATIONS`, `SHG_HEALTH_WINDOW_SECONDS`, `SHG_HEALTH_MAX_SAMPLES`, and `SHG_HEALTH_MIN_SAMPLES` control the new health/breaker behavior. A threshold of `0` disables that threshold; the legacy failure-count path applies only when both are disabled.

## [1.0.1] - 2026-11-29

### Fixed

- Retry backoff now implements full jitter: the capped exponential delay is computed first, then a uniform delay in `[0, capped_delay]` is drawn. The previous implementation used equal jitter despite the documentation.
- Provider routing now enforces declared capabilities: tool requests skip providers without tool support, streaming requests require streaming support, and a model with no compatible deployment returns a clear `400 provider_capability_mismatch` instead of a late provider failure.
- Weighted routing handles mixed zero/positive weights and an all-zero band without selecting a zero-weight deployment or raising.
- Circuit breakers no longer poison a provider after a terminal request error, and a success observed while a breaker is open no longer erases the failure evidence that opened it. The rolling failure window is no longer cleared by every success, success only closes a half-open breaker after the configured number of probes, and snapshots count only failures inside the window.
- The exact-match cache key now includes `logit_bias`, and `logit_bias` is forwarded to LiteLLM providers instead of being accepted and ignored.
- Idempotency fingerprints no longer include the key itself, so a key supplied by header on one request and in the body on a retry replays correctly. Reservations are released on unexpected exceptions, and streaming requests with idempotency keys are rejected explicitly rather than silently ignoring the key.
- Budget admission is now durable and atomic. A per-tenant PostgreSQL advisory lock serializes the spend/hold check, a conservative reservation is committed to `budget_holds` before the provider call, and the request record plus hold release commit together. Redis counters are no longer the budget ledger, so a Redis flush cannot reset spend, and cache-hit cost is excluded from the spend sum. Active requests renew their holds at one third of the configured lifetime; renewal refuses to resurrect an expired hold, so a long stream cannot outlive its reservation while abandoned holds still expire.
- Deferred queue idempotency is tenant-scoped in the schema via a new Alembic migration. Reusing a key with a different payload returns `422 idempotency_key_reused`, and concurrent enqueue races re-read the winning row.
- Queue claims now carry an owner, random lease token, and expiry. Workers renew at one third of the lease interval; recovery only reclaims expired leases through a conditional update; completion and retry transitions are fenced by the token, so a stale worker cannot overwrite a newer result.
- Queue workers wake on a Redis enqueue signal, stale-job recovery respects the attempt budget, and queue depth is bounded per tenant as well as globally. The depth check and insert are serialized with a PostgreSQL transaction advisory lock (or a process-local lock on SQLite), closing the last-slot race.
- Worker shutdown cancels its Redis wait tasks and releases an interrupted claim instead of leaking tasks or dead-lettering healthy work.
- `/metrics` can require a bearer token via `SHG_METRICS_TOKEN`; an empty value is treated as unset. Either a valid bearer credential or `X-Metrics-Token` is accepted, and a wrong value in one header no longer invalidates the other. nginx no longer proxies `/metrics`, the backend and Prometheus host ports bind to loopback by default, and the Compose Prometheus entrypoint forwards the optional token through a `credentials_file`.
- The breaker test no longer depends on a sub-second cooldown elapsing while PostgreSQL work runs.
- Terminal provider errors and mid-stream failures no longer record a successful provider attempt/breaker success for a stream that then fails. Streaming now forwards tool-call deltas and provider usage chunks, and records cost for partial streams and client cancellations.
- Admin cost totals and the Prometheus estimated-cost counter no longer count cache-hit cost as billable spend; cache savings remain visible separately.
- Gateway secret redaction now covers URL-safe key secrets, request IDs are bounded and validated before use, and chunked request bodies are capped before parsing.
- Missing provider token usage on non-streaming responses is estimated instead of recorded as zero, and failed requests attribute the provider that actually failed rather than a breaker-skipped candidate.

### Changed

- Added a Software and tech stack section to the README and corrected cache eligibility, budget, half-open probe, queue idempotency/depth/lease, metrics security, and streaming idempotency descriptions.
- CI now runs the complete backend suite twice: once on SQLite and once against a PostgreSQL 16 service, so PostgreSQL-specific locking, migrations, and SQL paths are exercised rather than inferred.
- Bumped the application, backend package, frontend package, and dashboard fallback version to 1.0.1.
- Added regression coverage for full jitter, capability routing, zero weights, cache key isolation, breaker failure windows and stale successes, tenant-scoped queue idempotency, queue wake-up behavior, streamed tool calls, idempotency source mixing, and request-body/request-ID bounds.

### Upgrade notes

- Run `alembic upgrade head`. Migration `601f6eccded3` drops the global queue idempotency uniqueness constraint and adds `UNIQUE (tenant_id, idempotency_key)`; its downgrade restores the old constraint.
- Migration `7b2f9c4d1a6e` adds `budget_holds` and queue lease columns. Existing running jobs have no lease; recovery falls back to the legacy `updated_at` cutoff until they are next claimed. Rolling back removes the new table and lease columns.

## [1.0.0] - 2026-11-28

### Added

- OpenAI-compatible chat completions, model listing, streaming, request lookup, idempotency, and deferred execution.
- Priority/weight routing across provider deployments with bounded retries, full-jitter backoff, ordered failover, and terminal-error short-circuiting.
- Redis-backed circuit breakers with rolling failure windows, half-open probes, cooldown escalation, operator reset, and durable transition history.
- Provider adapters for deterministic mock deployments and LiteLLM-backed upstreams.
- Tenant-scoped exact-match caching with explicit eligibility rules and cache cost savings.
- Token accounting, provider-reported/gateway-estimated cost provenance, daily and monthly budgets.
- Durable deferred queue with PostgreSQL `SKIP LOCKED` claims, Redis wake-ups, retry/backoff, dead-letter state, operator retry, and idempotent enqueue.
- Structured request and attempt traces, error normalization, rate limiting, and audit logging.
- Prometheus metrics, provisioned Grafana dashboard, and a React operator dashboard for overview, requests, providers, breakers, queue, costs, errors, playground, config, and audit.
- Authenticated chaos control plane with timeout, rate-limit, server-error, unavailable, slow, and connection faults.
- Multi-stage Dockerfiles, Compose stack with PostgreSQL, Redis, backend, frontend/nginx, Prometheus, and Grafana, plus health checks.
- Architecture/API documentation, measured benchmark harness and results, screenshots, and a walkthrough video.
- 41 backend tests, Ruff/format gates, MyPy, frontend production build, and a CI workflow.

### Security

- SHA-256 API key storage with prefix lookup and constant-time comparison.
- Separate admin and chaos credentials; production guardrails for default/absent secrets.
- Request size limits, strict request schemas, security headers, secret redaction, and non-root backend image.

### Known limitations

- The demo fleet uses deterministic mock providers; no commercial model output is claimed.
- Provider configuration is database/seed-driven; there is no provider CRUD UI.
- Cache is exact-match only; semantic caching is not implemented.
- Prompt-injection controls and per-user RBAC are outside the gateway scope.
