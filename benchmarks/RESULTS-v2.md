# v1.4.0 benchmark results

This is the reproducible v1.4.0 result. It is separate from the historical
v1.3.0 evidence in `benchmarks/RESULTS.md`; those files and numbers are not
rewritten.

## Run identity and environment

| Item | Value |
| --- | --- |
| Raw result | `benchmarks/results-v2/loadtest-20261129T233820Z.json` |
| Label | `workstation-v1.4.0-full` |
| Gateway version | `1.4.0` |
| Git commit recorded by harness | `53d5f89-dirty-v1.4.0` |
| Timestamp | 2026-11-29T23:38:20Z |
| Host | Windows 11 Pro workstation, Docker Desktop |
| Gateway topology | one backend process in Docker Compose |
| Providers | deterministic mock fleet (`mock-primary`, `mock-secondary`, `mock-tertiary`, `mock-fast`) |
| Client | `httpx.AsyncClient`, keep-alive, 128-connection ceiling |
| Database / Redis | PostgreSQL 16 and Redis 7 containers on the same host |
| Resource samples | backend CPU p50 43.58%, p95 89.79%, peak 101.71% |

The run used no commercial credentials. Every provider number is a mock-fleet
number, not a measurement of OpenAI, Anthropic or Gemini latency, throughput or
price. The dirty commit marker is expected: the harness ran before the v1.4.0
commit was created.

## Scenario results

| Scenario | Requests | Concurrency | Success | Throughput | p50 | p95 | Notes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Normal | 180 | 16 | 100% | 26.08 rps | 498.98 ms | 1,133.55 ms | all primary |
| Degraded 50% | 180 | 16 | 100% | 27.31 rps | 538.66 ms | 799.80 ms | 5 failovers |
| Complete primary failure | 100 | 16 | 100% | 23.60 rps | 592.70 ms | 945.56 ms | 7 failovers; secondary served all |
| Upstream rate-limit failover | 60 | 8 | 100% | 28.46 rps | 233.59 ms | 466.20 ms | 7 failovers |
| Timeout failover | 40 | 4 | 100% | 12.96 rps | 204.07 ms | 671.43 ms | 8 failovers |
| All providers down | 20 | 4 | 0% | 15.94 rps | 110.30 ms | 640.02 ms | 8 x 500, 12 x 503; fail-fast, no success |
| Streaming SSE | 40 | 8 | 100% | 14.35 rps | 481.21 ms | 839.44 ms | 1,120 chunks; TTFT p50 79.03 ms, p95 536.08 ms |
| Error-rate breaker | 20 | sequential | 100% | n/a | n/a | n/a | primary opened on 10 failures; clients served by secondary |
| p95-latency breaker | 20 | sequential | 100% | n/a | 844.85 ms | 882.92 ms | primary opened at 791.41 ms p95; clients still succeeded |
| Half-open recovery | 2 probes | sequential | 100% | n/a | n/a | n/a | probe 1 stayed half-open (1/2); probe 2 closed it |
| Error taxonomy / chaos | covered by scenarios above | | | | | | rate limit, timeout, server error, slow, connection error, unavailable are exercised by tests; benchmark arms rate limit, timeout and server error |

### Hedging

| Path | Calls | p50 | p95 | Billable cost | Provider |
| --- | ---: | ---: | ---: | ---: | --- |
| Sequential slow primary | 8 | 1,068.76 ms | 1,086.12 ms | $0.0002100 | primary |
| Hedged (100 ms delay) | 8 | 327.31 ms | 354.76 ms | $0.0001468 | secondary winner; 8 cancelled losers |

The hedge cut p50 latency by **741.45 ms**. In this particular run it did **not**
double cost: the cheaper secondary won, and the cancelled primary was charged
only its estimated input tokens. `cost_multiple` is 0.699. Hedging is not a
cost-saving feature; at equal prices and when both legs produce full output the
billable total approaches two calls. The harness now records that caveat next to
the delta.

### Request classes and attribution

| Check | Result |
| --- | --- |
| `interactive` | primary, 6/6, class preference rank 1 |
| `high_reliability` | secondary, 6/6, class preference rank 1 |
| `batch` | tertiary, 6/6, class preference rank 1 |
| `cost_sensitive` | tertiary, 6/6, class preference rank 1 |
| `standard` | primary, 6/6, base priority |
| Response attribution | 1.0 accuracy |
| Filtered usage/cost attribution | checkout 2/2, search 2/2, support 1/1; all exact |

### Cache, queue and idempotency

| Scenario | Result |
| --- | --- |
| Cache | 40 requests, 39 hits (97.5%), 18.57 ms p50; $0.000275 estimated savings; one provider call billed |
| Deferred queue | 30 accepted at 44.37 rps; drained in 2.751 s; 30 succeeded, 0 dead, 0 pending; max pending/running 23 |
| Deferred recovery | 12 accepted while primary failed; depth 10 pending + 2 running; 9 jobs had retries; drained 1.384 s; 12 succeeded, 0 dead |
| Idempotency | concurrent `[200, 409]`; replay 200 with `Idempotency-Replayed: true`; changed-body reuse 422 `idempotency_key_reused`; usage ledger 1 request |

The deferred queue is at-least-once. The idempotency replay prevents a second
visible request row, not a provider charge after a lost lease.

### Tenant isolation, rate limits and budgets

| Scenario | Result |
| --- | --- |
| Tenant rate limit (5 RPM) | 5 x 200, 15 x 429; `Retry-After: 60` |
| Concurrent tenant budget ($0.001/day) | 3 x 200, 17 x 402; spent $0.000083, reserved $0; one error code `budget_exceeded` |
| Two tenants, 40 requests each | 100% and 100%; 15.37 / 20.32 rps; no cross-tenant ledger leak |

Budgets are gateway admission guards, not provider invoice caps.

## Concurrency and sustained run

| Concurrency | Requests | Throughput | Success | p50 | p95 | p99 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 20 | 6.40 rps | 100% | 148.30 ms | 196.83 ms | 202.86 ms |
| 4 | 20 | 23.08 rps | 100% | 156.55 ms | 213.20 ms | 234.02 ms |
| 16 | 64 | 22.34 rps | 100% | 513.06 ms | 1,302.81 ms | 1,380.97 ms |
| 32 | 128 | 19.93 rps | 100% | 1,227.05 ms | 2,625.52 ms | 2,838.78 ms |
| 64 | 256 | 22.38 rps | 100% | 2,637.27 ms | 3,956.78 ms | 4,205.43 ms |

The single backend process saturates near 22–23 rps and queues latency grows
with concurrency. This is CPU-bound on the workstation; it is not a universal
capacity limit.

Sustained run: **5,000 / 5,000** requests succeeded at concurrency 64 over
**215.852 s** (23.16 rps). p50 **2,696.89 ms**, p95 **3,377.83 ms**, p99
**3,830.03 ms**, max 5,439.77 ms; estimated billable cost **$0.1537425**.
This is 5,000 total requests at 64 in flight, **not** 5,000 simultaneous
connections. A 5,000-simultaneous probe was not run; the result is therefore
reported as a measured sustained total, not as a concurrency proof.

Recovery after the fault scenarios: 40/40 successes, 26.63 rps, p50 269.55 ms,
p95 373.42 ms, primary selected again.

## Multi-worker consistency

The full 24-entry run is single-worker, so its `multi_worker_consistency`
scenario is marked skipped; the other 23 scenarios were measured. A separate two-process probe was run against the same
PostgreSQL and Redis:

- Workers: `http://127.0.0.1:8000`, `http://127.0.0.1:8010`
- 80/80 requests succeeded, split across both processes.
- Primary health sample count: 135 and 135; delta 0.
- Evidence: `docs/evidence/multi-worker-20261129T234119Z.json`

This proves shared-state consistency for two processes on one host. It does not
prove multi-host coordination, Redis failover or PostgreSQL HA.

## Gateway overhead

A separate idle probe compared client wall time with the winning provider
attempt latency for 60 sequential requests:

| Metric | Milliseconds |
| --- | ---: |
| min | 42.97 |
| mean | 72.07 |
| p50 | 62.56 |
| p90 | 107.06 |
| p95 | 110.26 |
| p99 | 115.53 |
| max | 131.50 |

The difference includes loopback HTTP, admission/rate-limit/budget checks,
PostgreSQL ledger writes, response serialization and client overhead. It is an
upper bound, not a CPU profile. It is **above** the 10 ms target, so that target
is reported as partial rather than passed. Evidence:
`docs/evidence/gateway-overhead-20261129T234158Z.json`.

## What this run does not establish

- No live commercial-provider response, latency, error taxonomy or invoice cost.
- No multi-host, Kubernetes, Redis replication or PostgreSQL HA behavior.
- No 5,000-simultaneous-connection capacity claim.
- No sub-10 ms gateway-overhead claim.
- No provider-side spending cap; gateway budgets are admission guards.
- The queue is at-least-once; PostgreSQL fencing does not undo a provider charge
  after a worker crash.

## Reproduce

```powershell
$env:SHG_BASE_URL="http://127.0.0.1:8000"
$env:SHG_DEMO_API_KEY=$env:SHG_BOOTSTRAP_API_KEY
$env:SHG_DEMO_ADMIN_KEY=$env:SHG_ADMIN_API_KEY
$env:SHG_DEMO_CHAOS_KEY=$env:SHG_CHAOS_API_KEY
$env:SHG_METRICS_TOKEN=$env:SHG_METRICS_TOKEN
$env:SHG_BENCH_CONTAINERS="self-healing-llm-gateway-backend-1,self-healing-llm-gateway-postgres-1,self-healing-llm-gateway-redis-1"
& backend\.venv\Scripts\python.exe benchmarks\loadtest.py --label workstation-v1.4.0-full
```

For a two-worker consistency check, start a second backend process against the
same PostgreSQL/Redis and set:

```powershell
$env:SHG_WORKER_BASE_URLS="http://127.0.0.1:8000,http://127.0.0.1:8010"
& backend\.venv\Scripts\python.exe scripts\multi_worker_probe.py
```

The committed raw JSON is evidence, not a promise that a future run will produce
the same numbers on different hardware or with live providers.