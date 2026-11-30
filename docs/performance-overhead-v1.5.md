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
