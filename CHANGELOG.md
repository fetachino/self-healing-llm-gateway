# Changelog

All notable changes to this project are documented here. The format follows Keep a Changelog; versions use semantic versioning.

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
