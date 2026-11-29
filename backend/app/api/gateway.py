"""Public OpenAI-compatible gateway endpoints."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.errors import ErrorClass, GatewayError, InvalidRequestError, NotFoundError, RateLimitExceeded
from app.metrics import BUDGET_REJECTED, RATE_LIMITED
from app.models import ProviderAttempt, QueueJob, RequestRecord
from app.queue_service import enqueue
from app.redis_state import get_store
from app.routing.engine import GatewayOutcome, Router, _combined_cost_source
from app.routing.registry import load_deployments
from app.routing.streaming import StreamingSession
from app.schemas import ChatCompletionRequest, DeferredAccepted, ModelCard, ModelList
from app.security import AuthContext, get_auth_context
from app.usage import CostBreakdown

router = APIRouter(prefix="/v1", tags=["gateway"])


_ROUTER: Router | None = None


def get_router() -> Router:
    global _ROUTER
    if _ROUTER is None:
        _ROUTER = Router()
    return _ROUTER


def reset_router() -> None:
    global _ROUTER
    _ROUTER = None


def completion_id(outcome: GatewayOutcome) -> str:
    return f"chatcmpl-{outcome.request_id}"


def build_response(outcome: GatewayOutcome, body: ChatCompletionRequest) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": outcome.content}
    if outcome.tool_calls:
        message["tool_calls"] = outcome.tool_calls
    return {
        "id": completion_id(outcome),
        "object": "chat.completion",
        "created": int(outcome.created_at.timestamp()),
        "model": outcome.model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": outcome.finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": outcome.usage.input_tokens,
            "completion_tokens": outcome.usage.output_tokens,
            "total_tokens": outcome.usage.total_tokens,
        },
        "gateway": {
            "request_id": outcome.request_id,
            "provider": outcome.provider,
            "served_model": outcome.served_model,
            "attempts": outcome.attempts,
            "failovers": outcome.failovers,
            "latency_ms": round(outcome.latency_ms, 2),
            "cache_hit": outcome.cache_hit,
            "deferred": False,
            "routing_outcome": outcome.routing_outcome,
            "cost": {
                **outcome.cost.to_dict(),
                "retry_usd": round(outcome.retry_cost_usd, 8),
                "hedge_usd": round(outcome.hedge.cost.usd if outcome.hedge else 0.0, 8),
            },
            "feature": outcome.feature,
            "request_class": outcome.request_class,
            "routing_reason": outcome.routing_reason,
            "hedge": (
                {
                    "provider": outcome.hedge.provider,
                    "outcome": outcome.hedge.outcome,
                    "latency_ms": round(outcome.hedge.latency_ms, 2),
                    "usage": {
                        "prompt_tokens": outcome.hedge.usage.input_tokens,
                        "completion_tokens": outcome.hedge.usage.output_tokens,
                        "total_tokens": outcome.hedge.usage.total_tokens,
                    },
                    "cost": outcome.hedge.cost.to_dict(),
                }
                if outcome.hedge is not None
                else None
            ),
            "billable_cost_usd": 0.0
            if outcome.cache_hit
            else round(
                outcome.cost.usd
                + outcome.retry_cost_usd
                + (outcome.hedge.cost.usd if outcome.hedge else 0.0),
                8,
            ),
            "billable_tokens": 0
            if outcome.cache_hit
            else outcome.usage.total_tokens
            + outcome.retry_tokens
            + (outcome.hedge.usage.total_tokens if outcome.hedge else 0),
        },
    }


def response_headers(outcome: GatewayOutcome, rate_limit: int, remaining: int) -> dict[str, str]:
    total_cost = (
        outcome.cost.usd + outcome.retry_cost_usd + (outcome.hedge.cost.usd if outcome.hedge else 0.0)
    )
    return {
        "X-Request-Id": outcome.request_id,
        "X-Gateway-Provider": outcome.provider,
        "X-Gateway-Model": outcome.served_model,
        "X-Gateway-Attempts": str(outcome.attempts),
        "X-Gateway-Failovers": str(outcome.failovers),
        "X-Gateway-Cache": "hit" if outcome.cache_hit else "miss",
        "X-Gateway-Cost-USD": f"{total_cost:.8f}",
        "X-Gateway-Cost-Source": (
            "gateway_estimate"
            if outcome.retry_cost_usd > 0
            else _combined_cost_source(outcome.cost, outcome.hedge.cost if outcome.hedge else None)
        ),
        "X-Gateway-Feature": outcome.feature,
        "X-Gateway-Request-Class": outcome.request_class,
        "X-Gateway-Routing-Reason": outcome.routing_reason or "",
        "X-RateLimit-Limit": str(rate_limit),
        "X-RateLimit-Remaining": str(max(0, remaining)),
    }


def request_fingerprint(body: ChatCompletionRequest) -> str:
    # The key identifies the request; it is not part of the request payload.
    payload = json.dumps(
        body.model_dump(mode="json", exclude={"idempotency_key", "feature", "request_class"}),
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def _detect_model(request: Request) -> str:
    settings = get_settings()
    with suppress(Exception):
        raw = await request.body()
        payload = json.loads(raw or b"{}")
        if isinstance(payload, dict) and isinstance(payload.get("model"), str):
            return payload["model"]
    return settings.default_public_model


async def _resolve_model_name(request: Request) -> str:
    return await _detect_model(request)


@router.post("/chat/completions")
async def chat_completions(
    request: Request,
    body: ChatCompletionRequest,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
    idempotency_header: str | None = Header(default=None, alias="Idempotency-Key"),
):
    settings = get_settings()
    request_id = getattr(request.state, "request_id", str(uuid4()))
    store = get_store()
    # The rate limit belongs to the tenant, not to one credential. Creating a
    # second API key must not multiply a tenant's allowance.
    decision = await store.check_rate_limit(f"tenant:{auth.tenant_id}", auth.rate_limit_rpm)
    if not decision.allowed:
        RATE_LIMITED.labels(tenant=auth.tenant_name).inc()
        raise RateLimitExceeded(
            "Rate limit exceeded for this tenant", retry_after=max(1, decision.retry_after_seconds)
        )
    if idempotency_header and body.idempotency_key and idempotency_header != body.idempotency_key:
        raise InvalidRequestError("Idempotency-Key header conflicts with the body idempotency_key")
    idempotency_key = idempotency_header or body.idempotency_key

    if body.deferred:
        if not settings.queue_enabled:
            raise InvalidRequestError("The deferred queue is disabled on this deployment")
        job = await enqueue(session, auth, body, idempotency_key=idempotency_key, settings=settings)
        accepted = DeferredAccepted(
            id=job.id,
            status=job.state,
            created_at=job.created_at.isoformat(),
            poll_url=f"/v1/deferred/{job.id}",
            attempts=job.attempts,
            max_attempts=job.max_attempts,
        )
        return JSONResponse(accepted.model_dump(), status_code=202, headers={"X-Request-Id": request_id})

    if body.stream:
        if idempotency_key:
            raise InvalidRequestError("Idempotency keys are not supported for streaming responses")
        session_obj = StreamingSession(
            get_router(),
            auth,
            body,
            request_id=request_id,
            source="live",
            client_fingerprint=request.headers.get("User-Agent", "")[:64] or None,
        )
        try:
            await session_obj.preflight()
        except Exception:
            await session_obj.release()
            raise
        return StreamingResponse(
            _sse_stream(session_obj, request, body),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "X-Request-Id": request_id,
                "X-Gateway-Feature": body.feature,
                "X-Gateway-Request-Class": body.request_class.lower(),
                "X-RateLimit-Limit": str(auth.rate_limit_rpm),
                "X-RateLimit-Remaining": str(max(0, decision.remaining)),
            },
        )

    fingerprint = request_fingerprint(body)
    reserved = False
    if idempotency_key:
        reservation = await store.reserve_idempotency(auth.tenant_id, idempotency_key, fingerprint)
        if not reservation.acquired:
            # A cached response may only be replayed for the exact payload that
            # created it. Check the reservation reason first: reusing a key for
            # different content is a client error even though a cached response
            # still exists.
            if reservation.reason == "key_reused_with_different_payload":
                raise GatewayError(
                    "This idempotency key was already used with a different payload",
                    code="idempotency_key_reused",
                    status_code=422,
                    error_class=ErrorClass.BAD_REQUEST,
                )
            replayed = await store.get_idempotent_response(auth.tenant_id, idempotency_key)
            if replayed is not None:
                return JSONResponse(
                    replayed,
                    headers={"Idempotency-Replayed": "true", "X-Request-Id": request_id},
                )
            raise GatewayError(
                "A request with this idempotency key is still in progress",
                code="idempotency_in_progress",
                status_code=409,
                retryable=True,
            )
        reserved = True

    try:
        outcome = await get_router().complete(
            session,
            auth,
            body,
            request_id=request_id,
            source="live",
            client_fingerprint=request.headers.get("User-Agent", "")[:64] or None,
            idempotency_key=idempotency_key,
        )
    except GatewayError as exc:
        if reserved and idempotency_key:
            await store.release_idempotency(auth.tenant_id, idempotency_key)
        if exc.code == "budget_exceeded":
            BUDGET_REJECTED.labels(
                tenant=auth.tenant_name, scope=str(exc.details.get("scope", "unknown"))
            ).inc()
        raise
    except Exception:
        if reserved and idempotency_key:
            await store.release_idempotency(auth.tenant_id, idempotency_key)
        raise
    envelope = build_response(outcome, body)
    if reserved and idempotency_key:
        await store.store_idempotent_response(auth.tenant_id, idempotency_key, envelope)
        await store.complete_idempotency(auth.tenant_id, idempotency_key, fingerprint)
    return JSONResponse(
        envelope,
        headers=response_headers(outcome, auth.rate_limit_rpm, decision.remaining),
    )


def _chunk(
    completion: str,
    created: int,
    model: str,
    delta: dict[str, Any],
    finish_reason: str | None = None,
    usage: dict[str, Any] | None = None,
    gateway: dict[str, Any] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "id": completion,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage is not None:
        payload["usage"] = usage
    if gateway is not None:
        payload["gateway"] = gateway
    return f"data: {json.dumps(payload, default=str)}\n\n"


async def _sse_stream(
    session_obj: StreamingSession,
    request: Request,
    body: ChatCompletionRequest,
) -> AsyncIterator[str]:
    try:
        async for chunk in _sse_stream_inner(session_obj, request, body):
            yield chunk
    finally:
        # A client can disconnect before the first delta is consumed. The hold
        # must not survive until its expiry in that case.
        await session_obj.release()


async def _sse_stream_inner(
    session_obj: StreamingSession,
    request: Request,
    body: ChatCompletionRequest,
) -> AsyncIterator[str]:
    created = int(time.time())
    completion = f"chatcmpl-{session_obj.request_id}"
    yield _chunk(completion, created, body.model, {"role": "assistant", "content": ""})
    try:
        async for kind, payload in session_obj.events():
            if await request.is_disconnected():
                break
            if kind == "delta":
                yield _chunk(completion, created, body.model, {"content": payload})
            elif kind == "tool_calls":
                yield _chunk(completion, created, body.model, {"tool_calls": payload})
            elif kind == "done":
                outcome = payload
                yield _chunk(
                    completion,
                    created,
                    body.model,
                    {},
                    finish_reason=outcome.finish_reason,
                    usage={
                        "prompt_tokens": outcome.usage.input_tokens,
                        "completion_tokens": outcome.usage.output_tokens,
                        "total_tokens": outcome.usage.total_tokens,
                    },
                    gateway={
                        "request_id": outcome.request_id,
                        "provider": outcome.provider,
                        "served_model": outcome.served_model,
                        "attempts": outcome.attempts,
                        "failovers": outcome.failovers,
                        "latency_ms": round(outcome.latency_ms, 2),
                        "cache_hit": False,
                        "deferred": False,
                        "routing_outcome": outcome.routing_outcome,
                        "feature": outcome.feature,
                        "request_class": outcome.request_class,
                        "routing_reason": outcome.routing_reason,
                        "cost": outcome.cost.to_dict(),
                    },
                )
                yield "data: [DONE]\n\n"
            elif kind == "error":
                error = payload
                envelope = error.to_envelope(session_obj.request_id)
                yield f"data: {json.dumps(envelope, default=str)}\n\n"
                yield "data: [DONE]\n\n"
    except Exception as exc:
        envelope = {
            "error": {
                "message": "The gateway could not complete the streamed response",
                "type": "stream_error",
                "code": "stream_error",
                "class": "unknown",
                "retryable": True,
                "request_id": session_obj.request_id,
                "details": {"exception": type(exc).__name__},
            }
        }
        yield f"data: {json.dumps(envelope)}\n\n"
        yield "data: [DONE]\n\n"


@router.get("/models", response_model=ModelList)
async def list_models(
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
) -> ModelList:
    deployments = await load_deployments(session)
    grouped: dict[str, list[Any]] = {}
    for deployment in deployments:
        grouped.setdefault(deployment.public_model, []).append(deployment)
    cards = [
        ModelCard(
            id=model,
            owned_by="self-healing-gateway",
            providers=sorted({item.name for item in items}),
            context_window=max(item.context_window for item in items),
        )
        for model, items in sorted(grouped.items())
    ]
    return ModelList(data=cards)


@router.get("/deferred/{job_id}")
async def deferred_status(
    job_id: str,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    job = await session.get(QueueJob, job_id)
    if job is None or job.tenant_id != auth.tenant_id:
        raise NotFoundError("Deferred request not found")
    base = {
        "id": job.id,
        "object": "gateway.deferred_request",
        "status": job.state,
        "created_at": job.created_at.isoformat(),
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "next_attempt_at": job.next_attempt_at.isoformat(),
        "error": job.last_error,
        "poll_url": f"/v1/deferred/{job.id}",
    }
    if job.state == "succeeded" and job.response:
        return JSONResponse(
            job.response, headers={"X-Deferred-Status": "succeeded", "X-Request-Id": job.request_id or job.id}
        )
    if job.state == "dead":
        return JSONResponse(base, status_code=200, headers={"X-Deferred-Status": "dead"})
    return JSONResponse(base, status_code=202, headers={"X-Deferred-Status": job.state})


@router.get("/requests/{request_id}")
async def request_status(
    request_id: str,
    auth: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    row = await session.get(RequestRecord, request_id)
    if row is None or row.tenant_id != auth.tenant_id:
        raise NotFoundError("Request not found")
    from app.models import RoutingEvent

    events = (
        (
            await session.execute(
                select(RoutingEvent).where(RoutingEvent.request_id == request_id).order_by(RoutingEvent.seq)
            )
        )
        .scalars()
        .all()
    )
    attempts = (
        (
            await session.execute(
                select(ProviderAttempt)
                .where(ProviderAttempt.request_id == request_id)
                .order_by(ProviderAttempt.attempt_number, ProviderAttempt.id)
            )
        )
        .scalars()
        .all()
    )
    return {
        "id": row.id,
        "status": row.status,
        "provider": row.provider,
        "model": row.public_model,
        "latency_ms": row.latency_ms,
        "total_tokens": row.total_tokens,
        "cost": {
            **CostBreakdown(
                float(row.cost_usd or 0.0),
                row.cost_source,  # type: ignore[arg-type]
                pricing_version=row.pricing_version,
                gateway_estimated_usd=(
                    float(row.cost_usd or 0.0) if row.cost_source == "gateway_estimate" else 0.0
                ),
            ).to_dict(),
            "retry_usd": round(float(row.retry_cost_usd or 0.0), 8),
            "hedge_usd": round(float(row.hedge_cost_usd or 0.0), 8),
            "budget_reserved_usd": round(float(row.budget_reserved_usd or 0.0), 8),
        },
        "billable_cost_usd": 0.0
        if row.cache_hit
        else round(
            float(row.cost_usd or 0.0) + float(row.retry_cost_usd or 0.0) + float(row.hedge_cost_usd or 0.0),
            8,
        ),
        "billable_tokens": 0
        if row.cache_hit
        else int(row.total_tokens or 0) + int(row.retry_total_tokens or 0) + int(row.hedge_total_tokens or 0),
        "attempt_ledger": [
            {
                "id": attempt.id,
                "attempt": attempt.attempt_number,
                "provider": attempt.provider,
                "model": attempt.model,
                "outcome": attempt.outcome,
                "is_hedge": attempt.is_hedge,
                "error_class": attempt.error_class,
                "latency_ms": attempt.latency_ms,
                "tokens": {
                    "input": attempt.input_tokens,
                    "output": attempt.output_tokens,
                    "cached_input": attempt.cached_input_tokens,
                    "total": attempt.total_tokens,
                    "estimated": attempt.usage_estimated,
                },
                "cost": {
                    "usd": attempt.cost_usd,
                    "source": attempt.cost_source,
                    "pricing_version": attempt.pricing_version,
                    "provider_reported_usd": attempt.provider_reported_cost_usd,
                    "gateway_estimated_usd": attempt.gateway_estimated_cost_usd,
                },
            }
            for attempt in attempts
        ],
        "retry": {
            "provider": row.retry_provider,
            "providers": sorted(
                {
                    attempt.provider
                    for attempt in attempts
                    if attempt.outcome == "error" and (row.status == "error" or not attempt.is_hedge)
                }
            ),
            "cost_usd": round(float(row.retry_cost_usd or 0.0), 8),
            "tokens": int(row.retry_total_tokens or 0),
        }
        if row.retry_cost_usd
        or row.retry_provider
        or any(
            attempt.outcome == "error" and (row.status == "error" or not attempt.is_hedge)
            for attempt in attempts
        )
        else None,
        "hedge": (
            {
                "provider": row.hedge_provider,
                "outcome": row.hedge_outcome,
                "latency_ms": row.hedge_latency_ms,
                "cost": CostBreakdown(
                    float(row.hedge_cost_usd or 0.0),
                    row.hedge_cost_source or "unavailable",  # type: ignore[arg-type]
                ).to_dict(),
                "tokens": int(row.hedge_total_tokens or 0),
            }
            if row.hedge_provider
            else None
        ),
        "routing_outcome": row.routing_outcome,
        "cache_hit": row.cache_hit,
        "streamed": row.streamed,
        "deferred": row.deferred,
        "error_class": row.error_class,
        "started_at": row.started_at.isoformat(),
        "attempts": [
            {
                "seq": event.seq,
                "provider": event.provider,
                "outcome": event.outcome,
                "error_class": event.error_class,
                "latency_ms": event.latency_ms,
                "chaos": event.chaos,
            }
            for event in events
        ],
    }
