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

On 2026-11-29 the production profile was built from the readiness branch and started
with a fresh Compose project and fresh PostgreSQL/Redis volumes, strong ephemeral
secrets, `SHG_SEED_DEMO_DATA=false`, and one registered mock provider for the
deployment smoke only. No commercial credential was available, so this verifies the
deployment and accounting path, not a live provider integration.

| Check | Observed |
| --- | --- |
| `docker compose config --quiet` | valid |
| Fresh PostgreSQL migrations | `fc76c38883bb` through `c2a4e6f8b901` applied at container start |
| Startup schema guard | requires `providers`, `requests`, `provider_attempts`, `feature_budgets`, `budget_holds`; a missing core table fails closed with an `alembic upgrade head` instruction |
| `/healthz` before provider registration | 200; version `1.3.0` |
| `/readyz` before provider registration | 503; only `providers` false |
| `/readyz` after provider registration | 200 |
| API through nginx `/v1/models` and `/v1/chat/completions` | 200; served by the registered provider |
| Request ledger | 1 success attempt; `pricing_version=2026-12-01`; `gateway_estimate` |
| `/metrics` without / with token | 401 / 200 |
| nginx `/metrics` | 404 (not proxied) |
| Prometheus target | `up` |
| Grafana | healthy; all 14 panels returned data |
| Fail-fast with a placeholder admin key | startup rejected with a non-placeholder validation error |
| Fail-fast with a placeholder Grafana password | container entrypoint exits 1 before Grafana starts |
| Backend container | non-root `gateway`, `no-new-privileges`, 1 GiB / 1 CPU, JSON log rotation 10 MiB x 3, `SIGTERM` |
| All services | `no-new-privileges`; memory/CPU limits; restart `unless-stopped` |
| `SIGTERM` shutdown | exit code 0 in 1.51 s; queue worker and application logged a clean stop |

Ports in that isolated run were `18001` (API), `13011` (frontend), `19091`
(Prometheus), and `13002` (Grafana). The final schema head was
`c2a4e6f8b901`, which the migration chain reports as `head`.

## 5. Operational notes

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