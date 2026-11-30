# Production deployment and verification

This is the operator path for the Docker Compose reference deployment. It assumes a
single Linux host, Docker Engine with Compose v2, a DNS name terminated by a TLS
reverse proxy or load balancer in front of the `frontend` service, and secrets held
outside Git. Compose is a reference topology, not a substitute for a managed
orchestrator, external secret storage, backups, or provider-side spending controls.

## 1. Prepare the environment

```bash
cp .env.production.example .env
```

Replace every `CHANGE_ME` value. Generate independent values, for example:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

The gateway runs with `SHG_ENVIRONMENT=production` by default in Compose. Startup
validation rejects placeholder, default, short, or shared operator/database
secrets; it also requires a metrics token and rejects wildcard CORS. Do not reuse
the admin key as the database password, Grafana password, or bootstrap key.

Set `SHG_CORS_ORIGINS` to the exact browser origin(s), comma separated, for example
`https://gateway.example.com`. Keep `SHG_SEED_DEMO_DATA=false`.

Validate interpolation without printing resolved secrets:

```bash
docker compose config --quiet
```

## 2. First boot: become ready before starting the edge

A fresh production database has no providers. `/healthz` reports process liveness,
but `/readyz` is `503` and the backend container is intentionally unhealthy until at
least one enabled provider is registered and the provider key is present. Do not use
`docker compose up -d --wait` on this first boot: Compose will wait on a backend that
cannot become ready before you can register the provider.

Start the data services and API first:

```bash
docker compose up -d --build postgres redis backend
```

The backend entrypoint runs `alembic upgrade head` before Uvicorn starts. Supply
the provider credential to the `backend` service through your secret mechanism
**before** registering an enabled provider. Compose reads environment variables
when it creates a container, so if you add the key after startup, recreate the
backend with `docker compose up -d --force-recreate backend`; a plain restart is
not enough.

Confirm liveness, then register and enable a real provider with the admin key:

```bash
curl -fsS http://127.0.0.1:8000/healthz

curl -fsS -X POST http://127.0.0.1:8000/api/admin/providers \
  -H "X-Admin-Key: $SHG_ADMIN_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "openai-primary",
    "kind": "litellm",
    "public_model": "smart-chat",
    "model": "gpt-4o-mini",
    "litellm_model": "openai/gpt-4o-mini",
    "api_key_env": "OPENAI_API_KEY",
    "priority": 1,
    "weight": 1.0,
    "timeout_seconds": 30,
    "input_price_per_mtok": 0.15,
    "output_price_per_mtok": 0.60,
    "context_window": 128000,
    "supports_streaming": true,
    "supports_tools": true,
    "enabled": true
  }'
```

This request both registers and enables the provider; the backend must already
see `OPENAI_API_KEY`. Repeat for a second provider family for real failover. The
seeded LiteLLM definitions are disabled by design and are not ready until you
enable one.

Confirm readiness and start the edge and monitoring services:

```bash
curl -fsS http://127.0.0.1:8000/readyz
docker compose up -d --build frontend prometheus grafana
```

`frontend` waits for the backend health check, so registering the provider first is
required. The container listens on port 80 and is published as
`${SHG_FRONTEND_PORT:-3000}` on the host; put TLS and authentication for the
dashboard behind your ingress. The raw API, Prometheus, and Grafana ports bind to
`127.0.0.1` by default.

## 3. Verify the running deployment

```bash
docker compose ps
curl -fsS http://127.0.0.1:8000/healthz
curl -fsS http://127.0.0.1:8000/readyz
curl -fsS http://127.0.0.1:8000/metrics -H "Authorization: Bearer $SHG_METRICS_TOKEN" | head
curl -fsS http://127.0.0.1:9090/-/ready
curl -fsS http://127.0.0.1:3001/api/health
node scripts/verify_grafana_panels.mjs
```

`/metrics` must return `401` without the token and `200` with it. Prometheus must
show its gateway target as `up`, and all 14 Grafana panels must return data after at
least two scrape intervals (the rate panels need two samples). Send a few requests
first so rate panels are populated. The verifier writes
`docs/grafana-panel-verification.json`.

Exercise the public path through nginx, not only the loopback backend:

```bash
curl -fsS http://127.0.0.1:3000/v1/models \
  -H "Authorization: Bearer $SHG_BOOTSTRAP_API_KEY"
```

Then send one chat completion, find its `gateway.request_id`, and confirm the admin
request detail contains the provider attempt, usage, `pricing_version`, and billable
cost. A successful gateway admission is not proof of provider billing; the cost
source identifies `provider_reported`, `gateway_estimate`, or `unavailable`.

## 4. Verified reference run

On 2026-11-30 the v1.5.0 production profile was built and started with a
fresh Compose project and fresh PostgreSQL/Redis volumes, strong ephemeral
secrets, `SHG_SEED_DEMO_DATA=false`, and one registered mock provider for the
deployment smoke only. No commercial credential was available, so this verifies
the deployment and accounting path, not a live provider integration. Ports were
`18000` (API), `13002` (frontend), `19090` (Prometheus), `13001` (Grafana),
`19093` (Alertmanager) and `19095` (receiver). Evidence:
`docs/evidence/production-profile-20261130T041239Z.json`.

The retained v1.4.0 run additionally queried all 14 Grafana panels and is kept
at `docs/evidence/production-profile-20261129T234645Z.json` and
`docs/evidence/grafana-production-20261129T234645Z.json`. The v1.5.0 smoke
re-checked Grafana health, not every panel frame.

| Check | Observed in the v1.5 run |
| --- | --- |
| `/healthz` before provider registration | 200; version `1.5.0` |
| `/readyz` before provider registration | 503 with only `providers` false |
| `/readyz` after provider registration | 200; database, providers, redis and worker true |
| API through nginx `/v1/models` and `/v1/chat/completions` | 200; `prod-mock` served `prod-mock-v1` |
| Request ledger | non-empty; success attempt; `pricing_version=2026-12-01`; `gateway_estimate` |
| `/metrics` without / with token | 401 / 200 |
| nginx `/metrics` | 404 (not proxied) |
| Prometheus target | `up{job="gateway"}` = 1 |
| Grafana | healthy (v1.4 separately verified all 14 panel frames) |
| Backend container | non-root `gateway`, `no-new-privileges`, 1 GiB / 1 CPU, restart `unless-stopped` |
| Frontend container | unprivileged nginx image (UID 101), 128 MiB / 0.25 CPU, `no-new-privileges`, restart `unless-stopped` |
| Database schema | `c2a4e6f8b901`, the migration chain's head |

The v1.3 readiness run additionally recorded the startup guards (placeholder
admin key and Grafana password rejected), the schema guard, non-root backend,
JSON log rotation and clean `SIGTERM` shutdown. Those code paths were not changed
by v1.4; the v1.4 evidence above is the fresh normal-path production run. The
frontend was changed to `nginxinc/nginx-unprivileged` in v1.4 so the previous
"all services non-root" claim is now true for the nginx process as well.

## 5. Backup and restore drills

The repository includes executable drills that restore into a **disposable**
database or container. They refuse to target a production-looking database and do
not overwrite the source. Run them against a copy of the production data, never
against the live database during traffic.

PostgreSQL logical restore (PowerShell, from the repository root):

```powershell
$env:PGPASSWORD = $env:POSTGRES_PASSWORD
./scripts/backup_restore_drill.ps1 -SourceDatabase gateway
```

The drill runs `pg_dump -Fc`, records the dump size and SHA-256, restores into a
database whose name starts with `gateway_restore_drill_`, compares the Alembic
revision and every table row count, then drops the drill database. It writes a JSON
report under `docs/evidence/`.

Redis RDB restore:

```powershell
./scripts/redis_backup_restore_drill.ps1
```

The drill writes a sentinel key, forces `BGSAVE`, copies `dump.rdb`, starts a
disposable Redis container on a separate port, verifies the sentinel and key count,
then removes the container and the source sentinel. This proves single-node RDB
restore, not Redis replication or host-level disaster recovery.

Recorded reference evidence:

| Drill | Evidence | Result |
| --- | --- | --- |
| PostgreSQL dump/restore | `docs/evidence/backup-restore-20261129T182135Z.json` | pass; 6,385 request rows restored; Alembic `c2a4e6f8b901` |
| Redis RDB restore | `docs/evidence/redis-backup-restore-20261129T182350Z.json` | pass; sentinel and 18 keys restored |
| Backend/Redis/PostgreSQL interruption | `docs/evidence/resilience-drills-20261129T233137Z.json` | pass; readiness 503 during outage and 200 after recovery |

These are same-host drills. For production, also test cross-host restore, encrypted
off-host backup retention, PostgreSQL PITR, Redis replication/failover and a
documented recovery time/point objective.

## 6. Operational notes

- Kubernetes/ECS users should expose `/healthz` as liveness and `/readyz` as
  readiness, and allow a deliberate provider-registration step before declaring the
  service ready.
- Persist PostgreSQL and Redis volumes; test restore, not only backup. Redis holds
  rolling health, cache, rate-limit, idempotency and queue state and can be rebuilt
  warm-state-only, but PostgreSQL is the request/budget ledger of record.
- The Compose file publishes the frontend on all interfaces. Restrict it to your
  ingress network; do not expose PostgreSQL (no host port), Redis (no host port),
  the raw API, Prometheus, or Grafana directly to the Internet.
- Rotate the admin, metrics, bootstrap, database, Grafana and provider keys on a
  schedule. Revoke tenant keys through the admin API.
- `SHG_WEB_WORKERS` defaults to 1. Multiple workers are supported; startup seeding
  is serialised with a PostgreSQL advisory lock. Scale only after checking your
  PostgreSQL and Redis capacity.
- Set provider-side budgets and alerts as well as gateway budgets. Gateway budget
  admission is atomic before upstream admission, but no gateway can cap a provider
  invoice if credentials are used outside it.
- The production validator rejects the development `.env.example` placeholders on
  purpose. Use `.env.production.example` and keep the real `.env` untracked.

See [`limitations.md`](limitations.md) and [`../benchmarks/RESULTS.md`](../benchmarks/RESULTS.md)
for the remaining boundaries and measured capacity.