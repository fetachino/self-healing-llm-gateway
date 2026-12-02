# Local HA reference stacks

The two Compose stacks below are **single-host multi-container simulations**,
not a claim of production HA. They exist to exercise the request path that a
real deployment must preserve: independent gateways, an active load balancer,
PostgreSQL promotion/rejoin, Redis primary discovery and recovery under
failure. A third lab, `deploy/ha/distributed/`, runs three separate VirtualBox
guests and is documented in `docs/independent-host-validation.md`. All three
still share one physical host here, so actual hardware, power, network and zone
failure remains an external prerequisite and A13 is **PARTIAL**.

Three topologies are kept deliberately separate:

| Stack | Path | Purpose |
| --- | --- | --- |
| Basic TLS/LB reference | `deploy/ha/docker-compose.yml` | Two gateways behind HAProxy, one PostgreSQL and one Redis. Demonstrates TLS termination, active health removal and re-entry. It does **not** promote PostgreSQL or Redis. |
| Replicated simulation | `deploy/ha/replicated/docker-compose.yml` | Patroni + etcd PostgreSQL primary/standby, Redis primary + two replicas + three Sentinels, two gateways and HAProxy. Adds local automatic promotion, rejoin, partition and persistence drills. |
| Independent-VM lab | `deploy/ha/distributed/` | Three separate VirtualBox guests, Patroni/etcd over mTLS, Redis Sentinel, two HAProxy/keepalived nodes and two mTLS gateways; repeated failover, replica/leader/unreachable-primary fence drills, Sentinel quorum loss, encrypted off-host PITR, gateway CA rotation, backup/restore and mTLS probes. Same physical host, so A13 remains PARTIAL. |

## Basic TLS/LB reference

```powershell
pwsh -File deploy/ha/generate-certs.ps1
docker compose --env-file .env -f deploy/ha/docker-compose.yml up -d --build
```

```bash
curl -k https://127.0.0.1:8443/healthz
curl -s "http://127.0.0.1:8404/stats;csv" | head
```

Stop one gateway and observe HAProxy remove it from rotation while requests
continue on the other. Start it again and observe re-entry without a reload:

```bash
docker compose --env-file .env -f deploy/ha/docker-compose.yml stop gateway-b
docker compose --env-file .env -f deploy/ha/docker-compose.yml start gateway-b
```

The earlier TLS drill evidence is
`docs/evidence/ha-tls-drill-20261130T035000Z.json` (both gateways v1.5.0, TLS
health 200, plaintext rejected, 6/6 round robin, gateway-b removed and restored,
0 5xx). The pre-release run is preserved at
`docs/evidence/ha-tls-drill-20261130T030823Z.json`.

## Replicated simulation

```powershell
docker compose --env-file .env -f deploy/ha/replicated/docker-compose.yml up -d --build
docker compose --env-file .env -f deploy/ha/replicated/docker-compose.yml ps
```

Topology (fixed addresses on `shg-ha-replicated-net`, `10.250.250.0/24`):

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

| Service | Address | Notes |
| --- | --- | --- |
| Patroni PostgreSQL | `patroni-a`, `patroni-b` | etcd3 quorum, `synchronous_mode: true`, `ttl: 10`, `loop_wait: 3`, `retry_timeout: 5`; HAProxy checks the `/primary` endpoint. |
| Redis | `.10`, `.11`, `.12` | Static container addresses. Sentinel monitors `10.250.250.10`; explicit service aliases keep container DNS resolvable after disconnect/reconnect. |
| Sentinel | `.20`, `.21`, `.22` | Quorum 2, `down-after-milliseconds 5000`, `failover-timeout 60000`, `resolve-hostnames no`. |
| Gateways | `gateway-a`, `gateway-b` | Both use `SHG_REDIS_SENTINEL_HOSTS`; no host port is published. |
| HAProxy | `load-balancer` | TLS termination, `/readyz` gateway checks, `/primary` PostgreSQL checks, 1 s interval, fall 2 / rise 2, `init-addr none`. |

Why these choices:

- **Static Redis addresses and `resolve-hostnames no`.** Hostname monitoring
  plus Docker DNS disappearance during a failover produced repeated Sentinel
  `+tilt` states and prevented promotion. The static-IP configuration is a
  local simulation of stable discovery, not production DNS guidance.
- **Explicit network aliases.** Docker may expose only the container name after
  `docker network disconnect/connect`; without aliases the former PostgreSQL
  primary could not resolve `patroni-a`/`patroni-b` and could not rejoin. Both
  names are explicit Compose aliases and were verified with `getent hosts`.
- **HAProxy checks `/readyz`, not liveness.** Readiness includes the database,
  Redis, provider and worker checks. A critical PostgreSQL outage therefore
  drains both gateways instead of routing traffic to a process that cannot
  serve it; the load balancer returns its own 503 until a gateway is ready
  again. This is deliberate fail-closed behavior, not a promise that every
  outage produces an OpenAI-shaped JSON error. The distributed drill measures
  removal and re-entry separately.
- **Patroni/etcd owns PostgreSQL promotion.** A Prometheus rule or a shell loop
  is not a split-brain-safe promotion mechanism. `synchronous_mode` and the
  `/primary` check make the local drill meaningful, but a real deployment still
  needs a managed service or formal fencing.
- **Sentinel, not RDB restore.** Restoring an RDB is backup recovery, not
  automatic HA. Sentinel is exercised here for primary discovery and promotion.

### Failure drills

Start the stack, then run the probes from the repository root. Raw JSON is
written to `docs/evidence/`; preserve every run, including failures.

```powershell
# gateway process failure: 120 requests, LB removal and re-entry
& backend\.venv\Scripts\python.exe benchmarks\ha_failover.py --scenario gateway-a --duration 50 --output docs/evidence/ha-gateway-failure.json

# PostgreSQL primary failure and rejoin
& backend\.venv\Scripts\python.exe benchmarks\ha_failover.py --scenario pg-primary --duration 70 --output docs/evidence/ha-pg-primary-failure.json

# Redis primary failure and rejoin
& backend\.venv\Scripts\python.exe benchmarks\ha_failover.py --scenario redis-primary --duration 70 --output docs/evidence/ha-redis-primary-failure.json

# network partition of the PostgreSQL primary
& backend\.venv\Scripts\python.exe benchmarks\ha_failover.py --scenario pg-partition --duration 70 --output docs/evidence/ha-pg-network-partition.json

# acknowledged ledger row survives promotion, and the replay is idempotent
& backend\.venv\Scripts\python.exe benchmarks\ha_pg_ledger.py --output docs/evidence/ha-pg-ledger-durability.json

# idempotency reservation survives Redis promotion
& backend\.venv\Scripts\python.exe benchmarks\ha_consistency.py --output docs/evidence/ha-idempotency-redis-failover.json

# write keys, kill the actual Sentinel primary, count keys on the new primary
& backend\.venv\Scripts\python.exe benchmarks\redis_durability.py --output docs/evidence/redis-durability.json

# inject a stale running queue lease, kill the PostgreSQL leader, and require the
# lease to be recovered and the job completed exactly once after promotion
& backend\.venv\Scripts\python.exe benchmarks\ha_queue_recovery.py --output docs/evidence/ha-queue-recovery.json
```

The probes run at `--interval 0.75` (about 1.33 rps) because the default tenant
limit is 120 rpm. They select the current Patroni leader and the actual Sentinel
master dynamically; do not hard-code a container name.

### Measured locally (preserve the raw files)

| Drill | Observed | Evidence |
| --- | --- | --- |
| Gateway process failure | 120 requests, 119 success (99.17%), one `RemoteProtocolError`; gateway-a removed about 18.45 s after stop and re-entered about 40 s; longest in-flight request 6,007 ms. | `ha-gateway-failure-20261201T000903Z.json` |
| PostgreSQL primary failure | Promotions observed at roughly 23-26 s; a later ledger run observed 26.375 s. Former primary rejoined as a sync standby with lag 0 after aliases were restored. | `ha-pg-primary-failure-*`, `ha-pg-ledger-durability-20261201T002900Z.json` |
| PostgreSQL network partition | 134 requests, 102-107 success (76-80%) depending on alias/rejoin state; 26-32 JSON 500 responses and one timeout; first run with repeated disconnect actions is invalid and retained. | `ha-pg-network-partition-20261201T001233Z.json`, `...001559Z`, `...002001Z` (valid), `...001024Z` (invalid harness repeat) |
| Redis primary failure | 134 requests, 125 success (93.28%), 9 JSON 500; promotion `.12` -> `.10` observed between 20.375 and 25 s; old primary restarted and demoted. | `ha-redis-primary-failure-20261201T002624Z.json` |
| Idempotency across Redis failover | First 200, immediate replay header true, promotion `.10` -> `.12` at 7.2 s, post-promotion replay true, one ledger row. | `ha-idempotency-redis-failover-20261201T002500Z.json` |
| Ledger row across PostgreSQL promotion | Acknowledged 200, old leader killed, new leader observed at 26.375 s, row survived, replay returned the same request row. | `ha-pg-ledger-durability-20261201T002900Z.json` |
| Redis durability | Two 1,000-key trials, no observed loss; one trial killed the master 437 ms after the write burst. `appendfsync everysec` plus asynchronous replication cannot guarantee zero loss. | `redis-durability-20261201T003200Z.json`, `...003500Z` |
| Queue lease across PostgreSQL promotion | Synthetic `running` job with an expired 45 s lease. Promotion observed at 26.938 s; periodic sweep recovered the lease, attempts became 2, the job reached `succeeded`, one row remained and the response was stored. The startup-only sweep failed the first run (job stayed `running`), which is retained. | `ha-queue-recovery-20261201T005048Z.json` (pass), `...004427Z` (failed) |

Invalid runs are not deleted: `ha-pg-network-partition-20261201T001024Z.json`
repeated partition actions because the harness flags were wrong,
`ha-redis-primary-failure-20261201T002416Z.json` killed a replica rather than
the actual master and therefore reported a misleading 100% success, and
`ha-queue-recovery-20261201T004427Z.json` exposed a startup-only lease sweep.
The last failure is why the gateway now sweeps expired leases every
`SHG_QUEUE_STALE_RECOVERY_SECONDS` (default 30 s), in addition to startup.

## Production boundary

A single Linux host still has one power supply, kernel, Docker daemon and
network path. This simulation cannot prove host or zone failure, external DNS,
a cloud load balancer, managed PostgreSQL promotion/PITR, quorum loss, or
cross-host clock skew. Redis is not the authoritative ledger; an RDB or AOF
copy is not a transactionally consistent backup of accepted requests. Internal
gateway-to-database and gateway-to-Redis traffic is plaintext inside the local
Docker network; there is no mTLS or secret-manager integration.

For production, use independent failure domains, a managed PostgreSQL with
tested promotion and PITR, a managed Redis or a deliberately operated Sentinel
deployment with stable discovery, an external load balancer with active health
checks, managed TLS certificates, a secret manager, network policy and
independent monitoring. See `docs/ha-tls-recovery.md` for the measured A13
status and `docs/limitations.md` for the explicit caveats.