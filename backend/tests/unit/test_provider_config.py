"""Three genuinely different LiteLLM provider families and readiness validation."""

from __future__ import annotations

import pytest
from app.providers.base import Deployment
from app.providers.config import validate_deployment

from tests.conftest import ADMIN_HEADERS


def _deployment(**overrides: object) -> Deployment:
    values: dict[str, object] = {
        "id": "id",
        "name": "litellm-test",
        "kind": "litellm",
        "public_model": "smart-chat",
        "model": "openai/gpt-4o-mini",
        "litellm_model": "openai/gpt-4o-mini",
        "api_base": None,
        "api_key_env": "OPENAI_API_KEY",
        "priority": 5,
        "weight": 1.0,
        "timeout_seconds": 20.0,
        "input_price_per_mtok": 0.15,
        "output_price_per_mtok": 0.60,
        "context_window": 128000,
        "supports_streaming": True,
        "supports_tools": True,
    }
    values.update(overrides)
    return Deployment(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("name", "family", "model", "env_name"),
    [
        ("litellm-openai", "openai", "openai/gpt-4o-mini", "OPENAI_API_KEY"),
        ("litellm-anthropic", "anthropic", "anthropic/claude-3-5-haiku-latest", "ANTHROPIC_API_KEY"),
        ("litellm-gemini", "gemini", "gemini/gemini-2.0-flash", "GEMINI_API_KEY"),
    ],
)
async def test_seeded_provider_families_are_distinct_and_have_independent_credentials(
    client, monkeypatch, name: str, family: str, model: str, env_name: str
) -> None:
    monkeypatch.delenv(env_name, raising=False)
    response = await client.get(f"/api/admin/providers/{name}/validate", headers=ADMIN_HEADERS)
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["family"] == family
    assert report["adapter"] == "litellm"
    assert report["credential_present"] is False
    assert report["configured"] is False
    assert report["enabled"] is False
    assert any(env_name in error for error in report["warnings"] + report["errors"])

    monkeypatch.setenv(env_name, "fake-key-for-validation-only")
    configured = (await client.get(f"/api/admin/providers/{name}/validate", headers=ADMIN_HEADERS)).json()
    assert configured["credential_present"] is True
    assert configured["configured"] is True
    assert configured["errors"] == []
    assert configured["family"] == family


async def test_admin_can_register_a_disabled_provider_without_demo_seed(client) -> None:
    payload = {
        "name": "litellm-test-registration",
        "kind": "litellm",
        "public_model": "test-chat",
        "model": "groq/llama-3.1-8b-instant",
        "litellm_model": "groq/llama-3.1-8b-instant",
        "api_key_env": "GROQ_API_KEY",
        "priority": 50,
        "enabled": False,
        "input_price_per_mtok": 0.05,
        "output_price_per_mtok": 0.08,
    }
    created = await client.post("/api/admin/providers", headers=ADMIN_HEADERS, json=payload)
    assert created.status_code == 201, created.text
    provider = created.json()["provider"]
    assert provider["name"] == payload["name"]
    assert provider["api_key_env"] == "GROQ_API_KEY"
    assert provider["enabled"] is False

    duplicate = await client.post("/api/admin/providers", headers=ADMIN_HEADERS, json=payload)
    assert duplicate.status_code == 400

    report = (
        await client.get("/api/admin/providers/litellm-test-registration/validate", headers=ADMIN_HEADERS)
    ).json()
    assert report["family"] == "groq"
    assert report["credential_present"] is False
    assert report["enabled"] is False


async def test_admin_can_toggle_a_seeded_provider_and_audit_it(client) -> None:
    response = await client.patch(
        "/api/admin/providers/litellm-openai",
        headers=ADMIN_HEADERS,
        json={"enabled": True, "priority": 4},
    )
    assert response.status_code == 200, response.text
    assert response.json()["provider"]["enabled"] is True
    assert response.json()["updated"] == ["enabled", "priority"]
    report = (await client.get("/api/admin/providers/litellm-openai/validate", headers=ADMIN_HEADERS)).json()
    assert report["enabled"] is True
    await client.patch(
        "/api/admin/providers/litellm-openai",
        headers=ADMIN_HEADERS,
        json={"enabled": False, "priority": 5},
    )

    rejected = await client.patch(
        "/api/admin/providers/litellm-openai",
        headers=ADMIN_HEADERS,
        json={"api_key_env": "EVIL_SECRET"},
    )
    assert rejected.status_code == 422


def test_missing_credentials_are_an_error_only_when_enabled(monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    report = validate_deployment(_deployment())
    assert report["configured"] is False
    assert report["credential_present"] is False
    assert any("OPENAI_API_KEY" in item for item in report["errors"])

    monkeypatch.setenv("OPENAI_API_KEY", "fake-key")
    ready = validate_deployment(_deployment())
    assert ready["configured"] is True
    assert ready["errors"] == []


def test_credential_values_are_never_returned(monkeypatch) -> None:
    secret = "sk-do-not-leak-this-value"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    report = validate_deployment(_deployment())
    serialized = repr(report)
    assert secret not in serialized
    assert report["credential_present"] is True


def test_invalid_provider_rows_are_rejected() -> None:
    assert validate_deployment(_deployment(kind="unknown"))["errors"]
    assert validate_deployment(_deployment(litellm_model=None))["errors"]
    assert validate_deployment(_deployment(api_key_env=None))["errors"]
    assert validate_deployment(_deployment(api_key_env="lowercase"))["errors"]
    assert validate_deployment(_deployment(weight=0))["errors"]
    assert validate_deployment(_deployment(priority=-1))["errors"]
    assert validate_deployment(_deployment(timeout_seconds=0))["errors"]
