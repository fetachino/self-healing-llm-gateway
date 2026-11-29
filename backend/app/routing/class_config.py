"""Production request-class configuration: defaults, file import and validation."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import Provider, RequestClass
from app.routing.classes import invalidate_class_cache, parse_preferences

log = logging.getLogger(__name__)

CLASS_NAME = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,39}$")
DEFAULT_HEDGE_DELAY_MS = 250

DEFAULT_REQUEST_CLASSES: list[dict[str, Any]] = [
    {
        "name": "default",
        "description": "Deployment priority and weight; no class override.",
        "preferences": [],
    },
    {
        "name": "standard",
        "description": "Balanced deployment policy using configured provider priority.",
        "preferences": [],
    },
    {
        "name": "interactive",
        "description": "Latency-first; hedging can be enabled explicitly for this class.",
        "max_attempts": 2,
        "preferences": [],
        "hedge_enabled": False,
        "hedge_delay_ms": 250,
    },
    {
        "name": "batch",
        "description": "Latency-tolerant work; prefer configured low-cost providers.",
        "preferences": [],
    },
    {
        "name": "high_reliability",
        "description": "Extra failover attempts for important work.",
        "max_attempts": 5,
        "preferences": [],
    },
    {
        "name": "cost_sensitive",
        "description": "Cheapest compatible deployment first when configured.",
        "max_attempts": 3,
        "preferences": [],
    },
]


class RequestClassConfigError(ValueError):
    """A request-class file or record failed validation."""


def _parse_hedging(raw: object) -> tuple[bool, int]:
    if raw is None:
        return False, DEFAULT_HEDGE_DELAY_MS
    if not isinstance(raw, dict):
        raise RequestClassConfigError("hedging must be an object")
    unknown = set(raw) - {"enabled", "delay_ms"}
    if unknown:
        raise RequestClassConfigError(f"hedging has unknown keys: {sorted(unknown)}")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise RequestClassConfigError("hedging.enabled must be a boolean")
    delay_ms = raw.get("delay_ms", DEFAULT_HEDGE_DELAY_MS)
    if not isinstance(delay_ms, int) or isinstance(delay_ms, bool) or not 10 <= delay_ms <= 10000:
        raise RequestClassConfigError("hedging.delay_ms must be an integer between 10 and 10000")
    return enabled, delay_ms


def parse_class_specs(raw: object) -> list[dict[str, Any]]:
    """Validate the documented on-disk class document and return normalized specs."""
    if not isinstance(raw, dict):
        raise RequestClassConfigError("request-class file must contain a JSON object")
    unknown = set(raw) - {"replace", "classes"}
    if unknown:
        raise RequestClassConfigError(f"request-class file has unknown keys: {sorted(unknown)}")
    if "classes" not in raw or not isinstance(raw["classes"], list):
        raise RequestClassConfigError("request-class file requires a classes array")
    if len(raw["classes"]) > 100:
        raise RequestClassConfigError("request-class file supports at most 100 classes")
    replace = raw.get("replace", False)
    if not isinstance(replace, bool):
        raise RequestClassConfigError("replace must be a boolean")
    specs: list[dict[str, Any]] = []
    names: set[str] = set()
    for index, item in enumerate(raw["classes"]):
        if not isinstance(item, dict):
            raise RequestClassConfigError(f"class {index} must be an object")
        allowed = {"name", "description", "enabled", "preferences", "max_attempts", "hedging"}
        extra = set(item) - allowed
        if extra:
            raise RequestClassConfigError(f"class {index} has unknown keys: {sorted(extra)}")
        name = str(item.get("name", "")).strip().lower()
        if not CLASS_NAME.fullmatch(name):
            raise RequestClassConfigError(
                f"class {index} name must be 1-40 lowercase letters, digits, dot, underscore, colon or hyphen"
            )
        if name in names:
            raise RequestClassConfigError(f"class {name!r} is listed more than once")
        names.add(name)
        description = item.get("description", "")
        if not isinstance(description, str) or len(description) > 240:
            raise RequestClassConfigError(
                f"class {name!r} description must be a string of at most 240 characters"
            )
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise RequestClassConfigError(f"class {name!r} enabled must be a boolean")
        max_attempts = item.get("max_attempts")
        if max_attempts is not None and (
            not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or not 1 <= max_attempts <= 10
        ):
            raise RequestClassConfigError(f"class {name!r} max_attempts must be between 1 and 10")
        try:
            preferences = parse_preferences(item.get("preferences", []))
        except ValueError as exc:
            raise RequestClassConfigError(f"class {name!r}: {exc}") from exc
        hedge_enabled, hedge_delay_ms = _parse_hedging(item.get("hedging"))
        specs.append(
            {
                "name": name,
                "description": description,
                "enabled": enabled,
                "preferences": [asdict(preference) for preference in preferences],
                "max_attempts": max_attempts,
                "hedge_enabled": hedge_enabled,
                "hedge_delay_ms": hedge_delay_ms,
            }
        )
    return specs


def load_class_file(path: str | Path) -> tuple[bool, list[dict[str, Any]]]:
    target = Path(path)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RequestClassConfigError(f"cannot read request-class file {target}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RequestClassConfigError(f"request-class file {target} is not valid JSON: {exc}") from exc
    specs = parse_class_specs(raw)
    return bool(raw.get("replace", False)), specs


async def _validate_providers(session: AsyncSession, specs: list[dict[str, Any]]) -> None:
    known = set((await session.execute(select(Provider.name))).scalars().all())
    for spec in specs:
        missing = [item["provider"] for item in spec["preferences"] if item["provider"] not in known]
        if missing:
            raise RequestClassConfigError(
                f"class {spec['name']!r} references unknown providers: {', '.join(missing)}"
            )


async def apply_request_classes(
    session: AsyncSession, specs: list[dict[str, Any]], *, replace: bool = False
) -> int:
    """Upsert validated class specs. ``replace`` removes classes absent from the file."""
    await _validate_providers(session, specs)
    names = {spec["name"] for spec in specs}
    changed = 0
    for spec in specs:
        row = await session.get(RequestClass, spec["name"])
        if row is None:
            row = RequestClass(name=spec["name"])
            session.add(row)
        row.description = spec["description"]
        row.enabled = spec["enabled"]
        row.preferences = spec["preferences"]
        row.max_attempts = spec["max_attempts"]
        row.hedge_enabled = spec["hedge_enabled"]
        row.hedge_delay_ms = spec["hedge_delay_ms"]
        changed += 1
    if replace:
        current = (await session.execute(select(RequestClass.name))).scalars().all()
        stale = [name for name in current if name not in names]
        if stale:
            await session.execute(delete(RequestClass).where(RequestClass.name.in_(stale)))
    await session.commit()
    invalidate_class_cache()
    log.info(
        "applied request-class configuration",
        extra={"extra_fields": {"classes": changed, "replace": replace}},
    )
    return changed


async def ensure_default_request_classes(session: AsyncSession) -> int:
    """Insert sensible defaults without overwriting operator-managed rows."""
    existing = set((await session.execute(select(RequestClass.name))).scalars().all())
    created = 0
    for spec in DEFAULT_REQUEST_CLASSES:
        if spec["name"] in existing:
            continue
        session.add(RequestClass(**spec))
        created += 1
    if created:
        await session.commit()
        invalidate_class_cache()
        log.info("seeded default request classes", extra={"extra_fields": {"created": created}})
    return created


async def bootstrap_request_classes(session: AsyncSession, settings: Settings) -> None:
    if settings.request_classes_file:
        replace, specs = load_class_file(settings.request_classes_file)
        await apply_request_classes(session, specs, replace=replace)
        return
    await ensure_default_request_classes(session)
