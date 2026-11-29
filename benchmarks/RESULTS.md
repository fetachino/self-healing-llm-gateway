# Benchmark Results

These numbers were measured on 2026-11-29 with the committed harness against the v1.1.0 gateway running in the local Docker Compose stack. They are mock-provider measurements, not commercial LLM performance. Raw output is in `benchmark-20261129T051333Z.json`.

> **v1.2.0 note:** this release did not repeat the load run. It added production request-class configuration, opt-in hedging and a Redis due-work index; the numbers below remain v1.1.0 observations and are not a v1.2.0 capacity claim. The v1.0.1 baseline (65.88 req/s) is also not directly comparable: it used one host process without rolling-health writes.

## Environment

| | |
| --- | --- |
| Gateway | v1.1.0, two Uvicorn workers behind the Compose frontend (`backend` plus a second worker on port 8001) |
| Host | Windows 11, 10.0.26300, AMD64 development workstation |
| Python | 3.12.10 |
| Storage | PostgreSQL 16 and Redis 7 in local Docker containers |
| Providers | Seeded mock fleet: primary 90 ms, secondary 140 ms, tertiary 210 ms |
| Load generator | `benchmarks/bench.py`, HTTPX async client on the same host |
| Concurrency | 16 for load scenarios; 1 for the cache scenario |
| Breaker policy | error rate 0.5, p95 400 ms, 10 minimum observations, 2 half-open probes, 8 s cooldown |
| Rate limit | Demo tenant raised to 100,000 rpm so load generation was not throttled |
| Measurement | Client-side wall time around each HTTP request; nearest-rank percentiles |

## End-to-end scenarios

| Scenario | Requests | RPS | Mean | p50 | p95 | p99 | Success | Notes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Normal | 120 | 28.69 | 536.69 ms | 446.56 ms | 1164.93 ms | 1369.84 ms | 100% | All requests served by `mock-primary`; 0 failovers |
| Degraded primary (50% errors) | 120 | 31.79 | 474.32 ms | 431.40 ms | 827.76 ms | 1005.63 ms | 100% | 117 served by secondary, 3 by primary; 4 requests executed a failover |
| Primary hard-down (100% errors) | 80 | 29.22 | 512.70 ms | 442.44 ms | 902.80 ms | 1043.57 ms | 100% | Breaker opened after 10 observations (5 warm-up, 5 measured); all 80 requests succeeded on secondary; 5 measured failovers |
| Healthy recovery | 12 | 22.28 | 163.50 ms | 160.67 ms | 184.08 ms | 194.32 ms | 100% | Primary returned after breaker close; all 12 served by primary |

`requests_with_failover` counts requests that attempted a failed provider before succeeding elsewhere. In the hard-down scenario five warm-up observations plus five measured failures reached the 10-observation threshold, so the remaining measured requests skipped the open primary instead of attempting it first.

## Circuit breaker and recovery

| Scenario | Threshold | Observed | Open reason | Result |
| --- | --- | --- | --- | --- |
| Error-rate breaker | 50% after 10 observations | 10 errors in 10 samples (100%) | `error_rate_threshold` | Opened after 10 requests; all 10 client requests still succeeded by failing over |
| Latency breaker | p95 > 400 ms after 10 observations | p95 893.61 ms across 10 samples | `latency_p95_threshold` | Opened on the configured latency signal, not on a failure count |
| Half-open recovery | 2 required probes | Probe 1 success, probe 2 success | n/a | State `half_open` after probe 1 (1/2 successes); state `closed` after probe 2; cooldown measured at 6.87 s |

The half-open run arms a complete primary outage, opens the breaker, clears the fault, waits for the cooldown, then sends exactly two probe-eligible requests. A single successful probe is deliberately insufficient: the breaker remains half-open until the second success.

## Request classes

Each class sent 8 requests. Every class reported 100% success, and every response carried a routing reason naming the class, selected provider, preference rank and candidate rank.

| Class | Providers | Representative routing reason |
| --- | --- | --- |
| `interactive` | `mock-primary` 8 | `class=interactive; selected=mock-primary; preference=1/3; candidate_rank=1` |
| `high_reliability` | `mock-secondary` 8 | `class=high_reliability; selected=mock-secondary; preference=1/3; candidate_rank=1` |
| `batch` | `mock-tertiary` 8 | `class=batch; selected=mock-tertiary; preference=1/3; candidate_rank=1` |
| `cost_sensitive` | `mock-tertiary` 8 | `class=cost_sensitive; selected=mock-tertiary; preference=1/3; candidate_rank=1` |
| `standard` | `mock-primary` 8 | `class=standard; selected=mock-primary; base-priority=10; candidate_rank=1` |

## Attribution and cache

Five requests used three features and four classes. Response attribution accuracy was **1.0** and filtered attribution accuracy was **1.0**: `/v1/usage` and `/api/admin/costs` returned exactly the expected counts, classes, providers, models and routing reasons when filtered by each feature. The feature names in the result carry a run-local suffix (for example `checkout-5a0b71fc`) so that a historical row from an earlier run cannot inflate a filtered count.

The cache scenario sent 40 identical temperature-0 requests: **39 hits / 1 miss (97.5%)**, mean 21.29 ms, p50 17.62 ms, p95 23.77 ms, p99 141.62 ms. Estimated cache savings were $0.001462 for that feature, against $0.000037 billable cost. These are gateway price-table estimates, not provider invoices.

## Multi-worker consistency

Two independently running backend workers received 24 requests (12 each) against the same PostgreSQL and Redis. Success was 100%, `/v1/usage` returned the same total from both workers (1475 in the database state used for this run), and both workers observed **25** rolling-health samples for `mock-primary`, a sample-count delta of **0**. The doubled sample count reflects health observations across the whole run, not only the 24 measured requests. The usage total is cumulative for the demo tenant and therefore includes earlier scenarios; the cross-worker equality, not the absolute total, is the consistency check.

## Historical v1.0.1 comparison

The repository retains the v1.0.1 run in `benchmark-20261128T214542Z.json`: 120 normal requests at 65.88 RPS, p50 224.94 ms, p95 376.55 ms, and 39/40 cache hits. That run was a single-process host server without rolling-health writes. The v1.1.0 headline run above uses two Compose workers and writes rolling-health samples to Redis on every attempt, so its wall-clock throughput is **not directly comparable** to that v1.0.1 baseline. The valid comparisons are behavioral: 100% availability in normal, degraded and hard-down scenarios; clean failover; and the same 39/40 cache outcome. No capacity claim is made from the historical delta.

## Reproduce

1. Start PostgreSQL and Redis, apply migrations, and start the gateway with the seeded mock fleet. For the two-worker run, start a second backend with the same `SHG_DATABASE_URL` and `SHG_REDIS_URL`, then expose it on another port.
2. Export client, admin and chaos credentials plus the worker URLs:

```bash
export SHG_DEMO_API_KEY='...'
export SHG_DEMO_ADMIN_KEY='...'
export SHG_DEMO_CHAOS_KEY='...'
export SHG_WORKER_BASE_URLS='http://127.0.0.1:8000,http://127.0.0.1:8001'

cd backend
.venv/bin/python ../benchmarks/bench.py          # Linux/macOS
.venv\Scripts\python.exe ..\benchmarks\bench.py  # Windows
```

Raise the benchmark tenant's `rate_limit_rpm` before the run. The committed run used 100,000 rpm; do not lower or disable production limits to reproduce it. The harness resets breakers, arms and clears chaos, warms each scenario, and writes a timestamped JSON file under `benchmarks/results/`.

## Interpretation and caveats

- Client latency includes HTTP overhead, gateway processing, PostgreSQL persistence, Redis health writes and the mock provider's fixed simulated latency. It is not a measurement of a commercial LLM provider.
- The run is a development-workstation measurement, useful for relative behavior and reproducibility, not a capacity plan.
- The hard-down and breaker scenarios intentionally manipulate the mock fleet through the chaos API. They demonstrate control-plane behavior, not real provider incidents.
- Results vary with hardware, database state, log level, worker count and load-generator placement. The raw JSON records the exact configuration used for this run.
