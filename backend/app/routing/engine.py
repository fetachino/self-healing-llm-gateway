"""The routing engine: health-aware admission, bounded retries, ordered failover and accounting."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.budget import BudgetReservation, release_budget, reserve_budget
from app.cache import CacheHit, ResponseCache, eligibility
from app.chaos import ChaosManager
from app.config import get_settings
from app.errors import (
    TERMINAL_CLASSES,
    ErrorClass,
    GatewayError,
    ProviderUnavailable,
    classify_exception,
)
from app.logging_setup import redact
from app.metrics import (
    CACHE_EVENTS,
    CACHE_SAVINGS,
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
from app.providers.base import Deployment, ProviderRequest, Usage, estimate_tokens, prompt_text
from app.providers.litellm_provider import LiteLLMProvider
from app.providers.mock import MOCK_PROVIDER
from app.redis_state import StateStore, get_store
from app.routing.backoff import backoff_delay
from app.routing.breaker import CircuitBreaker, policy_for
from app.routing.classes import (
    RoutingClassPolicy,
    load_request_classes,
    resolve_class,
    selection_reason,
)
from app.routing.registry import load_deployments, select_candidates
from app.schemas import ChatCompletionRequest
from app.security import AuthContext
from app.usage import CostBreakdown, estimate_cost, usage_from_dict, usage_to_dict

log = logging.getLogger(__name__)

ADAPTERS: dict[str, Any] = {"mock": MOCK_PROVIDER, "litellm": LiteLLMProvider()}


@dataclass(slots=True)
class AttemptRecord:
    provider: str
    attempt: int
    outcome: str
    error_class: str | None = None
    latency_ms: float | None = None
    chaos: bool = False
    detail: str | None = None


@dataclass(slots=True)
class GatewayOutcome:
    request_id: str
    provider: str
    model: str
    served_model: str
    content: str
    finish_reason: str
    usage: Usage
    cost: CostBreakdown
    cache_hit: bool
    attempts: int
    failovers: int
    latency_ms: float
    tool_calls: list[dict[str, Any]] | None
    routing_outcome: str
    feature: str = "default"
    request_class: str = "default"
    routing_reason: str | None = None
    created_at: datetime = field(default_factory=utcnow)


class Router:
    def __init__(
        self,
        store: StateStore | None = None,
        breaker: CircuitBreaker | None = None,
        chaos: ChaosManager | None = None,
        cache: ResponseCache | None = None,
    ) -> None:
        self.store = store or get_store()
        self.breaker = breaker or CircuitBreaker(self.store)
        self.chaos = chaos or ChaosManager(self.store)
        self.cache = cache or ResponseCache(self.store)

    # --- public entry points -------------------------------------------
    async def complete(
        self,
        session: AsyncSession,
        auth: AuthContext,
        body: ChatCompletionRequest,
        *,
        request_id: str,
        source: str = "live",
        client_fingerprint: str | None = None,
        deferred: bool = False,
        idempotency_key: str | None = None,
    ) -> GatewayOutcome:
        started = time.perf_counter()
        started_at = utcnow()
        budget_hold: BudgetReservation | None = None
        INFLIGHT.inc()
        try:
            deployments = await load_deployments(session)
            class_policy = resolve_class(body.request_class, await load_request_classes(session))
            candidates = select_candidates(
                deployments,
                body.model,
                require_tools=bool(body.tools),
                require_streaming=body.stream,
                class_policy=class_policy,
            )
            attempt_records: list[AttemptRecord] = []
            candidate_index = 0
            request_hash = hashlib.sha256(str(body.cache_key_payload()).encode("utf-8")).hexdigest()

            use_cache, reason = eligibility(body, tenant_cache_enabled=auth.cache_enabled)
            if use_cache:
                hit = await self.cache.get(auth.tenant_id, body)
                if hit is not None:
                    cached = self._outcome_from_cache(
                        hit,
                        request_id=request_id,
                        started=started,
                        started_at=started_at,
                        feature=body.feature,
                        request_class=class_policy.name,
                        routing_reason=f"class={class_policy.name}; selected=cache; source=response_cache",
                    )
                    CACHE_EVENTS.labels(result="hit").inc()
                    CACHE_SAVINGS.inc(cached.cost.usd)
                    attempt_records.append(
                        AttemptRecord(provider="cache", attempt=0, outcome="cache_hit", detail=hit.key)
                    )
                    await self._persist_success(
                        session,
                        auth=auth,
                        outcome=cached,
                        body=body,
                        attempts=0,
                        failover_count=0,
                        attempt_records=attempt_records,
                        source=source,
                        client_fingerprint=client_fingerprint,
                        request_hash=request_hash,
                        streamed=False,
                        deferred=deferred,
                        idempotency_key=idempotency_key,
                    )
                    self._observe(cached, auth, streamed=False)
                    log.info(
                        "served from cache",
                        extra={"request_id": request_id, "tenant_id": auth.tenant_id, "provider": "cache"},
                    )
                    return cached
                CACHE_EVENTS.labels(result="miss").inc()
            else:
                CACHE_EVENTS.labels(result="bypass").inc()

            budget_hold = await self._check_budget(session, auth, body, candidates)

            last_error: GatewayError | None = None
            attempts = 0
            failover_count = 0
            previous_provider: str | None = None
            outcome: GatewayOutcome | None = None
            max_attempts = max(1, get_settings().max_attempts_per_request)
            if class_policy.max_attempts is not None:
                max_attempts = max(1, min(max_attempts, class_policy.max_attempts))

            while attempts < max_attempts:
                chosen: Deployment | None = None
                for offset in range(len(candidates)):
                    deployment = candidates[(candidate_index + offset) % len(candidates)]
                    permit = await self.breaker.permit(deployment.name, policy=policy_for(deployment))
                    if permit.allowed:
                        chosen = deployment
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
                if chosen is None:
                    break
                attempts += 1
                if previous_provider is not None and chosen.name != previous_provider:
                    failover_count += 1
                    FAILOVERS.labels(from_provider=previous_provider, to_provider=chosen.name).inc()
                effect = await self.chaos.draw(chosen.name)
                attempt_started = time.perf_counter()
                error: GatewayError | None = None
                result = None
                try:
                    if effect is not None:
                        await self.chaos.apply(chosen.name, effect)
                    adapter = ADAPTERS.get(chosen.kind)
                    if adapter is None:
                        raise GatewayError(
                            f"Unsupported provider kind {chosen.kind!r}",
                            code="misconfigured_provider",
                            status_code=503,
                            error_class=ErrorClass.BAD_REQUEST,
                        )
                    provider_request = self.build_provider_request(chosen, body)
                    result = await adapter.complete(chosen, provider_request)
                except GatewayError as exc:
                    error = exc
                except Exception as exc:
                    error = self._wrap_exception(chosen, exc)
                latency_ms = (time.perf_counter() - attempt_started) * 1000

                if error is None and result is not None:
                    health = await self._record_health(
                        chosen, ok=True, latency_ms=latency_ms, error_class=None
                    )
                    await self.breaker.record_success(
                        chosen.name,
                        request_id=request_id,
                        health=health,
                        policy=policy_for(chosen),
                    )
                    UPSTREAM_ATTEMPTS.labels(provider=chosen.name, outcome="success", error_class="").inc()
                    PROVIDER_LATENCY.labels(provider=chosen.name, outcome="success").observe(
                        latency_ms / 1000
                    )
                    attempt_records.append(
                        AttemptRecord(
                            provider=chosen.name,
                            attempt=attempts,
                            outcome="success",
                            latency_ms=round(latency_ms, 2),
                            chaos=effect is not None,
                        )
                    )
                    result_usage = result.usage
                    if result_usage.total_tokens == 0:
                        prompt = prompt_text(
                            [message.model_dump(exclude_none=True) for message in body.messages]
                        )
                        input_tokens = estimate_tokens(prompt)
                        output_tokens = estimate_tokens(result.content or "")
                        result_usage = Usage(
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            total_tokens=input_tokens + output_tokens,
                            estimated=True,
                        )
                    cost = estimate_cost(chosen, result_usage)
                    outcome = GatewayOutcome(
                        request_id=request_id,
                        provider=chosen.name,
                        model=body.model,
                        served_model=result.model,
                        content=result.content,
                        finish_reason=result.finish_reason,
                        usage=result_usage,
                        cost=cost,
                        cache_hit=False,
                        attempts=attempts,
                        failovers=failover_count,
                        latency_ms=(time.perf_counter() - started) * 1000,
                        tool_calls=result.tool_calls,
                        routing_outcome=self._routing_outcome(failover_count),
                        feature=body.feature,
                        request_class=class_policy.name,
                        routing_reason=self._selection_reason(
                            chosen, candidates, class_policy, failover_count
                        ),
                        created_at=started_at,
                    )
                    break

                assert error is not None
                last_error = error
                previous_provider = chosen.name
                health = await self._record_health(
                    chosen,
                    ok=False,
                    latency_ms=latency_ms,
                    error_class=str(error.error_class),
                )
                if error.error_class not in TERMINAL_CLASSES:
                    await self.breaker.record_failure(
                        chosen.name,
                        error_class=str(error.error_class),
                        request_id=request_id,
                        health=health,
                        policy=policy_for(chosen),
                    )
                PROVIDER_LATENCY.labels(provider=chosen.name, outcome="error").observe(latency_ms / 1000)
                PROVIDER_ERRORS.labels(provider=chosen.name, error_class=str(error.error_class)).inc()
                UPSTREAM_ATTEMPTS.labels(
                    provider=chosen.name, outcome="error", error_class=str(error.error_class)
                ).inc()
                attempt_records.append(
                    AttemptRecord(
                        provider=chosen.name,
                        attempt=attempts,
                        outcome="error",
                        error_class=str(error.error_class),
                        latency_ms=round(latency_ms, 2),
                        chaos=effect is not None,
                        detail=redact(error.message)[:300],
                    )
                )
                if error.error_class in TERMINAL_CLASSES:
                    await self._persist_failure(
                        session,
                        auth=auth,
                        request_id=request_id,
                        body=body,
                        attempts=attempts,
                        failover_count=failover_count,
                        attempt_records=attempt_records,
                        error=error,
                        source=source,
                        client_fingerprint=client_fingerprint,
                        request_hash=request_hash,
                        latency_ms=(time.perf_counter() - started) * 1000,
                        started_at=started_at,
                        deferred=deferred,
                        idempotency_key=idempotency_key,
                        budget_hold=budget_hold,
                    )
                    raise error
                if attempts >= max_attempts:
                    break
                delay = backoff_delay(
                    attempts,
                    base_seconds=get_settings().retry_base_delay_seconds,
                    max_seconds=get_settings().retry_max_delay_seconds,
                )
                RETRIES.labels(provider=chosen.name, reason=str(error.error_class)).inc()
                log.warning(
                    "provider attempt failed, retrying",
                    extra={
                        "request_id": request_id,
                        "provider": chosen.name,
                        "attempt": attempts,
                        "extra_fields": {"error_class": str(error.error_class), "delay_s": round(delay, 3)},
                    },
                )
                await asyncio.sleep(delay)

            if outcome is None:
                failure = last_error or ProviderUnavailable(
                    "No healthy provider is currently eligible for this model",
                    details={"attempts": [asdict(record) for record in attempt_records]},
                )
                if last_error is not None:
                    failure = GatewayError(
                        last_error.message,
                        code=last_error.code,
                        status_code=last_error.status_code,
                        error_class=last_error.error_class,
                        retryable=last_error.retryable,
                        details={
                            **last_error.details,
                            "attempts": [asdict(record) for record in attempt_records],
                        },
                    )
                await self._persist_failure(
                    session,
                    auth=auth,
                    request_id=request_id,
                    body=body,
                    attempts=attempts,
                    failover_count=failover_count,
                    attempt_records=attempt_records,
                    error=failure,
                    source=source,
                    client_fingerprint=client_fingerprint,
                    request_hash=request_hash,
                    latency_ms=(time.perf_counter() - started) * 1000,
                    started_at=started_at,
                    deferred=deferred,
                    idempotency_key=idempotency_key,
                    budget_hold=budget_hold,
                )
                raise failure

            if use_cache:
                try:
                    await self.cache.put(
                        auth.tenant_id,
                        body,
                        content=outcome.content,
                        provider=outcome.provider,
                        model=outcome.served_model,
                        finish_reason=outcome.finish_reason,
                        tool_calls=outcome.tool_calls,
                        usage=usage_to_dict(outcome.usage),
                        cost_usd=outcome.cost.usd,
                        cost_source=outcome.cost.source,
                    )
                    CACHE_EVENTS.labels(result="store").inc()
                except Exception:
                    log.exception("cache store failed", extra={"request_id": request_id})

            await self._persist_success(
                session,
                auth=auth,
                outcome=outcome,
                body=body,
                attempts=attempts,
                failover_count=failover_count,
                attempt_records=attempt_records,
                source=source,
                client_fingerprint=client_fingerprint,
                request_hash=request_hash,
                streamed=False,
                deferred=deferred,
                idempotency_key=idempotency_key,
                budget_hold=budget_hold,
            )
            self._observe(outcome, auth, streamed=False)
            log.info(
                "request completed",
                extra={
                    "request_id": request_id,
                    "tenant_id": auth.tenant_id,
                    "provider": outcome.provider,
                    "status": "success",
                    "extra_fields": {
                        "attempts": attempts,
                        "failovers": failover_count,
                        "latency_ms": round(outcome.latency_ms, 2),
                        "cost_usd": outcome.cost.usd,
                    },
                },
            )
            return outcome
        finally:
            if budget_hold is not None:
                await budget_hold.stop_heartbeat()
            INFLIGHT.dec()

    # --- request construction ------------------------------------------
    def build_provider_request(self, deployment: Deployment, body: ChatCompletionRequest) -> ProviderRequest:
        settings = get_settings()
        extra: dict[str, Any] = {}
        if body.presence_penalty is not None:
            extra["presence_penalty"] = body.presence_penalty
        if body.frequency_penalty is not None:
            extra["frequency_penalty"] = body.frequency_penalty
        return ProviderRequest(
            messages=[message.model_dump(exclude_none=True) for message in body.messages],
            model=body.model,
            temperature=body.temperature,
            top_p=body.top_p,
            max_tokens=body.max_tokens,
            stop=body.stop,
            tools=body.tools,
            tool_choice=body.tool_choice,
            response_format=body.response_format,
            seed=body.seed,
            logit_bias=body.logit_bias,
            user=body.user,
            timeout_seconds=deployment.timeout_seconds or settings.request_timeout_seconds,
            extra=extra,
        )

    # --- helpers --------------------------------------------------------
    @staticmethod
    def _wrap_exception(deployment: Deployment, exc: BaseException) -> GatewayError:
        error_class, retryable, status = classify_exception(exc)
        return GatewayError(
            f"Provider {deployment.name} failed: {type(exc).__name__}",
            code="provider_error",
            status_code=status,
            error_class=error_class,
            retryable=retryable,
            details={"provider": deployment.name},
        )

    @staticmethod
    def _routing_outcome(failover_count: int) -> str:
        return "failover" if failover_count > 0 else "primary"

    @staticmethod
    def _selection_reason(
        chosen: Deployment,
        candidates: list[Deployment],
        policy: RoutingClassPolicy,
        failover_count: int,
    ) -> str:
        reason = selection_reason(chosen, candidates, policy)
        if failover_count:
            reason = f"{reason}; failover_count={failover_count}"
        return reason

    async def _record_health(
        self,
        deployment: Deployment,
        *,
        ok: bool,
        latency_ms: float,
        error_class: str | None,
    ) -> dict[str, Any] | None:
        """Health telemetry must never make an otherwise-routable request fail."""
        try:
            return await self.store.record_health(
                deployment.name,
                ok=ok,
                latency_ms=latency_ms,
                error_class=error_class,
                window_seconds=deployment.health_window_seconds,
            )
        except Exception:
            log.exception(
                "provider health observation failed; continuing without statistics",
                extra={"provider": deployment.name},
            )
            return None

    def _outcome_from_cache(
        self,
        hit: CacheHit,
        *,
        request_id: str,
        started: float,
        started_at: datetime,
        feature: str,
        request_class: str,
        routing_reason: str,
    ) -> GatewayOutcome:
        entry = hit.entry
        usage = usage_from_dict(entry.get("usage", {}))
        return GatewayOutcome(
            request_id=request_id,
            provider="cache",
            model=str(entry.get("model", "unknown")),
            served_model=str(entry.get("model", "unknown")),
            content=str(entry.get("content", "")),
            finish_reason=str(entry.get("finish_reason", "stop")),
            usage=usage,
            cost=CostBreakdown(
                usd=float(entry.get("cost_usd", 0.0) or 0.0),
                source=entry.get("cost_source", "unavailable"),  # type: ignore[arg-type]
            ),
            cache_hit=True,
            attempts=0,
            failovers=0,
            latency_ms=(time.perf_counter() - started) * 1000,
            tool_calls=entry.get("tool_calls"),
            routing_outcome="cache",
            feature=feature,
            request_class=request_class,
            routing_reason=routing_reason,
            created_at=started_at,
        )

    async def _check_budget(
        self,
        session: AsyncSession,
        auth: AuthContext,
        body: ChatCompletionRequest,
        candidates: list[Deployment],
    ) -> BudgetReservation:
        """Reserve a conservative upper bound before any provider call.

        The reservation and the committed request ledger live in PostgreSQL, so a
        Redis flush cannot silently reset spend. The hold is released in the same
        transaction that records the final cost.
        """
        reservation = await reserve_budget(session, auth, body, candidates)
        reservation.start_heartbeat()
        return reservation

    def _observe(self, outcome: GatewayOutcome, auth: AuthContext, *, streamed: bool) -> None:
        REQUESTS_TOTAL.labels(
            tenant=auth.tenant_name,
            provider=outcome.provider,
            model=outcome.served_model,
            status="success",
            streamed=str(streamed).lower(),
        ).inc()
        REQUEST_DURATION.labels(
            provider=outcome.provider, model=outcome.served_model, streamed=str(streamed).lower()
        ).observe(outcome.latency_ms / 1000)
        TOKENS_TOTAL.labels(provider=outcome.provider, model=outcome.served_model, direction="input").inc(
            outcome.usage.input_tokens
        )
        TOKENS_TOTAL.labels(provider=outcome.provider, model=outcome.served_model, direction="output").inc(
            outcome.usage.output_tokens
        )
        if outcome.cost.usd > 0 and outcome.provider != "cache":
            ESTIMATED_COST.labels(
                provider=outcome.provider, model=outcome.served_model, tenant=auth.tenant_name
            ).inc(outcome.cost.usd)

    async def _persist_success(
        self,
        session: AsyncSession,
        *,
        auth: AuthContext,
        outcome: GatewayOutcome,
        body: ChatCompletionRequest,
        attempts: int,
        failover_count: int,
        attempt_records: list[AttemptRecord],
        source: str,
        client_fingerprint: str | None,
        request_hash: str,
        streamed: bool,
        deferred: bool = False,
        idempotency_key: str | None = None,
        budget_hold: BudgetReservation | None = None,
    ) -> None:
        record = RequestRecord(
            id=outcome.request_id,
            tenant_id=auth.tenant_id,
            api_key_id=auth.api_key_id,
            provider=outcome.provider,
            feature=body.feature,
            request_class=outcome.request_class,
            routing_reason=outcome.routing_reason,
            public_model=body.model,
            model=outcome.served_model,
            started_at=outcome.created_at,
            completed_at=utcnow(),
            latency_ms=round(outcome.latency_ms, 2),
            status="success",
            input_tokens=outcome.usage.input_tokens,
            output_tokens=outcome.usage.output_tokens,
            total_tokens=outcome.usage.total_tokens,
            usage_estimated=outcome.usage.estimated,
            cost_usd=outcome.cost.usd,
            cost_source=outcome.cost.source,
            routing_outcome=outcome.routing_outcome,
            retry_count=max(0, attempts - 1),
            failover_count=failover_count,
            cache_hit=outcome.cache_hit,
            streamed=streamed,
            deferred=deferred,
            source=source,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            client_fingerprint=client_fingerprint,
            request_preview=self._preview_request(body),
            response_preview=redact(outcome.content)[:500],
        )
        session.add(record)
        for index, attempt in enumerate(attempt_records, start=1):
            session.add(
                RoutingEvent(
                    request_id=outcome.request_id,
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
        await release_budget(session, budget_hold)
        try:
            await session.commit()
        except Exception:
            await session.rollback()
            log.exception("failed to persist request record", extra={"request_id": outcome.request_id})
        else:
            if budget_hold is not None:
                budget_hold.ids.clear()
                budget_hold.released = True

    async def _persist_failure(
        self,
        session: AsyncSession,
        *,
        auth: AuthContext,
        request_id: str,
        body: ChatCompletionRequest,
        attempts: int,
        failover_count: int,
        attempt_records: list[AttemptRecord],
        error: GatewayError,
        source: str,
        client_fingerprint: str | None,
        request_hash: str,
        latency_ms: float,
        started_at: datetime,
        deferred: bool = False,
        idempotency_key: str | None = None,
        budget_hold: BudgetReservation | None = None,
    ) -> None:
        last_attempted_provider = next(
            (attempt.provider for attempt in reversed(attempt_records) if attempt.outcome != "breaker_open"),
            None,
        )
        record = RequestRecord(
            id=request_id,
            tenant_id=auth.tenant_id,
            api_key_id=auth.api_key_id,
            provider=last_attempted_provider,
            feature=body.feature,
            request_class=body.request_class.lower(),
            routing_reason=f"class={body.request_class.lower()}; status=failed",
            public_model=body.model,
            model=None,
            started_at=started_at,
            completed_at=utcnow(),
            latency_ms=round(latency_ms, 2),
            status="error",
            routing_outcome="failed",
            retry_count=max(0, attempts - 1),
            failover_count=failover_count,
            error_class=str(error.error_class),
            error_message=redact(error.message)[:1000],
            streamed=body.stream,
            deferred=deferred,
            source=source,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            client_fingerprint=client_fingerprint,
            request_preview=self._preview_request(body),
        )
        session.add(record)
        for index, attempt in enumerate(attempt_records, start=1):
            session.add(
                RoutingEvent(
                    request_id=request_id,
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
        REQUESTS_TOTAL.labels(
            tenant=auth.tenant_name,
            provider=record.provider or "none",
            model=body.model,
            status="error",
            streamed=str(body.stream).lower(),
        ).inc()
        await release_budget(session, budget_hold)
        try:
            await session.commit()
        except Exception:
            await session.rollback()
            log.exception("failed to persist failed request record", extra={"request_id": request_id})
        else:
            if budget_hold is not None:
                budget_hold.ids.clear()
                budget_hold.released = True

    @staticmethod
    def _preview_request(body: ChatCompletionRequest) -> str:
        for message in body.messages:
            if message.role == "user" and isinstance(message.content, str):
                return redact(message.content)[:500]
        return ""
