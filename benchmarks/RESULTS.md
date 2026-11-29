# Benchmark Results

These numbers were measured on 2026-11-29 with the committed harness against the production-readiness working tree based on `16885be` (`v1.2.0` plus the readiness changes). They are mock-provider measurements, not commercial LLM performance. Raw output is [`benchmark-20261129T202536Z.json`](results/benchmark-20261129T202536Z.json).

The raw JSON records `gateway_version=1.2.0` and `git_commit=16885be` because the API version was still 1.2.0 and the readiness changes were uncommitted when the run started. The measured code is the readiness tree described here, not a clean checkout of `16885be`; the version and commit fields are left untouched rather than rewritten after the fact.

## Environment

| | |
| --- | --- |
| Gateway | Two Uvicorn workers on the host (`127.0.0.1:8010`, `127.0.0.1:8011`), same PostgreSQL and Redis |
| Host CPU | 13th Gen Intel Core i7-13700F, 16 cores / 24 logical processors |
| Host memory | 31.7 GiB usable |
| Host OS | Windows 11, 10.0.26300, AMD64 |
| Python | 3.12.10 |
| Storage | PostgreSQL 16.15 and Redis 7.4.10 in local Docker Desktop 29.9.2 containers |
| Providers | Seeded mock fleet: primary 90 ms, secondary 140 ms, tertiary 210 ms |
| Load generator | `benchmarks/bench.py`, HTTPX async client on the same host |
| Concurrency | 16 for load scenarios; 8 for streaming; 4 for recovery; 1 for cache |
| Breaker policy | error rate 0.5, p95 400 ms, 10 minimum observations, 2 half-open probes, 8 s cooldown |
| Rate limit | Benchmark tenant raised to 100,000 rpm so load generation was not throttled |
| Measurement | Client-side wall time around each HTTP request; nearest-rank percentiles |

## End-to-end scenarios

| # | Scenario | Requests | Concurrency | RPS | Mean | p50 | p95 | p99 | Success |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | Normal | 120 | 16 | 38.91 | 395.38 ms | 295.07 ms | 1026.62 ms | 1173.74 ms | 100% |
| 2 | Degraded primary (50% errors) | 120 | 16 | 42.54 | 358.82 ms | 296.48 ms | 647.23 ms | 714.97 ms | 100% |
| 3 | Primary hard-down (100% errors) | 80 | 16 | 37.05 | 405.67 ms | 294.93 ms | 907.47 ms | 1004.95 ms | 100% |
| 4 | SSE streaming | 40 | 8 | 22.41 | 328.89 ms | 274.47 ms | 619.21 ms | 720.20 ms | 100% |
| 5 | Error-rate breaker | 10 to open | n/a | n/a | n/a | n/a | n/a | n/a | 100% |
| 6 | Latency breaker | 10 samples | n/a | n/a | n/a | n/a | n/a | n/a | n/a |
| 7 | Half-open recovery | 2 probes | n/a | n/a | n/a | n/a | n/a | n/a | 100% |
| 8 | Request-class routing | 40 (8/class) | 4 | n/a | n/a | n/a | n/a | n/a | 100% |
| 9 | Attribution/cost filters | 5 | 1 | n/a | n/a | n/a | n/a | n/a | 100% |
| 10 | Cache (40 identical) | 40 | 1 | 46.26 | 21.58 ms | 18.05 ms | 23.12 ms | 140.22 ms | 39/40 hits |
| 11 | Multi-worker consistency | 24 | 4 | n/a | n/a | n/a | n/a | n/a | 100% |
| 12 | Healthy recovery | 12 | 4 | 23.05 | 167.45 ms | 171.40 ms | 176.00 ms | 177.50 ms | 100% |

`requests_with_failover` counts requests that attempted a failed provider before succeeding elsewhere. In the hard-down scenario the breaker had already opened during warm-up, so the measured requests skipped the open primary; five measured requests still recorded a failover attempt.

## Load and streaming detail

| Scenario | Provider distribution | Failover detail |
| --- | --- | --- |
| Normal | `mock-primary` 120 | 0 requests with failover |
| Degraded primary | `mock-primary` 10, `mock-secondary` 110 | 14 requests with failover (11.67%) |
| Primary hard-down | `mock-secondary` 80 | 5 requests with failover (6.25%) |
| Healthy recovery | `mock-primary` 12 | 0 requests with failover |

Streaming emitted 1,200 SSE chunks across 40 requests. Time to first token was 125.41 ms mean, 63.73 ms p50, 438.00 ms p95 and 540.82 ms p99. The gateway reported usage and cost on the terminal stream response.

## Circuit breaker and recovery

| Scenario | Threshold | Observed | Open reason | Result |
| --- | --- | --- | --- | --- |
| Error-rate breaker | 50% after 10 observations | 10 errors in 10 samples (100%) | `error_rate_threshold` | Opened after 10 requests in 3.375 s; all client requests still succeeded by failing over |
| Latency breaker | p95 > 400 ms after 10 observations | p95 913.43 ms across 10 samples | `latency_p95_threshold` | Opened on the configured latency signal, not on a failure count |
| Half-open recovery | 2 required probes | Probe 1 success, probe 2 success | n/a | `half_open` at 1/2 after probe 1; `closed` after probe 2; cooldown measured at 6.77 s |

The half-open run arms a complete primary outage, opens the breaker, clears the fault, waits for the cooldown, then sends exactly two probe-eligible requests. A single successful probe is deliberately insufficient.

## Request classes

Each class sent 8 requests. Every class reported 100% success, and every response carried a routing reason naming the class, selected provider, preference rank and candidate rank.

| Class | Providers | Representative routing reason |
| --- | --- | --- |
| `interactive` | `mock-primary` 8 | `class=interactive; selected=mock-primary; preference=1/3; candidate_rank=1` |
| `high_reliability` | `mock-secondary` 8 | `class=high_reliability; selected=mock-secondary; preference=1/3; candidate_rank=1` |
| `batch` | `mock-tertiary` 8 | `class=batch; selected=mock-tertiary; preference=1/3; candidate_rank=1` |
| `cost_sensitive` | `mock-tertiary` 8 | `class=cost_sensitive; selected=mock-tertiary; preference=1/3; candidate_rank=1` |
| `standard` | `mock-primary` 8 | `class=standard; selected=mock-primary; base-priority=10; candidate_rank=1` |

## Attribution, cost and cache

Five requests used three features and four classes. Response attribution accuracy was **1.0** and filtered attribution accuracy was **1.0**: `/v1/usage` and `/api/admin/costs` returned exactly the expected counts, classes, providers, models and routing reasons when filtered by each feature. The feature names carry a run-local suffix so a historical row from an earlier run cannot inflate a filtered count.

The cumulative usage snapshot after the measured scenarios reported 459 requests, 28,744 tokens and $0.011153. The cost endpoint reported 459 billable requests, 29,119 tokens, $0.011209 gateway-estimated cost, $0 provider-reported cost, and zero unavailable pricing. Provider-reported and gateway-estimated values remain separate fields; this mock run is entirely gateway-estimated.

The cache scenario sent 40 identical temperature-0 requests: **39 hits / 1 miss (97.5%)**, mean 21.58 ms, p50 18.05 ms, p95 23.12 ms, p99 140.22 ms. Estimated cache savings were $0.001462 for that feature, against $0.000037 billable cost. These are gateway price-table estimates, not provider invoices.

## Multi-worker consistency

Two independently running backend workers received 24 requests (12 each) against the same PostgreSQL and Redis. Success was 100%, both workers observed **25** rolling-health samples for `mock-primary` (delta **0**), and `/v1/usage` returned the same total from both workers (523). The doubled sample count reflects health observations across the whole run, not only the 24 measured requests. The usage total is cumulative for the demo tenant; the cross-worker equality, not the absolute total, is the consistency check.

## Accounting integrity check

After the run, PostgreSQL held 540 request rows and 763 attempt-ledger rows with **0 orphaned attempts**. Attempt rows summed to $0.01244180 and request rows to $0.01384805; the difference is the 39 cache-hit requests, which store the would-be winner cost for savings display but bill $0 and therefore have no provider attempt. No attempt was written without its parent request.

## Historical comparison

The v1.1.0 run in `benchmark-20261129T051333Z.json` reported 28.69 RPS normal, 31.79 RPS degraded, 29.22 RPS hard-down and 22.28 RPS healthy recovery. The v1.0.1 baseline in `benchmark-20261128T214542Z.json` reported 65.88 RPS from a single host process without rolling-health writes. Those runs used different code and, for v1.0.1, a different storage path; they are retained for behavioral comparison, not as a capacity trend.

## Reproduce

1. Start PostgreSQL and Redis, create a dedicated benchmark database, apply `alembic upgrade head`, and start the gateway with the seeded mock fleet. Start a second Uvicorn process with the same `SHG_DATABASE_URL` and `SHG_REDIS_URL` on another port.
2. Export client, admin and chaos credentials plus both worker URLs:

```bash
export SHG_DEMO_API_KEY='...'
export SHG_DEMO_ADMIN_KEY='...'
export SHG_DEMO_CHAOS_KEY='...'
export SHG_BASE_URL='http://127.0.0.1:8010'
export SHG_WORKER_BASE_URLS='http://127.0.0.1:8010,http://127.0.0.1:8011'

cd backend
.venv/bin/python ../benchmarks/bench.py          # Linux/macOS
.venv\Scripts\python.exe ..\benchmarks\bench.py  # Windows
```

Raise the benchmark tenant's `rate_limit_rpm` (or set `SHG_DEFAULT_RATE_LIMIT_RPM=100000` for the dedicated benchmark tenant) before the run. Do not lower production limits to reproduce it. The harness resets breakers, arms and clears chaos, warms each scenario, and writes a timestamped JSON file under `benchmarks/results/`.

## Interpretation and caveats

- Client latency includes HTTP overhead, gateway processing, PostgreSQL persistence, Redis health writes and the mock provider's fixed simulated latency. It is not a measurement of a commercial LLM provider.
- This is a development-workstation measurement, useful for relative behavior and reproducibility, not a capacity plan or a cloud SLA.
- The hard-down and breaker scenarios intentionally manipulate the mock fleet through the chaos API. They demonstrate control-plane behavior, not real provider incidents.
- Results vary with hardware, database state, log level, worker count and load-generator placement. The raw JSON records the exact configuration used for this run, including the version/commit provenance caveat above.
- Both workers shared one host and one PostgreSQL instance. Horizontal scaling beyond this configuration was not measured.