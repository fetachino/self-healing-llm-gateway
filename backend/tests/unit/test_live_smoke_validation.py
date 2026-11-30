"""The opt-in live smoke validates the gateway envelope without credentials."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "live_provider_smoke.py"


@pytest.fixture(scope="module")
def smoke() -> ModuleType:
    spec = importlib.util.spec_from_file_location("live_provider_smoke", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _payload(gateway: dict | None = None) -> dict:
    return {
        "object": "chat.completion",
        "id": "chatcmpl-test",
        "model": "smart-chat",
        "choices": [{"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        "gateway": gateway
        or {
            "provider": "litellm-openai",
            "served_model": "gpt-4o-mini",
            "cost": {"usd": 0.00001, "source": "gateway_estimate"},
            "billable_cost_usd": 0.00001,
            "billable_tokens": 4,
        },
    }


def test_live_validation_reads_nested_cost(smoke: ModuleType) -> None:
    case = smoke.CASES["openai"]
    headers = {
        "x-gateway-provider": "litellm-openai",
        "x-request-id": "req-test",
        "x-gateway-cost-usd": "0.00001000",
        "x-gateway-cost-source": "gateway_estimate",
    }
    summary = smoke._validate(_payload(), headers, case, 0.05)
    assert summary == {
        "model": "smart-chat",
        "tokens": 4,
        "cost_usd": 0.00001,
        "cost_source": "gateway_estimate",
        "provider": "litellm-openai",
    }


def test_live_stream_validation_reads_final_chunk(smoke: ModuleType) -> None:
    case = smoke.CASES["openai"]
    base = _payload()
    summary = smoke._validate_stream(
        {
            "streamed": True,
            "content": "OK",
            "usage": base["usage"],
            "gateway": base["gateway"],
        },
        {"x-gateway-request-class": "live-smoke-openai"},
        case,
        0.05,
    )
    assert summary["tokens"] == 4
    assert summary["provider"] == "litellm-openai"


def test_live_preflight_bounds_one_request_before_network(smoke: ModuleType) -> None:
    estimate = smoke.preflight_budget(0.05, 16)
    assert 0 < estimate < 0.05
    with pytest.raises(smoke.SmokeFailure, match="worst-case estimate"):
        smoke.preflight_budget(0.001, 64)
    with pytest.raises(smoke.SmokeFailure, match="must not exceed"):
        smoke.preflight_budget(1.0, 16)
    with pytest.raises(smoke.SmokeFailure, match="must be positive"):
        smoke.preflight_budget(0.0, 16)


def test_live_validation_requires_a_cost_source(smoke: ModuleType) -> None:
    case = smoke.CASES["openai"]
    gateway = {
        "provider": "litellm-openai",
        "served_model": "gpt-4o-mini",
        "cost": {"usd": 0.0},
    }
    with pytest.raises(smoke.SmokeFailure, match="cost source"):
        smoke._validate(_payload(gateway), {"x-gateway-provider": "litellm-openai"}, case, 0.05)
