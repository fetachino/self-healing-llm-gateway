"""Streaming path with pre-first-token failover and post-stream accounting."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import datetime
from typing import Any

from app.budget import BudgetReservation, release_budget, release_budget_durably
from app.config import get_settings
from app.db import get_session_factory
from app.errors import TERMINAL_CLASSES, ErrorClass, GatewayError, ProviderUnavailable
from app.logging_setup import redact
from app.metrics import (
    ESTIMATED_COST,
    FAILOVERS,
    INFLIGHT,
    PROVIDER_ERRORS,
    PROVIDER_LATENCY,
    REQUEST_DURATION,
    REQUESTS_TOTAL,
    RETRIES,
    TOKENS_TOTAL,
    UPSTREAM_ATTEMPTS,
)
from app.models import RequestRecord, RoutingEvent, utcnow
from app.providers.base import Deployment, Usage, estimate_tokens, prompt_text
from app.routing.backoff import backoff_delay
from app.routing.breaker import policy_for
from app.routing.classes import (
    RoutingClassPolicy,
    load_request_classes,
    resolve_class,
    selection_reason,
)
from app.routing.engine import ADAPTERS, AttemptRecord, GatewayOutcome, Router
from app.routing.registry import load_deployments, select_candidates
from app.schemas import ChatCompletionRequest
from app.security import AuthContext
from app.usage import PRICING_VERSION, CostBreakdown, estimate_cost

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
        self._candidates: list[Deployment] = []
        self._class_policy: RoutingClassPolicy | None = None
        self._budget_hold: BudgetReservation | None = None

    async def preflight(self) -> None:
        """Fail before HTTP 200 when the request is over budget or unroutable.

        The budget hold is created exactly once here; events() reuses it so a
        streamed request cannot reserve twice or race a second admission check.
        """
        async with get_session_factory()() as session:
            deployments = await load_deployments(session)
            self._class_policy = resolve_class(self.body.request_class, await load_request_classes(session))
            self._candidates = select_candidates(
                deployments,
                self.body.model,
                require_tools=bool(self.body.tools),
                require_streaming=True,
                class_policy=self._class_policy,
            )
            max_attempts = max(1, get_settings().max_attempts_per_request)
            if self._class_policy.max_attempts is not None:
                max_attempts = max(1, min(max_attempts, self._class_policy.max_attempts))
            # Streaming does not hedge, but it can fail over between providers.
            self._budget_hold = await self.router._check_budget(
                session,
                self.auth,
                self.body,
                self._candidates,
                attempt_bound=max_attempts,
            )

    async def release(self) -> None:
        """Release an admission hold when the HTTP stream never starts."""
        await release_budget_durably(self._budget_hold)

    async def events(self) -> AsyncIterator[tuple[str, Any]]:
        started = time.perf_counter()
        started_at = utcnow()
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
        completed = False
        try:
            async with get_session_factory()() as session:
                if not self._candidates:
                    await self.preflight()
                candidates = self._candidates
                assert self._class_policy is not None
                class_policy = self._class_policy
                max_attempts = max(1, get_settings().max_attempts_per_request)
                if class_policy.max_attempts is not None:
                    max_attempts = max(1, min(max_attempts, class_policy.max_attempts))
                while attempts < max_attempts:
                    selected: Deployment | None = None
                    for offset in range(len(candidates)):
                        deployment = candidates[(candidate_index + offset) % len(candidates)]
                        permit = await self.router.breaker.permit(
                            deployment.name, policy=policy_for(deployment)
                        )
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
                        FAILOVERS.labels(from_provider=previous_provider, to_provider=selected.name).inc()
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
                        health = await self.router._record_health(
                            selected,
                            ok=False,
                            latency_ms=latency_ms,
                            error_class=str(failure.error_class),
                        )
                        if failure.error_class not in TERMINAL_CLASSES:
                            await self.router.breaker.record_failure(
                                selected.name,
                                error_class=str(failure.error_class),
                                request_id=self.request_id,
                                health=health,
                                policy=policy_for(selected),
                            )
                        PROVIDER_LATENCY.labels(provider=selected.name, outcome="error").observe(
                            latency_ms / 1000
                        )
                        PROVIDER_ERRORS.labels(
                            provider=selected.name, error_class=str(failure.error_class)
                        ).inc()
                        UPSTREAM_ATTEMPTS.labels(
                            provider=selected.name,
                            outcome="error",
                            error_class=str(failure.error_class),
                        ).inc()
                        failed_usage = self.router._failed_attempt_usage(self.body)
                        attempt_records.append(
                            AttemptRecord(
                                provider=selected.name,
                                attempt=attempts,
                                outcome="error",
                                error_class=str(failure.error_class),
                                latency_ms=round(latency_ms, 2),
                                chaos=effect is not None,
                                detail=failure.message[:300],
                                model=selected.model,
                                usage=failed_usage,
                                cost=estimate_cost(selected, failed_usage),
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
                    if first_chunk is not None:
                        if first_chunk.usage is not None:
                            usage = first_chunk.usage
                        if first_chunk.finish_reason:
                            finish_reason = first_chunk.finish_reason
                        if first_chunk.text:
                            content_parts.append(first_chunk.text)
                            yield ("delta", first_chunk.text)
                        if first_chunk.tool_calls:
                            yield ("tool_calls", first_chunk.tool_calls)
                    try:
                        async for chunk in stream:  # type: ignore[union-attr]
                            if chunk.usage is not None:
                                usage = chunk.usage
                            if chunk.finish_reason:
                                finish_reason = chunk.finish_reason
                            if chunk.text:
                                content_parts.append(chunk.text)
                                yield ("delta", chunk.text)
                            if chunk.tool_calls:
                                yield ("tool_calls", chunk.tool_calls)
                    except Exception as exc:
                        failure = self.router._wrap_exception(selected, exc)
                        elapsed_ms = (time.perf_counter() - started) * 1000
                        health = await self.router._record_health(
                            selected,
                            ok=False,
                            latency_ms=elapsed_ms,
                            error_class=str(failure.error_class),
                        )
                        if failure.error_class not in TERMINAL_CLASSES:
                            await self.router.breaker.record_failure(
                                selected.name,
                                error_class=str(failure.error_class),
                                request_id=self.request_id,
                                health=health,
                                policy=policy_for(selected),
                            )
                        PROVIDER_LATENCY.labels(provider=selected.name, outcome="error").observe(
                            elapsed_ms / 1000
                        )
                        PROVIDER_ERRORS.labels(
                            provider=selected.name, error_class=str(failure.error_class)
                        ).inc()
                        UPSTREAM_ATTEMPTS.labels(
                            provider=selected.name,
                            outcome="error",
                            error_class=str(failure.error_class),
                        ).inc()
                        partial_text = "".join(content_parts)
                        partial_usage = self._final_usage(partial_text, usage)
                        partial_cost = (
                            estimate_cost(selected, partial_usage)
                            if partial_text or partial_usage.total_tokens
                            else CostBreakdown(0.0, "unavailable")
                        )
                        attempt_records.append(
                            AttemptRecord(
                                provider=selected.name,
                                attempt=attempts,
                                outcome="error",
                                error_class=str(failure.error_class),
                                latency_ms=round(elapsed_ms, 2),
                                chaos=effect is not None,
                                detail=redact(failure.message)[:300],
                                model=selected.model,
                                usage=partial_usage,
                                cost=partial_cost,
                            )
                        )
                        await self._persist(
                            session,
                            status="error",
                            provider=selected.name,
                            attempts=attempts,
                            failover_count=failover_count,
                            attempt_records=attempt_records,
                            latency_ms=elapsed_ms,
                            error=failure,
                            request_hash=request_hash,
                            content=partial_text,
                            usage=partial_usage,
                            cost=partial_cost,
                            started_at=started_at,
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
                        started_at=started_at,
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
                usage = self._final_usage(text, usage)
                cost = estimate_cost(chosen, usage)
                latency_ms = (time.perf_counter() - started) * 1000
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
                    latency_ms=latency_ms,
                    tool_calls=None,
                    routing_outcome=Router._routing_outcome(failover_count),
                    feature=self.body.feature,
                    request_class=class_policy.name,
                    routing_reason=(
                        selection_reason(chosen, candidates, class_policy)
                        + (f"; failover_count={failover_count}" if failover_count else "")
                    ),
                    created_at=started_at,
                )
                attempt_records.append(
                    AttemptRecord(
                        provider=chosen.name,
                        attempt=attempts,
                        outcome="success",
                        latency_ms=round(latency_ms, 2),
                        chaos=effect is not None,
                        model=chosen.model,
                        usage=usage,
                        cost=cost,
                    )
                )
                UPSTREAM_ATTEMPTS.labels(provider=chosen.name, outcome="success", error_class="").inc()
                PROVIDER_LATENCY.labels(provider=chosen.name, outcome="success").observe(latency_ms / 1000)
                health = await self.router._record_health(
                    chosen, ok=True, latency_ms=latency_ms, error_class=None
                )
                await self.router.breaker.record_success(
                    chosen.name,
                    request_id=self.request_id,
                    health=health,
                    policy=policy_for(chosen),
                )
                await self._persist(
                    session,
                    status="success",
                    provider=chosen.name,
                    attempts=attempts,
                    failover_count=failover_count,
                    attempt_records=attempt_records,
                    latency_ms=latency_ms,
                    error=None,
                    request_hash=request_hash,
                    content=text,
                    usage=usage,
                    served_model=chosen.model,
                    cost=cost,
                    started_at=started_at,
                    routing_reason=outcome.routing_reason,
                )
                TOKENS_TOTAL.labels(provider=chosen.name, model=chosen.model, direction="input").inc(
                    usage.input_tokens
                )
                TOKENS_TOTAL.labels(provider=chosen.name, model=chosen.model, direction="output").inc(
                    usage.output_tokens
                )
                REQUESTS_TOTAL.labels(
                    tenant=self.auth.tenant_name,
                    provider=chosen.name,
                    model=chosen.model,
                    status="success",
                    streamed="true",
                ).inc()
                REQUEST_DURATION.labels(provider=chosen.name, model=chosen.model, streamed="true").observe(
                    latency_ms / 1000
                )
                if cost.usd > 0:
                    ESTIMATED_COST.labels(
                        provider=chosen.name, model=chosen.model, tenant=self.auth.tenant_name
                    ).inc(cost.usd)
                completed = True
                yield ("done", outcome)
        except (asyncio.CancelledError, GeneratorExit):
            if not completed:
                log.info("client disconnected during stream", extra={"request_id": self.request_id})
                text = "".join(content_parts)
                final_usage = self._final_usage(text, usage)
                cost = (
                    estimate_cost(chosen, final_usage)
                    if chosen is not None and (text or final_usage.total_tokens)
                    else CostBreakdown(0.0, "unavailable")
                )
                if chosen is not None:
                    attempt_records.append(
                        AttemptRecord(
                            provider=chosen.name,
                            attempt=attempts or 1,
                            outcome="cancelled",
                            latency_ms=round((time.perf_counter() - started) * 1000, 2),
                            chaos=effect is not None,
                            detail="client disconnected during stream",
                            model=chosen.model,
                            usage=final_usage,
                            cost=cost,
                        )
                    )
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
                        content=text,
                        usage=final_usage,
                        served_model=chosen.model if chosen else None,
                        cost=cost,
                        started_at=started_at,
                    )
                REQUESTS_TOTAL.labels(
                    tenant=self.auth.tenant_name,
                    provider=chosen.name if chosen else "none",
                    model=self.body.model,
                    status="cancelled",
                    streamed="true",
                ).inc()
            raise
        finally:
            if self._budget_hold is not None:
                await self._budget_hold.stop_heartbeat()
                if not self._budget_hold.released:
                    await release_budget_durably(self._budget_hold)
            INFLIGHT.dec()

    def _final_usage(self, text: str, usage: Usage) -> Usage:
        if usage.total_tokens == 0:
            prompt = prompt_text([m.model_dump(exclude_none=True) for m in self.body.messages])
            input_tokens = estimate_tokens(prompt)
            output_tokens = estimate_tokens(text)
            return Usage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=input_tokens + output_tokens,
                estimated=True,
            )
        return usage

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
        cost: CostBreakdown | None = None,
        started_at: datetime | None = None,
        routing_reason: str | None = None,
    ) -> None:
        cost = cost or CostBreakdown(0.0, "unavailable")
        class_name = self._class_policy.name if self._class_policy else self.body.request_class.lower()
        # On a mid-stream error the final failed attempt supplies cost_usd and
        # its partial usage. Do not also count that same attempt as a retry;
        # earlier failed attempts remain retry-billable.
        retry_records = attempt_records[:-1] if status == "error" else attempt_records
        retry_cost, retry_input, retry_output, retry_total, retry_provider = self.router._retry_accounting(
            retry_records,
            hedge_provider=None,
            exclude_success=status in {"success", "cancelled"},
        )
        record = RequestRecord(
            id=self.request_id,
            tenant_id=self.auth.tenant_id,
            api_key_id=self.auth.api_key_id,
            provider=provider,
            feature=self.body.feature,
            request_class=class_name,
            routing_reason=routing_reason or f"class={class_name}; status={status}",
            public_model=self.body.model,
            model=served_model or provider,
            started_at=started_at or utcnow(),
            completed_at=utcnow(),
            latency_ms=round(latency_ms, 2),
            status=status,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            total_tokens=usage.total_tokens,
            usage_estimated=usage.estimated or retry_cost > 0,
            cost_usd=cost.usd,
            cost_source="gateway_estimate" if retry_cost > 0 else cost.source,
            retry_cost_usd=retry_cost,
            retry_provider=retry_provider,
            retry_input_tokens=retry_input,
            retry_output_tokens=retry_output,
            retry_total_tokens=retry_total,
            cached_input_tokens=usage.cached_input_tokens,
            pricing_version=PRICING_VERSION if retry_cost > 0 else cost.pricing_version,
            budget_reserved_usd=self._budget_hold.amount_usd if self._budget_hold else 0.0,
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
        # The attempt ledger and routing events carry a real FK to the request on
        # PostgreSQL. Flush the parent row before adding children; otherwise
        # autoflush during budget release attempts to insert them first.
        await session.flush()
        Router._add_attempt_ledger(
            session,
            request_id=self.request_id,
            tenant_id=self.auth.tenant_id,
            feature=self.body.feature,
            request_class=class_name,
            records=attempt_records,
        )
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
        await release_budget(session, self._budget_hold)
        try:
            await session.commit()
        except Exception:
            await session.rollback()
            log.exception("failed to persist streaming record", extra={"request_id": self.request_id})
        else:
            if self._budget_hold is not None:
                self._budget_hold.ids.clear()
                self._budget_hold.released = True
