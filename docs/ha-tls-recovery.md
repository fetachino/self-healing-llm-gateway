# HA, TLS and recovery in v1.5.0

This document separates what was **tested locally on one host** from what a
production deployment must supply. The gateway process is stateless apart from
its PostgreSQL ledger and Redis coordination state; that is what makes the
request path horizontally scalable, but it is not by itself a multi-host HA
guarantee.

## Local reference topology

`deploy/ha/docker-compose.yml` starts:

```
client
  |
  | HTTPS 8443 (self-signed locally)
  v
HAProxy 2.9  --- active GET /readyz every 2 s, fall 2 / rise 2
  |                         |
  v                         v
gateway-a:8000          gateway-b:8000
  \_________________________/
        shared PostgreSQL 16 + Redis 7
```

- Both gateways run the same image, one worker each, and are independently
  health-checked.
- HAProxy is the only public listener. Neither gateway publishes a host port.
- The HAProxy stats endpoint binds only to `127.0.0.1:8404`.
- TLS terminates at HAProxy. The local certificate is self-signed and ignored
  by Git; production must use a managed certificate.
- The local stack uses `SHG_ENVIRONMENT=development` only because it seeds the
  deterministic mock providers. Production must use `production`, must not
  seed demo data, and must supply real provider credentials.

Run it:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\ha\generate-certs.ps1
docker compose --env-file .env -f deploy/ha/docker-compose.yml up -d --build
& backend\.venv\Scripts\python.exe scripts\ha_drill.py
```

## What the local drill proves

Final evidence: `docs/evidence/ha-tls-drill-20261130T035000Z.json`. Both
containers reported v1.5.0; the earlier drill against the pre-release build is
preserved at `docs/evidence/ha-tls-drill-20261130T030823Z.json`.

| Check | Result |
| --- | --- |
| TLS listener serves `/healthz` | 200 |
| Plaintext HTTP against the TLS port | rejected (`RemoteProtocolError`, no HTTP 200) |
| Both gateways initially healthy | gateway-a UP, gateway-b UP |
| Round-robin over 12 requests | 6 / 6 |
| Stop gateway-b | HAProxy marks it DOWN after the active check (`L4TOUT`) |
| 10 requests with one gateway down | 10/10 succeeded on gateway-a, 0 on b |
| Restart gateway-b | HAProxy marks it UP again |
| 12 requests after recovery | 6 / 6, no manual reload |
| HTTP 5xx during the drill | 0 |

The per-request `X-Gateway-Node` header comes from `SHG_NODE_NAME`. It is
optional, contains no secret, and lets an operator attribute a response to the
gateway chosen by the load balancer. It is not trusted for authorization.

## TLS and secrets

- Terminate TLS at the load balancer, not inside each application process. The
  local HAProxy PEM is `deploy/ha/certs/server.pem`, generated only for the
  drill and ignored by `.gitignore`.
- Production certificates should come from a managed CA with automated
  rotation. Set HSTS only after every client is confirmed to use HTTPS.
- `SHG_ADMIN_API_KEY`, `SHG_METRICS_TOKEN`, `SHG_BOOTSTRAP_API_KEY`,
  `POSTGRES_PASSWORD` and provider keys belong in a secret manager or an
  injected environment, never in an image, Compose file or repository.
- The API container runs as UID 10001 with `no-new-privileges`; the frontend
  nginx runs unprivileged. The HAProxy container does not publish the backend
  ports.
- Rotate admin, metrics and bootstrap keys independently. Revoke a leaked API
  key through `DELETE /api/admin/tenants/{tenant_id}/keys/{key_id}`; do not
  rotate by editing a database row while traffic is live.

## PostgreSQL recovery

The local drills already recorded:

- full logical backup: `pg_dump -Fc`, SHA-256 and a restore into a fresh
  database (`docs/evidence/backup-restore-20261129T182135Z.json`);
- PostgreSQL interruption and recovery of the gateway process
  (`docs/evidence/resilience-drills-20261129T233137Z.json`: 18.845 s).

A production runbook must add:

1. **Standby and promotion.** Use a managed PostgreSQL service with a
   synchronous or asynchronous standby, or configure streaming replication and
   a tested promotion command. Never promote by deleting the primary's data
   directory.
2. **PITR.** Archive WAL to object storage, set a retention window, and restore
   to a timestamp before the incident in an isolated environment. A logical
   dump alone cannot recover the last minutes.
3. **Split-brain prevention.** Promotion needs a consensus/fencing mechanism or
   the managed service's failover; two writable primaries corrupt the ledger.
4. **Connection budget.** Size each gateway's pool against
   `max_connections` across all pods. The local high-concurrency run used
   60 + 20 per process only after proving 80 + 20 exhausted PostgreSQL's 100
   connections. A production pool must leave headroom for migrations, backups
   and operators.
5. **Verification after failover.** `/readyz` must fail while the database is
   unavailable and recover without restarting the gateway. The 2 s readiness
   timeout is tested; do not replace it with an unbounded query.

Recovery targets are deployment-specific. A reasonable starting point is RPO
≤ 5 minutes with WAL archiving and RTO ≤ 30 minutes with a pre-warmed standby;
those are operational objectives, not measured claims from this repository.

## Redis failover

Redis holds rate-limit counters, rolling health samples, cache entries,
idempotency markers and queue wakeups. The gateway treats Redis outages as
fail-open where correctness allows and has been tested through interruption and
recovery (`docs/evidence/resilience-drills-20261129T233137Z.json`: 10.171 s).

Production options:

- a managed Redis with automatic failover and a stable endpoint;
- Redis Sentinel with three sentinels and a client that discovers the current
  primary;
- Redis Cluster only if the key layout is hash-tag compatible; the current
  single-key operations are, but cluster behavior has not been load-tested.

The local Compose stack uses a single Redis primary. It demonstrates recovery
after interruption, **not** automatic promotion. Do not describe the local
stack as Redis HA.

## Load balancing and health removal

- Use active health checks against `/readyz`, not merely a TCP connect. The
  readiness probe verifies database access and provider configuration.
- Drain a gateway before shutdown. The image uses a 40 s stop grace period and
  uvicorn's graceful shutdown; in-flight requests get time to finish.
- Keep the load balancer's failure threshold short enough to remove a bad
  instance, but long enough to avoid flapping during a GC pause or a brief
  database blip.
- Alert on the number of healthy upstreams, not only on 5xx responses.

The local HAProxy drill proves active removal and restoration for a stopped
container. A real multi-host deployment must also test node failure, network
partition, load-balancer failure and DNS failover.

## Monitoring and alerting

The existing Prometheus rules, Alertmanager routes and receiver are documented
in `docs/alerting.md`. `promtool` accepted all six rules
(`docs/evidence/promtool-alerts-20261130T0309Z.json`). Two different drills are
kept separate: the direct Alertmanager v2 API drill delivered and resolved all
six, routed critical separately, suppressed a warning with a silence and
observed the receiver-down failure counter go from 0 to 1 before recovery
(`docs/evidence/alert-delivery-20261130T035106Z.json`); the newer real-lifecycle
drill drove the production SHGProviderCircuitOpen rule through condition,
pending, firing, delivery, recovery and resolved notification
(`docs/evidence/alert-lifecycle-20261130T183608Z.json`). The latter proves one
warning rule, not every rule or every route.

For HA, add:

- a `GatewayInstanceDown` alert per target and an aggregate
  `TooFewHealthyGateways` alert;
- PostgreSQL replication lag, connection saturation, disk and WAL archive
  failures;
- Redis replication link status, Sentinel quorum and memory eviction;
- HAProxy upstream health and 5xx rate;
- a synthetic canary through the public TLS endpoint, not only internal
  `/readyz`.

The alert rules in this repository are loaded and evaluated by Prometheus in
the Compose stack with production `for` durations. The delivery drill posts
alerts through the Alertmanager v2 API so it can test routing and recovery
deterministically; it does not wait for live Prometheus evaluation, so a
`for: 5m`/`for: 10m` rule would not be exercised by the drill. Both boundaries
are stated in the traceability matrix.

## Backup and restore checklist

1. Back up PostgreSQL with `pg_dump -Fc` for logical recovery and archive WAL
   for PITR.
2. Back up Redis only as a cache/coordination aid; never treat it as the
   authoritative ledger.
3. Store backups off-host, encrypt them, and record checksums.
4. Restore into an isolated database, run Alembic to the expected revision,
   verify request/attempt counts and then switch traffic.
5. Rehearse the restore on a schedule. The recorded local restore took 1.415 s
   for 6,385 requests; that is a tiny dataset, not a production RTO.

## Production boundary

The local evidence is single-host. It does not prove power-loss survival,
multi-host networking, Kubernetes scheduling, cloud load-balancer behavior,
managed PostgreSQL promotion or Redis Sentinel failover. Those require real
infrastructure and are listed as external prerequisites in the traceability
matrix rather than claimed as completed.

## A13 disposition (v1.5.1)

This is an honest boundary statement, not a new claim of automatic HA.

| Area | Status | Evidence / boundary |
| --- | --- | --- |
| Multiple gateway hosts | **SIMULATED** | Two gateway containers on one Docker host; HAProxy round robin and active health checks. Not a multi-host or multi-zone test. |
| Load-balancer health removal | **TESTED LOCALLY** | Stop gateway-b: DOWN/L4TOUT; 10/10 requests on gateway-a; restart: UP and 6/6 round robin; 0 5xx. |
| TLS termination | **TESTED LOCALLY** | Self-signed HAProxy PEM; HTTPS health 200; plaintext rejected. Managed CA/rotation is external. |
| PostgreSQL promotion/recovery | **PARTIAL / MANUAL** | Logical backup and restore proven (1.415 s on 6,385 requests); process recovery after interruption proven (18.845 s). No standby, automatic promotion, PITR or fencing was implemented or tested. |
| Redis failover/persistence | **PARTIAL / SINGLE NODE** | RDB backup/restore proven (4.564 s); process interruption/recovery proven (10.171 s). No Sentinel, replication, automatic failover or eviction test. |
| Fencing/split brain | **NOT IMPLEMENTED** | No consensus or fencing layer. Promotion must use a managed service or operator procedure. |
| Queue recovery/duplicates | **TESTED FOR PROCESS RESTART, NOT HOST FAILURE** | Deferred queue uses leases, fencing tokens, backoff and dead-letter. `backend/tests/integration/test_queue.py` covers an active lease not being recovered, expired-lease recovery, dead-letter after attempts, and a stale owner failing to release a job reclaimed by a new owner (`test_stale_owner_cannot_release_a_reclaimed_job`). Duplicate delivery under a split-brain primary or multi-host clock skew is not proven. |
| Backup/restore | **TESTED LOCALLY** | PostgreSQL logical dump/restore and Redis RDB restore. Off-host, encrypted, PITR and restore-time objectives are external. |
| Secrets | **PARTIAL** | Injected environment/secrets in production guidance; local Compose uses an ignored .env and generated ignored certs. No secret-manager integration is implemented. |
| Internal encryption | **NOT IMPLEMENTED LOCALLY** | Client-to-HAProxy TLS is tested. Gateway-to-PostgreSQL, gateway-to-Redis and HAProxy-to-gateway traffic are not mTLS in the local stack; private-network controls or a service mesh are deployment responsibilities. |
| Dependency monitoring | **PARTIAL** | Prometheus rules and container health checks exist. There is no GatewayInstanceDown/TooFewHealthyGateways, replication-lag or Sentinel-quorum alert in the shipped rule set. |

The local Compose topology is a **single-host multi-container simulation**. It
demonstrates health removal, failover of traffic and recovery of a restarted
process. It does not demonstrate host failure, network partition, automatic
PostgreSQL promotion, Redis Sentinel failover or fencing. Those remain external
prerequisites and must not be reported as implemented.
