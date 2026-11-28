"""Chaos control plane. Requires a dedicated key and is disabled unless explicitly enabled."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.chaos import CHAOS_MODES, ChaosManager
from app.config import get_settings
from app.db import get_session
from app.errors import InvalidRequestError, NotFoundError
from app.models import Provider
from app.redis_state import get_store
from app.security import require_chaos_key

router = APIRouter(
    prefix="/internal/chaos",
    tags=["chaos"],
    dependencies=[Depends(require_chaos_key)],
)


class FaultRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=80)
    mode: Literal["timeout", "rate_limit", "server_error", "unavailable", "slow", "connection_error"]
    rate: float = Field(default=1.0, ge=0.0, le=1.0)
    latency_ms: int = Field(default=0, ge=0, le=60_000)
    duration_seconds: int = Field(default=120, ge=1, le=3600)
    remaining: int | None = Field(default=None, ge=1)
    note: str = Field(default="", max_length=280)


@router.get("")
async def list_faults() -> dict[str, object]:
    return {
        "enabled": get_settings().chaos_enabled,
        "modes": sorted(CHAOS_MODES),
        "active": await ChaosManager(get_store()).active(),
    }


@router.post("")
async def inject_fault(
    body: FaultRequest,
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    provider = (
        await session.execute(select(Provider).where(Provider.name == body.provider))
    ).scalar_one_or_none()
    if provider is None:
        raise NotFoundError(f"Provider {body.provider!r} does not exist")
    if not provider.enabled:
        raise InvalidRequestError("The provider is disabled; enable it before injecting faults")
    spec = await ChaosManager(get_store()).inject(
        body.provider,
        mode=body.mode,
        rate=body.rate,
        latency_ms=body.latency_ms,
        duration_seconds=body.duration_seconds,
        remaining=body.remaining,
        note=body.note,
    )
    return {"injected": True, "spec": spec}


@router.delete("/{provider}")
async def clear_fault(provider: str) -> dict[str, object]:
    await ChaosManager(get_store()).clear(provider)
    return {"cleared": True, "provider": provider}
