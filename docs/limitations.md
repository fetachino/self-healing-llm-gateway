# Known limitations and honest caveats

These are intentional boundaries, not claims that the gateway solves every
production concern.

## Live provider evidence

The repository's regular tests use deterministic mock deployments. The opt-in
live smoke test is the only path that proves a real commercial provider call.
In this environment no `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` or
`GEMINI_API_KEY` was available, so the recorded result is **BLOCKED/NOT RUN**.
Three real LiteLLM configurations exist and are structurally tested, but no
commercial request was made. Mocked tests are not presented as a live provider
pass.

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

## Benchmark comparability and coverage

The v1.5.0 full run (15.99 req/s normal, p95 1,107.71 ms) used **one** host
Uvicorn worker, PostgreSQL 16, Redis rolling-health writes and the mock fleet.
The v1.4.0 run (26.08 req/s, p95 1,133.55 ms) used the same topology in a
quieter window; the v1.3.0 run used two workers. Only behavioral outcomes are
compared across releases. All are single-workstation, mock-provider
measurements, not commercial LLM latency or cloud capacity claims. The v1.5 run
overlapped unrelated container/disk load, so its lower throughput is not a
regression claim. Any future run must state its worker count, datastores,
hardware, client type and host load.

The v1.5 sustained scenario completed 5,000 requests at concurrency 64 over
326.938 s. That is a sustained-total measurement, not 5,000 simultaneous
connections. A separate raw-socket ramp did open 5,000 simultaneous connections
and completed 5,000/5,000 HTTP 200 with peak active 5,001, but TTFB p50 was
64.90 s and the run used a raised limit (6,000), a 60/20 pool and the latency
breaker disabled. It is a capacity/acceptance result, not a low-latency claim.
The idle gateway-overhead probe measured p50 58.99 ms and p95 77.58 ms in the
v1.5 canonical run (client wall minus winning provider-attempt latency); the
v1.5.1 baseline was 54.49/54.48 ms p50 and the final post-experiment range was
51.88-55.21 ms p50. The sub-10 ms target was not met and PostgreSQL durable
commit dominates. The direct commit floor was 1.687 ms p50; the committed
request path adds multiple writes and WAL syncs (measured 21,055 WAL
bytes/request and ~1 sync/request), so sub-10 ms is not reachable without a
durability/product tradeoff. The schema/index experiment that briefly looked
faster did not reproduce across six runs and was reverted. Two same-host workers
showed shared state (80/80 requests, health sample delta 0), but that is not a
multi-host or HA result. See `benchmarks/RESULTS-v1.5.md`,
`docs/connection-ramp-v1.5.md` and `docs/performance-overhead-v1.5.md`.

The run 4 staged service-capacity result completed every request (100%) at
concurrency 1, 4, 16, 32 and 64 and at concurrency 16 with 50% primary-server
errors. Throughput was only 2.69-21.18 rps because the Windows host was
contended; it is not a production capacity claim. SQLAlchemy checkout wait is
now instrumented directly: p95 rose from 2.49 ms at concurrency 1 to 55.28 ms at
16, 442.00 ms at 32 and 626.19 ms at 64, where the pool reached 30 checked out
+ 20 overflow without a checkout timeout. A separate concurrency-32 degradation
run failed at 55.68% success because the fallback providers' latency breakers
also opened (attempt p95 437 ms over a 400 ms threshold); that failed run is
retained rather than hidden. See `docs/service-capacity-v1.5.md`.

## Alert rules versus notification delivery

Prometheus evaluates six alert rules and `promtool` validates the file. The
repository provisions an Alertmanager and a local webhook receiver. A real
six-rule drill drove each production condition through condition, pending,
`for:`, firing, Alertmanager delivery, clearing, inactive and resolved; the
critical rule reached `/critical` and the others `/alerts`, and a four-alert
circuit group exercised grouping. A separate direct Alertmanager v2 API drill
proved silence expiry, receiver-down/recovery and a second delivery after a
temporarily reduced 15 s repeat interval, then restored the 1 h config; it
bypasses Prometheus evaluation and is labelled separately. Live paging/email
integration and multi-host Alertmanager clustering remain operator
integrations.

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

Admission reserves the worst-case attempt/hedge bound before the first upstream
call; a provider may still report more tokens or a higher price than the bound,
and a crash after the provider call but before the ledger commit can lose that
individual spend. Tenant and feature scopes are independent admission guards,
not invoice-level hard stops. Set provider-side budgets and alerts as well.

## Hedging costs money

Hedging is opt-in per class. A slow primary can cause a second billable provider
call. Both calls are accounted for, including the cancelled loser, but the
gateway cannot recover a charge the provider already made. The cost direction is
not fixed: in the v1.4 run the cheaper secondary won and the cancelled primary
was charged input-only, so combined cost was below the slow primary's full cost.
At equal prices and full output on both legs, the billable total approaches two
calls. Streaming and per-request overrides are intentionally unsupported.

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

The Compose stack is a reference deployment. The frontend is published on the
host; the API, Prometheus and Grafana ports bind to loopback by default, and
PostgreSQL/Redis have no host ports. It is not a multi-region or highly
available control plane. Production deployments must supply TLS termination,
managed PostgreSQL/Redis, external secret management, backups/restore drills,
network policy, alert routing and independent monitoring. A fresh production
database is intentionally not ready until a provider is registered.

The HA reference stack is a **single-host multi-container simulation**, not
multi-host HA. HAProxy health removal, TLS termination, PostgreSQL logical
restore and Redis RDB restore are tested. There is no automatic PostgreSQL
promotion, PITR, Redis Sentinel/failover, fencing/split-brain prevention,
cross-host queue duplicate proof, secret-manager integration or internal mTLS
between gateway and PostgreSQL/Redis. Historical queue recovery tests cover
process restart and fenced leases, not a split-brain primary. Do not describe
the local stack as highly available. See `docs/ha-tls-recovery.md` for the
explicit A13 disposition.

## Backup and interruption drills are same-host

The committed PostgreSQL restore, Redis RDB restore and process/datastore
interruption drills run against disposable targets on the same Windows host.
They prove the scripts, schema/row counts, restart behavior and bounded readiness,
not cross-host disaster recovery, PostgreSQL PITR, Redis replication/failover,
off-host encrypted retention or a tested RTO/RPO.
