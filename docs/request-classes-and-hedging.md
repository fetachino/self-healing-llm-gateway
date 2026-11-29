# Request classes and hedging

Request classes are server-owned routing policies. A client may submit a class
name, but it cannot submit a provider name, priority, weight, attempt budget or
hedge setting. The class row is stored in PostgreSQL and is resolved before
candidate ordering; the breaker still gates every attempt.

## Built-in classes

| Class | Intended use | Preferred order | Attempt budget |
| --- | --- | --- | ---: |
| `default` | No explicit class | deployment priority/weight | global |
| `standard` | General traffic | deployment priority/weight | global |
| `interactive` | Latency-sensitive chat | primary, secondary, tertiary | 2 |
| `high_reliability` | Availability over latency | secondary, primary, tertiary | 4 |
| `batch` | Latency-tolerant work | tertiary, secondary, primary | global |
| `cost_sensitive` | Cheapest compatible provider first | tertiary, secondary, primary | 3 |

The orders above are the Compose demo seed, which uses the mock fleet. In a
production deployment the built-in rows start with deployment priority/weight
and class-local attempt budgets; set `SHG_REQUEST_CLASSES_FILE` to give each
class its own ordered provider preferences. A preference can carry `priority`
and `weight`. Unlisted compatible providers remain after the preferred set, so
a class cannot disable failover. A provider
that lacks the requested capability is skipped. A preference that names a
deleted provider fails closed with `503 request_class_misconfigured`; this is a
configuration error, not a reason to silently route elsewhere.

## File configuration

Set `SHG_REQUEST_CLASSES_FILE` to a JSON file. The whole document is validated
before any row is written:

```json
{
  "replace": false,
  "classes": [
    {
      "name": "interactive",
      "description": "Customer-facing chat",
      "enabled": true,
      "preferences": [
        {"provider": "litellm-openai", "priority": 1, "weight": 1.0},
        {"provider": "litellm-anthropic", "priority": 2}
      ],
      "max_attempts": 2,
      "hedging": {"enabled": true, "delay_ms": 250}
    }
  ]
}
```

Rules:

- `classes` is required and limited to 100 entries.
- Names are 1-40 lowercase letters, digits, dot, underscore, colon or hyphen.
- `max_attempts` is 1-10 or `null` for the global budget.
- `hedging.delay_ms` is 10-10,000 ms.
- Preferences may not list a provider twice.
- Every referenced provider must exist in the `providers` table. It may be
  disabled; disabled providers are not routable but the row is still a valid
  configuration target.
- With `replace: true`, classes absent from the file are deleted. Without it,
  only listed classes are upserted.

The file is applied at startup. Without a file, the built-in classes are
inserted only when missing, so operator or API changes survive a restart.
Validation failure aborts startup and leaves existing class rows unchanged.

## Admin API

```http
GET    /api/admin/request-classes
PUT    /api/admin/request-classes/{name}
DELETE /api/admin/request-classes/{name}
```

Class writes are committed to PostgreSQL and invalidate the writer's local
cache. Each worker caches policies for five seconds, so another worker sees a
change within that window. A restart reads the persisted rows, not the previous
process cache.

## Hedging

Hedging is opt-in per class:

```json
"hedging": {"enabled": true, "delay_ms": 250}
```

The primary candidate starts immediately. If it is still running after the
delay and another healthy candidate exists, the secondary starts. The first
valid completion is returned. The other call is cancelled where the adapter
supports cancellation; its usage and cost are still recorded because the
provider may already have billed it.

Accounting:

- The request row keeps the winner in the normal `provider`, `cost_usd`,
  `estimated_cost_usd`, token fields and stores the other call in
  `hedge_provider`, `hedge_outcome`, `hedge_cost_usd`,
  `hedge_input_tokens`, `hedge_output_tokens`, `hedge_total_tokens` and
  `hedge_cost_source`.
- The attempt trace has one row for each call; the secondary/hedge attempt has
  `is_hedge = true`.
- The public response reports `gateway.hedge`, `gateway.billable_cost_usd`
  and `gateway.billable_tokens` as the combined values. The
  `X-Gateway-Cost-USD` header is also the combined total.
- Admin cost/usage views, Prometheus cost and token counters, daily/monthly
  budget spend, and the Grafana cost-per-hour panels include the hedge call.
  Cache hits remain excluded from billable cost.

Limits and warnings:

- Streaming bypasses hedging because the gateway cannot safely replay a
  partially emitted stream.
- There is no per-request hedge override.
- If both calls fail, the normal bounded failure path returns one error; there
  is no duplicate response body and no success recorded.
- A slow primary can turn one client request into two billable provider calls.
  Leave hedging off unless the class genuinely needs tail-latency reduction.
- The hedge uses the same breaker-gated candidate list as normal routing, so it
  cannot bypass an open provider.
