# Concurrent-connection ramp in v1.5.0

This report closes the v1.4.0 A9 gap: the previous release proved 5,000
**total** sustained requests at concurrency 64, but did not prove 5,000
simultaneously open connections. The v1.5.0 evidence is a raw-socket ramp with
64, 128, 256, 512, 1,024, 2,048 and 5,000 TCP connections opened before any
request is sent.

- Evidence: `docs/evidence/connection-ramp-v1.5-final.json`
- Harness: `benchmarks/connection_ramp.py`
- Gateway: v1.5.0, one Uvicorn worker, deterministic mock provider,
  `cache=false`, one `POST /v1/chat/completions` per connection,
  `Connection: close`
- Host: Windows 11, loopback only, default ephemeral-port range

## Method and pass rule

The harness opens N raw `asyncio` TCP sockets first, then writes one complete
HTTP request on each socket. It samples
`shg_http_requests_active` every 250 ms, parses the JSON response and
`Server-Timing`, and requires all three conditions for attainment:

1. at least N sockets opened with zero open failures;
2. at least 99% HTTP 200 responses;
3. peak active gateway requests at least 90% of N.

Health and breaker state is reset through the operator endpoint before each
level. The tenant is created for the ramp and has no daily or monthly budget,
so the run measures admission/accounting/persistence rather than serialized
budget locking.

## Configuration used for the passing run

| Setting | Value |
| --- | --- |
| `SHG_WEB_LIMIT_CONCURRENCY` | `6000` |
| `SHG_WEB_BACKLOG` | `8192` |
| `SHG_DB_POOL_SIZE` / `SHG_DB_MAX_OVERFLOW` | `60` / `20` |
| `SHG_DB_POOL_TIMEOUT` | `180` s |
| `SHG_BREAKER_P95_LATENCY_MS` | `0` (latency trip disabled for the ramp) |
| `SHG_REQUEST_TIMING_ENABLED` | `true` |
| PostgreSQL `max_connections` | `100` |

The concurrency limit and pool are deliberately raised for this drill. They are
not the defaults, and the run therefore proves a configuration ceiling, not a
claim that the default 1,000-connection limit is unnecessary.

## Results

All seven levels passed. TTFB is the time from the request write to the first
response byte; with a single worker and 5,000 sockets it reflects queueing, not
steady-state latency.

| Connections | Opened | HTTP 200 | Peak active | Connect (ms) | TTFB p50 (ms) | TTFB p95 (ms) | Attained |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| 64 | 64 | 64 | 64 | 37.35 | 1,284.31 | 1,332.44 | yes |
| 128 | 128 | 128 | 129 | 79.28 | 2,976.18 | 3,082.59 | yes |
| 256 | 256 | 256 | 256 | 157.56 | 5,234.85 | 5,746.64 | yes |
| 512 | 512 | 512 | 512 | 299.29 | 7,980.77 | 9,804.29 | yes |
| 1,024 | 1,024 | 1,024 | 1,025 | 611.91 | 13,707.62 | 18,630.48 | yes |
| 2,048 | 2,048 | 2,048 | 2,049 | 1,432.79 | 25,829.92 | 33,692.70 | yes |
| 5,000 | 5,000 | 5,000 | **5,001** | 3,909.53 | 64,899.82 | 79,237.03 | yes |

The 5,000-connection level completed in 80.59 s, which is about 62 requests/s
including connection setup and teardown. Active requests drained monotonically
from 5,001 to 6 while the harness collected 97 samples. There were no 5xx, no
connection-open failures and no early stop.

## What the result does and does not prove

It proves that the gateway process, PostgreSQL pool and Redis path can accept
and complete 5,000 simultaneously open loopback connections with one worker
when the configured limit and pool are sized for it. It also proves that the
2,048 level no longer exhausts the pool or strands a read transaction on the
unbudgeted path; both defects were found and fixed in this release, with
regression tests.

It does **not** prove:

- sub-second latency at 5,000 connections. The single CPU is saturated and TTFB
  is tens of seconds; this is a capacity/acceptance result, not a low-latency
  result.
- 5,000 connections through a real internet path, TLS termination, a load
  balancer, or multiple gateway pods. The run is loopback and single-host.
- that the default `SHG_WEB_LIMIT_CONCURRENCY=1000` should be raised in
  production. The limit is a deliberate overload guard; size it from measured
  capacity and available PostgreSQL connections.
- that 5,000 total requests at concurrency 64 is the same experiment. That is a
  separate sustained-throughput scenario in `benchmarks/RESULTS-v1.5.md`.

## Failed 1,024 attempt and preserved evidence

The first 1,024 attempt was made with the default
`SHG_WEB_LIMIT_CONCURRENCY=1000`. Uvicorn correctly rejected the excess with 205
HTTP 503 responses; 819 requests succeeded. That is the configured overload
guard working, not a gateway defect. The failed run is preserved at
`docs/evidence/connection-ramp-v1.5-final-limit1000-failed.json`. The passing
run above recreated the backend with the raised limit before retrying.

An earlier 2,048 attempt also exposed a real defect: the unbudgeted auth/budget
path held a read transaction open, pinning PostgreSQL connections. The fix
rolls that transaction back before the upstream call; the regression test is in
`backend/tests/integration/test_budget_atomic.py`. Raising the pool alone was
not accepted as the fix.

## Reproduce

Start the stack with the configuration table above, then run from the repository
root with the demo credentials mapped into the environment:

```powershell
& backend\.venv\Scripts\python.exe benchmarks\connection_ramp.py --reset-health
```

Use `--levels 64,128,256,512,1024,2048,5000` to select levels explicitly. The
harness refuses to report attainment if the open, HTTP 200 or peak-active
thresholds are not met and writes the raw JSON evidence.
