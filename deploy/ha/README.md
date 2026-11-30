# Local HA reference stack

This stack is a **local, single-host reference deployment**, not a claim of
multi-host production HA. It demonstrates the request path that a real
deployment must preserve:

- two independent gateway processes behind HAProxy;
- active health checks against `/readyz`, so an unhealthy gateway is removed
  from rotation and restored automatically;
- TLS termination at the load balancer with a local self-signed certificate;
- PostgreSQL and Redis shared by both gateways, with recovery behavior covered
  by `scripts/resilience_drills.py`;
- no gateway port published directly. Only the TLS listener and the HAProxy
  stats endpoint bind to loopback.

## Run it

```powershell
pwsh -File deploy/ha/generate-certs.ps1
docker compose --env-file .env -f deploy/ha/docker-compose.yml up -d --build
```


```bash
curl -k https://127.0.0.1:8443/healthz
curl -k https://127.0.0.1:8443/v1/chat/completions \
  -H "Authorization: Bearer $SHG_DEMO_API_KEY" -H "Content-Type: application/json" \
  -d '{"model":"smart-chat","messages":[{"role":"user","content":"ha"}],"max_tokens":8}'
curl -s "http://127.0.0.1:8404/stats;csv" | head
```

Stop one gateway and observe HAProxy's `status` column change from `UP` to
`DOWN` while requests continue to succeed:

```bash
docker compose --env-file .env -f deploy/ha/docker-compose.yml stop gateway-b
curl -k https://127.0.0.1:8443/healthz
docker compose --env-file .env -f deploy/ha/docker-compose.yml start gateway-b
```

## Production boundary

A single Linux host has one power, kernel, Docker daemon, PostgreSQL primary and
Redis primary. Real HA needs independent failure domains: a managed PostgreSQL
with a standby and tested promotion/PITR, a managed Redis with Sentinel or
cluster failover, an external load balancer with active health checks, and TLS
certificates from a managed CA. The repository's PostgreSQL backup/restore and
Redis interruption drills validate application recovery, not automatic database
promotion. See `docs/ha-tls-recovery.md` for the production topology and
operational runbooks.
