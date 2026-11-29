"""Provider configuration preflight shared by startup and the admin API."""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from app.models import Provider
from app.providers.base import Deployment
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

log = logging.getLogger(__name__)

SUPPORTED_ADAPTERS = frozenset({"mock", "litellm"})
SUPPORTED_FAMILIES = frozenset({"openai", "anthropic", "gemini", "azure", "deepseek", "groq", "ollama"})
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{1,119}$")


class ConfigurationError(ValueError):
    """A provider row that cannot be called safely."""


def validate_deployment(deployment: Deployment) -> dict[str, Any]:
    """Return a secret-free readiness report. Never raises for a single bad row."""
    errors: list[str] = []
    warnings: list[str] = []
    credential_present: bool | None = None
    family = deployment.provider_family
    if deployment.kind not in SUPPORTED_ADAPTERS:
        errors.append(f"unsupported adapter kind {deployment.kind!r}")
    if deployment.kind == "litellm":
        if not deployment.litellm_model:
            errors.append("litellm deployments require litellm_model")
        if family not in SUPPORTED_FAMILIES:
            warnings.append(f"unrecognized LiteLLM provider family {family!r}")
        env_name = deployment.api_key_env
        if not env_name:
            errors.append("litellm deployments require api_key_env")
        elif not _ENV_NAME.fullmatch(env_name):
            errors.append("api_key_env must be an uppercase environment variable name")
        else:
            credential_present = bool(os.getenv(env_name, "").strip())
            if not credential_present:
                errors.append(f"credential environment variable {env_name} is not set")
    elif deployment.kind == "mock":
        credential_present = True
    if deployment.priority < 0:
        errors.append("priority must be non-negative")
    if deployment.weight <= 0:
        errors.append("weight must be positive")
    if deployment.timeout_seconds is not None and deployment.timeout_seconds <= 0:
        errors.append("timeout_seconds must be positive when set")
    configured = deployment.kind in SUPPORTED_ADAPTERS and not errors
    if not deployment.supports_streaming:
        warnings.append("streaming requests will not select this deployment")
    return {
        "provider": deployment.name,
        "family": family,
        "adapter": deployment.kind,
        "enabled": True,
        "configured": configured,
        "credential_present": credential_present,
        "errors": errors,
        "warnings": warnings,
    }


async def provider_configuration(session: AsyncSession) -> list[dict[str, Any]]:
    """Validate every provider row, including disabled rows."""
    rows = (
        (await session.execute(select(Provider).order_by(Provider.priority, Provider.name))).scalars().all()
    )
    reports: list[dict[str, Any]] = []
    for row in rows:
        report = validate_deployment(Deployment.from_row(row))
        report["enabled"] = bool(row.enabled)
        # Missing credentials on a deliberately disabled deployment is a warning,
        # not a startup failure. An enabled broken row is an error.
        if not row.enabled:
            # Disabled placeholders must not fail startup, but they are still
            # honestly reported as not ready until their credentials exist.
            report["warnings"] = list(report["warnings"]) + list(report["errors"])
            report["errors"] = []
        reports.append(report)
    return reports


async def log_provider_configuration(session: AsyncSession) -> list[dict[str, Any]]:
    reports = await provider_configuration(session)
    for report in reports:
        if report["enabled"] and report["errors"]:
            log.error(
                "provider configuration is not ready",
                extra={
                    "provider": report["provider"],
                    "extra_fields": {
                        "family": report["family"],
                        "errors": report["errors"],
                    },
                },
            )
        elif report["enabled"]:
            log.info(
                "provider configuration ready",
                extra={
                    "provider": report["provider"],
                    "extra_fields": {"family": report["family"], "adapter": report["adapter"]},
                },
            )
    return reports
