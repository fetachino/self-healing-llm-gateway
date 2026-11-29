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
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import BudgetExceeded
from app.models import BudgetHold, RequestRecord, utcnow
from app.providers.base import Deployment
from app.schemas import ChatCompletionRequest
from app.security import AuthContext

log = logging.getLogger(__name__)

_SQLITE_LOCK = asyncio.Lock()


@dataclass(slots=True)
class BudgetReservation:
    ids: list[str] = field(default_factory=list)
    amount_usd: float = 0.0
    released: bool = False


def _window_start(period: str, now: datetime) -> datetime:
    if period == "day":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def estimate_reservation_usd(body: ChatCompletionRequest, candidates: list[Deployment]) -> float:
    """Conservative upper bound for one request across all eligible deployments.

    Input is bounded by the serialized request bytes (a tokenizer cannot emit more
    tokens than UTF-8 bytes for normal text), and output by max_tokens or by the
    largest eligible context window.  Unknown/zero-priced deployments reserve zero.
    """
    if not candidates:
        return 0.0
    encoded = json.dumps(body.model_dump(mode="json", exclude_none=True), sort_keys=True).encode()
    input_bound = len(encoded) + 256
    output_bound = body.max_tokens or max(max(1, item.context_window) for item in candidates)
    bound = max(
        (
            input_bound / 1_000_000 * item.input_price_per_mtok
            + output_bound / 1_000_000 * item.output_price_per_mtok
        )
        for item in candidates
    )
    return max(0.0, round(bound, 10))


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
    async with _SQLITE_LOCK:
        yield


async def reserve_budget(
    session: AsyncSession,
    auth: AuthContext,
    body: ChatCompletionRequest,
    candidates: list[Deployment],
) -> BudgetReservation:
    """Atomically reserve a conservative cost against daily and monthly limits."""
    amount = estimate_reservation_usd(body, candidates)
    if amount <= 0 or (auth.daily_budget_usd is None and auth.monthly_budget_usd is None):
        return BudgetReservation(amount_usd=amount)

    settings = get_settings()
    now = utcnow()
    hold_ids: list[str] = []
    async with _tenant_lock(session, auth.tenant_id):
        try:
            await session.execute(
                delete(BudgetHold).where(
                    BudgetHold.tenant_id == auth.tenant_id,
                    BudgetHold.expires_at < now,
                )
            )
            for period, limit in (("day", auth.daily_budget_usd), ("month", auth.monthly_budget_usd)):
                if limit is None:
                    continue
                start = _window_start(period, now)
                spent = float(
                    (
                        await session.execute(
                            select(func.coalesce(func.sum(RequestRecord.cost_usd), 0.0)).where(
                                RequestRecord.tenant_id == auth.tenant_id,
                                RequestRecord.started_at >= start,
                                RequestRecord.cache_hit.is_(False),
                            )
                        )
                    ).scalar_one()
                    or 0.0
                )
                reserved = float(
                    (
                        await session.execute(
                            select(func.coalesce(func.sum(BudgetHold.amount_usd), 0.0)).where(
                                BudgetHold.tenant_id == auth.tenant_id,
                                BudgetHold.period == period,
                                BudgetHold.window_start == start,
                                BudgetHold.expires_at > now,
                            )
                        )
                    ).scalar_one()
                    or 0.0
                )
                if spent + reserved + amount > limit + 1e-9:
                    await session.rollback()
                    raise BudgetExceeded(
                        f"{period.capitalize()} spending limit reached for this tenant",
                        scope="daily" if period == "day" else "monthly",
                        limit_usd=limit,
                        spent_usd=spent + reserved,
                        reserved_usd=reserved,
                    )
                hold = BudgetHold(
                    tenant_id=auth.tenant_id,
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


async def release_budget(session: AsyncSession, reservation: BudgetReservation | None) -> None:
    """Remove holds inside the caller transaction (request record commits atomically)."""
    if reservation is None or reservation.released or not reservation.ids:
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
