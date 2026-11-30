"""Durable budget reservations backed by the request ledger.

A request cannot know its final provider cost before it runs.  The admission path
therefore reserves a conservative upper bound in PostgreSQL, and the final cost is
recorded in the same transaction as the request record.  Redis is deliberately not
part of this path: flushing Redis cannot erase committed spend or active holds.
"""

from __future__ import annotations

import asyncio
import json
import logging
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import BudgetExceeded
from app.models import BudgetHold, FeatureBudget, RequestRecord, utcnow
from app.providers.base import Deployment
from app.schemas import ChatCompletionRequest
from app.security import AuthContext
from app.timing import mark, phase

log = logging.getLogger(__name__)

# One lock per running loop. A module-level lock binds to the first loop that
# waits on it, which breaks test clients and embedded runners that create a new
# loop per component while the module stays imported.
_SQLITE_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _sqlite_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _SQLITE_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _SQLITE_LOCKS[loop] = lock
    return lock


@dataclass(slots=True)
class BudgetReservation:
    ids: list[str] = field(default_factory=list)
    amount_usd: float = 0.0
    released: bool = False
    _heartbeat: asyncio.Task[None] | None = field(default=None, repr=False)

    def start_heartbeat(self) -> None:
        """Keep active holds alive without keeping a crashed process alive forever.

        The initial hold is deliberately short enough that a crashed worker cannot
        block a tenant for long.  A request that is still running renews its holds;
        renewal only updates rows that have not already expired, so a hold is never
        resurrected after admission has treated it as free capacity.
        """
        if self._heartbeat is not None or self.released or not self.ids:
            return
        seconds = max(30, get_settings().budget_hold_seconds)
        self._heartbeat = asyncio.create_task(_heartbeat_loop(self, seconds))

    async def stop_heartbeat(self) -> None:
        task = self._heartbeat
        self._heartbeat = None
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def _window_start(period: str, now: datetime) -> datetime:
    if period == "day":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def estimate_reservation_usd(
    body: ChatCompletionRequest,
    candidates: list[Deployment],
    attempt_bound: int = 1,
) -> float:
    """Conservative upper bound for one request across every possible call.

    Input is bounded by the serialized request bytes (a tokenizer cannot emit more
    tokens than UTF-8 bytes for normal text), and output by max_tokens or by the
    largest eligible context window. Unknown/zero-priced deployments reserve zero.
    attempt_bound covers retries and both hedge legs so admission happens before
    the first upstream call and no later retry can exceed the reserve.
    """
    if not candidates:
        return 0.0
    encoded = json.dumps(body.model_dump(mode="json", exclude_none=True), sort_keys=True).encode()
    input_bound = len(encoded) + 256
    output_bound = body.max_tokens or max(max(1, item.context_window) for item in candidates)
    per_call = max(
        (
            input_bound / 1_000_000 * item.input_price_per_mtok
            + output_bound / 1_000_000 * item.output_price_per_mtok
        )
        for item in candidates
    )
    return max(0.0, round(per_call * max(1, attempt_bound), 10))


@asynccontextmanager
async def _tenant_lock(session: AsyncSession, tenant_id: str) -> AsyncIterator[None]:
    dialect = session.bind.dialect.name if session.bind is not None else ""
    if dialect == "postgresql":
        # Transaction-scoped, so the hold and the depth/admission decision are serialized.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"shg:budget:{tenant_id}"},
        )
        yield
        return
    # SQLite has no advisory locks.  This protects concurrent coroutines in one
    # process; multi-process deployments must use PostgreSQL.
    async with _sqlite_lock():
        yield


async def reserve_budget(
    session: AsyncSession,
    auth: AuthContext,
    body: ChatCompletionRequest,
    candidates: list[Deployment],
    attempt_bound: int = 1,
) -> BudgetReservation:
    """Atomically reserve before any upstream call, including retries and hedges.

    Tenant limits and an optional per-feature limit are checked under one
    transaction lock. A single request creates holds for every applicable scope,
    so a feature cannot bypass the tenant budget and a feature limit cannot be
    bypassed by concurrent requests.
    """
    estimate_started = mark()
    amount = estimate_reservation_usd(body, candidates, attempt_bound)
    phase("budget_estimate", estimate_started)
    # The request schema defaults an omitted feature to "default", and the
    # ledger stores that same value, so a budget on that row covers unattributed
    # traffic consistently at admission and spend time.
    feature = body.feature
    lookup_started = mark()
    feature_budget = (
        await session.execute(
            select(FeatureBudget).where(
                FeatureBudget.tenant_id == auth.tenant_id,
                FeatureBudget.feature == feature,
            )
        )
    ).scalar_one_or_none()
    phase("budget_lookup", lookup_started)
    tenant_limited = auth.daily_budget_usd is not None or auth.monthly_budget_usd is not None
    feature_limited = feature_budget is not None and (
        feature_budget.daily_budget_usd is not None or feature_budget.monthly_budget_usd is not None
    )
    if amount <= 0 or not (tenant_limited or feature_limited):
        # No configured limit means no hold was created. Release the read
        # transaction before the upstream call; otherwise an unbudgeted tenant
        # pins a pooled PostgreSQL connection for the whole request and a burst
        # exhausts the pool even though admission is unconstrained.
        release_started = mark()
        await session.rollback()
        phase("budget_release", release_started)
        return BudgetReservation(amount_usd=0.0)

    settings = get_settings()
    now = utcnow()
    hold_ids: list[str] = []
    spent_sql = func.coalesce(
        func.sum(RequestRecord.cost_usd + RequestRecord.retry_cost_usd + RequestRecord.hedge_cost_usd),
        0.0,
    )
    checks: list[tuple[str, str, float, str | None]] = []
    if tenant_limited:
        if auth.daily_budget_usd is not None:
            checks.append(("tenant", "day", auth.daily_budget_usd, None))
        if auth.monthly_budget_usd is not None:
            checks.append(("tenant", "month", auth.monthly_budget_usd, None))
    if feature_limited:
        assert feature_budget is not None
        if feature_budget.daily_budget_usd is not None:
            checks.append(("feature", "day", feature_budget.daily_budget_usd, feature))
        if feature_budget.monthly_budget_usd is not None:
            checks.append(("feature", "month", feature_budget.monthly_budget_usd, feature))

    async with _tenant_lock(session, auth.tenant_id):
        try:
            await session.execute(
                delete(BudgetHold).where(
                    BudgetHold.tenant_id == auth.tenant_id,
                    BudgetHold.expires_at < now,
                )
            )
            for scope, period, limit, feature_scope in checks:
                start = _window_start(period, now)
                spend_query = select(spent_sql).where(
                    RequestRecord.tenant_id == auth.tenant_id,
                    RequestRecord.started_at >= start,
                    RequestRecord.cache_hit.is_(False),
                )
                if feature_scope is not None:
                    spend_query = spend_query.where(RequestRecord.feature == feature_scope)
                spent = float((await session.execute(spend_query)).scalar_one() or 0.0)
                hold_query = select(func.coalesce(func.sum(BudgetHold.amount_usd), 0.0)).where(
                    BudgetHold.tenant_id == auth.tenant_id,
                    BudgetHold.scope == scope,
                    BudgetHold.period == period,
                    BudgetHold.window_start == start,
                    BudgetHold.expires_at > now,
                )
                if feature_scope is not None:
                    hold_query = hold_query.where(BudgetHold.feature == feature_scope)
                reserved = float((await session.execute(hold_query)).scalar_one() or 0.0)
                if spent + reserved + amount > limit + 1e-9:
                    await session.rollback()
                    label = f"feature {feature_scope!r}" if feature_scope else "this tenant"
                    scope_name = (
                        f"feature_{period}" if feature_scope else ("daily" if period == "day" else "monthly")
                    )
                    raise BudgetExceeded(
                        f"{period.capitalize()} spending limit reached for {label}",
                        scope=scope_name,
                        limit_usd=limit,
                        spent_usd=spent + reserved,
                        reserved_usd=reserved,
                        feature=feature_scope,
                    )
                hold = BudgetHold(
                    tenant_id=auth.tenant_id,
                    scope=scope,
                    feature=feature_scope,
                    period=period,
                    window_start=start,
                    amount_usd=amount,
                    expires_at=now + timedelta(seconds=max(30, settings.budget_hold_seconds)),
                )
                session.add(hold)
                await session.flush()
                hold_ids.append(hold.id)
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
    return BudgetReservation(ids=hold_ids, amount_usd=amount)


async def renew_budget(reservation: BudgetReservation | None) -> bool:
    """Extend a live reservation, refusing to resurrect an expired hold."""
    if reservation is None or reservation.released or not reservation.ids:
        return False
    from app.db import get_session_factory

    seconds = max(30, get_settings().budget_hold_seconds)
    now = utcnow()
    try:
        async with get_session_factory()() as session:
            result = await session.execute(
                update(BudgetHold)
                .where(
                    BudgetHold.id.in_(reservation.ids),
                    BudgetHold.expires_at > now,
                )
                .values(expires_at=now + timedelta(seconds=seconds))
            )
            await session.commit()
    except Exception:
        log.warning("failed to renew active budget hold", exc_info=True)
        return False
    renewed = result.rowcount
    if renewed != len(reservation.ids):
        log.warning(
            "budget hold renewal missed rows",
            extra={"extra_fields": {"expected": len(reservation.ids), "renewed": renewed}},
        )
        return False
    return True


async def _heartbeat_loop(reservation: BudgetReservation, seconds: int) -> None:
    interval = max(0.25, seconds / 3)
    while not reservation.released:
        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise
        if reservation.released:
            return
        if not await renew_budget(reservation):
            return


async def release_budget(session: AsyncSession, reservation: BudgetReservation | None) -> None:
    """Remove holds inside the caller transaction (request record commits atomically)."""
    if reservation is None:
        return
    await reservation.stop_heartbeat()
    if reservation.released or not reservation.ids:
        return
    await session.execute(delete(BudgetHold).where(BudgetHold.id.in_(reservation.ids)))


async def release_budget_durably(reservation: BudgetReservation | None) -> None:
    """Best-effort cleanup for an abandoned streaming request or unexpected error."""
    if reservation is None or reservation.released or not reservation.ids:
        return
    from app.db import get_session_factory

    try:
        async with get_session_factory()() as session:
            await release_budget(session, reservation)
            await session.commit()
            reservation.ids.clear()
            reservation.released = True
    except Exception:
        # Holds also expire; cleanup failure must not break the client response.
        log.warning("failed to release abandoned budget hold", exc_info=True)
