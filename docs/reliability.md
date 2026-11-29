# Reliability: rolling health, adaptive breakers, and request classes

This document describes the v1.1.0 reliability path. It is the operational companion to the architecture overview: what is measured, which observations are trusted, how a provider is excluded and admitted again, and how a request class changes order without bypassing safety policy.

## 1. Rolling provider health

Every completed provider attempt writes one sample to a bounded Redis list keyed by provider:

```text
shg:health:samples:<provider>
```

A sample records success/failure, latency in milliseconds, normalized error class, and an observation timestamp. Writes are a single Lua operation (`LPUSH`, `LTRIM`, `PEXPIRE`), so concurrent workers cannot exceed the configured bound:

| Setting | Default | Effect |
| --- | --- | --- |
| `SHG_HEALTH_WINDOW_SECONDS` | `300` | Old samples are ignored by readers and the key expires after `max(60, window * 2)` seconds |
| `SHG_HEALTH_MAX_SAMPLES` | `512` | Hard cap per provider list |
| `SHG_HEALTH_MIN_SAMPLES` | `10` | Below this count, rates and percentiles are marked insufficient |

Percentiles are exact nearest-rank calculations over the current window, not a Prometheus approximation. The health payload exposes `p50_ms`, `p95_ms`, `p99_ms`, success/error rates, counts, timeouts, rate limits, normalized `error_classes`, last success/failure timestamps, `sample_count`, and `sufficient_samples`.

If Redis is unavailable, health reads fail open with an explicit `redis_available: false` marker. Breaker eligibility remains the authority; a missing health snapshot never invents a healthy provider. The key is shared, so a second worker sees the same samples and percentiles as the first. Tests cover exact percentile math, newest-sample truncation, expiration, the minimum-sample gate, 80 concurrent writers, second-worker visibility, normalized classes, and Redis failure.

## 2. Threshold breaker policy

The breaker is still a per-provider state machine shared through Redis (`shg:cb:<provider>` and `shg:cb:fail:<provider>`). In v1.1.0 opening is threshold-based rather than only an absolute failure count:

| Setting | Default | Meaning |
| --- | --- | --- |
| `SHG_BREAKER_ERROR_RATE_THRESHOLD` | `0.5` | Open when the rolling error rate is at least this value |
| `SHG_BREAKER_P95_LATENCY_MS` | `0` (disabled) | Open when rolling p95 is at least this value |
| `SHG_BREAKER_MIN_OBSERVATIONS` | `10` | Do not evaluate thresholds before this many samples |
| `SHG_BREAKER_WINDOW_SECONDS` | `60` | Breaker failure window |
| `SHG_BREAKER_COOLDOWN_SECONDS` | `10` | Initial open cooldown |
| `SHG_BREAKER_HALF_OPEN_PROBES` | `2` | Concurrent probe permits while half-open |

A provider row may override `health_window_seconds`, `breaker_error_rate_threshold`, `breaker_p95_latency_ms`, `breaker_min_observations`, and `breaker_cooldown_seconds`. The legacy absolute failure-count rule is used only when both rolling thresholds are disabled. This preserves upgrades for deployments that intentionally keep the v1.0.1 behavior.

State transitions record why they happened. `open_reason` is one of:

- `error_rate_threshold`
- `latency_p95_threshold`
- `legacy_failure_threshold`
- `recovery_probe_failed:<normalized-class>` after a failed half-open probe

Snapshots also include the threshold values that were active, `opened_error_rate`, `opened_p95_ms`, `opened_samples`, probe successes, required probes, the last probe result, cooldown remaining, and escalation count.

### Recovery contract

1. `closed` admits normal traffic.
2. Threshold crossing atomically transitions to `open`; no new attempts are admitted.
3. After cooldown, the next permitted attempt moves the breaker to `half_open`.
4. Up to the configured number of probes are allowed. Each success is counted; any failure reopens the breaker with an escalated cooldown.
5. The breaker closes only after the required number of successful probes. Closing clears the rolling health window so failures from before the outage cannot immediately re-trigger it.
6. An explicit `POST /api/admin/breakers/{provider}/reset` is audit-logged and available to operators.

All transitions are Lua scripts, so two independent workers observe one breaker. Tests cover shared state across stores, two successful probes, a failed probe, per-provider overrides, minimum observations, exact open reasons, and concurrent failures producing one escalation.

## 3. Request classes

Clients submit a validated class name (`feature` and `request_class` accept letters, digits, dot, underscore, colon and hyphen). The server resolves it against PostgreSQL; a client can never submit a provider name or arbitrary routing metadata.

Seeded classes:

| Class | Order | Max attempts |
| --- | --- | ---: |
| `default` | Deployment priority and weight; no override | global default |
| `standard` | Deployment priority and weight | global default |
| `interactive` | primary, secondary, tertiary | 2 |
| `high_reliability` | secondary, primary, tertiary | 4 |
| `batch` | tertiary, secondary, primary | global default |
| `cost_sensitive` | tertiary, secondary, primary | 3 |

Preferences carry an optional class-local priority and weight. Unlisted but compatible providers are retained after the preferred set with a synthetic fallback priority, so an incomplete preference list cannot disable failover. A preferred provider that does not support the request (for example, tools) is skipped rather than treated as deleted. A preference naming a provider that no longer exists produces `503 request_class_misconfigured`.

Class resolution happens before candidate ordering. Breaker permits are still checked per attempt, and open providers are skipped; a class cannot bypass the breaker. If no compatible provider remains, the request returns the normal routing capacity error.

For production, set `SHG_REQUEST_CLASSES_FILE` to a JSON document. It is read at startup, validated as a whole, and upserted into PostgreSQL only if every class is valid. `replace: true` deletes classes not present in the file; omit it to leave unrelated classes untouched. Without a file, the built-in defaults are inserted only when missing, so API changes survive a restart. The admin API can also manage classes:

```http
GET /api/admin/request-classes
PUT /api/admin/request-classes/{name}
DELETE /api/admin/request-classes/{name}
```

`PUT` validates names, duplicates, priorities, weights, attempt bounds, hedge settings, and that every referenced provider exists. Writes are committed to PostgreSQL and invalidate the local class cache. Each worker caches policies for five seconds, so a change made by one worker becomes visible to the others within that window; a restart loads the persisted rows.

### Hedging

A class can opt into hedging with:

```json
"hedging": {"enabled": true, "delay_ms": 250}
```

When enabled and at least two candidates are available, the primary starts immediately and the hedge starts after the delay if the primary is still running. The first valid response wins; the loser is cancelled where possible. Both calls are persisted, including the loser's tokens and cost, and the hedge attempt is marked in the routing trace. The public response reports the combined billable cost and tokens. Streaming bypasses hedging; a class cannot enable hedging per request. The delay is intentionally bounded to 10-10,000 ms. Enabling hedging is a cost decision: a slow primary can cause two provider calls for one client request.

Hedging uses the same breaker-gated candidate list as normal routing, so it cannot revive an open provider. If both calls fail, one bounded failure is returned; the request is not reported as a success and no duplicate response body is emitted.

## 4. Attribution and cost provenance

Every live request stores `feature`, resolved `request_class`, public model, served model, provider, tokens, cost, cost source, cache result, and routing reason. Retries and failovers preserve the original attribution; only the final provider/model are reported as served. Cache hits keep the current request attribution while recording avoided cost.

`GET /v1/usage` is tenant-scoped and supports `window_minutes`, `feature`, `request_class`, `model`, and `status`. It returns totals plus breakdowns by feature, class, provider, and model, with recent rows for drill-down. `GET /api/admin/costs` adds tenant-scoped filters, cache savings, cost-source splits, and error breakdowns for the operator dashboard.

Prometheus labels intentionally exclude `feature` and `request_class`: those are unbounded user dimensions and belong in PostgreSQL-backed dashboard queries, not metric labels. Existing bounded labels (`provider`, `model`, `tenant`, `status`) remain.

## 5. Operating checks

```bash
# Liveness and dependency readiness
curl -fsS http://localhost:8000/healthz
curl -fsS http://localhost:8000/readyz

# Configured provider readiness (secret-free report)
curl -fsS http://localhost:8000/api/admin/providers/litellm-openai/validate \
  -H "X-Admin-Key: $SHG_ADMIN_API_KEY"

# Breaker and rolling-health snapshot
curl -fsS http://localhost:8000/api/admin/breakers \
  -H "X-Admin-Key: $SHG_ADMIN_API_KEY"
```

For a latency-sensitive deployment, set a p95 threshold that reflects the provider mix (for example `SHG_BREAKER_P95_LATENCY_MS=400` for the local mock fleet) and keep `SHG_BREAKER_MIN_OBSERVATIONS` above the noise floor. The default `0` leaves the latency threshold disabled so upgrades do not change routing unexpectedly.
