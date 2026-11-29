"""Request-class parsing, validation and class-aware ordering."""

from __future__ import annotations

import random

import pytest
from app.errors import GatewayError, InvalidRequestError
from app.providers.base import Deployment
from app.routing.classes import (
    DEFAULT_CLASS,
    ClassPreference,
    RoutingClassPolicy,
    order_for_class,
    parse_preferences,
    resolve_class,
    selection_reason,
)
from app.routing.registry import select_candidates


def _deployment(name: str, *, priority: int = 10, tools: bool = True) -> Deployment:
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
        weight=1.0,
        timeout_seconds=None,
        input_price_per_mtok=0.0,
        output_price_per_mtok=0.0,
        context_window=8192,
        supports_streaming=True,
        supports_tools=tools,
    )


def _policy(*prefs: ClassPreference, name: str = "interactive") -> RoutingClassPolicy:
    return RoutingClassPolicy(name=name, description="test", preferences=prefs, max_attempts=2)


def test_parse_preferences_accepts_priority_and_weight() -> None:
    parsed = parse_preferences(
        [
            {"provider": "fast", "priority": 5, "weight": 2},
            {"provider": "cheap"},
        ]
    )
    assert parsed == (
        ClassPreference("fast", 5, 2.0),
        ClassPreference("cheap", None, None),
    )


@pytest.mark.parametrize(
    "raw",
    [
        {"provider": "fast"},
        [{"provider": "fast"}, {"provider": "fast"}],
        [{"provider": "fast", "priority": -1}],
        [{"provider": "fast", "weight": 0}],
        [{"provider": "fast", "mystery": True}],
        [{"priority": 1}],
    ],
)
def test_parse_preferences_rejects_invalid_configuration(raw: object) -> None:
    with pytest.raises(ValueError):
        parse_preferences(raw)


def test_resolve_default_is_synthetic_when_not_configured() -> None:
    policy = resolve_class(None, {})
    assert policy.name == DEFAULT_CLASS
    assert policy.preferences == ()
    assert resolve_class("DEFAULT", {}).name == DEFAULT_CLASS


def test_resolve_unknown_class_is_a_400() -> None:
    with pytest.raises(InvalidRequestError) as caught:
        resolve_class("does-not-exist", {})
    assert caught.value.code == "unknown_request_class"
    assert caught.value.status_code == 400


def test_preferences_set_order_and_unlisted_providers_fail_over_after() -> None:
    primary = _deployment("primary", priority=1)
    cheap = _deployment("cheap", priority=50)
    fallback = _deployment("fallback", priority=5)
    policy = _policy(ClassPreference("cheap", priority=10), ClassPreference("primary", priority=20))
    ordered = order_for_class([primary, cheap, fallback], policy, rng=random.Random(1))
    assert [item.name for item in ordered] == ["cheap", "primary", "fallback"]
    assert ordered[0].priority == 10
    assert ordered[2].priority > 100


def test_unlisted_compatible_provider_is_used_when_preferred_is_incompatible() -> None:
    no_tools = _deployment("preferred-no-tools", tools=False)
    fallback = _deployment("fallback", tools=True)
    policy = _policy(ClassPreference("preferred-no-tools"))
    candidates = select_candidates([no_tools, fallback], "test-chat", require_tools=True, class_policy=policy)
    assert [item.name for item in candidates] == ["fallback"]


def test_missing_preferred_provider_is_a_server_configuration_error() -> None:
    policy = _policy(ClassPreference("deleted-provider"))
    with pytest.raises(GatewayError) as caught:
        order_for_class([_deployment("fallback")], policy)
    assert caught.value.code == "request_class_misconfigured"
    assert caught.value.status_code == 503


def test_selection_reason_distinguishes_preference_and_fallback() -> None:
    primary = _deployment("primary")
    fallback = _deployment("fallback")
    policy = _policy(ClassPreference("primary"))
    ordered = order_for_class([primary, fallback], policy, rng=random.Random(1))
    reason = selection_reason(ordered[0], ordered, policy)
    assert "class=interactive" in reason
    assert "preference=1/1" in reason
    fallback_reason = selection_reason(ordered[1], ordered, policy)
    assert "base-fallback" in fallback_reason
