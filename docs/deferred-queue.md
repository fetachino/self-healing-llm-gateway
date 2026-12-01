# Deferred queue: PostgreSQL ledger, Redis due index

Deferred work is admitted by `POST /v1/chat/completions` with
`"deferred": true`. The gateway returns `202` only after the job row is
committed to PostgreSQL. Polling is tenant-scoped at
`GET /v1/deferred/{job_id}`.

## Why two stores

| Store | Role |
| --- | --- |
| PostgreSQL `queue_jobs` | Durable system of record: payload, state, attempts, due time, lease owner/token, response, last error |
| Redis sorted set `shg:queue:due` | Rebuildable due-work index and low-latency claim path |
| Redis list `shg:queue:signal` | Optional wake-up signal; polling still works without it |

Redis is not the system of record. Losing Redis can delay claims until the
periodic rebuild, but cannot lose an accepted job. A full Redis flush cannot
erase a committed job or its attempt count.

## Lifecycle

```mermaid
stateDiagram-v2
    [*] --> pending: 202 accepted; PostgreSQL commit
    pending --> running: Redis due-ID claim + conditional row claim
    running --> succeeded: router success
    running --> pending: retryable failure + jittered backoff
    running --> dead: attempts exhausted or terminal failure
    dead --> pending: operator retry
    pending --> cancelled: operator cancel
```

Enqueue commits the row and, in the same request path, adds the job ID to the
due index at its `next_attempt_at`. The index add is best effort: if Redis is
down, the PostgreSQL fallback still finds the row, and reconciliation rebuilds
the index later.

Claiming:

1. A worker asks Redis for due IDs up to `now`, in one Lua script that removes
   the returned IDs atomically.
2. For each ID, the worker runs a conditional PostgreSQL `UPDATE ... WHERE
   state = 'pending' AND next_attempt_at <= now` (or the SQLite compare-and-swap
   equivalent) to set `running`, `attempts = attempts + 1`, a random lease token
   and the lease expiry.
3. If the conditional claim matches no row, the ID is stale and discarded.
4. If Redis is unavailable or returns nothing, the worker scans PostgreSQL with
   `FOR UPDATE SKIP LOCKED` on PostgreSQL and a conditional update on SQLite.

The PostgreSQL conditional update is the final authority, so two workers that
both see the same stale hint cannot both own the live job. A process that pops
IDs and dies before claiming loses only hints; the periodic reconciliation
re-adds pending jobs. Reconciliation runs every
`SHG_QUEUE_REDIS_RECONCILE_SECONDS` (default 5) and at startup.

## Retries and dead-letter

A retryable router failure transitions the job back to `pending` with
`next_attempt_at = now + delay`, where the delay is bounded exponential backoff
with full jitter. The attempt count is already incremented by the claim. When
`attempts >= SHG_QUEUE_MAX_ATTEMPTS` (or the error is terminal), the job becomes
`dead`, stores the last error and completion time, and is removed from the due
index. A dead job can be requeued by an operator through
`POST /api/admin/queue/{job_id}/retry`.

The retry and dead transitions are fenced by the lease token:
`WHERE id = ... AND state = 'running' AND lease_token = ...`. A stale worker
cannot overwrite a newer owner's state, schedule a duplicate retry, or
dead-letter a job that another worker has recovered.

## Leases and crashes

Each claim carries a random token and an expiry. The worker renews at one third
of `SHG_QUEUE_LEASE_SECONDS`. Recovery examines expired leases only; it does not
steal a live lease. A job whose owner disappears is reclaimed and its attempt
count reflects the new claim. A job that exhausts attempts while its owner is
lost is dead-lettered during recovery rather than retried forever.

Recovery runs at startup and every `SHG_QUEUE_STALE_RECOVERY_SECONDS` (default
30). The periodic sweep matters when a worker dies but the gateway process stays
up: startup-only recovery would strand the job until the next restart. The
conditional update re-checks lease expiry, so a worker that renews after the
scan keeps ownership.

The HA probe inserted a synthetic `running` job with an expired 45 s lease and
killed the PostgreSQL leader. The first run exposed the startup-only gap and
left the job `running`; it is retained as failed evidence. After the periodic
sweep was added, the next run observed promotion at 26.938 s, recovered the
lease with `attempts = 2`, stored the response and left exactly one row, with
the job `succeeded` about 60.5 s after insertion. The probe injects the row
directly, so it proves lease recovery and fenced completion, not HTTP acceptance
across promotion or exactly-once provider delivery.

## Delivery guarantee

**At-least-once, not exactly-once.** If a worker is paused past its lease and
another worker recovers the job while the first is still inside a provider
call, the provider call can happen twice. Fencing protects database state and
prevents duplicate transitions; it cannot undo an upstream side effect. Closing
that gap requires provider-side idempotency keys, which are not available on
every adapter. Consumers should tolerate a duplicate completion after a crash.

Interactive (non-deferred) requests do not enter this queue. A Redis outage
therefore does not convert an interactive request into deferred work; it may
affect shared rate-limit/breaker/cache operations. Deferrable work remains
enqueueable while PostgreSQL is available and is claimed through the fallback
path.

## Idempotency

Enqueue is idempotent by explicit `idempotency_key` or a derived request
fingerprint, scoped to the tenant. Reusing a key with a different payload
returns `422 idempotency_key_reused`. The same key with the same payload
returns the existing job rather than creating a second one.

## Bounds and observability

- `SHG_QUEUE_MAX_DEPTH` bounds pending + running jobs globally.
- Each tenant also has a per-tenant depth bound. The depth check and insert are
  serialized with a PostgreSQL advisory lock; SQLite uses a process-local lock
  in development only.
- `shg_queue_depth` is the durable pending + running count.
- `shg_queue_redis_due` is the current Redis due-index size.
- `shg_queue_retries_total` increments when a failed job is rescheduled.
- The admin queue endpoint exposes state, attempts, next attempt, lease owner
  and last error without exposing payload secrets.

## Operations

- If Redis is down, deferrable traffic continues through PostgreSQL but claims
  are slower; watch `shg_queue_redis_due` and worker logs.
- If PostgreSQL is down, no new deferred job can be accepted and the API returns
  an error rather than a false `202`.
- Do not run destructive queue migrations while workers are active. Stop
  workers, upgrade PostgreSQL, then restart; the index is rebuilt.
- Back up PostgreSQL. Redis persistence is useful for latency but is not
  required for correctness.
