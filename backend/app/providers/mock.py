"""Deterministic mock provider used for development, tests and fault simulation.

It performs no network I/O and returns stable output for identical input, which makes
cache and routing assertions reproducible.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator

from app.providers.base import (
    CompletionResult,
    Deployment,
    ProviderRequest,
    StreamChunk,
    Usage,
    estimate_tokens,
    prompt_text,
)


class MockProvider:
    kind = "mock"

    def _render(self, deployment: Deployment, request: ProviderRequest) -> tuple[str, Usage]:
        prompt = prompt_text(request.messages)
        digest = hashlib.sha256(f"{deployment.name}:{prompt}:{request.temperature}".encode()).hexdigest()[:12]
        last_user = next(
            (
                m.get("content")
                for m in reversed(request.messages)
                if m.get("role") == "user" and isinstance(m.get("content"), str)
            ),
            "",
        )
        summary = (last_user or "empty prompt").strip().replace("\n", " ")[:160]
        text = (
            f"[{deployment.name}] Deterministic mock response {digest}. "
            f"You said: {summary}. "
            "This reply is generated locally by the gateway test provider and is not a model output."
        )
        if request.max_tokens is not None and request.max_tokens > 0:
            words = text.split()
            text = " ".join(words[: max(1, request.max_tokens)])
        input_tokens = estimate_tokens(prompt) + 4
        output_tokens = estimate_tokens(text)
        return text, Usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            estimated=True,
        )

    async def complete(self, deployment: Deployment, request: ProviderRequest) -> CompletionResult:
        text, usage = self._render(deployment, request)
        delay_ms = deployment.base_latency_ms
        if delay_ms > 0:
            await asyncio.sleep(delay_ms / 1000)
        tool_calls = None
        finish_reason = "stop"
        if request.tools and deployment.supports_tools:
            first = request.tools[0]
            function = first.get("function", {}) if isinstance(first, dict) else {}
            tool_calls = [
                {
                    "id": f"call_{hashlib.sha256(text.encode()).hexdigest()[:16]}",
                    "type": "function",
                    "function": {"name": function.get("name", "mock_tool"), "arguments": "{}"},
                }
            ]
            finish_reason = "tool_calls"
        return CompletionResult(
            content=text,
            model=deployment.model,
            finish_reason=finish_reason,
            usage=usage,
            tool_calls=tool_calls,
            raw={"mock": True, "provider": deployment.name},
        )

    async def stream(self, deployment: Deployment, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        text, usage = self._render(deployment, request)
        if deployment.base_latency_ms > 0:
            await asyncio.sleep(deployment.base_latency_ms / 1000)
        words = text.split(" ")
        for index, word in enumerate(words):
            piece = word if index == 0 else " " + word
            yield StreamChunk(text=piece)
            await asyncio.sleep(0.002)
        if request.tools and deployment.supports_tools:
            first = request.tools[0]
            function = first.get("function", {}) if isinstance(first, dict) else {}
            yield StreamChunk(
                tool_calls=[
                    {
                        "id": f"call_{hashlib.sha256(text.encode()).hexdigest()[:16]}",
                        "type": "function",
                        "function": {"name": function.get("name", "mock_tool"), "arguments": "{}"},
                    }
                ]
            )
            yield StreamChunk(finish_reason="tool_calls", usage=usage)
            return
        yield StreamChunk(finish_reason="stop", usage=usage)


MOCK_PROVIDER = MockProvider()
