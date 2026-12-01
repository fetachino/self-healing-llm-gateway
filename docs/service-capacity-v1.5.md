# Service-level capacity, v1.5.1

The v1.5 connection-ramp run answered a narrow question: can the gateway hold
5,000 open sockets and eventually return an HTTP response on each? It did, but
that result does **not** describe request capacity. This document reports the
separate service-level measurement: a closed-loop client at staged concurrency,
where a success means a complete HTTP 200 with gateway metadata, not an open TCP
connection and not an eventual response after tens of seconds.

## Method

Harness: benchmarks/service_capacity.py.

- One backend container, one Uvicorn worker, loopback HTTP.
- Deterministic mock providers; mock-primary is normally selected.
- Temporary unbudgeted tenant, cache disabled, request_class=default.
- Five normal levels: concurrency 1, 4, 16, 32 and 64. Each level runs for
  10 seconds; workers issue the next request as soon as the previous one
  completes (closed loop). Runs 1-3 used 10 seconds per level; run 4 used 20.
- A sixth level injects a 50% server_error chaos rate on mock-primary for the
  whole level. Runs 1-3 used concurrency 32; run 4 used 16 so failover could be
  observed without the fallback latency-breaker cascade. Failover and retries
  remain enabled.
- Client timeout: 30 seconds. A status of 0 means a transport or timeout
  failure, not a gateway response.
- PostgreSQL, Redis, queue depth and container resources are sampled during each
  level. PostgreSQL sampling records active sessions, non-idle wait events, lock
  waits, connections, commits, rollbacks and block I/O.
- Provider phase latency is read from Prometheus
  (shg_gateway_phase_seconds{phase="provider"}), not inferred from client
  wall time.

Run:

    $env:SHG_DEMO_API_KEY = $env:SHG_BOOTSTRAP_API_KEY
    $env:SHG_DEMO_ADMIN_KEY = $env:SHG_ADMIN_API_KEY
    $env:SHG_DEMO_CHAOS_KEY = $env:SHG_CHAOS_API_KEY
    & backend\.venv\Scripts\python.exe benchmarks\service_capacity.py --duration 10

The evidence records the host as a contended Windows 11 / Docker Desktop
workstation. The backend has a 1 CPU limit; other unrelated containers were
present. These are local mock-provider numbers, not a production capacity
guarantee.

## Result

Run 1: docs/evidence/service-capacity-20261130T184740Z.json.

| Concurrency | Requests | Success | RPS | p50 ms | p95 ms | p99 ms | Timeouts | Transport failures | Backend CPU mean/max | DB max active / connections | Provider phase p95 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 70 | 100% | 6.91 | 148.48 | 168.23 | 182.69 | 0 | 0 | 15.96 / 20.18% | 2 / 11 | 236.50 |
| 4 | 238 | 100% | 23.54 | 167.13 | 205.93 | 242.02 | 0 | 0 | 45.12 / 56.76% | 4 / 11 | 133.75 |
| 16 | 414 | 100% | 40.69 | 331.83 | 739.36 | 998.51 | 0 | 0 | 94.97 / 112.32% | 3 / 14 | 123.15 |
| 32 | 291 | 100% | 27.22 | 1002.08 | 2398.78 | 2797.25 | 0 | 0 | 96.17 / 103.96% | 10 / 28 | 228.96 |
| 64 | 405 | 100% | 35.86 | 1642.93 | 2626.49 | 3044.14 | 0 | 0 | 94.69 / 101.93% | 7 / 31 | 238.93 |
| 32, 50% primary errors | 320 | 100% | 30.79 | 915.79 | 1761.75 | 2142.75 | 0 | 0 | 95.54 / 102.45% | 9 / 26 | 244.82 |

Run 2: docs/evidence/service-capacity-20261130T184941Z.json. It is a separate
full run, not a rerun of selected levels.

| Concurrency | Requests | Success | RPS | p50 ms | p95 ms | p99 ms | Timeouts | Transport failures | Backend CPU mean/max | DB max active / connections |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 69 | 100% | 6.90 | 144.26 | 175.97 | 177.68 | 0 | 0 | 16.53 / 16.72% | 2 / 11 |
| 4 | 240 | 100% | 24.00 | 165.68 | 202.11 | 262.87 | 0 | 0 | 48.48 / 56.09% | 2 / 11 |
| 16 | 418 | 100% | 41.14 | 338.45 | 613.51 | 987.43 | 0 | 0 | 96.97 / 97.92% | 3 / 14 |
| 32 | 287 | 100% | 26.86 | 1025.85 | 2631.32 | 2903.09 | 0 | 0 | 94.63 / 95.81% | 6 / 25 |
| 64 | 405 | 100% | 34.68 | 1665.36 | 2566.58 | 2723.60 | 0 | 0 | 97.88 / 98.22% | 6 / 31 |
| 32, 50% primary errors | 326 | 100% | 31.08 | 841.04 | 1869.13 | 2174.61 | 0 | 0 | 95.94 / 96.09% | 6 / 23 |

Run 2 is consistent with run 1: about 41 completed requests/second at 16
concurrent requests, then CPU saturation and lower completed throughput at 32
and 64. The degraded level again completed every request, with 20 from
mock-primary and 306 from mock-secondary. No request timed out, no transport
failure occurred and no 5xx was returned in either run.

Run 3 adds direct pool instrumentation:
docs/evidence/service-capacity-20261130T202415Z.json. The backend now exports
`shg_db_pool_checked_out`, `shg_db_pool_size`, `shg_db_pool_overflow`,
`shg_db_pool_checkout_seconds` (histogram), `shg_db_pool_checkout_timeouts_total`,
`shg_db_pool_connections_created_total` and
`shg_db_pool_connections_invalidated_total`. The checkout histogram is recorded
by an instrumented async queue pool around `connect()`; gauges are collected at
scrape time so check-in ordering cannot leave stale values. Unit coverage is
`backend/tests/unit/test_db_pool_metrics.py`.

| Concurrency | Requests | Success | RPS | p50 ms | p95 ms | p99 ms | Max checked out | Max overflow | Checkout p95 ms | Checkout timeouts | Connections created | Invalidated | Backend CPU mean/max |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 50 | 100% | 4.98 | 181.18 | 256.55 | 385.24 | 0 | 0 | 2.47 | 0 | 3 | 0 | 11.02 / 13.10% |
| 4 | 185 | 100% | 18.50 | 215.05 | 297.63 | 468.69 | 4 | 0 | 7.08 | 0 | 6 | 0 | 28.62 / 31.21% |
| 16 | 342 | 100% | 32.95 | 383.80 | 1169.98 | 1397.48 | 4 | 0 | 17.39 | 0 | 18 | 0 | 66.63 / 69.24% |
| 32 | 269 | 100% | 24.45 | 986.10 | 2805.06 | 3267.75 | 0 | 0 | 134.74 | 0 | 90 | 0 | 71.66 / 77.82% |
| 64 | 380 | 100% | 31.13 | 1659.51 | 3071.40 | 3700.55 | 30 | 20 | 202.87 | 0 | 182 | 0 | 76.53 / 91.16% |
| 32, 50% primary errors | 233 | 100% | 21.32 | 1295.95 | 2806.13 | 3332.07 | 22 | 12 | 394.66 | 0 | 220 | 0 | 63.48 / 71.59% |

The pool checkout p95 rose from 2.47 ms at concurrency 1 to 202.87 ms at
concurrency 64, while the configured pool (10 + 20 overflow) reached its full
30 checked-out connections. The c32 checked-out sample read zero while the
same level recorded a 134.74 ms checkout p95 and created 90 connections; that
is a 2 s sampler gap, not evidence that the pool was idle, and it is left in
the raw file rather than smoothed away. The degraded level reached 22 checked out / 12
overflow and a 394.66 ms checkout p95, in the same run where completed
throughput fell to 21.32 rps. No checkout timed out. `connections_created_total`
grows during bursts because overflow connections are closed on check-in, not
because the pool leaks; `connections_invalidated_total` stayed zero. These are
direct pool-wait observations, but they do not by themselves prove a unique
bottleneck: backend CPU also rose and the run remains single-host.

Run 4: docs/evidence/service-capacity-20261130T221200Z.json. This run
replaces the five-minute rate window used for checkout quantiles with a
per-level delta against a cumulative-bucket baseline captured before the level
starts. The old window could attribute a previous level's waits to the next
one; the delta cannot. Each normal level runs for 20 seconds and the degraded
level keeps concurrency 16 (not 32), because the 32-concurrency degradation
variant produced a separate failure described below.

| Concurrency | Requests | Success | RPS | p50 ms | p95 ms | p99 ms | Max checked out | Max overflow | Checkout p95 ms | Checkout timeouts | Connections created | Invalidated | Backend CPU mean/max |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 54 | 100% | 2.69 | 428.87 | 493.37 | 543.65 | 0 | 0 | 2.49 | 0 | 1432 | 0 | 6.20 / 6.85% |
| 4 | 186 | 100% | 9.25 | 442.90 | 607.20 | 657.39 | 0 | 0 | 7.48 | 0 | 1432 | 0 | 19.20 / 43.87% |
| 16 | 382 | 100% | 18.44 | 723.51 | 1841.30 | 2455.74 | 4 | 1 | 55.28 | 0 | 1443 | 0 | 21.79 / 30.71% |
| 32 | 413 | 100% | 18.89 | 1454.39 | 3461.91 | 4560.98 | 25 | 15 | 442.00 | 0 | 1521 | 0 | 46.76 / 98.34% |
| 64 | 507 | 100% | 21.18 | 2262.72 | 6403.06 | 10259.81 | 30 | 20 | 626.19 | 0 | 1576 | 0 | 40.02 / 80.24% |
| 16, 50% primary errors | 367 | 100% | 17.41 | 792.77 | 1824.81 | 2231.65 | 0 | 0 | 46.36 | 0 | 1607 | 0 | 28.42 / 51.66% |

At concurrency 32 the pool reached 25 checked out and 15 overflow, with a
442.00 ms checkout p95; at 64 it reached the full 30 checked out and 20
overflow, with 626.19 ms. The end-of-level p95 values were 580.60 ms at 32 and
374.48 ms at 64; the per-sample maximum and the end snapshot are different
windows and are both retained. No checkout timed out. Connection creation rose
from 1432 to 1576 while invalidation stayed zero, which is consistent with
overflow connections being closed on check-in. PostgreSQL reported at most 4
active sessions / 19 connections at 32 and 5 / 31 at 64; it reported no lock
waits.

The degraded level completed all 367 requests, with 24 from mock-primary and
343 from mock-secondary, no 5xx, and a 46.36 ms checkout p95. This isolates
successful failover from the 32-concurrency variant, which did **not** pass:
docs/evidence/service-capacity-20261130T220700Z.json recorded 458 requests,
55.68% success and 202 all_providers_unavailable errors. In that level
mock-primary's breaker opened as intended, but the fallback providers' attempt
p95 reached 437 ms against the 400 ms latency threshold, so their breakers
opened too. That is a real cascading-failure finding, not a reason to raise the
threshold after the fact. The c16 degraded run is reported as the failover
result; the c32 run is retained as a failed experiment.

## c32 cascade: diagnosis and guard

The failed run is `docs/evidence/service-capacity-20261130T220700Z.json`. Its
458 requests produced 255 successes (55.68%), 202 `all_providers_unavailable`
responses and one upstream server error. The primary breaker was open for
errors as intended. The secondary breaker was also open with
`open_reason=latency_p95_threshold`, `opened_p95_ms=441.85`, an observed error
rate of 0.0 and only 12 samples. Opening a healthy fallback removed the last
capacity; the client then received fast 503-like failures. This was a policy
cascade, not evidence that the 400 ms threshold was too low in general.

The fix is a latency guard in the distributed breaker, not a threshold change
and not a fallback bypass. A latency-only opening now requires either an error
rate of at least 5% or p95 at least twice the threshold. A slow success below
that bar returns `latency_guarded` and leaves the breaker closed; error-rate
openings, half-open probes, cooldowns and fast-fail are unchanged. The
configuration is `SHG_BREAKER_LATENCY_MIN_ERROR_RATE=0.05` and
`SHG_BREAKER_LATENCY_HARD_MULTIPLIER=2.0`, covered by
`backend/tests/integration/test_breaker_policy.py` (slow success guarded,
extreme latency still opens, slow provider with errors still opens, half-open
failure reopens, concurrent failures produce one transition).

Guarded c32 replay: `service-capacity-c32-guarded-20261130T230939Z.json`
completed 446/446 normal requests (20.95 rps, p50 1,474.2 ms, p95 2,996.5 ms,
p99 4,112.6 ms) and 400/400 degraded requests (18.73 rps, p50 1,637.6 ms, p95
3,071.6 ms, p99 3,468.9 ms). The secondary stayed closed at p95 299 ms with
zero errors; the primary was open with 73.3% errors. The controlled
slow-secondary experiment separates the mechanism: unguarded
`...slow-secondary-unguarded-20261130T231256Z.json` completed 437 requests at
65.22%, opening the secondary at p95 441.85 ms with zero errors; guarded
`...slow-secondary-20261130T231116Z.json` completed 442/442 (20.94 rps, p95
2,742.6 ms) even though the secondary p95 was 654.17 ms. The tertiary stayed
closed at p95 337 ms. The guard therefore preserves availability by accepting
higher tail latency; it does not make the slow provider fast, and it should not
be presented as a commercial-provider guarantee.

The unguarded c32 diagnostic with no chaos (`...c32-diagnostic-...230436Z.json`)
also completed 452/452 before the cascade, so the failure required the
simultaneous primary-error condition rather than load alone.

## Pool wait versus physical creation

The checkout histogram covers the complete SQLAlchemy checkout path. A separate
run (`service-capacity-pool-split-20261130T232234Z.json`) instruments pure
queue wait in the pool and physical connection creation separately:

| Concurrency | Requests | Success | RPS | p50 / p95 / p99 ms | Total checkout p95 ms | Pure wait p95 ms | Creation p95 ms |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 4 | 340 | 100% | 16.86 | 228.1 / 369.3 / 462.5 | 24.40 | 0.095 | 242.5 |
| 8 | 542 | 100% | 26.88 | 243.1 / 474.4 / 692.1 | 20.28 | 0.095 | 238.8 |
| 16 | 589 | 100% | 28.64 | 480.0 / 1,195.2 / 1,492.9 | 96.54 | 0.095 | 725.0 |
| 32 | 522 | 100% | 25.21 | 910.5 / 3,018.6 / 4,047.3 | 876.00 | 0.095 | 1,788.2 |
| 32, 50% primary errors | 533 | 100% | 24.61 | 1,029.1 / 2,612.1 / 3,446.3 | 604.17 | 0.095 | 1,673.7 |

Pure wait stayed at about 0.095 ms while creation rose from about 243 ms to
1,788 ms; the total checkout p95 rose to 876 ms at c32. The pool reached 30
checked out plus 20 overflow at c64 in the earlier run, but this split run did
not log a checkout timeout. The measured dominant term was connection creation,
not a queue for a free pool slot. That is evidence against the claim that pool
wait caused the latency; it is not proof that PostgreSQL was the only
bottleneck, because host CPU, backend CPU and creation cost moved together.

The lower RPS than run 3 (2.69 versus 4.98 at concurrency 1, 18.44 versus 32.95
at 16) is consistent with the shared Windows host: unrelated containers from
other projects were using a core during these runs, and backend CPU was not
saturated at low levels. It is not evidence that the gateway became slower by
design. The pool-wait column is the useful new observation; the end-to-end
latency column is not a capacity guarantee.

Provider split in the degraded level of run 1: 8 responses from mock-primary, 312 from
mock-secondary. The client received no 5xx and no connection failures; failover
kept the requests successful. The primary was effectively removed after the
breaker crossed its threshold, so failing fast and routing to the secondary was
cheaper than retrying the failing primary.

In runs 1-2, at 16 concurrent requests the gateway completed about 41
requests/second; above that point backend CPU was pinned at roughly 95%, latency
grew several-fold, and completed throughput did not rise. Run 4 did not reproduce
that CPU ceiling: c16 averaged 21.79%, c32 46.76% and c64 40.02% (98.34% maximum),
while throughput stayed at 18-21 rps and latency rose. Run 4 is therefore a
host-contended latency and pool-queue observation, not a stable saturation curve,
and its 64 level being faster than its 32 level is run-to-run variance rather
than evidence that 64 is faster.

Redis showed no rejected connections. Queue depth remained zero (no deferred
jobs). PostgreSQL reported no lock waits at any level; it opened up to 25-31
connections at the two highest levels, consistent with the configured 10 + 20
pool plus sampler connections. The raw JSON also records commits, rollbacks,
block read/write time, temp bytes, Redis ops/hits/misses and queue state.

## What this does and does not establish

Established:

- Direct SQLAlchemy pool checkout wait, checked-out count, overflow and
  connection-creation/invalidation observations at every staged level.
- Complete-request success at every staged level, with p50/p95/p99 and status
  distribution.
- Provider degradation at 50% still completed every request through failover
  at concurrency 16, with higher latency and no 5xx.
- At concurrency 32, the same 50% degradation opened the fallback providers'
  latency breakers as well (attempt p95 437 ms against a 400 ms threshold), so
  55.68% of requests returned 503 all_providers_unavailable. This is a
  cascading-failure limit, not proof that failover is absent.
- CPU saturation was the visible bottleneck above roughly 16 concurrent
  requests in runs 1-2; run 4 did not reproduce it under host contention. The
  client timeout was not reached in any level.
- PostgreSQL connection growth and absence of lock waits under this load.

Not established:

- A production capacity figure. The run is one host, one worker, mock
  providers and a contended desktop.
- A unique cause of the throughput ceiling. Run 4 now measures SQLAlchemy
  checkout wait directly, but backend CPU, PostgreSQL CPU and host contention
  all move at the same time; the pool observation does not isolate causality.
- Pool exhaustion beyond the configured 10 + 20 overflow boundary, or the
  behavior with a longer queue above 64 concurrent requests. Run 4 reached the
  boundary without a checkout timeout, but did not test beyond it.
- Multi-host, multi-pod, TLS/load-balancer or live-provider capacity.
- That the 5,000-socket ramp's TTFB is a service-level latency target. It is
  not; the socket ramp deliberately holds connections and measures eventual
  response.

## Repeatability

The harness is deterministic in request shape but not in host scheduling. A
second full run is retained under docs/evidence/service-capacity-*.json; compare
distributions rather than selecting the best level. The published conclusion
uses the lower observed completed throughput and the saturation point, not the
highest single number.
