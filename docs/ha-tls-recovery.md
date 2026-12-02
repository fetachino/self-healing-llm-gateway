# HA, TLS and recovery in v1.5.x

This document separates what was **tested locally on one host** from what a
production deployment must supply. The gateway process is stateless apart from
its PostgreSQL ledger and Redis coordination state. That makes the request path
horizontally scalable in principle, but it is not by itself a multi-host HA
guarantee.

## Local topologies

Two deliberately separate Compose stacks exist:

1. `deploy/ha/docker-compose.yml` - the original TLS/load-balancer reference
   with one PostgreSQL and one Redis. It proves health removal and TLS, not
   automatic database failover.
2. `deploy/ha/replicated/docker-compose.yml` - the A13 single-host simulation:
   two Patroni-managed PostgreSQL nodes with etcd3, one Redis primary plus two
   replicas and three Sentinels, two gateways and HAProxy. This adds local
   promotion, rejoin, partition and persistence drills.

These two stacks are retained as **single-host multi-container simulations**.
A third topology, `deploy/ha/distributed/`, runs on three separate VirtualBox
guests with static addresses, Patroni/etcd, Redis Sentinel, HAProxy and two
gateways. It is documented in `docs/independent-host-validation.md`. The guests
are separate failure domains at the guest level, but they share one physical
Windows host, CPU, disk and virtual switch, so this is **not** independent
hardware, power or network-path validation. A13 remains **PARTIAL** for that
reason and for the security gaps listed in the disposition below.

## Independent-VM validation (new in v1.5.1)

The distributed lab is built by `deploy/ha/distributed/deploy.py` and drilled by
`validate.py`, `fence_test.py` and `backup_restore.py`. Three VirtualBox guests
(A/B/C at 192.168.99.101/102/103) run Patroni 4.0.4 with PostgreSQL 16, three
etcd members, Redis 7 with three Sentinels, HAProxy on C and gateways on A/B.

The full method, raw results, failed runs and non-claims are in
`docs/independent-host-validation.md`. In brief, three valid repeated runs
measured gateway removal/re-entry 0.53-1.86 s / 0.48-1.98 s, PostgreSQL
promotion 2.02-2.05 s (one run's 0.015 s is not a promotion latency; see that
document), former-primary rejoin 2.16-2.61 s, Redis Sentinel promotion
6.05-6.92 s, and deferred-queue recovery 51.45-64.73 s. Two replica fences
stopped the guest after 80.94 s and 79.28 s. A leader-isolation run promoted a
survivor at 25.42 s, rejected the old primary's write as read-only, stopped the
old primary at 84.48 s, and rejoined it in 7.719 s; its earlier failed run is
retained. Logical PostgreSQL restore matched 300 requests and a TLS-only Redis
RDB reload matched 26 keys.

This does not close A13. The guests share one physical host and power/network
domain; etcd now uses mTLS with a peer-trust drill, HAProxy/keepalived runs on A
and C behind a VIP, the database URL uses that VIP instead of `C:5433`, and an
encrypted archive/PITR test lives outside the VMs. The remaining limits are
that the archive is still on the same Windows host with no schedule/retention,
the fence is a host API rather than managed power/STONITH, secrets are generated
locally rather than supplied by a secret manager, and the public/PostgreSQL/
Redis/etcd CAs were not rotated online. Those are explicit limitations, not
hidden assumptions. See `docs/independent-host-validation.md` for the current
evidence.

## Basic TLS/load-balancer reference

```
client
  |
  | HTTPS 8443 (self-signed locally)
  v
HAProxy 2.9  --- active GET /healthz every 2 s, fall 2 / rise 2
  |                         |
  v                         v
gateway-a:8000          gateway-b:8000
   \_________________________/
         shared PostgreSQL 16 + Redis 7
```

- Both gateways run the same image, one worker each, and are independently
  health-checked.
- HAProxy is the only public listener; neither gateway publishes a host port.
- The HAProxy stats endpoint binds only to `127.0.0.1:8404`.
- TLS terminates at HAProxy. The local certificate is self-signed and ignored
  by Git; production must use a managed certificate.
- The local stack uses `SHG_ENVIRONMENT=development` only because it seeds the
  deterministic mock providers. Production must use `production`, must not
  seed demo data, and must supply real provider credentials.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\ha\generate-certs.ps1
docker compose --env-file .env -f deploy/ha/docker-compose.yml up -d --build
& backend\.venv\Scripts\python.exe scripts\ha_drill.py
```

The final basic drill evidence is
`docs/evidence/ha-tls-drill-20261130T035000Z.json`: both containers reported
v1.5.0, TLS health returned 200, plaintext against the TLS port was rejected,
both gateways were initially UP, 12 requests split 6/6, stopping gateway-b made
HAProxy mark it DOWN, 10/10 requests succeeded on gateway-a, restart made it UP,
12 requests split 6/6 again, and there were 0 HTTP 5xx. The earlier pre-release
drill is preserved at `docs/evidence/ha-tls-drill-20261130T030823Z.json`.

The per-request `X-Gateway-Node` header comes from `SHG_NODE_NAME`. It is
optional, contains no secret, and lets an operator attribute a response to the
gateway chosen by the load balancer. It is not trusted for authorization.

## Replicated PostgreSQL and Redis simulation

```
                       HAProxy :8443 / stats :8404
                        /                    \
                gateway-a                 gateway-b
                   |  \                      /  |
                   |   +---- PostgreSQL ------+   |
                   |         Patroni x2           |
                   |         etcd x3              |
                   +--------- Redis ---------------+
                             primary + 2 replicas
                             Sentinel x3 (quorum 2)
```

### PostgreSQL

Patroni 4.0.4 manages PostgreSQL 16 against a three-member etcd cluster. The
local policy uses `synchronous_mode: true`, `ttl: 10`, `loop_wait: 3`,
`retry_timeout: 5`, rewind and slots. HAProxy checks Patroni's `/primary`
endpoint so only the writable leader receives application traffic. The former
primary is expected to rejoin as a standby; a divergent timeline requires
`patronictl reinit`, which is an operator action, not automatic repair.

Measured locally:

- Automatic promotion was observed at roughly 23-26 s from killing the leader
  until a probe saw the new leader; the ledger drill recorded 26.375 s.
- A request acknowledged before the kill remained in the ledger after
  promotion. Replaying the same idempotency key returned the same request row.
- A former primary rejoined as a sync standby with streaming lag 0 after the
  explicit service aliases were restored. Without those aliases Docker exposed
  only the container name and the former primary could not resolve its peer.
- A network partition produced 102-107 successes out of 134 (76-80%) with
  26-32 JSON 500 responses and one timeout. The first partition run is invalid
  because the harness repeated disconnect actions; it is retained. The valid
  runs still show a real availability gap, not a clean pass.

Raw evidence: `ha-pg-primary-failure-20261130T235315Z.json`,
`ha-pg-primary-failure-20261130T235531Z.json`,
`ha-pg-primary-failure-20261201T000702Z.json`,
`ha-pg-ledger-durability-20261201T002900Z.json`, and the partition files
`ha-pg-network-partition-20261201T001024Z.json` (invalid harness repeat),
`...001233Z`, `...001559Z`, `...002001Z`.

### Redis

The gateway discovers the current primary through three Sentinels
(`SHG_REDIS_SENTINEL_HOSTS`, master name `shg-master`). Sentinel uses static
container IPs, `resolve-hostnames no`, quorum 2, `down-after-milliseconds 5000`
and `failover-timeout 60000`. The static addresses are a local workaround for
Docker DNS disappearing during failover; they are not production discovery
guidance. Hostname monitoring caused repeated `+tilt` states and blocked
promotion in an earlier attempt.

Measured locally:

- Killing the actual Sentinel primary (`.12`) produced a new primary (`.10`)
  between 20.375 and 25 s. The probe completed 125/134 requests (93.28%), with
  9 JSON 500 responses and no silent success. The old primary restarted and was
  demoted to a replica; both replicas reported link up.
- An earlier run killed a replica by mistake, reported 100%, and is invalid
  evidence; it is retained as `ha-redis-primary-failure-20261201T002416Z.json`.
- An idempotency reservation survived a `.10` -> `.12` promotion: first request
  200, immediate replay header true, post-promotion replay true, one ledger row.
- Two 1,000-key durability trials observed no key loss after promotion. One
  trial killed the master 437 ms after the write burst; `appendfsync everysec`
  plus asynchronous replication still cannot guarantee zero loss. Do not turn
  two clean trials into an RPO=0 claim.

Raw evidence: `ha-redis-primary-failure-20261130T235730Z.json` and
`ha-redis-primary-failure-20261201T000504Z.json` (earlier),
`ha-redis-primary-failure-20261201T002624Z.json` (valid dynamic target),
`ha-idempotency-redis-failover-20261201T002500Z.json`,
`redis-durability-20261201T003200Z.json` and `...003500Z`.

### Queue and deferred delivery

Queue leases, fencing tokens, backoff and dead-letter behavior are covered by
`backend/tests/integration/test_queue.py`: an active lease is not stolen, an
expired lease is recovered, a job dead-letters after its attempts, and a stale
owner cannot release a job reclaimed by a new owner. A worker now sweeps
expired leases every `SHG_QUEUE_STALE_RECOVERY_SECONDS` (default 30 s), not
only at process start; a test asserts the sweep runs without a restart.

The first HA probe inserted a running job with a 45 s lease and killed the
PostgreSQL leader. It failed: the promotion succeeded, but the job stayed
`running` because only startup recovery existed. That failed evidence is
retained. After adding the periodic sweep and rebuilding the gateways, the
same probe completed: the new leader was observed at 26.9 s, the lease was
recovered, the job finished at 60.5 s with `attempts=2`, a stored response and
one row. The probe injects the running row directly rather than accepting an
HTTP deferred request across the failure, so acceptance and provider-call
duplication are still not proven. The delivery contract stays at-least-once.

Raw evidence: `ha-queue-recovery-20261201T004427Z.json` (failed: no periodic
sweep) and `ha-queue-recovery-20261201T005048Z.json` (passed).

## Load-balancer health

- HAProxy uses active checks against `/healthz`, interval 1 s, fall 2, rise 2.
  `/healthz` is liveness plus process health; it does not depend on PostgreSQL
  or Redis. `/readyz` remains dependency-aware and is the right probe for
  orchestration and canaries, but it must not be the only LB check when both
  gateways share a datastore: a database outage would remove every gateway and
  replace the application's structured JSON 500 with an HTML 503.
- Gateway failure drill: 120 requests, 119 success (99.17%), one
  `RemoteProtocolError`; gateway-a disappeared from HAProxy about 18.45 s after
  stop and returned about 40 s after restart. The longest in-flight request was
  6,007 ms. No manual reload was needed.
- The earlier `/readyz` LB drill was invalid for availability because both
  gateways were drained during a database outage; it is preserved, not reused.

## TLS and secrets

- Terminate client TLS at the load balancer, not inside each application
  process. The local HAProxy PEM is `deploy/ha/certs/server.pem`, generated for
  the drill and ignored by `.gitignore`.
- Production certificates should come from a managed CA with automated
  rotation. Set HSTS only after every client is confirmed to use HTTPS.
- `SHG_ADMIN_API_KEY`, `SHG_METRICS_TOKEN`, `SHG_BOOTSTRAP_API_KEY`,
  `POSTGRES_PASSWORD`, Sentinel credentials and provider keys belong in a
  secret manager or an injected environment, never in an image, Compose file or
  repository. The local stack reads an ignored `.env`; this is not secret-
  manager integration.
- The API container runs as UID 10001 with `no-new-privileges`; the frontend
  nginx runs unprivileged. The HAProxy container does not publish the backend
  ports.
- Rotate admin, metrics and bootstrap keys independently. Revoke a leaked API
  key through `DELETE /api/admin/tenants/{tenant_id}/keys/{key_id}`; do not
  rotate by editing a database row while traffic is live.
- Internal traffic is plaintext on the Docker network: gateway-to-PostgreSQL,
  gateway-to-Redis and HAProxy-to-gateway are not mTLS. Private network policy,
  a service mesh or a managed service with enforced TLS is an external
  prerequisite. The local stack does not implement internal encryption.

## PostgreSQL recovery beyond the local drill

The local drills recorded:

- a full logical backup with `pg_dump -Fc`, SHA-256 and restore into a fresh
  database (`docs/evidence/backup-restore-20261129T182135Z.json`);
- PostgreSQL interruption and gateway recovery
  (`docs/evidence/resilience-drills-20261129T233137Z.json`: 18.845 s);
- Patroni promotion, former-primary rejoin and ledger/idempotency survival as
  described above.

A production runbook still must add:

1. **A managed or formally operated standby.** Patroni/etcd is a credible
   local mechanism, but production needs independent failure domains and a
   tested promotion runbook. Never promote by deleting the primary's data
   directory.
2. **PITR.** Archive WAL to object storage, set a retention window, and restore
   to a timestamp before the incident in an isolated environment. A logical
   dump alone cannot recover the last minutes.
3. **Split-brain prevention and fencing.** Etcd quorum plus Patroni prevents
   two leaders under normal operation, but a partitioned old primary can remain
   alive briefly. Production needs STONITH/fencing or a managed service's
   guarantee. This repository does not prove that the old primary is physically
   fenced before the new leader accepts writes.
4. **Connection budget.** Size each gateway's pool against `max_connections`
   across all pods. The local high-concurrency run used 60 + 20 per process only
   after proving 80 + 20 exhausted PostgreSQL's 100 connections. Leave
   headroom for migrations, backups and operators.
5. **Verification after failover.** `/readyz` must fail while the database is
   unavailable and recover without restarting the gateway. The 2 s readiness
   timeout is tested; do not replace it with an unbounded query.

Recovery targets are deployment-specific. RPO <= 5 minutes with WAL archiving
and RTO <= 30 minutes with a pre-warmed standby are reasonable starting points,
not measured claims from this repository.

## Redis recovery beyond the local drill

Redis holds rate-limit counters, rolling health samples, cache entries,
idempotency markers and queue wakeups. The gateway treats Redis outages as
fail-open where correctness allows and has been tested through interruption and
recovery (`docs/evidence/resilience-drills-20261129T233137Z.json`: 10.171 s).

Production options:

- a managed Redis with automatic failover and a stable endpoint;
- Redis Sentinel with three sentinels and a client that discovers the current
  primary (the local stack now does this, but with static container IPs);
- Redis Cluster only if the key layout is hash-tag compatible; the current
  single-key operations are, but cluster behavior has not been load-tested.

The local stack uses `appendonly yes` with `appendfsync everysec`. That can lose
up to about one second of writes on a host crash, and asynchronous replication
can lose writes that the old primary acknowledged but no replica received
before promotion. Two 1,000-key trials observed no loss; that is not a
transactional guarantee and Redis is not the authoritative ledger.

## Monitoring and alerting

The existing Prometheus rules, Alertmanager routes and receiver are documented
in `docs/alerting.md`. `promtool` accepted all six rules
(`docs/evidence/promtool-alerts-20261130T0309Z.json`). Two different drills are
kept separate: the direct Alertmanager v2 API drill delivered and resolved all
six and exercised routing, silence and receiver failure
(`docs/evidence/alert-delivery-20261130T035106Z.json`); the real-lifecycle drill
drove production Prometheus rules through condition, pending, `for:`, firing,
delivery, clearing, inactive and resolved
(`docs/evidence/alert-six-rules-20261130T210039Z.json` and later fixed-budget
runs).

For HA, add:

- a `GatewayInstanceDown` alert per target and an aggregate
  `TooFewHealthyGateways` alert;
- PostgreSQL replication lag, connection saturation, disk and WAL archive
  failures;
- Redis replication link status, Sentinel quorum and memory eviction;
- HAProxy upstream health and 5xx rate;
- a synthetic canary through the public TLS endpoint, not only internal
  `/readyz`.

None of those HA-specific rules is in the shipped six-rule set; dependency
monitoring is **PARTIAL**. The rules in this repository are loaded and evaluated
by Prometheus in the Compose stack with production `for` durations. The direct
Alertmanager API drill posts alerts so routing can be tested deterministically;
it does not exercise a live Prometheus `for:` window.

## Backup and restore checklist

1. Back up PostgreSQL with `pg_dump -Fc` for logical recovery and archive WAL
   for PITR.
2. Back up Redis only as a cache/coordination aid; never treat it as the
   authoritative ledger.
3. Store backups off-host, encrypt them, and record checksums.
4. Restore into an isolated database, run Alembic to the expected revision,
   verify request/attempt counts and then switch traffic.
5. Rehearse the restore on a schedule. The earlier local restore took 1.415 s
   for 6,385 requests. The distributed lab restore took 3.782 s for 295 requests
   and matched 295/295 rows; those are tiny datasets, not a production RTO.

## A13 disposition (v1.5.1)

This is an honest boundary statement, not a claim of production HA.

| Area | Status | Evidence / boundary |
| --- | --- | --- |
| Multiple gateway guests | **TESTED ON SEPARATE VMs / A13 PARTIAL** | Two gateways on VirtualBox guests A/B; HAProxy/keepalived on A and C behind a VIP. Not independent hardware, power or network path. |
| Load-balancer health removal and dual-LB failure | **TESTED ON SEPARATE VMs** | Three valid gateway-removal runs: stopped 1.500/0.531/1.859 s, restart-ready 12.328/17.344/11.750 s, re-entry 1.453/1.984/0.484 s; 40/40 requests succeeded during each removal. A later HAProxy/keepalived drill moved the VIP in 0.25-0.48 s with 36/37 and 6/6 probes. Both proxies remain on one physical host. |
| TLS termination | **TESTED ON SEPARATE VMs** | HTTPS health 200; plaintext, gateway-without-client-cert, PostgreSQL-without-client-cert and Redis-without-client-cert probes rejected. |
| PostgreSQL promotion/recovery | **TESTED ON SEPARATE VMs** | Patroni 4.0.4 + PostgreSQL 16 synchronous mode; clean promotion observations 2.016 and 2.047 s, former-primary rejoin 2.156/2.516/2.610 s. One run reported 0.015 s from stop-return to the first `/primary`; that is an observation boundary, not a promotion latency. Traffic during promotion was 35.29-47.06%. |
| Redis failover/persistence | **TESTED ON SEPARATE VMs** | Sentinel quorum promotion 6.047/6.140/6.922 s; former master became a slave; successful traffic during the window 9.23-14.75%. No zero-loss claim. |
| Fencing/split brain | **TESTED WITH EXPLICIT LAB FENCE / PARTIAL** | Replica fences stopped the guest after 80.94 s and 79.28 s. Leader isolation promoted a survivor at 25.42 s, rejected the old primary write as read-only, stopped the old primary at 84.48 s and rejoined it in 7.719 s. A failed leader run (no host PID) is retained. The deployment now asserts `HostConfig.PidMode=host`. This is a lab fence, not a managed power controller; etcd is still plaintext and no independent power/network fault was injected. |
| Queue recovery/duplicates | **TESTED ON SEPARATE VMs** | 51.453/64.734/62.063 s; each finished `succeeded`, one row, duplicate_rows 1, and replay true. This does not prove zero provider-side duplication. |
| Backup/restore | **TESTED, INCLUDING ENCRYPTED PITR** | An earlier PostgreSQL `pg_dump -Fc` restore matched 295 requests; a post-fence run matched 300/300 and reloaded 26/26 Redis keys. An AES-256-GCM archive outside the guests restored to a clean PostgreSQL in 3.59 s; truncated and bit-flipped archives were rejected. The archive is still on the same Windows host and has no schedule/retention/KMS, so this is not off-site disaster recovery. |
| Secrets | **PARTIAL** | Generated local secrets and 30-day test certificates are ignored by Git. No secret-manager integration or automated rotation. |
| Internal encryption | **PARTIAL** | PostgreSQL, Redis, gateway, HAProxy and etcd paths use mTLS as tested. Live matrix (PG, Redis, gateway): 24/24; trusted and rotated client accepted; missing, untrusted-CA, expired and wrong-CA client trust rejected; SAN mismatch rejected. Etcd peer-CA replacement and a scoped gateway CA/server/client rotation were also exercised. Public listener, PostgreSQL/Redis server and etcd CA online rotation remain unperformed. HAProxy PostgreSQL is TCP passthrough, so PostgreSQL verifies the client certificate. |
| Dependency monitoring | **PARTIAL** | Six rules and local alert lifecycle evidence exist. No GatewayInstanceDown/TooFewHealthyGateways, replication-lag or Sentinel-quorum rule in the shipped set. |

The distributed guests share one physical Windows host and virtual switch. They
are genuine separate guests, not one-host container simulations, but they do
not prove host failure, power loss, network-zone partition, independent storage,
external load-balancer failure or managed-service behavior. A13 remains
**PARTIAL** and must not be reported as completed. The earlier single-host
measurements are retained in the v1.5 traceability matrix and raw evidence.