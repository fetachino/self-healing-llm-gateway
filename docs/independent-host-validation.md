# Independent-VM HA validation (v1.5.1)

Status: **PARTIAL**. This document records genuine separate VirtualBox guests,
not a one-host container simulation. The gateway/public and database entry
points now have two HAProxy/keepalived nodes, etcd is mTLS-only, and encrypted
backup/PITR is stored outside the guests. It also states exactly where the test
stops: the guests share one physical Windows host and one power/network failure
domain, there is no managed power/STONITH device, and the off-host archive is
outside the VMs but still on the same Windows host. Do not read this as a
production HA or disaster-recovery certification.

## 1. Environment and provenance

| Item | Value |
| --- | --- |
| Host | Windows 11 Home 26300, 24 logical CPUs, 32 GB RAM, VirtualBox 7.2.16 |
| Guests | `shg-node-a` 192.168.99.101, `shg-node-b` .102, `shg-node-c` .103 |
| Guest runtime | Docker 19.03.12 on boot2docker; headless VirtualBox guests |
| Database | PostgreSQL 16 in Patroni 4.0.4, synchronous mode, 3 etcd members |
| Coordination | etcd v3.5.17; separate client/peer CAs, SAN validation and mTLS on both listeners |
| Cache/coordination | Redis 7.4.12, TLS-only listeners, 3 Sentinel members |
| Proxy | HAProxy 2.9-alpine on guests A and C behind a keepalived VIP, HTTPS 8443 for gateways, TCP 5433 for PostgreSQL |
| Gateway | `shg-backend:dist`, app 1.5.0, one worker per guest, uvicorn mTLS on 8000 |
| Certificates | Test CA, 30-day server/gateway/replicator certificates; generated under the ignored `.generated/` directory |
| Raw evidence | `docs/evidence/ha-distributed-*.json`, `fence-distributed-*.json`, `backup-restore-distributed-*.json`, `mtls-validation-*.json`, `etcd-mtls-*.json`, `sentinel-quorum-*.json`, `lb-failover-*.json`, `offhost-pitr-*.json`, `unreachable-fence-*.json`, `gateway-pki-rotation-*.json` |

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
python deploy/ha/distributed/lb_failover.py --out docs/evidence
python deploy/ha/distributed/unreachable_fence.py --out docs/evidence
python deploy/ha/distributed/sentinel_quorum.py --out docs/evidence
python deploy/ha/distributed/etcd_mtls_test.py --out docs/evidence
python deploy/ha/distributed/offhost_pitr.py --out docs/evidence
python deploy/ha/distributed/rotate_gateway_mtls.py --out docs/evidence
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
| etcd 2379/2380 | Rejected without a trusted client cert; accepted with the etcd client cert | mTLS on client and peer listeners, separate etcd CA |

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
store on the running PostgreSQL or Redis servers. Separate etcd and gateway
rotation drills cover their own trust domains; the public HAProxy listener CA
and the PostgreSQL/Redis server CA were not rotated in this lab.

### 3.1 etcd mTLS and peer trust

`generate_certs.py` now creates a separate etcd CA, server certificates for all
three members/SANs, and client certificates for Patroni. `etcd_mtls_test.py`
proves a client with no certificate is rejected, a client signed by a rogue CA
is rejected, and a normal etcd client succeeds. It also replaces the peer CA on
one member, observes that member report unhealthy with
`certificate signed by unknown authority`, restores the CA, and waits for 3/3
health. Passing evidence is
`docs/evidence/etcd-mtls-20261202T042251Z.json`; the failed attempts before it
are retained. The drill does not rotate the etcd CA or certificates online.

### 3.2 Gateway internal server/client rotation

`rotate_gateway_mtls.py` generates a second CA (`SHG rotation CA 2`) and new
gateway server and HAProxy backend client certificates, installs an overlapping
CA bundle on HAProxy and the gateways, then switches the gateway server and
HAProxy client material. It verifies the new direct mTLS path and the public
VIP with both old and new clients while old and new CAs overlap, then verifies
that HAProxy accepts only the new CA for its backend connection. The gateway
trust store intentionally keeps both CAs because that same file is also the
outbound PostgreSQL/Redis trust store; removing the old CA there during this
drill would break the data plane. The passing evidence is
`docs/evidence/gateway-pki-rotation-20261202T045540Z.json`; earlier failed runs
and their evidence files are retained. This is a scoped rotation, not a full
PKI replacement: the public certificate, PostgreSQL/Redis server certificates
and etcd CA were not rotated.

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

This is a logical dump plus RDB check, not PITR and not an RTO/RPO proof. The
restored PostgreSQL database was dropped after counting.

### 6.1 Encrypted off-host archive and clean-target PITR

`offhost_pitr.py` takes a physical `pg_basebackup -X stream`, copies the current
WAL segment plus the base backup into a bundle, downloads it to the Windows
host, and writes one AES-256-GCM archive under
`C:\Users\abald\.shg-offhost\backups\`. The key is outside the repository and
the guest VMs. The script truncates and bit-flips copies of the archive; both
fail authentication with `InvalidTag` and are never restored.

The restore target is a disposable PostgreSQL container on the other guest,
with a separate port (55432), Unix-socket-only access and `ssl=off`. It restores
the base backup, replays archived WAL to a recorded LSN, promotes, and checks
that the marker committed at the target is present and a later marker is absent.
Passing evidence is `docs/evidence/offhost-pitr-20261202T050029Z.json`:

| Measurement | Result |
| --- | --- |
| Base backup | 6.89 s |
| Bundle creation | 11.50 s, 6,417,611 bytes |
| Encrypted archive | 6,417,866 bytes, AES-256-GCM |
| Clean-target restore to ready | 3.59 s (RTO for this archive size) |
| PITR target / later marker | 1 row present / 0 rows present |
| Recovery-point age at archive close | 19.02 s (RPO measurement below) |
| Truncated / bit-flipped archive | both rejected, no restore |

The RPO number is the age of the selected commit target when the encrypted
archive was closed, not a continuous WAL-shipping lag. It does not prove that a
crash at an arbitrary instant loses at most 19 s; it proves the archive contains
a consistent target and that recovery stops there. The archive is off-host with
respect to the VMs but still on the same physical Windows host, so it does not
survive loss of that host. There is no scheduled backup, retention policy,
off-site copy or KMS/HSM-backed key custody.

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

### 7.3 Fully unreachable former primary

`unreachable_fence.py` pauses Patroni, drops all IPv4 traffic to and from the
primary on the data network, and only then powers the guest off through the
VirtualBox host API. The old primary therefore has no SSH, database, etcd or
guest-side fence path. Passing evidence is
`docs/evidence/unreachable-fence-20261202T042803Z.json`:

| Check | Result |
| --- | --- |
| Old primary before / after | B / VirtualBox `Stopped`, SSH unavailable |
| Host poweroff command | 0.156 s; guest state `poweroff` in 0.06 s |
| Survivor promotion | C in 3.05 s |
| Old primary restart and rejoin | 13.48 s as replica |
| New primary idempotency rows | 1 after replay |
| Failure gate: fence API unavailable, new primary isolated | no promotion for 28.27 s |
| Failure gate cleanup | isolation removed, C remained primary |

The failure gate is the important safety check: if the fence cannot be
performed, Patroni does not promote a survivor. The fence is a host API
(`VBoxManage controlvm poweroff`), not a managed power/STONITH controller, and
the host API shares the physical Windows host with all guests.

## 8. Dual HAProxy and keepalived

`lb_failover.py` runs HAProxy and keepalived on guests A and C. Keepalived uses
VRRP unicast on `eth1`, VRID 51, priorities A=150 and C=100, `nopreempt`, and
moves the VIP `192.168.99.100`. The gateway database URL is
`postgresql+asyncpg://...@192.168.99.100:5433/gateway`; it no longer contains
the fixed `C:5433` address.

The final passing run is `docs/evidence/lb-failover-20261202T050327Z.json`:

| Failure | VIP owner transition | VIP ready after owner | Stop start to ready | Probe traffic |
| --- | ---: | ---: | ---: | --- |
| Stop HAProxy on A | A to C in 0.48 s | 0.05 s | 11.19 s | 36/37 (97.3%); one connect timeout |
| Stop keepalived on C | C to A in 0.25 s | 0.06 s | 1.88 s | 6/6 |

The 11.19 s includes the graceful `docker stop` before the VRRP transition;
the post-transition readiness is 0.05 s. The HAProxy failure lost one client
connection during the stop. The result shows the VIP path survives loss of one
proxy or one VRRP daemon; it does not prove zero interruption. Both proxies are still guests
on the same physical host, so this is not an independent network or power
failure domain.

## 9. Redis Sentinel quorum loss

`sentinel_quorum.py` produced
`docs/evidence/sentinel-quorum-20261202T012648Z.json`. With two Sentinels
stopped, quorum is lost while the Redis master remains healthy: 38/38 requests
succeeded in the 10.25 s window and the master did not move. With quorum still
lost and the master stopped, no Sentinel promotion occurred for 25.61 s; all
140 requests failed fast with HTTP 503 and the remaining Redis roles stayed
`slave`. After both Sentinels were restarted, C was promoted in 3.78 s, the old
master rejoined as a replica in 10.61 s, and 51/51 requests succeeded.

Redis replication is asynchronous. The drill proves quorum-loss behavior and
recovery, not zero data loss or an RPO guarantee. Sentinels and Redis still share
the same physical host.

## 10. Limitations and non-claims

1. **Same physical host.** All guests share one Windows kernel host, CPU, RAM,
   disk and virtual switch. A host/power/disk failure is a total outage; this
   is not independent-host or multi-zone validation.
2. **Etcd mTLS is not an automated PKI.** Client/peer trust, certificate
   onboarding and CA replacement are manually driven and were tested by a
   one-member trust-anchor drill, not by online certificate rotation or
   revocation of a compromised etcd identity.
3. **Both HAProxy/keepalived nodes share the physical host.** The VIP survives
   one proxy or VRRP-daemon failure, but not Windows-host, power or virtual-switch
   loss. The VIP is a lab-local address, not an externally managed load balancer.
4. **The off-host archive is outside the VMs, not outside the host.** It does not
   survive loss of the Windows host. There is no backup schedule, retention,
   off-site copy, KMS/HSM key custody or automated restore service. The measured
   RPO is the selected commit-target age at archive close, not continuous WAL
   shipping lag.
5. **No zero-loss claim.** PostgreSQL synchronous mode reduces loss but does not
   make RPO=0. Redis persistence is asynchronous and no AOF/RDB loss guarantee
   is claimed.
6. **No formal split-brain proof.** The host-API fence and the no-promotion
   failure gate are positive evidence, but the fence is `VBoxManage`, not a
   managed power/STONITH controller, and the host API shares the same physical
   Windows host.
7. **Mock providers only.** All traffic uses the deterministic mock fleet. No
   commercial-provider call, invoice or billing evidence was produced.
8. **Sentinel quorum-loss behavior is measured, not loss-bounded.** With quorum
   lost the gateway returned fast 503s and no promotion occurred; Redis
   replication remains asynchronous, so no RPO or bounded outage is claimed.
9. **PKI rotation is scoped.** Gateway server/HAProxy client rotation and a
   one-member etcd trust-anchor replacement were exercised. The public HAProxy
   listener CA, PostgreSQL/Redis server certificates and the etcd CA were not
   rotated online, and no secret manager or automated revocation exists.

## 11. Overall result

The independent-VM paths for gateway removal/re-entry, PostgreSQL promotion and
rejoin, dual-LB failover, Redis Sentinel promotion and quorum loss,
etcd mTLS/peer trust, deferred-queue recovery, encrypted archive/PITR, and
host-API fencing of an unreachable primary are implemented and measured. The
shared physical-host, unmanaged power-control and scoped-PKI caveats above keep
A13 **PARTIAL**, not COMPLETE. The earlier one-host results remain in
`docs/v1.5.0-requirements-traceability.md` and are not replaced by this document.
