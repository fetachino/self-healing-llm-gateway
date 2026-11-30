# Gateway overhead in v1.5.0

The v1.4.0 measurement reported a p50 of 62.56 ms and correctly called the
sub-10 ms target unmet. v1.5.0 keeps that target, changes the probe so budget
admission can be separated from accounting, and adds per-phase wall/CPU timing.
It still does **not** claim sub-10 ms.

## What changed in the measurement

The original probe used the shared demo tenant, which has a daily $5 budget and
therefore made every request wait on the serialized PostgreSQL budget admission
path. That is a real production path, but it hid the cost of an unconstrained
tenant. The probe now creates a fresh unbudgeted tenant by default and records
the tenant scope in the evidence. It also parses `Server-Timing` phases and
reports both wall time and thread CPU time.

The client-side overhead is:

```
client wall time - winning provider-attempt latency
```

It is an upper bound: it includes loopback HTTP, gateway auth/admission,
PostgreSQL ledger writes, response serialization and client work. It is not a
CPU profile and must not be read as pure gateway CPU.

## Final sequential result

Unbudgeted tenant, 60 requests, one gateway process, deterministic mock provider
with a fixed ~90 ms upstream delay. Evidence:
`docs/evidence/gateway-overhead-20261130T034450Z.json`.

| Metric | p50 | p95 | Mean |
| --- | ---: | ---: | ---: |
| Client-visible gateway overhead | **58.99 ms** | **77.58 ms** | 57.68 ms |
| Server total wall | 144.74 ms | 163.25 ms | 142.82 ms |
| Winning provider attempt | 90.64 ms | 90.91 ms | 90.44 ms |
| Server thread CPU, all phases | **19.22 ms** | **26.24 ms** | 20.18 ms |

Phase breakdown for the same run:

| Phase | Wall p50 | Wall p95 | CPU p50 | CPU p95 |
| --- | ---: | ---: | ---: | ---: |
| auth | 4.67 | 6.96 | 3.42 | 4.48 |
| config | 0.09 | 0.16 | 0.09 | 0.16 |
| budget estimate | 0.06 | 0.09 | 0.06 | 0.09 |
| budget lookup | 3.24 | 4.01 | 2.19 | 2.86 |
| budget release | 0.72 | 0.88 | 0.49 | 0.60 |
| budget (total) | 4.23 | 4.88 | 2.88 | 3.53 |
| persist write | 5.25 | 6.89 | 2.60 | 3.33 |
| persist commit | **31.91** | **46.93** | 2.56 | 7.99 |
| persist (total) | 37.06 | 54.35 | 5.79 | 13.35 |

The unbudgeted path no longer leaves an empty read transaction open after
authentication and budget lookup. That fix was necessary for the 2,048- and
5,000-connection runs; it also avoids pinning a pooled PostgreSQL connection
while the upstream provider is thinking.

## Repeatability and the budgeted path

A second 30-request probe on the same pre-release code measured p50 **50.56 ms**
and p95 **71.11 ms** (`docs/evidence/gateway-overhead-20261130T025700Z.json`).
That file still says `gateway_version: 1.4.0` because it was captured before the
version bump; it is a v1.5.0 working-tree measurement, not a v1.4.0 result.
The final 60-request run is 8.4 ms slower at p50 and 6.5 ms slower at p95. The
phase data shows the difference is in wall time waiting for PostgreSQL commit,
not in gateway CPU (19.22 ms vs 16.87 ms total CPU), and the benchmark host had
unrelated container and disk contention during the final run. The honest
conclusion is a repeatable tens-of-milliseconds range, not a single precise
number.

A budgeted run with the same provider and 60 requests is recorded in
`docs/evidence/gateway-overhead-20261130T025244Z.json`: p50 **64.26 ms**, p95
**110.53 ms**, with budget admission itself at 31.89 ms wall / 13.04 ms CPU.
It also predates the version bump and therefore says `gateway_version: 1.4.0`;
treat it as a working-tree measurement on this branch. That is the cost of
correctness under concurrent spend, not an unexplained gateway regression.

## Why sub-10 ms is still not met

At p50 the remaining wall cost is dominated by PostgreSQL commit durability
(`persist_commit` 31.91 ms wall, 2.56 ms CPU). The process is waiting for the
database, not burning CPU. The whole server CPU total is 19.22 ms p50; even
removing all network/serialization overhead cannot make the commit fsync free.
The auth and budget queries add a further ~9 ms of wall time before the
upstream call, so a sub-10 ms end-to-end overhead is not reachable with the
current authoritative-ledger design on this host.

Options that would make the number look better but are not acceptable as a
silent default:

- disable `synchronous_commit` or commit the ledger asynchronously, which
  trades away the durability that makes the request ledger authoritative;
- keep a request open only until the response is serialized and write the
  ledger in a background task, which can lose accounting on a crash;
- remove the ledger write for cache hits or unbudgeted tenants, which breaks
  the cost/audit contract.

None was adopted. The implementation reports the measured result and leaves
the durability decision explicit. A deployment that accepts weaker durability
can tune PostgreSQL itself and must document the tradeoff.

## Reproduce

With the Compose stack running and `SHG_REQUEST_TIMING_ENABLED=true`:

```powershell
$env:SHG_BASE_URL = "http://127.0.0.1:8000"
$env:SHG_DEMO_API_KEY = $env:SHG_BOOTSTRAP_API_KEY
$env:SHG_DEMO_ADMIN_KEY = $env:SHG_ADMIN_API_KEY
& backend\.venv\Scripts\python.exe scripts\gateway_overhead_probe.py --requests 60
```

The probe writes `docs/evidence/gateway-overhead-<utc>.json`. Use
`--budgeted` to measure the shared demo tenant's admission path instead of the
fresh unbudgeted tenant. `SHG_DEMO_*` values can be mapped from the bootstrap,
admin and chaos keys used by the local `.env`; no key is written to evidence.

## v1.5.1 A10 investigation (2026-11-30)

The v1.5.1 phase re-ran the same sequential probe against the same Compose
deployment and kept the method unchanged: unbudgeted tenant, 60 requests,
client wall minus winning provider-attempt latency, Server-Timing phase data.
No accounting, idempotency, security or durability behaviour was relaxed during
this investigation.

### Measurements

| Run | Code | Client overhead p50 | p95 | persist commit p50 | p95 | Evidence |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Pre-change baseline | HEAD | 54.49 ms | 71.54 ms | 30.77 ms | 43.74 ms | gateway-overhead-20261130T180348Z.json |
| Baseline repeat | HEAD | 54.48 ms | 68.25 ms | 29.26 ms | 37.25 ms | gateway-overhead-20261130T180609Z.json |
| Queue disabled | HEAD + env override | 57.46 ms | 77.09 ms | 31.73 ms | 53.37 ms | gateway-overhead-20261130T181612Z.json |
| Experimental schema, run 1 | worktree | 35.61 ms | 66.26 ms | 9.19 ms | 36.82 ms | gateway-overhead-20261130T182541Z.json |
| Experimental schema, run 2 | worktree | 54.32 ms | 64.41 ms | 31.16 ms | 40.28 ms | gateway-overhead-20261130T182643Z.json |
| Experimental schema, run 3 | worktree | 44.52 ms | 69.79 ms | 19.64 ms | 49.89 ms | gateway-overhead-20261130T182737Z.json |
| Experimental schema, run 4 | worktree | 51.88 ms | 76.25 ms | 24.60 ms | 52.79 ms | gateway-overhead-20261130T184121Z.json |
| Experimental schema, run 5 | worktree | 52.66 ms | 71.78 ms | 29.00 ms | 46.11 ms | gateway-overhead-20261130T184135Z.json |
| Experimental schema, run 6 | worktree | 54.50 ms | 73.15 ms | 31.37 ms | 45.81 ms | gateway-overhead-20261130T184150Z.json |
| Post-revert, commit recorded | 3d315c6-dirty | 55.21 ms | 74.81 ms | 31.08 ms | 45.22 ms | gateway-overhead-20261130T185832Z.json |

The experimental schema was a UUID primary-key change plus removal of redundant
ledger indexes. Its first run looked substantially faster, but the result did
not reproduce: the five later runs covered 44.52-54.50 ms p50 and 19.64-31.37 ms commit p50,
overlapping the baseline. Disabling the deferred queue also did not improve the
number (57.46 ms p50). The experiment was therefore reverted in full, including
its Alembic migration and its test; the database indexes were restored with
alembic downgrade. Keeping an unreproduced optimization would have been a
measurement artifact, not a reliable improvement.

### Direct commit floor and WAL attribution

A separate direct asyncpg probe against the same PostgreSQL service, using a
temporary ordinary table and 60 insert/commit/SELECT samples, measured:

| Operation | p50 | p95 |
| --- | ---: | ---: |
| INSERT round trip | 0.377 ms | 0.486 ms |
| COMMIT round trip | **1.687 ms** | **2.132 ms** |
| SELECT 1 round trip | 0.375 ms | 0.495 ms |

Evidence: docs/evidence/db-commit-floor-20261130T180522Z.json.

The gateway's persist commit is much larger (typically 20-40 ms wall) because it
includes more than one INSERT, SQLAlchemy flush/ordering, the gateway's writes
for request, attempts, routing events and budget state, and the PostgreSQL
durable COMMIT. A WAL attribution probe measured 30 sequential 200 responses
and recorded a delta of 631,645 WAL bytes, 85 full-page images and 31 WAL syncs
for 30 completed requests: **21,054.8 WAL bytes/request**, **2.83 FPI/request**
and approximately one WAL sync per request
(docs/evidence/db-wal-20261130T185220Z.json). WAL is cluster-wide and the probe
includes other activity, so this is attribution evidence, not a per-statement
profile. It is consistent with the commit phase waiting on durable WAL sync
while the process uses little CPU (persist_commit CPU p50 2.56 ms in the v1.5
run).

No synchronous_commit change, background-ledger write, cache-hit exemption or
other durability relaxation was adopted. Those would change the product
contract to make a benchmark threshold look better.

### Conclusion

- Sub-10 ms client-visible overhead remains **unmet**. The measured range is
  tens of milliseconds (p50 51.88-55.21 ms in the final post-experiment runs)
  even on the favourable unbudgeted path, and the dominant
  wall component is durable PostgreSQL commit/waiting, not gateway CPU.
- Removing the redundant indexes and changing the primary key did not produce a
  stable gain and was reverted.
- The queue was not the cause: disabling it did not reduce overhead.
- The direct commit floor (~1.7 ms p50) shows that a sub-10 ms end-to-end target
  would require eliminating most other work as well; with multiple durable
  writes and fsyncs it is not reachable by micro-optimizing Python.
- These are contended Windows/Docker Desktop loopback measurements with mock
  providers. They are not a production latency SLO.

The capacity saturation result is separate: see docs/service-capacity-v1.5.md.
