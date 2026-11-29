# Known limitations and honest caveats

These are intentional boundaries, not claims that the gateway solves every
production concern.

## Live provider evidence

The repository's regular tests use deterministic mock deployments. The opt-in
live smoke test is the only path that proves a real commercial provider call.
In this environment no `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` or
`GEMINI_API_KEY` was available, so the recorded result is **SKIPPED**. Mocked
tests are not presented as a live provider pass.

## Cache provenance

On a cache hit the gateway returns `provider = "cache"` because that is the
serving path for the current request. The original upstream provider and model
are retained in the request ledger and routing provenance, but they are not
surfaced as the current provider in the OpenAI-compatible response. This is a
deliberate serving-path representation, not a claim that a provider was called
again.

## Demo tenant rate limit

The Compose demo seeds a development tenant with a high rate limit
(`100000` requests/minute by default in the demo seed) so a benchmark or
screen recording can generate traffic without hitting a demo-only throttle.
Production tenants get `SHG_DEFAULT_RATE_LIMIT_RPM` unless explicitly changed.
The elevated demo limit is not a production default.

## Benchmark comparability

The v1.1.0 headline benchmark (28.69 req/s normal) is **not directly
comparable** to the v1.0.1 baseline (65.88 req/s). The v1.1.0 run used two
Uvicorn workers behind the Compose frontend plus Redis rolling-health writes on
every attempt; the v1.0.1 baseline was a single-process host server without
those writes. Only behavioral outcomes are compared. Any future v1.2.0 run must
state its worker count, datastores, hardware and client type; a wall-clock
number from a differently shaped stack is not a capacity claim.

## Deferred delivery is at-least-once

A worker crash after a provider call but before the fenced database transition
can cause the same job to be executed again after lease recovery. PostgreSQL
fencing prevents duplicate database state and duplicate retry scheduling, but
it cannot make an upstream provider call exactly-once. There is no universal
provider-side idempotency key.

## Redis is rebuildable coordination state

Redis holds rate-limit windows, caches, breaker/health state, idempotency
reservations and the queue due index. It is not the durable ledger for requests,
budgets or accepted queue jobs. A Redis flush resets those windows and can
temporarily increase provider calls; it cannot delete a committed request or a
queue row. Queue claims fall back to PostgreSQL while Redis is unavailable, but
latency and wake-up behavior degrade.

## Budget guards are not hard financial caps

Admission reserves a conservative bound; a provider may report more tokens or a
higher price than the bound, and a crash after the provider call but before the
ledger commit can lose that individual spend. The tenant budget is an admission
guard, not an invoice-level hard stop.

## Hedging costs money

Hedging is opt-in per class. A slow primary can cause a second billable provider
call. Both calls are accounted for, including the cancelled loser, but the
gateway cannot recover a charge the provider already made. Streaming and
per-request overrides are intentionally unsupported.

## Class cache visibility

Each worker caches request classes for five seconds. A class update is durable
immediately in PostgreSQL and invalidates the writer's cache, but another worker
may route with the previous policy for up to that window. This is a deliberate
latency/consistency trade-off; there is no distributed invalidation bus.

## Security scope

This is a data-plane gateway, not a prompt firewall. It does not detect prompt
injection, enforce content policy beyond normalized provider errors, provide
per-user RBAC, or replace a WAF. Run admin/chaos endpoints on a restricted
network, terminate TLS at a trusted proxy, rotate keys and back up PostgreSQL.

## Single-host Compose reference

The Compose stack is a reference deployment with loopback port bindings. It is
not a multi-region or highly available control plane. Production deployments
must supply managed PostgreSQL/Redis, external secret management, backups,
network policy and independent monitoring.
