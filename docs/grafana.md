# Grafana dashboard and verification

The Compose stack provisions Grafana 11 with a Prometheus datasource and a
PostgreSQL datasource. The dashboard UID is `shg-overview`; the committed JSON
is `docker/grafana/dashboards/gateway-overview.json`.

## Datasources

| Name | UID | Type | Source |
| --- | --- | --- | --- |
| `Prometheus` | `prometheus` | Prometheus | `http://prometheus:9090` |
| `GatewayPostgres` | `gateway-postgres` | PostgreSQL | `postgres:5432`, database/user `gateway` |

The PostgreSQL password is supplied to the Grafana container from
`POSTGRES_PASSWORD`; it is not committed. Provisioning lives in
`docker/grafana/provisioning/datasources/`. Recreate Grafana after changing
its environment (`docker compose up -d --force-recreate grafana`); a plain
restart does not apply new container environment variables.

## Required panel coverage

| Requirement | Panel(s) |
| --- | --- |
| Request rate by provider | `Request rate by provider` |
| Error rate | `Error ratio` |
| p95 latency | `p95 gateway latency`, plus p50/p99 in `Latency percentiles` |
| Breaker state timeline | `Circuit breaker state` (state timeline) |
| Failover events | `Failovers and retries` |
| Queue depth | `Deferred queue depth` |
| Cost/hour by tenant | `Cost per hour by tenant` (PostgreSQL) |
| Cost/hour by feature | `Cost per hour by feature` (PostgreSQL) |

The dashboard has 14 panels in total, including requests/minute, inflight,
cache events, tokens and estimated cost.

## Prometheus queries

Examples:

```promql
sum by (provider) (rate(shg_requests_total[1m]))
(sum(rate(shg_requests_total{status="error"}[5m])) or vector(0))
  / clamp_min(sum(rate(shg_requests_total[5m])), 0.000001)
histogram_quantile(0.95, sum by (le) (rate(shg_request_duration_seconds_bucket[5m])))
max by (provider) (shg_circuit_breaker_state)
sum(rate(shg_failover_total[5m]))
sum(shg_queue_depth)
```

Breaker states are `0 = closed`, `1 = half-open`, `2 = open`; the panel maps
them to colors and labels.

## Cost queries

Tenant cost per hour:

```sql
SELECT $__timeGroupAlias(r.completed_at, '1h'),
       t.name AS tenant,
       SUM(r.cost_usd + r.hedge_cost_usd) AS cost_usd
FROM requests r
JOIN tenants t ON t.id = r.tenant_id
WHERE $__timeFilter(r.completed_at)
  AND r.status = 'success'
  AND r.cache_hit = false
  AND (r.cost_usd + r.hedge_cost_usd) > 0
GROUP BY 1, 2
ORDER BY 1
```

Feature cost per hour uses `COALESCE(NULLIF(r.feature, ''), 'default')` and the
same hedge-inclusive, cache-excluded predicate.
These read the request ledger, not a synthetic series, so a feature appears
only after a successful request with a cost. Requests with unknown/provider-
unavailable pricing are not silently imputed into this chart.

`$__timeGroupAlias` already aliases its expression as `time`; do not append a
second `AS time`, which PostgreSQL rejects.

## Verify actual data, not JSON

Start the stack, generate traffic and run:

```bash
node scripts/verify_grafana_panels.mjs
```

The script logs in with `.env` credentials without printing them, loads the
dashboard by UID, calls `/api/ds/query` for every panel target with a 24-hour
window, and writes `docs/grafana-panel-verification.json`. It exits non-zero if
any panel returns an error or no non-null numeric values. A committed JSON file is evidence from
a run against the live Compose stack, not a substitute for re-running the
check after a dashboard change.

## Security

- Grafana binds to loopback by default.
- The admin password is supplied through `.env`; the committed example uses a
  placeholder.
- Dashboard queries do not include prompts, API keys or response bodies.
- Feature and class are unbounded tenant dimensions and are intentionally not
  Prometheus labels; they are queried from PostgreSQL instead.
