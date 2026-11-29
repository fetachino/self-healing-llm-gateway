"""LiteLLM-backed provider adapter for real, OpenAI-compatible upstreams."""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from typing import Any

import litellm
from app.errors import ErrorClass, GatewayError, classify_exception
from app.providers.base import (
    CompletionResult,
    Deployment,
    ProviderRequest,
    StreamChunk,
    Usage,
    estimate_tokens,
    prompt_text,
)

log = logging.getLogger(__name__)

litellm.suppress_debug_info = True
litellm.drop_params = True
litellm.set_verbose = False  # type: ignore[attr-defined]


class LiteLLMProvider:
    """Calls a real provider through LiteLLM. Credentials are read from the environment."""

    kind = "litellm"

    def _credentials(self, deployment: Deployment) -> str | None:
        if not deployment.api_key_env:
            return None
        value = os.environ.get(deployment.api_key_env)
        if not value:
            raise GatewayError(
                f"Provider {deployment.name} is enabled but {deployment.api_key_env} is not set",
                code="provider_not_configured",
                status_code=503,
                error_class=ErrorClass.AUTH,
                retryable=False,
                details={"provider": deployment.name},
            )
        return value

    def _kwargs(self, deployment: Deployment, request: ProviderRequest, *, stream: bool) -> dict[str, Any]:
        model = deployment.litellm_model or deployment.model
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": request.messages,
            "timeout": request.timeout_seconds,
            "max_retries": 0,
            "api_key": self._credentials(deployment),
        }
        if deployment.api_base:
            kwargs["api_base"] = deployment.api_base
        for field in (
            "temperature",
            "top_p",
            "stop",
            "tools",
            "tool_choice",
            "response_format",
            "seed",
            "logit_bias",
            "user",
        ):
            value = getattr(request, field)
            if value is not None:
                kwargs[field] = value
        if request.max_tokens is not None:
            kwargs["max_tokens"] = request.max_tokens
        if stream:
            kwargs["stream"] = True
            if model.startswith(("openai/", "azure/", "deepseek/")):
                kwargs["stream_options"] = {"include_usage": True}
        return kwargs

    async def complete(self, deployment: Deployment, request: ProviderRequest) -> CompletionResult:
        kwargs = self._kwargs(deployment, request, stream=False)
        try:
            response = await litellm.acompletion(**kwargs)
        except Exception as exc:
            raise _wrap(deployment, exc) from exc
        return _to_result(deployment, request, response)

    async def stream(self, deployment: Deployment, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        kwargs = self._kwargs(deployment, request, stream=True)
        try:
            response = await litellm.acompletion(**kwargs)
        except Exception as exc:
            raise _wrap(deployment, exc) from exc
        emitted_text: list[str] = []
        final_usage: Usage | None = None
        try:
            async for chunk in response:  # type: ignore[union-attr]
                usage = getattr(chunk, "usage", None)
                if usage is not None:
                    final_usage = _usage_from(usage)
                    yield StreamChunk(usage=final_usage)
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                choice = choices[0]
                delta = getattr(choice, "delta", None)
                piece = getattr(delta, "content", None) if delta is not None else None
                if piece:
                    emitted_text.append(piece)
                    yield StreamChunk(text=piece)
                raw_tool_calls = getattr(delta, "tool_calls", None) if delta is not None else None
                if raw_tool_calls:
                    serialized = [
                        call.model_dump() if hasattr(call, "model_dump") else call for call in raw_tool_calls
                    ]
                    yield StreamChunk(tool_calls=serialized)
                finish = getattr(choice, "finish_reason", None)
                if finish:
                    usage = final_usage or Usage(
                        input_tokens=estimate_tokens(prompt_text(request.messages)),
                        output_tokens=estimate_tokens("".join(emitted_text)),
                        total_tokens=estimate_tokens(prompt_text(request.messages))
                        + estimate_tokens("".join(emitted_text)),
                        estimated=True,
                    )
                    yield StreamChunk(finish_reason=finish, usage=usage)
        except Exception as exc:
            raise _wrap(deployment, exc) from exc


def _wrap(deployment: Deployment, exc: BaseException) -> GatewayError:
    error_class, retryable, status = classify_exception(exc)
    log.warning(
        "upstream provider error",
        extra={
            "provider": deployment.name,
            "extra_fields": {"error_class": str(error_class), "error_type": type(exc).__name__},
        },
    )
    return GatewayError(
        f"Provider {deployment.name} failed: {type(exc).__name__}",
        code="provider_error",
        status_code=status,
        error_class=error_class,
        retryable=retryable,
        details={"provider": deployment.name, "error_class": str(error_class)},
    )


def _usage_from(usage: Any) -> Usage:
    prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion = int(getattr(usage, "completion_tokens", 0) or 0)
    total = int(getattr(usage, "total_tokens", 0) or (prompt + completion))
    reported_cost = getattr(usage, "cost", None)
    # LiteLLM normalizes OpenAI-style details; Anthropic also exposes a direct
    # cache-read counter. Prefer the normalized value and fall back safely.
    cached = 0
    details = getattr(usage, "prompt_tokens_details", None)
    if details is not None:
        if isinstance(details, dict):
            cached = int(details.get("cached_tokens", 0) or 0)
        else:
            cached = int(getattr(details, "cached_tokens", 0) or 0)
    if not cached:
        cached = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
    return Usage(
        input_tokens=prompt,
        output_tokens=completion,
        total_tokens=total,
        estimated=False,
        provider_cost_usd=float(reported_cost) if isinstance(reported_cost, int | float) else None,
        cached_input_tokens=max(0, cached),
    )


def _to_result(deployment: Deployment, request: ProviderRequest, response: Any) -> CompletionResult:
    choices = getattr(response, "choices", None) or []
    content = ""
    finish_reason = "stop"
    tool_calls = None
    if choices:
        choice = choices[0]
        message = getattr(choice, "message", None)
        if message is not None:
            raw_content = getattr(message, "content", None)
            content = raw_content if isinstance(raw_content, str) else (raw_content or "")
            raw_tool_calls = getattr(message, "tool_calls", None)
            if raw_tool_calls:
                tool_calls = []
                for call in raw_tool_calls:
                    if hasattr(call, "model_dump"):
                        tool_calls.append(call.model_dump())
                    elif isinstance(call, dict):
                        tool_calls.append(call)
        finish_reason = getattr(choice, "finish_reason", None) or "stop"
    usage_obj = getattr(response, "usage", None)
    usage = _usage_from(usage_obj) if usage_obj is not None else Usage()
    if usage.total_tokens == 0:
        usage = Usage(
            input_tokens=estimate_tokens(prompt_text(request.messages)),
            output_tokens=estimate_tokens(content),
            total_tokens=estimate_tokens(prompt_text(request.messages)) + estimate_tokens(content),
            estimated=True,
        )
    hidden = getattr(response, "_hidden_params", None) or {}
    cost = hidden.get("response_cost") if isinstance(hidden, dict) else None
    usage_provider_cost: float | None
    if isinstance(cost, int | float) and usage.provider_cost_usd is None:
        usage_provider_cost = float(cost)
    else:
        usage_provider_cost = usage.provider_cost_usd
    return CompletionResult(
        content=content,
        model=getattr(response, "model", deployment.model) or deployment.model,
        finish_reason=finish_reason,
        usage=Usage(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            total_tokens=usage.total_tokens,
            estimated=usage.estimated,
            provider_cost_usd=usage_provider_cost,
            cached_input_tokens=usage.cached_input_tokens,
        ),
        tool_calls=tool_calls,
        raw={"id": getattr(response, "id", None), "mock": False},
    )
