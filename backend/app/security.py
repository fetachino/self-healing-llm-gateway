"""API key authentication, admin authorization, and key lifecycle helpers."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, timedelta

from fastapi import Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.errors import AuthenticationError, AuthorizationError
from app.models import ApiKey, Tenant, utcnow

KEY_PREFIX = "shg_live"
KEY_PREFIX_LENGTH = 8


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key() -> tuple[str, str, str]:
    """Return (plaintext, prefix, hash). The plaintext is shown exactly once."""
    # token_hex returns two characters per byte; the prefix parser expects
    # exactly KEY_PREFIX_LENGTH characters.
    prefix = secrets.token_hex(KEY_PREFIX_LENGTH // 2)
    secret = secrets.token_urlsafe(32)
    plaintext = f"{KEY_PREFIX}_{prefix}_{secret}"
    return plaintext, prefix, hash_api_key(plaintext)


def extract_key_prefix(raw_key: str) -> str | None:
    parts = raw_key.split("_", 3)
    if len(parts) != 4 or parts[0] != "shg" or parts[1] != "live" or len(parts[2]) != KEY_PREFIX_LENGTH:
        return None
    return parts[2]


@dataclass(frozen=True, slots=True)
class AuthContext:
    tenant_id: str
    tenant_name: str
    api_key_id: str
    rate_limit_rpm: int
    daily_budget_usd: float | None
    monthly_budget_usd: float | None
    cache_enabled: bool


def _raw_key_from_headers(authorization: str | None, x_api_key: str | None) -> str | None:
    if x_api_key:
        return x_api_key.strip()
    if authorization:
        scheme, _, credentials = authorization.partition(" ")
        if scheme.lower() == "bearer" and credentials.strip():
            return credentials.strip()
    return None


async def authenticate(session: AsyncSession, raw_key: str) -> AuthContext:
    prefix = extract_key_prefix(raw_key)
    if prefix is None:
        raise AuthenticationError()
    key_hash = hash_api_key(raw_key)
    stmt = (
        select(ApiKey, Tenant)
        .join(Tenant, Tenant.id == ApiKey.tenant_id)
        .where(ApiKey.key_prefix == prefix, ApiKey.revoked_at.is_(None), Tenant.is_active.is_(True))
    )
    row = (await session.execute(stmt)).first()
    if row is None:
        raise AuthenticationError()
    api_key, tenant = row
    if not secrets.compare_digest(api_key.key_hash, key_hash):
        raise AuthenticationError()
    now = utcnow()
    last_used = api_key.last_used_at
    if last_used is not None and last_used.tzinfo is None:
        last_used = last_used.replace(tzinfo=UTC)
    if last_used is None or (now - last_used) > timedelta(minutes=5):
        api_key.last_used_at = now
        await session.commit()
    return AuthContext(
        tenant_id=tenant.id,
        tenant_name=tenant.name,
        api_key_id=api_key.id,
        rate_limit_rpm=tenant.rate_limit_rpm,
        daily_budget_usd=tenant.daily_budget_usd,
        monthly_budget_usd=tenant.monthly_budget_usd,
        cache_enabled=tenant.cache_enabled,
    )


async def get_auth_context(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    session: AsyncSession = Depends(get_session),
) -> AuthContext:
    raw_key = _raw_key_from_headers(authorization, x_api_key)
    if not raw_key:
        raise AuthenticationError("An API key is required")
    context = await authenticate(session, raw_key)
    request.state.tenant_id = context.tenant_id
    request.state.api_key_id = context.api_key_id
    return context


async def require_admin(
    request: Request,
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
    authorization: str | None = Header(default=None),
) -> str:
    settings = get_settings()
    supplied = x_admin_key
    if supplied is None and authorization:
        scheme, _, credentials = authorization.partition(" ")
        if scheme.lower() == "bearer":
            supplied = credentials.strip()
    expected = settings.admin_api_key.get_secret_value()
    if not supplied or not secrets.compare_digest(supplied, expected):
        raise AuthorizationError("A valid admin key is required")
    request.state.tenant_id = "admin"
    return "admin"


async def require_chaos_key(
    x_chaos_key: str | None = Header(default=None, alias="X-Chaos-Key"),
) -> str:
    settings = get_settings()
    if not settings.chaos_enabled:
        raise AuthorizationError("Chaos endpoints are disabled on this deployment")
    expected = settings.chaos_api_key.get_secret_value() if settings.chaos_api_key else ""
    if not expected or not x_chaos_key or not secrets.compare_digest(x_chaos_key, expected):
        raise AuthorizationError("A valid chaos key is required")
    return "chaos"


def safe_key_label(raw_key: str) -> str:
    """A non-sensitive label for logs."""
    prefix = extract_key_prefix(raw_key)
    label = prefix or "unknown"
    return f"{KEY_PREFIX}_{label}_***"
