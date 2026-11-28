from __future__ import annotations

import pytest
from app.schemas import ChatCompletionRequest
from pydantic import ValidationError


def make(**overrides):
    payload = {
        "model": "smart-chat",
        "messages": [{"role": "user", "content": "hello"}],
        "temperature": 0.2,
    }
    payload.update(overrides)
    return payload


def test_minimal_request() -> None:
    request = ChatCompletionRequest(**make())
    assert request.model == "smart-chat"
    assert request.n == 1


def test_unknown_field_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ChatCompletionRequest(**make(unknown_field=True))


def test_stream_and_deferred_are_exclusive() -> None:
    with pytest.raises(ValidationError):
        ChatCompletionRequest(**make(stream=True, deferred=True))


def test_idempotency_not_allowed_for_streaming() -> None:
    with pytest.raises(ValidationError):
        ChatCompletionRequest(**make(stream=True, idempotency_key="abc"))


def test_empty_messages_rejected() -> None:
    with pytest.raises(ValidationError):
        ChatCompletionRequest(**make(messages=[]))


def test_deferred_tools_rejected() -> None:
    with pytest.raises(ValidationError):
        ChatCompletionRequest(
            **make(
                deferred=True,
                tools=[{"type": "function", "function": {"name": "lookup", "parameters": {}}}],
            )
        )


def test_stop_sequence_limits() -> None:
    assert ChatCompletionRequest(**make(stop="END")).stop == "END"
    with pytest.raises(ValidationError):
        ChatCompletionRequest(**make(stop=[f"s{i}" for i in range(5)]))
