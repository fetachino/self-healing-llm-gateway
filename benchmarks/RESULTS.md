# Benchmark Results

These numbers were measured on 2026-11-28 with the committed harness against a locally running gateway, not copied from a design target. Raw output is in `benchmark-20261128T214542Z.json`.

## Environment

| | |
| --- | --- |
| Gateway | Uvicorn, single process, Python 3.12.10 |
| Storage | PostgreSQL 16 and Redis 7 in local Docker containers |
| Providers | Seeded mock fleet: primary 90 ms, secondary 140 ms, tertiary 210 ms |
| Load generator | `benchmarks/bench.py`, HTTPX async client on the same host |
| Concurrency | 16 for the routing scenarios; 1 for the cache scenario |
| Rate limit | Raised to 100,000 rpm for the demo tenant so load generation was not throttled |
| Measurement | Client-side wall time around each HTTP request |

## Results

| Scenario | Requests | RPS | Mean | p50 | p95 | p99 | Success | Notes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Normal | 120 | 65.88 | 233.05 ms | 224.94 ms | 376.55 ms | 409.14 ms | 100% | All requests served by `mock-primary` |
| Degraded primary | 120 | 60.53 | 249.97 ms | 215.50 ms | 462.31 ms | 619.23 ms | 100% | 50% injected server errors; 7 explicit failovers; 111 served by secondary, 9 by primary |
| Primary hard-down | 80 | 64.94 | 228.53 ms | 198.35 ms | 425.61 ms | 427.77 ms | 100% | 100% injected server errors; breaker opened during warm-up; all 80 served by secondary |
| Cache | 40 | 29.29 | 34.12 ms | 32.76 ms | 46.68 ms | — | 39/40 hits | Identical deterministic request; first call is the miss |

`requests_with_failover` in the raw JSON counts failovers that occurred inside the measured requests. In the hard-down scenario the five pre-scenario warm-up calls opened the breaker, so measured requests skipped the failed primary instead of attempting it first.

## Raw JSON comparison

Every number above is derived from `benchmark-20261128T214542Z.json`. The fields below are the ones not visible in the summary table, reproduced exactly:

| Scenario | Wall | Max latency | Status counts | Provider split | Failovers | Cache hits |
| --- | ---: | ---: | --- | --- | ---: | ---: |
| Normal | 1.82 s | 410.65 ms | 200: 120 | primary 120 | 0 | 0 |
| Degraded primary | 1.98 s | 655.67 ms | 200: 120 | secondary 111, primary 9 | 7 | 0 |
| Primary hard-down | 1.23 s | 434.01 ms | 200: 80 | secondary 80 | 0 | 0 |
| Cache | 1.37 s | 46.68 ms (p95) | 200: 40 | not recorded | 0 | 39 / 40 |

`throughput_rps` is computed from the harness's unrounded wall clock; the `wall_seconds` field is rounded to two decimals. The cache scenario records a p95 but no p99 because 40 samples are too few for a stable tail estimate. The JSON includes no errors for any scenario.

## Reproduce

1. Start PostgreSQL and Redis, apply migrations, and start the gateway with the seeded mock fleet. If you expect more than 120 requests/minute, raise the demo tenant's `rate_limit_rpm` or use a fresh tenant configured for load.
2. Run:

```bash
# From the repository root, with the gateway on 127.0.0.1:8000.
# The harness requires client, admin, and chaos credentials via environment.
export SHG_DEMO_API_KEY='...'
export SHG_DEMO_ADMIN_KEY='...'
export SHG_DEMO_CHAOS_KEY='...'

cd backend
.venv\Scripts\python.exe ..\benchmarks\bench.py    # Windows
# or: .venv/bin/python ../benchmarks/bench.py       # Linux/macOS
```

On a demo deployment, raise the benchmark tenant's rate limit before starting; the committed run used 100,000 rpm so the load generator was not throttled. Do not lower or disable production limits to reproduce it.

3. The harness resets breakers, arms and clears chaos, warms each scenario, and writes a timestamped JSON file under `benchmarks/results/`.

## Interpretation and caveats

- Client latency includes HTTP overhead, gateway processing, PostgreSQL persistence, and the mock provider's fixed simulated latency. It is not a measurement of a commercial LLM provider.
- This is a single-process, single-host run on a development workstation. It is useful for relative behavior (normal vs. degraded vs. failover) and as a reproducible baseline, not as a capacity plan.
- The hard-down scenario intentionally demonstrates the breaker's open path: after warm-up, requests avoid the unhealthy provider entirely, so the measured failover count is zero while availability remains 100%.
- Cache timing includes request persistence and response serialization; it is not a pure Redis lookup benchmark.
- Results will vary with hardware, database state, log level, and load-generator placement.
