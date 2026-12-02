# BASWE final requirement audit

Date: 2026-12-01 (UTC)
Base: `main` @ `842541714ff6e4f7c8ad4ef0f4f6dda5dd77198c`; work branch
`feature/independent-host-validation`. App version remains 1.5.0; no release
bump is made by this audit.

## Basis and honesty statement

The repository does not contain a separate original BASWE specification file.
The v1.1 audit recorded the same fact. This audit therefore uses the BASWE
requirements preserved in this repository: the v1.1 requirement audit and the
A1-A14 / phase 1.1-5.4 traceability matrix in
`docs/v1.5.0-requirements-traceability.md`. That is a limitation of provenance,
not a substitute for an unavailable source document.

Status meanings: **COMPLETE** means implementation, automated coverage and
measurement all exist for the stated scope; **PARTIAL** means a real gap remains;
**BLOCKED** means the next step needs an external prerequisite; **NOT
IMPLEMENTED** means no working implementation. Code presence alone is never
treated as completion. Every claim below is limited to the measured environment.

Summary of the 14 completion requirements: **11 COMPLETE, 2 PARTIAL, 1 BLOCKED**.
The two PARTIAL rows are A10 (sub-10 ms target not met) and A13 (independent
hardware/power, etcd mTLS and single-LB gaps). A12 is BLOCKED by the absence of
funded live-provider credentials and permission to spend. The phase checklist
has 20 rows; all 20 have a local implementation, while the live portions of 1.2/1.3 and the A10/A12/A13 caveats remain open. "Local implementation" is not the same as production validation.

## A1-A14 requirement audit

These are the **completion requirements**, not the phase checklist. The wording
below is the preserved summary from the v1.5 traceability matrix; the v1.1 audit
is the older provenance record.

| ID | Requirement (summary) | Implementation location | Automated tests / failure tests | Measurement and raw evidence | Repro | Status | Limitations |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A1 | Tenant API keys and per-key/tenant rate limits; duplicate keys must not multiply the limit | Key issue/list/revoke with hashed storage and prefix-only listing; tenant RPM limiter | `test_tenants.py`; rate-limit tests; duplicate-key limit behavior | Duplicate-key limit behavior verified; rate-limit scenario in the benchmark | `pytest backend/tests -q -k tenant` | **COMPLETE** | Redis-backed limit; no independent-hardware quota test |
| A2 | Tenant and feature budgets, including concurrent admission | PostgreSQL budget service with tenant advisory lock; feature-budget admin endpoints | Budget tests; `concurrent_tenant_budget` | Concurrent run: 2x200, 18x402, no overspend; ledger/usage reconciled | `pytest backend/tests -q -k budget`; benchmark budget scenario | **COMPLETE** | No live invoice reconciliation |
| A3 | Per-attempt cost attribution and provenance (reported/estimated/unavailable) | `provider_attempts`; winner/retry/hedge cost; pricing version; response provenance | Cost/attribution tests; attribution benchmark | Base winner-only fields; billable includes retries/hedges; provenance labels observed | `pytest backend/tests -q -k cost` | **COMPLETE** | Mock providers cannot provide provider-reported cost |
| A4 | Cache behavior and savings; a hit must not call a provider | Tenant-scoped cache; metrics and savings counters | Cache tests; `cache` scenario | 39/40 hits (97.5%); p50 19.75 ms; no provider attempt on hit | benchmark `cache` | **COMPLETE** | Single Redis lab; production cache size not tested |
| A5 | Prometheus alert rules (six production rules) | `docker/prometheus/alerts.yml`; Prometheus/Alertmanager | `promtool check rules`; real six-rule condition/pending/for/firing/delivery/clear drill | 6 rules found; all six driven through real lifecycle; critical/default routes observed | `promtool check rules docker/prometheus/alerts.yml`; `scripts/alert_six_rules.py` | **COMPLETE** | Local webhook receiver; no production pager |
| A6 | PostgreSQL backup and restore | `scripts/backup_restore_drill.ps1`; disposable database; row/Alembic verification | Logical dump/restore; automated count checks | 1,066,578 bytes; 6,385 requests; restore 1.415 s | `scripts/backup_restore_drill.ps1` | **COMPLETE** | Off-host/PITR/encryption external |
| A7 | Redis backup and restore | `scripts/redis_backup_restore_drill.ps1`; RDB dump/restore; sentinel key | RDB restore and key check | 6,222 bytes; 18 keys; restore 4.564 s | `scripts/redis_backup_restore_drill.ps1` | **COMPLETE** for single-node RDB | No zero-loss or HA guarantee |
| A8 | Backend, Redis and PostgreSQL interruption recovery | `scripts/resilience_drills.py`; bounded readiness; post-recovery request | Stop/start each dependency; recovery assertions | Worker 13.873 s, Redis 10.171 s, PostgreSQL 18.845 s | `python scripts/resilience_drills.py` | **COMPLETE** for single-host restarts | Host failure needs independent infrastructure |
| A9 | Genuine 64-5,000 concurrent connections plus service-level capacity | Raw-socket ramp and closed-loop capacity harness; breaker latency guard | Connection/pool tests; ramp/capacity scenarios; repeated guarded c32 | 5,000/5,000 HTTP 200, peak 5,001, TTFB p50 64.90 s/p95 79.24 s; c32 guarded 446/446 and 400/400; pool wait ~0.095 ms vs creation 243-1,788 ms; checkout p95 24.4-876 ms | `python benchmarks/connection_ramp.py`; `python benchmarks/service_capacity.py` | **COMPLETE** for local connection attainment/characterization | Host-contended, mock providers; not production capacity |
| A10 | Sub-10 ms gateway overhead with phase separation and safe optimization | `backend/app/timing.py`, `Server-Timing`, phase CPU metrics, `scripts/gateway_overhead_probe.py`, `scripts/db_commit_probe.py`, `scripts/db_wal_probe.py` | Full SQLite/PostgreSQL suite; sequential wall/CPU; direct commit floor; WAL delta; queue/index experiments | Sub-10 **unmet**: p50 51.88-55.21 ms, p95 71.54-74.81 ms; direct commit 1.687/2.132 ms; gateway commit 20-40 ms; WAL 21,054.8 B/request; no safe retained optimization | `python scripts/gateway_overhead_probe.py`; `python scripts/db_commit_probe.py`; `python scripts/db_wal_probe.py` | **PARTIAL** | Sub-10 ms cannot be reached without a durability/product tradeoff; host, mock latency, WAL/fsync and serialization not fully separable |
| A11 | Multi-worker consistency | Shared Redis/PostgreSQL state; `scripts/multi_worker_probe.py` | Two same-host processes; 80 requests; health sample deltas | 80/80; sample counts 135/135; delta 0 | `python scripts/multi_worker_probe.py` | **COMPLETE** for two same-host processes | Multi-host/multi-pod not tested |
| A12 | Live OpenAI, Anthropic and Gemini success plus invoice-level cost | LiteLLM adapters; wire-level mocked tests; opt-in `scripts/live_provider_smoke.py` with bounded preflight | Live smoke only with funded keys; never print/commit; mocked tests are not a pass | Credential booleans all False; default live-smoke preflight `SKIPPED`; no commercial call or invoice | `python scripts/live_provider_smoke.py` | **BLOCKED BY EXTERNAL PREREQUISITE** | No funded accounts/quota/invoice access; no billing evidence |
| A13 | Multi-gateway HA, TLS, PostgreSQL recovery, Redis failover, health removal, secrets, backup, monitoring | Distributed Patroni/etcd with etcd mTLS, Redis Sentinel, two HAProxy/keepalived nodes, two mTLS gateways, fence and pinned harnesses in `deploy/ha/distributed/` | Three independent-VM failover runs; dual-LB failover; replica, leader-isolation and fully unreachable host-API fence; no-promotion failure gate; trusted/missing/untrusted/expired/wrong-CA/rotated/SAN TLS probes; etcd mTLS and peer-CA replacement; Sentinel quorum loss/recovery; encrypted off-host PITR with corruption rejection; gateway CA/server/client rotation; backup/restore; earlier one-host drills retained | Gateway removal/re-entry 0.531-1.859 s / 0.484-1.984 s; PG clean promotion 2.016-2.047 s, rejoin 2.156-2.610 s; Redis promotion 6.047-6.922 s; queue 51.453-64.734 s; dual-LB owner transition 0.25-0.48 s, readiness after owner 0.05-0.06 s, stop-start to ready 1.88/11.19 s (36/37 and 6/6 probes); unreachable-primary poweroff 0.28 s, promotion 3.05 s, rejoin 13.48 s, no-promotion gate 28.27 s; Sentinel quorum loss 38/38 success while master healthy, zero promotion and 140 fast 503s when master down; etcd peer-CA rejection and 3/3 restore; off-host PITR RTO 3.59 s, target-age RPO 19.02 s, corruption rejected; gateway rotation new server/client accepted, old client overlap accepted; live mTLS matrix 24/24 (PG, Redis, gateway); PG restore 300/300, Redis 26/26 | `python deploy/ha/distributed/deploy.py`; `.../validate.py`; `.../fence_test.py`; `.../leader_fence_test.py`; `.../unreachable_fence.py`; `.../lb_failover.py`; `.../sentinel_quorum.py`; `.../etcd_mtls_test.py`; `.../offhost_pitr.py`; `.../rotate_gateway_mtls.py`; `.../mtls_matrix.py`; `.../backup_restore.py` | **PARTIAL** | Still one physical Windows host/power/network/disk domain; fence is `VBoxManage`, not managed power/STONITH; off-host archive is same host with no schedule/retention/KMS; etcd and PostgreSQL/Redis server CAs not rotated online; no secret manager or formal split-brain proof |
| A14 | Actual alert delivery through Alertmanager/webhook: six alerts, labels, severity, routing, recovery, suppression, receiver-down | Six rules; `scripts/alert_six_rules.py`; `scripts/alerting_e2e.py`; `scripts/alert_repeat_probe.py` | Real rule lifecycles; direct API repeat/silence; receiver-down | Six rules passed real lifecycle 21:00:39-21:49:33 UTC; delivery 0.02-0.19 s; clear 44.70-348.61 s; fixed-budget rerun 6/6; silence expiry and receiver 0->1->0 | `python scripts/alert_six_rules.py`; `python scripts/alerting_e2e.py` | **COMPLETE for local Prometheus/Alertmanager/webhook path** | No production pager/email, Alertmanager clustering or on-call escalation |
## Phase requirement checklist

The preserved BASWE phase checklist is tracked in the v1.5 matrix. This table
gives the independent disposition; the matrix has the per-item implementation
and evidence references.

| Phase / item | Requirement summary | Status | Main limitation |
| --- | --- | --- | --- |
| 1.1 | FastAPI OpenAI-compatible service: `/v1/chat/completions`, streaming, usage | **COMPLETE** | Mock/live adapters; no funded live call |
| 1.2 | LiteLLM normalizes provider differences; real adapter plus deterministic mocks | **COMPLETE for mock/adapter; live BLOCKED** | No provider key/quota |
| 1.3 | At least three provider configurations, independent enablement and env credentials | **COMPLETE structurally; live BLOCKED** | Disabled live rows; no live call |
| 1.4 | Tenant, feature and request-id metadata | **COMPLETE** | Client cannot set tenant |
| 2.1 | Rolling success rate and p50/p95/p99 per provider | **COMPLETE** | Host contention affects measurements |
| 2.2 | Error taxonomy: rate limit, timeout, server, connection, unavailable, content filter | **COMPLETE** | Local fault injection |
| 2.3 | Redis rolling window survives restart | **COMPLETE for single-node RDB** | No zero-loss/HA guarantee |
| 2.4 | `/metrics` before failover, token-protected | **COMPLETE** | Production scrape not deployed |
| 3.1 | Closed/open/half-open circuit breaker | **COMPLETE** | Local Redis/PostgreSQL |
| 3.2 | Trip on error rate or p95 latency | **COMPLETE** | High-concurrency tests intentionally disable latency trip |
| 3.3 | Route to next provider by request class | **COMPLETE** | No live class-specific provider validation |
| 3.4 | Automatic half-open recovery | **COMPLETE** | Local only |
| 3.5 | Hedging: delay, first valid, cancel loser, cost | **COMPLETE** | Mock latency model |
| 4.1 | Interactive vs deferrable boundary | **COMPLETE** | Local |
| 4.2 | Durable queue with backoff, jitter, leases/fencing, dead-letter | **COMPLETE** | At-least-once; no zero provider duplication proof |
| 4.3 | Idempotency prevents duplicate side effects | **COMPLETE** | Local DB; distributed replay exercised |
| 5.1 | Grafana RPS/errors/p95/breakers/failovers/queue/cost | **COMPLETE** | Production datasource/load not provisioned |
| 5.2 | Chaos endpoint/proxy, six modes, disabled by default | **COMPLETE** | Not all malformed/auth inputs |
| 5.3 | ~90-second recovery demo | **COMPLETE** | Recorded v1.3 media; behavior re-tested |
| 5.4 | Degrade live provider while dashboard shows trip/reroute/recovery | **COMPLETE for local stack** | Independent hardware remains A13 PARTIAL |
## Implementation, measurement and operational readiness are separate

### Implementation completeness

**INCOMPLETE for the full BASWE completion bar.** All core application paths
(providers, routing, budgets, queue, idempotency, observability) are implemented
and have local automated coverage. The distributed deployment assets are present
and exercised. However A10 is an unmet quantitative target, A13 has named
security and failure-domain gaps, and A12 has no external validation. Marking
the project complete would contradict the evidence.

### Measurement completeness

**SUFFICIENT FOR THE LOCAL CLAIMS; INCOMPLETE FOR PRODUCTION.** The repository
now has repeated, timestamped, raw evidence for SQLite/PostgreSQL tests, mTLS,
three independent-VM failover runs, replica and leader-isolation fence drills,
backup/restore and full quality gates, including encrypted off-host PITR. It does not have
independent hardware/power, an off-site backup service, production load,
commercial-provider calls, invoices, or a managed-power split-brain proof. No
estimate is substituted for those missing measurements.

### Operational readiness

**NOT PRODUCTION-READY.** The lab is reproducible and observable. Etcd mTLS,
dual HAProxy/keepalived, VIP-based DB routing, encrypted off-host PITR and scoped
gateway/etcd rotation are now exercised. Production deployment still needs:
independent physical/zone failure domains; managed power/STONITH; an off-site
backup service with retention and KMS/HSM custody; a secret manager and broader
certificate lifecycle automation; capacity/load validation on production
hardware; and funded provider/billing validation. A10's sub-10 ms target also
remains unmet.

## Quality gate snapshot (final tree)

| Gate | Result |
| --- | --- |
| Ruff app/tests | pass |
| Ruff format app/tests | 81 files formatted, check pass |
| MyPy app | 39 source files, no issues |
| SQLite pytest | **265 passed** |
| PostgreSQL pytest | **265 passed** |
| Frontend Vitest | 4 passed |
| Playwright | 6 passed |
| Production build | 687.26 kB JS, 194.98 kB gzip; chunk-size warning |
| `npm audit --omit=dev` | 0 vulnerabilities |
| Compose config (base and HA) | pass |
| Prometheus rules | 6 rules, success |
| Smoke (queue enabled) | ALL SMOKE CHECKS PASSED |
| Alembic | head `c2a4e6f8b901`, no new operations |

The full test count is 265, not the 255 recorded in the earlier v1.5 matrix;
the new internal-TLS and host-PID fence-guard tests account for the increase.

## Evidence index

| Evidence | Purpose |
| --- | --- |
| `docs/evidence/mtls-validation-20261201T045035Z.json` | Final real PG/Redis app-level mTLS pass |
| `docs/evidence/mtls-matrix-20261202T000450Z.json` | Live distributed mTLS matrix: PG, Redis and gateway; trusted/missing/untrusted/expired/wrong-CA/rotated/SAN, 24/24 |
| `docs/evidence/mtls-matrix-20261202T000328Z.json` | Earlier PG/Redis matrix pass; retained, not counted |
| `docs/evidence/mtls-matrix-20261202T000224Z.json` | Earlier PG/Redis-only pass without captured server log; retained, not counted |
| `docs/evidence/mtls-validation-20261201T024322Z.json` | Earlier real mTLS pass |
| `docs/evidence/ha-distributed-20261201T040356Z.json` | Independent-VM failover run 1 |
| `docs/evidence/ha-distributed-20261201T040705Z.json` | Independent-VM failover run 2 |
| `docs/evidence/ha-distributed-20261201T040920Z.json` | Independent-VM failover run 3 |
| `docs/evidence/fence-distributed-20261201T042357Z.json` | Replica fence pass 1 |
| `docs/evidence/fence-distributed-20261201T044146Z.json` | Replica fence pass 2 |
| `docs/evidence/leader-fence-20261201T052149Z.json` | Retained failed leader-isolation run (fence lacked host PID) |
| `docs/evidence/leader-fence-20261201T053004Z.json` | Leader-isolation fence pass; old write rejected, rejoin and idempotency verified |
| `docs/evidence/backup-restore-distributed-20261201T041131Z.json` | PostgreSQL dump/restore + Redis RDB check (earlier) |
| `docs/evidence/backup-restore-distributed-20261201T053300Z.json` | Post-leader-fence 300/300 PostgreSQL restore + 26/26 Redis reload |
| `docs/evidence/mtls-validation-20261201T024157Z.json` | Retained failed mTLS attempt |
| `docs/evidence/ha-distributed-20261201T035814Z.json` | Retained invalid 404 drill |
| `docs/evidence/fence-distributed-20261201T041238Z.json` | Retained failed fence (no host PID) |

## Reproduction and provenance

All commands run from the repository root on the Windows host described above.
Test services: PostgreSQL on 55432, Redis on 56379. The distributed lab uses
static guest addresses and generated `.generated/` secrets/certificates that are
ignored by Git.

```powershell
$env:SHG_TEST_DATABASE_URL='postgresql+asyncpg://gateway:gateway@localhost:55432/gateway_test'
$env:SHG_TEST_REDIS_URL='redis://localhost:56379/15'
& backend\.venv\Scripts\python.exe -m pytest backend/tests -q
& backend\.venv\Scripts\python.exe -m pytest backend/tests -q -m postgres
docker build -f docker/backend.Dockerfile -t shg-backend:dist .
python deploy/ha/distributed/deploy.py
python deploy/ha/distributed/validate.py
python deploy/ha/distributed/backup_restore.py
python deploy/ha/distributed/fence_test.py --node shg-node-a
python deploy/ha/distributed/leader_fence_test.py --timeout 180 --rejoin-timeout 240
python benchmarks/mtls_validation.py
python deploy/ha/distributed/mtls_matrix.py
```

Failed experiments are retained with their timestamps and are not re-labelled
as passes. No RPO=0 or guaranteed RTO is claimed. No commercial-provider
validation is claimed without calls and billing evidence.