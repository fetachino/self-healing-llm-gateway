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
  completes (closed loop).
- A sixth level keeps concurrency 32 and injects a 50% server_error chaos
  rate on mock-primary for the whole level. Failover and retries remain enabled.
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

Provider split in the degraded level of run 1: 8 responses from mock-primary, 312 from
mock-secondary. The client received no 5xx and no connection failures; failover
kept the requests successful. The primary was effectively removed after the
breaker crossed its threshold, so failing fast and routing to the secondary was
cheaper than retrying the failing primary.

At 16 concurrent requests the gateway completed about 41 requests/second on one
CPU. Above that point backend CPU was pinned at roughly 95%, latency grew
several-fold, and completed throughput did not rise. The 32 and 64 levels
should be read as saturation/queueing points, not as extra capacity. The 64
level's throughput being higher than the 32 level is run-to-run variance under
host contention, not evidence that 64 is faster.

Redis showed no rejected connections. Queue depth remained zero (no deferred
jobs). PostgreSQL reported no lock waits at any level; it opened up to 25-31
connections at the two highest levels, consistent with the configured 10 + 20
pool plus sampler connections. The raw JSON also records commits, rollbacks,
block read/write time, temp bytes, Redis ops/hits/misses and queue state.

## What this does and does not establish

Established:

- Complete-request success at every staged level, with p50/p95/p99 and status
  distribution.
- Provider degradation at 50% still completed every request through failover,
  with higher latency and no 5xx.
- CPU saturation is the visible bottleneck above roughly 16 concurrent
  requests on this one-CPU local backend; the client timeout was not reached.
- PostgreSQL connection growth and absence of lock waits under this load.

Not established:

- A production capacity figure. The run is one host, one worker, mock
  providers and a contended desktop.
- A direct measure of SQLAlchemy pool checkout wait time. The harness records
  PostgreSQL connections, active sessions, non-idle waits and lock waits, but
  the application does not expose a pool-wait histogram. A future measurement
  must instrument pool_timeout/checkout waits before claiming pool saturation.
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
