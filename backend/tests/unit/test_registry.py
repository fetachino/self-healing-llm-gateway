from __future__ import annotations

import random

import pytest
from app.errors import NoCompatibleProvider
from app.providers.base import Deployment
from app.routing.registry import _order, select_candidates


def _deployment(
    name: str,
    *,
    priority: int = 10,
    weight: float = 1.0,
    supports_tools: bool = True,
    supports_streaming: bool = True,
) -> Deployment:
    return Deployment(
        id=name,
        name=name,
        kind="mock",
        public_model="test-chat",
        model=f"{name}-v1",
        litellm_model=None,
        api_base=None,
        api_key_env=None,
        priority=priority,
        weight=weight,
        timeout_seconds=None,
        input_price_per_mtok=0.0,
        output_price_per_mtok=0.0,
        context_window=8192,
        supports_streaming=supports_streaming,
        supports_tools=supports_tools,
    )


def test_zero_weight_provider_is_never_picked_when_weighted_peer_is_positive() -> None:
    zero = _deployment("zero", weight=0.0)
    positive = _deployment("positive", weight=1.0)
    rng = random.Random(7)
    for _ in range(100):
        ordered = _order([zero, positive], rng=rng)
        assert [item.name for item in ordered] == ["positive", "zero"]


def test_all_zero_weights_fall_back_to_uniform_selection() -> None:
    first = _deployment("first", weight=0.0)
    second = _deployment("second", weight=0.0)
    rng = random.Random(42)
    seen = set()
    for _ in range(100):
        seen.add(_order([first, second], rng=rng)[0].name)
    assert seen == {"first", "second"}


def test_priority_bands_are_preserved() -> None:
    high = _deployment("high", priority=5)
    low = _deployment("low", priority=20)
    assert [item.name for item in _order([low, high], rng=random.Random(1))] == ["high", "low"]


def test_capability_filter_excludes_incompatible_providers() -> None:
    no_tools = _deployment("no-tools", supports_tools=False, supports_streaming=True)
    tools = _deployment("tools", supports_tools=True, supports_streaming=True)
    no_stream = _deployment("no-stream", supports_tools=True, supports_streaming=False)
    candidates = select_candidates(
        [no_tools, tools, no_stream], "test-chat", require_tools=True, require_streaming=True
    )
    assert [item.name for item in candidates] == ["tools"]


def test_capability_filter_reports_when_no_provider_matches() -> None:
    with pytest.raises(NoCompatibleProvider) as exc_info:
        select_candidates([_deployment("plain", supports_tools=False)], "test-chat", require_tools=True)
    assert exc_info.value.code == "provider_capability_mismatch"
    assert exc_info.value.status_code == 400
