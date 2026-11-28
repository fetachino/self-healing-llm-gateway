"""Streaming path with pre-first-token failover and post-stream accounting."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any

from app.config import get_settings
from app.db import get_session_factory
from app.errors import ErrorClass, GatewayError, ProviderUnavailable
from app.metrics import INFLIGHT, REQUESTS_TOTAL, RETRIES, TOKENS_TOTAL
from app.models import RequestRecord, RoutingEvent, utcnow
from app.providers.base import Deployment, Usage, estimate_tokens, prompt_text
from app.routing.backoff import backoff_delay
from app.routing.engine import ADAPTERS, AttemptRecord, GatewayOutcome, Router
from app.routing.registry import load_deployments, select_candidates
from app.schemas import ChatCompletionRequest
from app.security import AuthContext
from app.usage import estimate_cost

log = logging.getLogger(__name__)


class StreamingSession:
    """Yields ("delta", text), ("done", GatewayOutcome) or ("error", GatewayError) events."""

    def __init__(
        self,
        router: Router,
        auth: AuthContext,
        body: ChatCompletionRequest,
        *,
        request_id: str,
        source: str = "live",
        client_fingerprint: str | None = None,
    ) -> None:
        self.router = router
        self.auth = auth
        self.body = body
        self.request_id = request_id
        self.source = source
        self.client_fingerprint = client_fingerprint

    async def events(self) -> AsyncIterator[tuple[str, Any]]:
        started = time.perf_counter()
        INFLIGHT.inc()
        attempt_records: list[AttemptRecord] = []
        content_parts: list[str] = []
        usage = Usage()
        finish_reason = "stop"
        request_hash = hashlib.sha256(str(self.body.cache_key_payload()).encode()).hexdigest()
        attempts = 0
        candidate_index = 0
        failover_count = 0
        previous_provider: str | None = None
        last_error: GatewayError | None = None
        chosen: Deployment | None = None
        try:
            async with get_session_factory()() as session:
                deployments = await load_deployments(session)
                candidates = select_candidates(deployments, self.body.model)
                await self.router._check_budget(self.auth)
                max_attempts = max(1, get_settings().max_attempts_per_request)
                while attempts < max_attempts:
                    selected: Deployment | None = None
                    for offset in range(len(candidates)):
                        deployment = candidates[(candidate_index + offset) % len(candidates)]
                        permit = await self.router.breaker.permit(deployment.name)
                        if permit.allowed:
                            selected = deployment
                            candidate_index = (candidate_index + offset + 1) % len(candidates)
                            break
                        attempt_records.append(
                            AttemptRecord(
                                provider=deployment.name,
                                attempt=attempts + 1,
                                outcome="breaker_open",
                                detail=f"state={permit.state}",
                            )
                        )
                    if selected is None:
                        break
                    attempts += 1
                    if previous_provider is not None and selected.name != previous_provider:
                        failover_count += 1
                    effect = await self.router.chaos.draw(selected.name)
                    attempt_started = time.perf_counter()
                    first_chunk = None
                    stream = None
                    failure: GatewayError | None = None
                    try:
                        if effect is not None:
                            await self.router.chaos.apply(selected.name, effect)
                        adapter = ADAPTERS.get(selected.kind)
                        if adapter is None:
                            raise GatewayError(
                                f"Unsupported provider kind {selected.kind!r}",
                                code="misconfigured_provider",
                                status_code=503,
                                error_class=ErrorClass.BAD_REQUEST,
                            )
                        stream = adapter.stream(
                            selected, self.router.build_provider_request(selected, self.body)
                        )
                        first_chunk = await anext(stream)
                    except StopAsyncIteration:
                        first_chunk = None
                    except GatewayError as exc:
                        failure = exc
                    except Exception as exc:
                        failure = self.router._wrap_exception(selected, exc)

                    latency_ms = (time.perf_counter() - attempt_started) * 1000
                    if failure is not None:
                        last_error = failure
                        previous_provider = selected.name
                        await self.router.breaker.record_failure(
                            selected.name, error_class=str(failure.error_class), request_id=self.request_id
                        )
                        await self.router.store.record_health(
                            selected.name,
                            ok=False,
                            latency_ms=latency_ms,
                            error_class=str(failure.error_class),
                        )
                        attempt_records.append(
                            AttemptRecord(
                                provider=selected.name,
                                attempt=attempts,
                                outcome="error",
                                error_class=str(failure.error_class),
                                latency_ms=round(latency_ms, 2),
                                chaos=effect is not None,
                                detail=failure.message[:300],
                            )
                        )
                        if attempts >= max_attempts:
                            break
                        RETRIES.labels(provider=selected.name, reason=str(failure.error_class)).inc()
                        await asyncio.sleep(
                            backoff_delay(
                                attempts,
                                base_seconds=get_settings().retry_base_delay_seconds,
                                max_seconds=get_settings().retry_max_delay_seconds,
                            )
                        )
                        continue

                    chosen = selected
                    attempt_records.append(
                        AttemptRecord(
                            provider=selected.name,
                            attempt=attempts,
                            outcome="success",
                            latency_ms=round(latency_ms, 2),
                            chaos=effect is not None,
                        )
                    )
                    if first_chunk is not None:
                        if first_chunk.usage is not None:
                            usage = first_chunk.usage
                        if first_chunk.finish_reason:
                            finish_reason = first_chunk.finish_reason
                        if first_chunk.text:
                            content_parts.append(first_chunk.text)
                            yield ("delta", first_chunk.text)
                    try:
                        async for chunk in stream:  # type: ignore[union-attr]
                            if chunk.usage is not None:
                                usage = chunk.usage
                            if chunk.finish_reason:
                                finish_reason = chunk.finish_reason
                            if chunk.text:
                                content_parts.append(chunk.text)
                                yield ("delta", chunk.text)
                    except Exception as exc:
                        failure = self.router._wrap_exception(selected, exc)
                        await self.router.breaker.record_failure(
                            selected.name, error_class=str(failure.error_class), request_id=self.request_id
                        )
                        await self.router.store.record_health(
                            selected.name,
                            ok=False,
                            latency_ms=(time.perf_counter() - started) * 1000,
                            error_class=str(failure.error_class),
                        )
                        await self._persist(
                            session,
                            status="error",
                            provider=selected.name,
                            attempts=attempts,
                            failover_count=failover_count,
                            attempt_records=attempt_records,
                            latency_ms=(time.perf_counter() - started) * 1000,
                            error=failure,
                            request_hash=request_hash,
                            content="".join(content_parts),
                            usage=usage,
                        )
                        REQUESTS_TOTAL.labels(
                            tenant=self.auth.tenant_name,
                            provider=selected.name,
                            model=self.body.model,
                            status="error",
                            streamed="true",
                        ).inc()
                        yield ("error", failure)
                        return
                    finally:
                        if stream is not None:
                            with suppress(Exception):
                                await stream.aclose()
                    break

                if chosen is None:
                    failure = last_error or ProviderUnavailable(
                        "No healthy provider is currently eligible for this model",
                    )
                    await self._persist(
                        session,
                        status="error",
                        provider=None,
                        attempts=attempts,
                        failover_count=failover_count,
                        attempt_records=attempt_records,
                        latency_ms=(time.perf_counter() - started) * 1000,
                        error=failure,
                        request_hash=request_hash,
                        content="",
                        usage=usage,
                    )
                    REQUESTS_TOTAL.labels(
                        tenant=self.auth.tenant_name,
                        provider="none",
                        model=self.body.model,
                        status="error",
                        streamed="true",
                    ).inc()
                    yield ("error", failure)
                    return

                text = "".join(content_parts)
                if usage.total_tokens == 0:
                    prompt = prompt_text([m.model_dump(exclude_none=True) for m in self.body.messages])
                    input_tokens = estimate_tokens(prompt)
                    output_tokens = estimate_tokens(text)
                    usage = Usage(
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        total_tokens=input_tokens + output_tokens,
                        estimated=True,
                    )
                cost = estimate_cost(chosen, usage)
                outcome = GatewayOutcome(
                    request_id=self.request_id,
                    provider=chosen.name,
                    model=self.body.model,
                    served_model=chosen.model,
                    content=text,
                    finish_reason=finish_reason,
                    usage=usage,
                    cost=cost,
                    cache_hit=False,
                    attempts=attempts,
                    failovers=failover_count,
                    latency_ms=(time.perf_counter() - started) * 1000,
                    tool_calls=None,
                    routing_outcome=Router._routing_outcome(failover_count),
                )
                await self.router.breaker.record_success(chosen.name, request_id=self.request_id)
                await self.router.store.record_health(
                    chosen.name,
                    ok=True,
                    latency_ms=(time.perf_counter() - started) * 1000,
                    error_class=None,
                )
                await self._persist(
                    session,
                    status="success",
                    provider=chosen.name,
                    attempts=attempts,
                    failover_count=failover_count,
                    attempt_records=attempt_records,
                    latency_ms=(time.perf_counter() - started) * 1000,
                    error=None,
                    request_hash=request_hash,
                    content=text,
                    usage=usage,
                    served_model=chosen.model,
                )
                TOKENS_TOTAL.labels(provider=chosen.name, model=chosen.model, direction="input").inc(
                    usage.input_tokens
                )
                TOKENS_TOTAL.labels(provider=chosen.name, model=chosen.model, direction="output").inc(
                    usage.output_tokens
                )
                await self.router.store.add_spend(self.auth.tenant_id, cost.usd)
                REQUESTS_TOTAL.labels(
                    tenant=self.auth.tenant_name,
                    provider=chosen.name,
                    model=chosen.model,
                    status="success",
                    streamed="true",
                ).inc()
                yield ("done", outcome)
        except (asyncio.CancelledError, GeneratorExit):
            log.info("client disconnected during stream", extra={"request_id": self.request_id})
            async with get_session_factory()() as session:
                await self._persist(
                    session,
                    status="cancelled",
                    provider=chosen.name if chosen else None,
                    attempts=attempts,
                    failover_count=failover_count,
                    attempt_records=attempt_records,
                    latency_ms=(time.perf_counter() - started) * 1000,
                    error=None,
                    request_hash=request_hash,
                    content="".join(content_parts),
                    usage=usage,
                )
            raise
        finally:
            INFLIGHT.dec()

    async def _persist(
        self,
        session: Any,
        *,
        status: str,
        provider: str | None,
        attempts: int,
        failover_count: int,
        attempt_records: list[AttemptRecord],
        latency_ms: float,
        error: GatewayError | None,
        request_hash: str,
        content: str,
        usage: Usage,
        served_model: str | None = None,
    ) -> None:
        record = RequestRecord(
            id=self.request_id,
            tenant_id=self.auth.tenant_id,
            api_key_id=self.auth.api_key_id,
            provider=provider,
            public_model=self.body.model,
            model=served_model or provider,
            started_at=utcnow(),
            completed_at=utcnow(),
            latency_ms=round(latency_ms, 2),
            status=status,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            total_tokens=usage.total_tokens,
            usage_estimated=usage.estimated,
            routing_outcome="stream_cancelled"
            if status == "cancelled"
            else Router._routing_outcome(failover_count),
            retry_count=max(0, attempts - 1),
            failover_count=failover_count,
            error_class=str(error.error_class) if error else None,
            error_message=error.message[:1000] if error else None,
            streamed=True,
            source=self.source,
            request_hash=request_hash,
            client_fingerprint=self.client_fingerprint,
            request_preview=Router._preview_request(self.body),
            response_preview=content[:500],
        )
        session.add(record)
        for index, attempt in enumerate(attempt_records, start=1):
            session.add(
                RoutingEvent(
                    request_id=self.request_id,
                    seq=index,
                    attempt=attempt.attempt,
                    provider=attempt.provider,
                    outcome=attempt.outcome,
                    error_class=attempt.error_class,
                    latency_ms=attempt.latency_ms,
                    chaos=attempt.chaos,
                    detail=attempt.detail,
                )
            )
        try:
            await session.commit()
        except Exception:
            await session.rollback()
            log.exception("failed to persist streaming record", extra={"request_id": self.request_id})
