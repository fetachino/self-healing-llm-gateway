# Changelog

All notable changes to this project are documented here. The format follows Keep a Changelog; versions use semantic versioning.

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
