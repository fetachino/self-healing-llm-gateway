# Post-release audit report: v1.0.1

Branch: `audit/post-release-v1.0.1` (based on `main` at `991ce46`, `v1.0.0` untouched).

Status: audit fixes are implemented and under final verification on the PR branch. `v1.0.1` has not been tagged; `v1.0.0` remains untouched.

## Findings and fixes

### 1. Concurrent budget overspending and Redis resets

**Cause.** Admission read a Redis spend counter, then incremented it after the provider call. Two requests could both pass the last unit of budget, and flushing Redis erased spend.

**Fix.** Budgets now use the PostgreSQL request ledger plus durable reservations:

- `backend/app/budget.py` takes a per-tenant transaction advisory lock, removes expired holds, sums committed non-cache cost in the day/month window, adds active `budget_holds`, and commits a conservative reservation before the provider call.
- The request record and hold release commit in the same transaction. Redis is not in the budget path.
- Cache-hit cost is explicitly excluded from the spend sum because a cache hit does not spend.
- SQLite uses a process-local lock and is documented as a development/test fallback, not a multi-process budget authority.
- Active requests renew their holds at one third of `SHG_BUDGET_HOLD_SECONDS`. Renewal only updates rows that have not already expired, so a delayed heartbeat cannot resurrect a hold that admission has reused. Abandoned holds still expire.
- Provider-reported cost can exceed the reserved bound; the reservation is an admission guard, not a hard financial cap. This is documented in README and architecture.

Files: `backend/app/budget.py`, `backend/app/routing/engine.py`, `backend/app/routing/streaming.py`, `backend/app/models.py`, `backend/app/errors.py`, `backend/app/config.py`, migration `7b2f9c4d1a6e`.

### 2. Stale queue recovery and duplicate execution

**Cause.** Recovery used a time cutoff on `updated_at`, so a slow but healthy worker could be reclaimed and a second worker could run the same job. Completion was a read-check-write, so a stale worker could overwrite a newer result.

**Fix.** Claims now carry `lease_owner`, a random `lease_token`, and `lease_expires_at`:

- PostgreSQL claims keep `FOR UPDATE SKIP LOCKED`; SQLite uses a conditional compare-and-swap update.
- A heartbeat renews at one third of the lease interval.
- Recovery only requeues/dead-letters expired leases, using a conditional `UPDATE` that re-checks the lease at write time.
- Completion and retry transitions are fenced by `(state="running", lease_token=token)`, so a stale owner cannot overwrite a newer result.
- Worker shutdown releases an interrupted claim; a crashed worker lets the lease expire instead of dead-lettering immediately.

**Unattainable guarantee.** Delivery remains at-least-once. A worker paused past its lease can still make a duplicate upstream call; fencing protects database state, not the provider side effect. This is documented rather than hidden.

Files: `backend/app/queue_service.py`, `backend/app/models.py`, migration `7b2f9c4d1a6e`, queue tests.

### 3. Queue-depth check-then-insert race

**Cause.** The depth count and insert were separate statements; concurrent enqueues could both pass the last slot.

**Fix.** Enqueue now holds `pg_advisory_xact_lock(hashtext('shg:queue:enqueue'))` around the idempotency lookup, depth check, insert, and commit. SQLite uses a process-local async lock; the multi-process SQLite limitation is documented.

### 4. Streaming cancellation cleanup

Streaming now releases an unseen reservation before the response starts and ensures cleanup runs when an SSE generator is closed. The regression test opens a slow stream, reads one event, closes it, and asserts the request is recorded as `cancelled` with no remaining budget hold.

### 5. PostgreSQL CI coverage

CI runs the complete backend suite twice: the SQLite fallback and PostgreSQL 16 with a dedicated `gateway_test` database. PostgreSQL locking and SQL paths are now exercised rather than inferred. The breaker test was rewritten to avoid a sub-second cooldown elapsing while database work runs.

### 6. `/metrics` exposure

`/metrics` now accepts an optional `SHG_METRICS_TOKEN` (bearer or `X-Metrics-Token`). Either valid credential is accepted; a wrong value in one header no longer invalidates a valid value in the other. Empty values are treated as unset, and the bearer scheme is case-insensitive.

The deployment mismatch was also closed. The nginx config previously proxied `/metrics` even though the docs said it did not; that location is removed. The backend host port is bound to `127.0.0.1` (configurable through `SHG_BACKEND_PORT`) instead of all interfaces, and Prometheus and Grafana are loopback-bound too. The Compose Prometheus entrypoint renders `SHG_METRICS_TOKEN` into a `credentials_file`, so setting the token does not break scraping. Static deployment-asset tests cover all three properties.

### 7. Metrics and Grafana with real traffic

Not just a scrape check: after a backend restart the harness sent six live requests, confirmed `shg_requests_total{status="success"} 6`, input/output token samples, estimated cost, and `shg_request_duration_seconds_count 6` at `/metrics`; Prometheus returned `up{job="gateway"} = 1` and a nonzero 5-minute request rate. Sustained traffic then populated the provisioned Grafana dashboard, which was captured at 1440x900. The "Requests / minute" panel query was corrected from a 1-minute `increase` to `sum(rate(...[5m])) * 60` so it does not read zero immediately after traffic. A final cache miss/hit check showed `shg_cache_savings_usd_estimated_total` increasing while no `shg_estimated_cost_usd_total{provider="cache"}` series was emitted, so cache hits are not counted as spend.

## Regression coverage added

- `tests/integration/test_budget_atomic.py`: concurrent admission cannot both overspend; spend survives a Redis flush; cache-hit cost does not consume budget; released holds disappear; active holds renew; expired holds are not resurrected; the heartbeat loop extends a live hold.
- `tests/integration/test_queue.py`: concurrent enqueue cannot exceed depth; a live lease is not recovered; an expired lease is recovered; an expired exhausted lease is dead-lettered; a stale owner cannot release a reclaimed job.
- `tests/integration/test_streaming_cancel.py`: closing a stream records cancellation and releases the reservation.
- `tests/integration/test_api.py`: metrics token protection, lowercase bearer, alternative header, and precedence-independence.
- `tests/unit/test_config.py`: empty metrics token means unset.
- `tests/unit/test_deployment_assets.py`: nginx does not publish `/metrics`; backend and Prometheus ports bind loopback; Prometheus renders the optional bearer credential.

## Local verification

| Gate | Result |
| --- | --- |
| Ruff format check | 56 files already formatted |
| Ruff check | all checks passed |
| MyPy | no issues in 33 source files |
| Pytest, SQLite | 95 passed in 38.54s |
| Pytest, PostgreSQL 16 | 95 passed in 68.25s |
| Migration round-trip | clean schema -> head -> base -> head; `alembic check` reports no new operations |
| Compose | config valid; backend and frontend images build; six services start; `/readyz` healthy; with a token, unauthenticated `/metrics` returns 401, authenticated metrics returns 200, Prometheus target `up`, nginx `/metrics` 404; backend/Prometheus/Grafana ports are loopback-only |
| GitHub Actions (clean runner) | run 46213679727 on code head `41bbf44`: backend SQLite **95 passed in 46.64s**, PostgreSQL **95 passed in 23.47s**, Ruff/format/MyPy, frontend build, and image/Compose jobs succeeded |

Additional caveats are recorded in `README.md` and `docs/architecture.md`: at-least-once queue delivery, the provider-cost/crash window around budgets, SQLite limits, and the network requirement when metrics auth is unset.

## Open before merge

- Review the PR and the residual risks above. All local gates and the clean-runner code-head CI run are green; required checks must also be green on the exact PR head that is merged.
- Merge and tag only after that final check. `v1.0.0` remains untouched.
