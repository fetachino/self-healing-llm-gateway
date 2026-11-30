# API Reference

The gateway exposes an OpenAI-compatible data plane under `/v1` and an operator plane under `/api/admin` and `/internal/chaos`. The running OpenAPI schema is available at `/openapi.json`; interactive documentation is at `/docs`.

Base URLs in the Compose stack:

- Direct API: `http://localhost:8000`
- Through nginx: `http://localhost:3000` (or `SHG_FRONTEND_PORT`)

## Authentication

Client endpoints accept either:

```http
Authorization: Bearer shg_live_<8 hex>_<secret>
```

or:

```http
X-API-Key: shg_live_<8 hex>_<secret>
```

Admin endpoints require:

```http
X-Admin-Key: <SHG_ADMIN_API_KEY>
```

Chaos endpoints require:

```http
X-Chaos-Key: <SHG_CHAOS_API_KEY>
```

Missing or invalid client credentials return `401 invalid_api_key`. Invalid admin/chaos credentials return `403 forbidden`. Chaos endpoints return `403` when `SHG_CHAOS_ENABLED=false`.

## Data plane

### `POST /v1/chat/completions`

OpenAI-compatible chat completion. Request fields:

| Field | Type | Notes |
| --- | --- | --- |
| `model` | string | Defaults to `smart-chat`; may be a public model or provider name |
| `messages` | array | Required, 1–200 messages |
| `temperature` | number | 0–2 |
| `top_p` | number | 0–1 |
| `max_tokens` | integer | 1–8192 |
| `stream` | boolean | SSE streaming; cannot combine with `deferred` or `idempotency_key` |
| `tools` | array | Up to 32; not allowed for deferred requests |
| `seed` | integer | Makes caching eligible even without temperature 0 |
| `deferred` | boolean | Gateway extension: enqueue durable work, return `202` |
| `cache` | boolean | Gateway extension: `false` opts out of cache |
| `idempotency_key` | string | Gateway extension; header `Idempotency-Key` is preferred |
| `feature` | string | Attribution dimension; letters, digits, dot, underscore, colon, hyphen; max 80 |
| `request_class` | string | Server-owned class name; resolved to preferences, never to an arbitrary provider |

Unknown JSON fields are rejected (`422`). There is no request-level provider or routing-policy override: `feature` and `request_class` are attribution and class selection inputs, and class preferences are configured by an operator. An unknown class returns `400 unknown_request_class`. Requests over `SHG_MAX_REQUEST_BYTES` (256 KiB) return `413`.

**Example**

```bash
curl -sS http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $SHG_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "smart-chat",
    "messages": [{"role": "user", "content": "What is a half-open circuit?"}],
    "temperature": 0,
    "max_tokens": 100
  }'
```

**Success response**

```json
{
  "id": "chatcmpl-3f2b...",
  "object": "chat.completion",
  "created": 1795900000,
  "model": "smart-chat",
  "choices": [{"index": 0, "message": {"role": "assistant", "content": "..."}, "finish_reason": "stop"}],
  "usage": {"prompt_tokens": 12, "completion_tokens": 40, "total_tokens": 52},
  "gateway": {
    "request_id": "3f2b...",
    "provider": "mock-primary",
    "served_model": "mock-primary-v1",
    "attempts": 1,
    "failovers": 0,
    "latency_ms": 92.7,
    "cache_hit": false,
    "deferred": false,
    "feature": "checkout",
    "request_class": "interactive",
    "routing_reason": "class=interactive; selected=mock-primary; preference=1/3; candidate_rank=1",
    "routing_outcome": "primary",
    "cost": {
      "usd": 0.0000258,
      "source": "gateway_estimate",
      "pricing_version": "2026-12-01",
      "estimated": true,
      "gateway_estimated_usd": 0.0000258,
      "note": "Estimated from configured list prices and gateway usage; not a provider invoice.",
      "retry_usd": 0.0,
      "hedge_usd": 0.0
    },
    "hedge": null,
    "billable_cost_usd": 0.0000258,
    "billable_tokens": 52
  }
}
```

`gateway.cost.usd` prices the winning call only. Failed retries are exposed as
`gateway.cost.retry_usd` and a losing or cancelled hedge as `gateway.cost.hedge_usd`;
`gateway.billable_cost_usd` is the sum of the three. The admin request detail also
returns a per-attempt ledger so retry spend can be attributed even when several
providers failed.

**Response headers**

| Header | Meaning |
| --- | --- |
| `X-Request-Id` | Gateway request ID; also embedded in the body |
| `X-Gateway-Provider` | Provider that produced the final response (`cache` for a cache hit) |
| `X-Gateway-Model` | Upstream served model |
| `X-Gateway-Attempts` | Provider attempts made |
| `X-Gateway-Failovers` | Provider switches |
| `X-Gateway-Cache` | `hit` or `miss` |
| `X-Gateway-Feature` | Persisted feature attribution for the request |
| `X-Gateway-Request-Class` | Resolved request class used for ordering and retry budget |
| `X-Gateway-Cost-USD` | Billable total (winner + failed retries + hedge), 8 decimal places |
| `X-Gateway-Cost-Source` | `provider_reported`, `gateway_estimate`, or `unavailable`; any retry charge makes the aggregate an estimate |
| `X-Gateway-Routing-Reason` | Human-readable selection reason |
| `X-RateLimit-Limit`, `X-RateLimit-Remaining` | Per-key rate-limit state |
| `Retry-After` | Seconds until retry for `429` rate-limit responses |
| `Idempotency-Replayed` | `true` on a stored idempotent replay |

**Errors** use a stable envelope:

```json
{
  "error": {
    "message": "All providers are unavailable",
    "type": "all_providers_unavailable",
    "code": "all_providers_unavailable",
    "class": "unavailable",
    "retryable": true,
    "request_id": "...",
    "details": {}
  }
}
```

Common codes:

| HTTP | Code | Meaning |
| ---: | --- | --- |
| 400 | `invalid_request` | Validation/business rule failure |
| 401 | `invalid_api_key` | Missing or invalid client key |
| 402 | `budget_exceeded` | Tenant daily/monthly budget reached; details include `scope`, `limit_usd`, `spent_usd`, and `reserved_usd` |
| 403 | `forbidden` | Invalid operator/chaos credential |
| 404 | `not_found` / `model_not_found` | Unknown resource/model |
| 409 | `idempotency_in_progress` | Duplicate request still running |
| 413 | `payload_too_large` | Request body over limit |
| 422 | `idempotency_key_reused` | Same key, different payload |
| 429 | `rate_limit_exceeded` / `queue_full` | Rate limited or queue capacity reached |
| 503 | `all_providers_unavailable` | No provider could serve the request |
| 504 | timeout class | Upstream deadline exceeded |
| 400 | `unknown_request_class` | `request_class` is not configured or enabled |
| 503 | `request_class_misconfigured` | A class preference names a provider that no longer exists, or no provider is left |

### `GET /v1/models`

Returns public model aliases, serving providers, and maximum context window:

```bash
curl -sS http://localhost:8000/v1/models -H "Authorization: Bearer $SHG_API_KEY"
```

```json
{
  "object": "list",
  "data": [
    {"id": "fast-chat", "object": "model", "owned_by": "self-healing-gateway", "providers": ["mock-fast"], "context_window": 8192},
    {"id": "smart-chat", "object": "model", "owned_by": "self-healing-gateway", "providers": ["mock-primary", "mock-secondary", "mock-tertiary"], "context_window": 32768}
  ]
}
```

### `GET /v1/usage`

Tenant-scoped attribution for the last `window_minutes` (1–10080). Optional filters: `feature`, `request_class`, `model`, `status=success|error`.

The response contains `totals` plus `by_feature`, `by_request_class`, `by_provider`, and `by_model` breakdowns, each with requests, tokens, billable `cost_usd`, and `cache_savings_usd`, plus recent rows for drill-down. Billable cost includes every retry and both sides of a hedge; cache hits bill $0 and show avoided cost separately. Each row carries a cost source (`provider_reported`, `gateway_estimate`, or `unavailable`) and, for gateway estimates, `pricing_version=2026-12-01`. Cached input tokens are billed at the input rate; no undocumented cache discount is invented.

```bash
curl -sS "http://localhost:8000/v1/usage?window_minutes=60&feature=checkout" \
  -H "Authorization: Bearer $SHG_API_KEY"
```

### `GET /v1/requests/{request_id}`

Returns the caller's request record and ordered attempt trace. Useful when a client did not capture response headers. The body includes `billable_cost_usd`, `billable_tokens`, retry/hedge costs and an `attempts` ledger with one row per provider call (including failed or cancelled attempts), each with provider/model, outcome/error, latency, tokens, cached tokens, cost source and pricing version.

```bash
curl -sS http://localhost:8000/v1/requests/<request_id> -H "Authorization: Bearer $SHG_API_KEY"
```

### Streaming

Set `"stream": true` to receive `text/event-stream`:

```bash
curl -N http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $SHG_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"smart-chat","messages":[{"role":"user","content":"Count to three"}],"stream":true}'
```

Events are `data:` JSON chunks in `chat.completion.chunk` form, followed by a usage/gateway chunk and `data: [DONE]`. If the upstream fails before any bytes are sent, normal failover applies. After streaming starts, a failure is emitted as an error event; partial output is not replayed.

### Idempotency

Send `Idempotency-Key: order-123` (or body `idempotency_key`). A completed replay returns the stored envelope and `Idempotency-Replayed: true`. A different payload with the same key returns `422`; a concurrent duplicate returns `409`. Idempotency is not supported for streaming.

### Deferred requests

```bash
curl -sS http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $SHG_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"smart-chat","messages":[{"role":"user","content":"Generate a report later"}],"deferred":true}'
```

`202 Accepted`:

```json
{
  "id": "a3f4...",
  "object": "gateway.deferred_request",
  "status": "pending",
  "created_at": "2026-11-28T21:50:00+00:00",
  "poll_url": "/v1/deferred/a3f4...",
  "attempts": 0,
  "max_attempts": 5
}
```

Poll `GET /v1/deferred/{job_id}`. Pending/running responses return `202` with `X-Deferred-Status`; `dead` returns `200` with `status: dead` and the last error; `succeeded` returns the stored completion envelope plus `X-Deferred-Status: succeeded` (the envelope does not include a top-level `status` field).

Deferred requests cannot use `stream` or `tools`. Queue depth is bounded globally and per tenant; a full queue returns `429 queue_full`. Explicit and derived idempotency keys are scoped to the tenant, and reusing a key with a different payload returns `422 idempotency_key_reused`.

## Admin API

All admin routes require `X-Admin-Key`. They are read-only except breaker reset, provider/class/tenant configuration, dead-job retry, and queue cancel.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/admin/overview?window_minutes=60` | Traffic, latency, fleet, queue and seed summary |
| GET | `/api/admin/timeseries?window_minutes=60&bucket_seconds=60` | Bucketed traffic, errors, tokens, cost, latency |
| GET | `/api/admin/providers` | Provider fleet with rolling health, breaker policy/state, pricing, adapter readiness |
| POST | `/api/admin/providers` | Register a provider (`name`, `kind`, `model`/`litellm_model`, `api_key_env`, prices, priority/weight); requires credential presence, rejects duplicates, invalidates routing, audit-logged; `201` |
| PATCH | `/api/admin/providers/{provider}` | Update enablement, priority, weight or timeout; validates and invalidates the routing cache; audit-logged |
| GET | `/api/admin/providers/{provider}/validate` | Secret-free configuration/credential readiness report for one row, including disabled rows |
| GET | `/api/admin/breakers` | Breaker state, thresholds, open reason, sampled rates/percentiles, cooldown, probes |
| POST | `/api/admin/breakers/{provider}/reset` | Force a breaker closed; audit-logged |
| GET | `/api/admin/requests?limit=50&offset=0&status=&provider=&source=&feature=&request_class=&search=` | Paginated request list with attribution filters (search is an ID prefix) |
| GET | `/api/admin/requests/{id}` | Request detail with attribution, retry/hedge/budget detail and attempt trace |
| GET | `/api/admin/attempts?window_minutes=60&tenant_id=&feature=&provider=&outcome=&limit=200` | Per-attempt accounting rows across requests |
| GET | `/api/admin/request-classes` | Server-owned class preferences, retry budgets, hedge settings, enabled state |
| PUT | `/api/admin/request-classes/{name}` | Validate and replace a class policy, including `hedge_enabled` and `hedge_delay_ms`; audit-logged |
| DELETE | `/api/admin/request-classes/{name}` | Delete a class and invalidate the local cache; audit-logged |
| GET | `/api/admin/tenants` | Tenant list for the dashboard cost/volume filter |
| POST | `/api/admin/tenants` | Create a tenant (`name`, `rate_limit_rpm`, optional daily/monthly budget); duplicate names return `400`; audit-logged; `201` |
| PATCH | `/api/admin/tenants/{tenant_id}` | Update tenant rate limit, budget or active state; audit-logged |
| GET | `/api/admin/tenants/{tenant_id}/keys` | List API-key metadata (prefix, label, timestamps); never returns the secret or hash |
| POST | `/api/admin/tenants/{tenant_id}/keys` | Issue a tenant key; the plaintext `api_key` is returned once; a second key shares the tenant RPM bucket; `201` |
| DELETE | `/api/admin/tenants/{tenant_id}/keys/{key_id}` | Revoke a key by setting `revoked_at`; audit-logged |
| GET | `/api/admin/tenants/{tenant_id}/budgets` | Tenant plus per-feature spend, reserved, limit and available values |
| PUT | `/api/admin/tenants/{tenant_id}/features/{feature}` | Create/replace a feature budget (daily/monthly limits) |
| DELETE | `/api/admin/tenants/{tenant_id}/features/{feature}` | Remove a feature budget; the tenant budget applies again |
| GET | `/api/admin/queue?state=&limit=50` | Queue depth, worker state, jobs |
| POST | `/api/admin/queue/{job_id}/retry` | Requeue a dead/cancelled job; audit-logged |
| GET | `/api/admin/costs?window_minutes=1440&tenant_id=&feature=&request_class=` | Totals, provenance, spend/volume/tokens by tenant, feature, class, provider and model |
| GET | `/api/admin/errors?window_minutes=1440` | Error groups and recent failures |
| GET | `/api/admin/chaos` | Active faults and current chaos configuration |
| GET | `/api/admin/config` | Redacted runtime configuration and enabled providers |
| GET | `/api/admin/audit` | Operator action history |
| GET | `/api/admin/health` | Database, Redis, worker, provider readiness |
| GET | `/api/admin/metrics-preview` | Parsed metric families for the dashboard |

A tenant key is shown in plaintext only in the `POST /api/admin/tenants/{id}/keys` response; only a
keyed hash and its prefix are stored. Clients send it as `X-API-Key` or
`Authorization: Bearer`. Revocation takes effect on the next request. The tenant's
`rate_limit_rpm` is one bucket shared by every active key, so issuing a second key
does not multiply the allowance. Deactivating a tenant with
`PATCH /api/admin/tenants/{id} {"is_active": false}` blocks all of its keys without
deleting the ledger.

Example:

```bash
curl -sS http://localhost:8000/api/admin/overview \
  -H "X-Admin-Key: $SHG_ADMIN_API_KEY"
```

## Chaos API (test only)

Requires `SHG_CHAOS_ENABLED=true` and `X-Chaos-Key`.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/internal/chaos` | Enabled modes and active faults |
| POST | `/internal/chaos` | Inject a fault |
| DELETE | `/internal/chaos/{provider}` | Clear a provider's fault |

Request body:

```json
{
  "provider": "mock-primary",
  "mode": "server_error",
  "rate": 0.6,
  "latency_ms": 0,
  "duration_seconds": 60,
  "remaining": 20,
  "note": "failover drill"
}
```

Modes: `timeout`, `rate_limit`, `server_error`, `unavailable`, `slow`, `connection_error`. Faults are drawn per attempt at the given rate and expire after `duration_seconds` or after `remaining` draws.

```bash
curl -sS -X POST http://localhost:8000/internal/chaos \
  -H "X-Chaos-Key: $SHG_CHAOS_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"provider":"mock-primary","mode":"server_error","rate":1.0,"duration_seconds":30}'

curl -sS -X DELETE http://localhost:8000/internal/chaos/mock-primary \
  -H "X-Chaos-Key: $SHG_CHAOS_API_KEY"
```

Chaos is intentionally excluded from production client traffic and must never be enabled on a deployment where the control plane is reachable by untrusted users.

## Operational endpoints

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/healthz` | none | Liveness |
| GET | `/readyz` | none | Database/Redis readiness |
| GET | `/metrics` | optional: `Authorization: Bearer` or `X-Metrics-Token` when `SHG_METRICS_TOKEN` is set; none when unset | Prometheus exposition |
| GET | `/docs` | none | Swagger UI |
| GET | `/openapi.json` | none | OpenAPI schema |
| GET | `/dashboard/` | admin key in UI | Operator SPA |

`/metrics` exposes aggregate request, provider, latency, queue, token, and cost series; it never exposes prompts, response bodies, or API keys. The endpoint accepts either a valid `Authorization: Bearer` credential or `X-Metrics-Token`; a wrong value in one header does not invalidate a valid value in the other. The production profile and Compose reference require a non-empty `SHG_METRICS_TOKEN`; a standalone development process leaves the endpoint unauthenticated when it is unset. nginx does not proxy `/metrics`, and the API/Prometheus/Grafana host ports bind to loopback. Restrict `/metrics`, `/docs`, and admin traffic at the network layer in production.
