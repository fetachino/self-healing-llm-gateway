# Independent-VM HA validation (v1.5.1)

Status: **PARTIAL**. This document records genuine separate VirtualBox guests,
not a one-host container simulation. It also states exactly where the test
stops: the guests share one physical Windows host, etcd is plaintext, HAProxy
is single-instance, and backups are not off-host. Do not read this as a
production HA or disaster-recovery certification.

## 1. Environment and provenance

| Item | Value |
| --- | --- |
| Host | Windows 11 Home 26300, 24 logical CPUs, 32 GB RAM, VirtualBox 7.2.16 |
| Guests | `shg-node-a` 192.168.99.101, `shg-node-b` .102, `shg-node-c` .103 |
| Guest runtime | Docker 19.03.12 on boot2docker; headless VirtualBox guests |
| Database | PostgreSQL 16 in Patroni 4.0.4, synchronous mode, 3 etcd members |
| Coordination | etcd v3.5.17; client/peer URLs are HTTP in this lab |
| Cache/coordination | Redis 7.4.12, TLS-only listeners, 3 Sentinel members |
| Proxy | HAProxy 2.9-alpine on guest C, HTTPS 8443 for gateways, TCP 5433 for PostgreSQL |
| Gateway | `shg-backend:dist`, app 1.5.0, one worker per guest, uvicorn mTLS on 8000 |
| Certificates | Test CA, 30-day server/gateway/replicator certificates; generated under the ignored `.generated/` directory |
| Raw evidence | `docs/evidence/ha-distributed-*.json`, `fence-distributed-*.json`, `backup-restore-distributed-*.json`, `mtls-validation-*.json` |

The three guests are separate OS instances with separate Docker daemons and
separate failure at the guest level. They are **not** independent hardware,
power feeds, disks or network paths: killing the Windows host kills all three.
The test therefore proves more than a Compose simulation, but less than a
multi-host production datacenter.

## 2. Build and deployment procedure

```powershell
docker build -f docker/backend.Dockerfile -t shg-backend:dist .
docker build -t shg-patroni:dist deploy/ha/distributed/patroni
python deploy/ha/distributed/deploy.py
python deploy/ha/distributed/validate.py
python deploy/ha/distributed/backup_restore.py
python deploy/ha/distributed/fence_test.py --node shg-node-a
python benchmarks/mtls_validation.py
```

`deploy.py` prepares all three guests, loads images, starts etcd/Patroni/Redis/
Sentinel/fence containers, seeds the ledger and starts gateways. It wipes the
distributed lab data on a normal deployment; that is intentional for a
reproducible lab and is not a production upgrade procedure.

## 3. TLS and mTLS boundaries

| Path | Result | Boundary |
| --- | --- | --- |
| Client to HAProxy 8443 | HTTPS 200 with the test CA | HAProxy terminates external TLS |
| Plain HTTP to 8443 | Rejected (`RemoteProtocolError`) | No plaintext listener |
| Gateway 8000 without client certificate | Rejected | uvicorn `--ssl-cert-reqs 2` |
| Gateway 8000 with gateway certificate | 200 | mTLS succeeds |
| PostgreSQL via HAProxy 5433 without client certificate | Rejected by PostgreSQL: `connection requires a valid client certificate` | HAProxy PG is TCP passthrough; PostgreSQL performs end-to-end mTLS |
| PostgreSQL via HAProxy 5433 with gateway certificate | `SELECT 1` returned 1 | End-to-end database mTLS |
| Redis 6379 without client certificate | TLS alert `certificate required` | Redis TLS-only with `tls-auth-clients yes` |
| Redis 6379 with gateway certificate | `PONG` | Client certificate accepted |
| etcd 2379/2380 | Plain HTTP | **Not mTLS**; explicit gap |

HAProxy does not inspect the PostgreSQL client certificate. That is deliberate:
the PostgreSQL frontend has no TLS termination, and PostgreSQL's
`hostssl ... clientcert=verify-ca` policy enforces the certificate. This is
accurate for the tested path; it is not a claim that HAProxy itself validates
database clients.

`benchmarks/mtls_validation.py` also starts real TLS-only PostgreSQL 16 and
Redis 7 containers and runs the application's own DB/Redis code against them.
The final run is `docs/evidence/mtls-validation-20261201T045035Z.json`; the
earlier failed run `...024157Z.json` is retained and is not counted as a pass.

`mtls_matrix.py` added read-only probes against the live PostgreSQL primary and
Redis master over their direct node addresses. The final run is
`docs/evidence/mtls-matrix-20261202T000450Z.json` (all 24 assertions true; the
earlier `...000224Z.json` and `...000328Z.json` passes are retained but not
counted because they lacked the full three-path matrix):

| Probe | PostgreSQL | Redis | Gateway `readyz` |
| --- | --- | --- | --- |
| Lab gateway certificate | accepted, `SELECT 1` | accepted, `PING` | 200 |
| No client certificate | rejected | rejected | rejected |
| Client certificate signed by an untrusted CA | rejected | rejected | rejected |
| Expired client certificate | rejected | rejected | rejected |
| Client trusting a different CA for the server | rejected | rejected | rejected |
| Rotated client certificate, same lab CA | accepted | accepted | 200 |
| Server identity matches SAN | accepted | accepted | accepted |
| Wrong hostname / SAN mismatch | rejected | rejected | rejected |

The PostgreSQL server log independently records `unable to get local issuer
certificate` for the untrusted certificate, `certificate has expired` for the
expired certificate and `connection requires a valid client certificate` for the
missing certificate. Redis returned `unknown ca`, `certificate expired` and
`certificate required` alerts.

This matrix rotates a **client** certificate and exercises server-side rejection
of untrusted and expired client certificates. It does **not** replace the trust
store on the running PostgreSQL or Redis servers, does not rotate the server
certificate or CA, and does not test external HAProxy certificate rotation.
Those remain explicit gaps; no "certificate rotation complete" claim is made.

## 4. Repeated failover drill

Three complete runs used the same topology and the public `smart-chat` model:
`ha-distributed-20261201T040356Z.json` (101.593 s),
`...040705Z.json` (123.610 s) and `...040920Z.json` (110.512 s). The earlier
`...035814Z.json` is retained as **INVALID**: it used the non-public
`mock-primary-v1` model, produced 404s, and its HAProxy stats parser returned
empty timing fields. It is not used in any table below.

| Measurement | Run 1 (040356) | Run 2 (040705) | Run 3 (040920) |
| --- | ---: | ---: | ---: |
| Gateway stop to HAProxy DOWN | 1.500 s | 0.531 s | 1.859 s |
| Gateway restart to `/readyz` | 12.328 s | 17.344 s | 11.750 s |
| Gateway re-entry to HAProxy UP | 1.453 s | 1.984 s | 0.484 s |
| Requests during gateway removal | 40/40 | 40/40 | 40/40 |
| PostgreSQL old primary | C | A | B |
| PostgreSQL new primary | A | B | C |
| PostgreSQL promotion observation | 0.015 s* | 2.016 s | 2.047 s |
| Former primary rejoin | 2.610 s | 2.156 s | 2.516 s |
| PostgreSQL traffic success during failover | 6/17 (35.29%) | 9/21 (42.86%) | 8/17 (47.06%) |
| Redis old master | A | C | A |
| Redis new master | C | A | C |
| Redis Sentinel promotion | 6.140 s | 6.047 s | 6.922 s |
| Redis traffic success during failover | 6/65 (9.23%) | 8/64 (12.50%) | 9/61 (14.75%) |
| Deferred queue completion | 51.453 s | 64.734 s | 62.063 s |
| Queue final state / attempts / one row | succeeded / 2 / true | succeeded / 2 / true | succeeded / 2 / true |

* The 0.015 s value is the interval from the return of `docker stop` to the
first successful `/primary` poll. Patroni may have completed the election while
the stop command was still returning, so this is not a promotion latency and is
excluded from the 2.016-2.047 s range. All three runs ended with exactly one
primary.

Every valid run also checked: idempotency row count was 1 before and after
failure, the replay was accepted with `replayed=true`, the former PostgreSQL
primary reached `/replica`, and the former Redis master reported `slave`.
Those checks passed in all three runs. Traffic dropped during promotion and
Sentinel election; this document does not claim zero failed requests.

Aggregate client-observed latency across the three valid runs (nearest-rank
percentiles; the samples are small and are not a capacity curve):

| Traffic path | Requests | Success | HTTP 200 / 500 / 503 | p50 | p95 | p99 |
| --- | ---: | ---: | --- | ---: | ---: | ---: |
| External LB during gateway removal | 120 | 120 (100%) | 120 / 0 / 0 | 328 ms | 422 ms | 562 ms |
| External LB during PostgreSQL failover | 55 | 23 (41.82%) | 23 / 7 / 25 | 234 ms | 3,047 ms | 3,093 ms |
| External LB during Redis failover | 190 | 23 (12.11%) | 23 / 31 / 136 | 31 ms | 328 ms | 1,063 ms |

The PostgreSQL tail is dominated by a small number of long internal errors and
HAProxy 503s; most successful requests remained in the low hundreds of
milliseconds. Redis failures were mostly fast 503s while Sentinel converged.
These counts include every request sent, not only successful ones.

## 5. Deferred queue and ledger

The queue drill inserts a running job with an expired lease directly in
PostgreSQL, then observes the periodic sweep and worker recovery. In all three
valid runs the job finished `succeeded`, `attempts=2`, one row, `duplicate_rows=1`,
and replay was true. Completion times were 51.453-64.734 s, longer than the
one-host runs because the worker had to reconnect to the promoted database.
The injected-row method proves lease recovery and idempotent ledger behavior;
it does not prove that no provider-side side effect occurred before the crash.

## 6. Backup and restore

`backup_restore.py` produced `backup-restore-distributed-20261201T041131Z.json`:

| Check | Result |
| --- | --- |
| PostgreSQL `pg_dump -Fc` | 108,690 bytes, 0.75 s, 295 requests before |
| Restore into fresh database `gateway_restore_041131` | 3.782 s, 295 requests after, count matches |
| Redis BGSAVE | 111,062 bytes, 211 keys, `redis-check-rdb` exit 0, checksum OK |
| Redis TLS-only reload on port 6381 | DBSIZE 211, count matches |

A second, post-leader-fence run (`backup-restore-distributed-20261201T053300Z.json`)
restored 300/300 requests from a 110,335-byte dump in 5.25 s, and reloaded a
26-key Redis RDB (12,914 bytes) with DBSIZE 26/26 and `redis-check-rdb` exit 0.
The key count is lower than the earlier run because the Redis/TTL state had
changed; it is a consistency check, not a fixed-size expectation.

This is a logical dump plus RDB check, not PITR, not an off-host copy, and not
an RTO/RPO proof. The restored PostgreSQL database was dropped after counting.

## 7. Explicit fencing

The fence is a privileged `redis:7-alpine` container with `--pid=host` running
`/fence.sh`. It polls all three etcd endpoints; after 10 consecutive failures it
runs `sync` and `poweroff -f`. The host-PID option is required: without it the
container's `poweroff` only ends the container and the guest continues running.

### 7.1 Replica fence (earlier runs)

| Run | Blocked | Guest stopped | Surviving DB primary | LB `/readyz` | Replay rows | Restart to SSH/gateway |
| --- | ---: | ---: | --- | --- | ---: | --- |
| `...042357Z` | etcd 2379 on A | 80.94 s | C | 200 | 1 | 64.19 s / ready |
| `...044146Z` | etcd 2379 on A | 79.28 s | C | 200 | 1 | 72.02 s / ready |

The failed earlier attempt `fence-distributed-20261201T041238Z.json` installed
the same iptables rule but the guest did not stop within 120.23 s (the fence
container lacked host PID). It is retained, not relabelled as a pass. The two
passing runs stopped A, a replica; they do not by themselves prove leader
fencing.

### 7.2 Leader-isolation fence (2026-12-01T05:21/05:30Z)

`leader_fence_test.py` isolates the **current primary** from etcd, waits for a
survivor to be promoted, and attempts a direct authenticated write to the old
primary before waiting for the fence. A successful old-primary write would be
split brain and would fail the drill.

```powershell
python deploy\ha\distributed\leader_fence_test.py --timeout 180 --rejoin-timeout 240
```

| Run | Old primary | New primary | New primary detected | Old-primary write after promotion | Fence stop | Rejoin as replica | LB ready | Idempotency rows | Result |
| --- | --- | --- | ---: | --- | ---: | ---: | ---: | ---: | --- |
| `...052149Z` | C | B | 29.73 s | Rejected: `ReadOnlySQLTransactionError` | **not stopped**; harness timeout 181.16 s | not reached | not reached | not reached | **FAIL (runtime defect)** |
| `...053004Z` | A | C | 25.42 s | Rejected: `ReadOnlySQLTransactionError` | 84.48 s stopped | 7.719 s | 0.094 s | 1 | **PASS** |

The first run exposed a real deployment defect: the running `fence-c` container
had no `HostConfig.PidMode=host`, so the fence logged
`FENCING: powering off guest` and was restarted by Docker while the guest stayed
up. `deploy.start_fence()` only checked `State.Running`. It now requires the
exact state `true|host` and fails deployment otherwise. All three fence
containers were recreated with host PID mode before the passing run. The failed
run is retained as `leader-fence-20261201T052149Z.json`; it is not relabelled.

In the passing run, the old primary was already read-only before the poweroff,
the new primary accepted a direct write, the old primary was stopped by the
fence, restarted, and rejoined as a replica. This is evidence of no observed
split-brain write in this drill, not a formal proof against arbitrary network
partitions or a failed Docker daemon.

This is a lab STONITH-equivalent, not a managed power controller. It does not
protect against a failed Docker daemon, a host that never schedules the fence
container, or a network partition that also prevents the fence from reaching
the guest. Etcd quorum plus Patroni still provides the normal single-leader
path.

## 8. Limitations and non-claims

1. **Same physical host.** All guests share one Windows kernel host, CPU, RAM,
   disk and virtual switch. A host/power/disk failure is a total outage; this
   is not independent-host or multi-zone validation.
2. **Etcd is plaintext HTTP.** Client and peer traffic is not mTLS. This is an
   A13 security gap, even though PostgreSQL, Redis, gateway and external
   HAProxy paths use mTLS.
3. **HAProxy is single-instance on C.** Gateways use `C:5433` for PostgreSQL and
   `C:8443` is the public entry point. A C failure removes both the proxy and
   the only load-balancer path; this was not tested as an independent LB failure.
4. **No off-host backup, encryption-at-rest test, PITR, or secret manager.**
   Backups and certificates are lab-local; rotation is manual.
5. **No zero-loss claim.** PostgreSQL synchronous mode reduces loss but does not
   make RPO=0. Redis persistence is asynchronous and no AOF/RDB loss guarantee
   is claimed.
6. **No formal split-brain proof.** The leader-isolation drill is positive
   evidence, but no adversarial network partition plus managed power-controller
   test was performed, and the fence is a lab container rather than STONITH
   hardware.
7. **Mock providers only.** All traffic uses the deterministic mock fleet. No
   commercial-provider call, invoice or billing evidence was produced.
8. **No Sentinel quorum-loss drill.** Sentinel is configured with quorum 2, but
   only primary loss with all three Sentinels available was measured. Stopping
   two Sentinels and then failing the master was not exercised; gateway behavior
   with an unreachable/lost quorum is therefore unmeasured.
9. **No fully unreachable old-primary fence case.** The leader drill dropped the
   old primary's etcd traffic while its PostgreSQL port remained reachable, so
   the direct write and poweroff were tested. A fence against a guest that is
   unreachable on every management path was not exercised; the missing-host-PID
   failure is a different failure mode.

## 9. Overall result

The independent-VM paths for gateway removal/re-entry, PostgreSQL promotion and
rejoin, Redis Sentinel promotion, deferred-queue recovery, logical backup/restore
and explicit leader/replica fencing are implemented and measured. The
feature-domain caveats above keep A13 **PARTIAL**, not COMPLETE. The earlier one-host results remain in
`docs/v1.5.0-requirements-traceability.md` and are not replaced by this document.
