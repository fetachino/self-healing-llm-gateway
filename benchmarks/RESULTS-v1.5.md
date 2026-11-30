# Benchmark results v2 — v1.5.0

This is the v1.5.0 rerun of the 24-entry benchmark suite first published for
v1.4.0. It preserves the v1.4.0 report and raw runs unchanged. The suite is a
functional and capacity characterization on a single workstation, not a
production SLA.

- Canonical v1.5.0 run: `benchmarks/results-v2/loadtest-20261130T033606Z.json`
- Heavier-contention replicate: `benchmarks/results-v2/loadtest-20261130T042432Z.json`
- Earlier v1.5 validation runs, retained for provenance but not used for headline
  comparisons: `loadtest-20261130T032003Z.json` (pre-isolation protocol) and
  `loadtest-20261130T032720Z.json` (intermediate protocol before the canonical
  isolated rerun)
- v1.4.0 baseline: `benchmarks/results-v2/loadtest-20261129T233820Z.json`
- Harness: `benchmarks/loadtest.py`
- Gateway: v1.5.0, one worker, deterministic mock fleet

## Methodology corrections in this rerun

The v1.4.0 report described 24 entries as "21 scenarios" in places. There are
**24 entries, 23 measured, and one skipped** (`multi_worker_consistency`, which
needs `SHG_WORKER_BASE_URLS`). This report uses the correct count.

Other corrections and explicit boundaries:

- Provider health and breaker state are reset through the operator endpoint
  before a run, so a previous breaker trip cannot silently turn a "primary"
  scenario into a failover scenario.
- Sustained warmup is 32-128 requests (bounded by the target concurrency), not
  five sequential requests. The old warmup left the PostgreSQL pool cold.
- Each raw file records the short Git commit and a `-dirty` marker, so a result
  cannot be attributed to a clean tag by accident.
- The HTTPX client has a hard 128-connection ceiling. Concurrency above 128 is
  not exercised by this harness; the separate raw-socket ramp covers that.
- `sustained` is 5,000 **total** requests at concurrency 64. It is not a
  5,000-concurrent-connection test; see `docs/connection-ramp-v1.5.md`.
- Latency is client wall time and includes HTTP, queueing, gateway work,
  PostgreSQL commit and the synthetic upstream delay. Percentiles are
  nearest-rank over observed requests.
- Success is a 2xx response with a gateway metadata block, or 202 for deferred
  work. `all_providers_down` intentionally expects 5xx and is scored on its
  error contract, not on a 100% success rate.

## Functional and latency results

Canonical run: 2026-11-30T03:36:06Z, `workstation-v1.5.0-isolated`, 23 measured
entries. The p50 columns are milliseconds. "PASS" means the scenario-specific
contract held; it does not mean the latency was good.

| # | Entry | Requests | C | v1.4 p50 | v1.4 p95 | v1.5 p50 | v1.5 p95 | Verification |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | `normal` | 180 | 16 | 498.98 | 1,133.55 | 906.68 | 1,107.71 | 180/180 200; PASS |
| 2 | `degraded_50pct` | 180 | 16 | 538.66 | 799.80 | 922.97 | 1,200.76 | 4 failovers, 180/180 200; PASS |
| 3 | `complete_primary_failure` | 100 | 16 | 592.70 | 945.56 | 918.23 | 1,220.84 | 7 failovers, 100/100 200; PASS |
| 4 | `upstream_rate_limit_failover` | 60 | 8 | 233.59 | 466.20 | 445.42 | 594.07 | 7 failovers, 60/60 200; PASS |
| 5 | `timeout_failover` | 40 | 4 | 204.07 | 671.43 | 240.64 | 687.73 | 8 failovers, 40/40 200; PASS |
| 6 | `all_providers_down` | 20 | 4 | 110.30 | 640.02 | 218.79 | 928.93 | 8×500 + 12×503, expected classes; PASS |
| 7 | `streaming_sse` | 40 | 8 | — | — | 458.85 | 614.39 | 1,120 chunks, TTFT p50 205.14; PASS |
| 8 | `error_rate_breaker` | 20 | — | — | — | — | — | opened on error rate, 20/20 served by secondary; PASS |
| 9 | `p95_latency_breaker` | 20 | — | — | — | 881.20 | 911.60 | opened at p95 792.19 ms; PASS |
| 10 | `half_open_recovery` | — | — | — | — | — | — | 2 probes, half_open→closed; PASS |
| 11 | `hedged_vs_sequential` | 16 | — | — | — | 348.70 | — | hedge p50 348.70 vs 1,106.73; PASS |
| 12 | `request_class_routing` | 30 | — | — | — | — | — | 5 classes, 6/6 correct provider each; PASS |
| 13 | `attribution` | 5 | — | — | — | — | — | response/filter accuracy 1.0; PASS |
| 14 | `cache` | 40 | — | — | — | 19.75 | 22.10 | 39/40 hits, 97.5%; PASS |
| 15 | `deferred_queue` | 30 | — | — | — | — | — | 30 accepted, 30 succeeded, 0 dead; PASS |
| 16 | `deferred_queue_recovery` | 12 | — | — | — | — | — | 12/12 after retries, 0 dead; PASS |
| 17 | `idempotency` | 3 | — | — | — | — | — | replay 200/1 use, race 200+409, mismatch 422; PASS |
| 18 | `tenant_rate_limit` | 20 | — | — | — | — | — | 5×200, 15×429, Retry-After 60; PASS |
| 19 | `concurrent_tenant_budget` | 20 | — | — | — | — | — | 2×200, 18×402, no overspend; PASS |
| 20 | `multi_tenant_concurrency` | 80 | — | — | — | — | — | both tenants 40/40, no leak; PASS |
| 21 | `multi_worker_consistency` | — | — | — | — | — | — | **SKIPPED**: needs two workers |
| 22 | `concurrency_ramp` | 488 | 1→64 | — | — | — | — | all levels 100% 2xx; PASS |
| 23 | `sustained` | 5,000 | 64 | 2,696.89 | 3,377.83 | 4,168.13 | 4,642.85 | 5,000/5,000 200, 15.29 rps; PASS |
| 24 | `healthy_recovery` | 40 | 8 | 269.55 | 373.42 | 522.65 | 623.49 | 40/40 after recovery; PASS |

The v1.4 p50/p95 columns are the original published run. They use the same suite
but a different run window and host state; a difference is not by itself a
regression proof.

## What changed and what did not

All 23 measured entries passed their functional contract in v1.5.0. The most
important release-relevant behaviors are:

- The unbudgeted auth/budget path no longer leaves a read transaction open, so
  the 2,048- and 5,000-connection ramps do not pin the PostgreSQL pool.
- The operator health reset lets the benchmark start from a known breaker state;
  this was added because a previous scenario could otherwise contaminate the
  next one.
- Sustained 5,000/5,000 still succeeds at concurrency 64, but on this host it
  took 326.9 s (15.29 rps) versus 215.9 s (23.16 rps) in the v1.4.0 run. The
  suite is not a controlled A/B: the v1.5 run overlapped unrelated container
  workloads and PostgreSQL disk contention, and a later replicate
  (`loadtest-20261130T042432Z.json`) produced 12.73 rps with p50 5,005.45 ms
  while every request still returned 200. Neither run supports a claim that
  v1.5.0 is faster or slower than v1.4.0 in a clean environment.
- The `normal` p50 moved from 498.98 ms to 906.68 ms, and the `normal` replicate
  to 1,115.07 ms. The gateway CPU samples were not saturated in the canonical
  run (p50 43.91%, p95 83.51%), so the wall-time change is consistent with
  host/DB contention or queueing rather than a CPU-bound application change,
  but this harness cannot prove the cause.

No raw run was deleted or replaced. The canonical run is the one with valid CPU
and container samples; the replicate is included as a variance/contention
observation, not cherry-picked as the headline.

## Capacity boundary

The measured one-worker ceiling on this host is roughly 13-16 requests/s for
ledgered, non-streaming chat at moderate concurrency; the earlier v1.4.0 run
reached 23-26 requests/s in a quieter window. PostgreSQL commit latency and host
disk contention dominate. The 5,000-connection ramp reaches about 62 requests/s
because it admits all sockets at once and then drains; it is not a higher
steady-state capacity.

Do not use these numbers as a production sizing guarantee. Use them to identify
the bottleneck (authoritative ledger persistence), then benchmark on the target
host with the target PostgreSQL durability settings.

## v1.5.1 follow-up measurements

Two focused harnesses were added after the v1.5.0 report. They do not replace
the 24-entry suite or its raw runs.

- **Service capacity** (`benchmarks/service_capacity.py`): closed-loop levels at
  concurrency 1, 4, 16, 32 and 64 for 10 s each. Both runs completed 100% of
  requests, with zero timeouts and zero transport failures. Throughput rose from
  ~6.9 rps at c1 to ~41 rps at c16, then fell to ~27-36 rps at c32/c64 as the
  backend reached ~95% CPU and p95 rose to ~2.4-2.6 s. A 50% primary-server-error
  level completed 100% via 306-312 secondary responses. Evidence:
  `docs/evidence/service-capacity-20261130T184740Z.json` and
  `...184941Z.json`; method and limits in `docs/service-capacity-v1.5.md`.
- **Overhead investigation**: p50 was 54.49/54.48 ms in the baseline and
  51.88-55.21 ms after a schema experiment was reverted; the sub-10 ms target is
  still unmet. Direct PostgreSQL COMMIT floor was 1.687 ms p50, while the
  gateway's durable commit remained ~20-40 ms. WAL attribution measured 21,055
  bytes/request, 2.83 full-page images/request and approximately one sync per
  request. Evidence and the full run table are in
  `docs/performance-overhead-v1.5.md`.

The ~41 rps staged result and the 13-16 rps 24-entry result are not directly
comparable: they use different loop structures, warmup and host windows. Both
are single-host mock-provider observations, and neither is a production SLO.

## Reproduce

From the repository root, with the Compose stack running and the demo keys
mapped into the process environment:

```powershell
& backend\.venv\Scripts\python.exe benchmarks\loadtest.py --label workstation-v1.5.0
```

For the 5,000-connection experiment use `benchmarks/connection_ramp.py`, not
this suite. The suite refuses to run without the demo tenant keys and writes a
new timestamped JSON file; it never overwrites the historical runs.
