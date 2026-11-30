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

from app.budget import BudgetReservation, release_budget, release_budget_durably, reserve_budget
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
from app.providers.base import (
    CompletionResult,
    Deployment,
    ProviderRequest,
    Usage,
    estimate_tokens,
    prompt_text,
)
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
from app.timing import mark, phase
from app.usage import (
    PRICING_VERSION,
    CostBreakdown,
    CostSource,
    estimate_cost,
    usage_from_dict,
    usage_to_dict,
)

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
    is_hedge: bool = False
    detail: str | None = None
    model: str | None = None
    usage: Usage | None = None
    cost: CostBreakdown | None = None


@dataclass(slots=True)
class HedgeRecord:
    provider: str
    outcome: str
    latency_ms: float
    error_class: str | None = None
    usage: Usage = field(default_factory=lambda: Usage(0, 0, 0, True, None))
    cost: CostBreakdown = field(default_factory=lambda: CostBreakdown(0.0, "unavailable"))
    cancelled: bool = False


def _combined_cost_source(primary: CostBreakdown, hedge: CostBreakdown | None) -> CostSource:
    if hedge is None or hedge.usd <= 0:
        return primary.source
    if "gateway_estimate" in (primary.source, hedge.source):
        return "gateway_estimate"
    if "provider_reported" in (primary.source, hedge.source):
        return "provider_reported"
    return "unavailable"


@dataclass(slots=True)
class _CallResult:
    deployment: Deployment
    result: CompletionResult | None
    error: GatewayError | None
    latency_ms: float
    chaos: bool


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
    hedge: HedgeRecord | None = None
    retry_cost_usd: float = 0.0
    retry_tokens: int = 0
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
            config_started = mark()
            deployments = await load_deployments(session)
            class_policy = resolve_class(body.request_class, await load_request_classes(session))
            candidates = select_candidates(
                deployments,
                body.model,
                require_tools=bool(body.tools),
                require_streaming=body.stream,
                class_policy=class_policy,
            )
            phase("config", config_started)
            attempt_records: list[AttemptRecord] = []
            candidate_index = 0
            request_hash = hashlib.sha256(str(body.cache_key_payload()).encode("utf-8")).hexdigest()

            use_cache, reason = eligibility(body, tenant_cache_enabled=auth.cache_enabled)
            if use_cache:
                cache_started = mark()
                hit = await self.cache.get(auth.tenant_id, body)
                phase("cache", cache_started)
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

            max_attempts = max(1, get_settings().max_attempts_per_request)
            if class_policy.max_attempts is not None:
                max_attempts = max(1, min(max_attempts, class_policy.max_attempts))
            hedge_possible = class_policy.hedge_enabled and not body.stream and len(candidates) >= 2
            # Hedging can be tried first and, if both legs fail, the normal retry
            # loop can still run. Reserve for that whole worst case up front.
            attempt_bound = max_attempts + (2 if hedge_possible else 0)
            budget_hold = await self._check_budget(
                session, auth, body, candidates, attempt_bound=attempt_bound
            )
            # Admission is complete. Release the read transaction (and therefore
            # the pooled PostgreSQL connection) before the upstream call so a slow
            # provider cannot pin one connection per concurrent request. A real
            # reservation already committed inside reserve_budget, so this rollback
            # never discards a hold.
            if session.in_transaction():
                await session.rollback()

            last_error: GatewayError | None = None
            attempts = 0
            failover_count = 0
            previous_provider: str | None = None
            outcome: GatewayOutcome | None = None

            if class_policy.hedge_enabled and not body.stream and len(candidates) >= 2:
                hedged, hedge_records, hedge_error, hedge_calls = await self._try_hedged(
                    session,
                    auth=auth,
                    body=body,
                    candidates=candidates,
                    class_policy=class_policy,
                    request_id=request_id,
                    started=started,
                    started_at=started_at,
                )
                attempt_records.extend(hedge_records)
                attempts = hedge_calls
                if hedged is not None:
                    outcome = hedged
                    if hedged.provider != candidates[0].name:
                        failover_count = 1
                        FAILOVERS.labels(from_provider=candidates[0].name, to_provider=hedged.provider).inc()
                elif hedge_error is not None:
                    last_error = hedge_error
                    previous_provider = hedge_records[-1].provider if hedge_records else None
                    candidate_index = min(2, len(candidates) - 1)

            while outcome is None and attempts < max_attempts:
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
                attempt_started = mark()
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
                latency_ms = (time.perf_counter() - attempt_started[0]) * 1000
                phase("provider", attempt_started)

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
                    attempt_records[-1].model = result.model
                    attempt_records[-1].usage = result_usage
                    attempt_records[-1].cost = cost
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
                failed_usage = self._failed_attempt_usage(body)
                failed_cost = estimate_cost(chosen, failed_usage)
                attempt_records.append(
                    AttemptRecord(
                        provider=chosen.name,
                        attempt=attempts,
                        outcome="error",
                        error_class=str(error.error_class),
                        latency_ms=round(latency_ms, 2),
                        chaos=effect is not None,
                        detail=redact(error.message)[:300],
                        model=chosen.model,
                        usage=failed_usage,
                        cost=failed_cost,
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
                if not budget_hold.released:
                    # The request record commit is the normal release path. If an
                    # unexpected error happens before it, do not strand capacity
                    # until the hold TTL expires. Roll back the caller's session
                    # first so a SQLite write lock cannot block the cleanup.
                    await session.rollback()
                    await release_budget_durably(budget_hold)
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

    async def _call_provider(
        self, deployment: Deployment, body: ChatCompletionRequest, request_id: str
    ) -> _CallResult:
        attempt_started = time.perf_counter()
        effect = await self.chaos.draw(deployment.name)
        error: GatewayError | None = None
        result: CompletionResult | None = None
        try:
            if effect is not None:
                await self.chaos.apply(deployment.name, effect)
            adapter = ADAPTERS.get(deployment.kind)
            if adapter is None:
                raise GatewayError(
                    f"Unsupported provider kind {deployment.kind!r}",
                    code="misconfigured_provider",
                    status_code=503,
                    error_class=ErrorClass.BAD_REQUEST,
                )
            result = await adapter.complete(deployment, self.build_provider_request(deployment, body))
        except GatewayError as exc:
            error = exc
        except Exception as exc:
            error = self._wrap_exception(deployment, exc)
        return _CallResult(
            deployment=deployment,
            result=result,
            error=error,
            latency_ms=(time.perf_counter() - attempt_started) * 1000,
            chaos=effect is not None,
        )

    async def _record_hedge_call(
        self,
        call: _CallResult,
        attempt: int,
        *,
        is_hedge: bool,
        body: ChatCompletionRequest | None = None,
    ) -> AttemptRecord:
        deployment = call.deployment
        if call.result is not None and call.error is None:
            health = await self._record_health(
                deployment, ok=True, latency_ms=call.latency_ms, error_class=None
            )
            await self.breaker.record_success(
                deployment.name,
                request_id=None,
                health=health,
                policy=policy_for(deployment),
            )
            UPSTREAM_ATTEMPTS.labels(provider=deployment.name, outcome="success", error_class="").inc()
            PROVIDER_LATENCY.labels(provider=deployment.name, outcome="success").observe(
                call.latency_ms / 1000
            )
            usage = self._result_usage(body, call.result) if body is not None else call.result.usage
            return AttemptRecord(
                provider=deployment.name,
                attempt=attempt,
                outcome="success",
                latency_ms=round(call.latency_ms, 2),
                chaos=call.chaos,
                is_hedge=is_hedge,
                model=call.result.model,
                usage=usage,
                cost=estimate_cost(deployment, usage),
            )
        error = call.error or self._wrap_exception(deployment, RuntimeError("provider returned no result"))
        health = await self._record_health(
            deployment, ok=False, latency_ms=call.latency_ms, error_class=str(error.error_class)
        )
        if error.error_class not in TERMINAL_CLASSES:
            await self.breaker.record_failure(
                deployment.name,
                error_class=str(error.error_class),
                request_id=None,
                health=health,
                policy=policy_for(deployment),
            )
        PROVIDER_LATENCY.labels(provider=deployment.name, outcome="error").observe(call.latency_ms / 1000)
        PROVIDER_ERRORS.labels(provider=deployment.name, error_class=str(error.error_class)).inc()
        UPSTREAM_ATTEMPTS.labels(
            provider=deployment.name, outcome="error", error_class=str(error.error_class)
        ).inc()
        usage = self._failed_attempt_usage(body) if body is not None else Usage()
        return AttemptRecord(
            provider=deployment.name,
            attempt=attempt,
            outcome="error",
            error_class=str(error.error_class),
            latency_ms=round(call.latency_ms, 2),
            chaos=call.chaos,
            is_hedge=is_hedge,
            detail=redact(error.message)[:300],
            model=deployment.model,
            usage=usage,
            cost=estimate_cost(deployment, usage),
        )

    def _result_usage(self, body: ChatCompletionRequest, result: CompletionResult) -> Usage:
        if result.usage.total_tokens > 0:
            return result.usage
        prompt = prompt_text([message.model_dump(exclude_none=True) for message in body.messages])
        input_tokens = estimate_tokens(prompt)
        output_tokens = estimate_tokens(result.content or "")
        return Usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            estimated=True,
        )

    def _failed_attempt_usage(self, body: ChatCompletionRequest) -> Usage:
        """Conservative input-only estimate for an attempt with no usable usage.

        Failed and cancelled calls can still consume provider input tokens. The
        gateway cannot see that invoice, so it records a clearly-estimated
        input-only cost rather than silently treating the attempt as free.
        """
        prompt = prompt_text([message.model_dump(exclude_none=True) for message in body.messages])
        input_tokens = estimate_tokens(prompt)
        return Usage(
            input_tokens=input_tokens,
            output_tokens=0,
            total_tokens=input_tokens,
            estimated=True,
        )

    def _hedge_outcome(
        self,
        *,
        body: ChatCompletionRequest,
        winner: _CallResult,
        loser: _CallResult | None,
        loser_cancelled: bool,
        request_id: str,
        started: float,
        started_at: datetime,
        class_policy: RoutingClassPolicy,
        candidates: list[Deployment],
        winner_was_secondary: bool,
        attempts: int,
    ) -> GatewayOutcome:
        assert winner.result is not None
        usage = self._result_usage(body, winner.result)
        cost = estimate_cost(winner.deployment, usage)
        hedge: HedgeRecord | None = None
        if loser is not None:
            if loser_cancelled:
                cancelled_usage = self._failed_attempt_usage(body)
                hedge = HedgeRecord(
                    provider=loser.deployment.name,
                    outcome="cancelled",
                    latency_ms=round(loser.latency_ms, 2),
                    cancelled=True,
                    usage=cancelled_usage,
                    cost=estimate_cost(loser.deployment, cancelled_usage),
                )
            elif loser.result is not None and loser.error is None:
                loser_usage = self._result_usage(body, loser.result)
                hedge = HedgeRecord(
                    provider=loser.deployment.name,
                    outcome="success",
                    latency_ms=round(loser.latency_ms, 2),
                    usage=loser_usage,
                    cost=estimate_cost(loser.deployment, loser_usage),
                )
            else:
                error = loser.error or self._wrap_exception(
                    loser.deployment, RuntimeError("provider returned no result")
                )
                error_usage = self._failed_attempt_usage(body)
                hedge = HedgeRecord(
                    provider=loser.deployment.name,
                    outcome="error",
                    latency_ms=round(loser.latency_ms, 2),
                    error_class=str(error.error_class),
                    usage=error_usage,
                    cost=estimate_cost(loser.deployment, error_usage),
                )
        reason = self._selection_reason(
            winner.deployment, candidates, class_policy, 1 if winner_was_secondary else 0
        )
        if loser is not None:
            outcome_name = hedge.outcome if hedge else "unknown"
            reason += f"; hedge={outcome_name}; delay_ms={class_policy.hedge_delay_ms}"
        return GatewayOutcome(
            request_id=request_id,
            provider=winner.deployment.name,
            model=body.model,
            served_model=winner.result.model,
            content=winner.result.content,
            finish_reason=winner.result.finish_reason,
            usage=usage,
            cost=cost,
            cache_hit=False,
            attempts=attempts,
            failovers=1 if winner_was_secondary else 0,
            latency_ms=(time.perf_counter() - started) * 1000,
            tool_calls=winner.result.tool_calls,
            routing_outcome=(
                "hedged" if loser is not None else self._routing_outcome(1 if winner_was_secondary else 0)
            ),
            feature=body.feature,
            request_class=class_policy.name,
            routing_reason=reason,
            hedge=hedge,
            created_at=started_at,
        )

    async def _try_hedged(
        self,
        session: AsyncSession,
        *,
        auth: AuthContext,
        body: ChatCompletionRequest,
        candidates: list[Deployment],
        class_policy: RoutingClassPolicy,
        request_id: str,
        started: float,
        started_at: datetime,
    ) -> tuple[GatewayOutcome | None, list[AttemptRecord], GatewayError | None, int]:
        # Only the first two permitted candidates participate. The class config
        # decides whether this is enabled; there is no per-request bypass.
        permitted: list[Deployment] = []
        for deployment in candidates[:2]:
            permit = await self.breaker.permit(deployment.name, policy=policy_for(deployment))
            if permit.allowed:
                permitted.append(deployment)
        if len(permitted) < 2:
            return None, [], None, 0
        primary, secondary = permitted
        primary_task = asyncio.create_task(self._call_provider(primary, body, request_id))
        delay_s = class_policy.hedge_delay_ms / 1000
        await asyncio.wait({primary_task}, timeout=delay_s)
        primary_call = primary_task.result() if primary_task.done() else None
        # A hedge exists only when the secondary call starts while the primary is
        # still in flight. If the primary already failed before the delay, the
        # secondary is an ordinary failover; its predecessor must be billed as a
        # retry, not relabelled as a hedge leg.
        hedge_raced = primary_call is None
        if primary_call is not None and primary_call.error is None:
            record = await self._record_hedge_call(primary_call, 1, is_hedge=False, body=body)
            return (
                self._hedge_outcome(
                    body=body,
                    winner=primary_call,
                    loser=None,
                    loser_cancelled=False,
                    request_id=request_id,
                    started=started,
                    started_at=started_at,
                    class_policy=class_policy,
                    candidates=candidates,
                    winner_was_secondary=False,
                    attempts=1,
                ),
                [record],
                None,
                1,
            )
        secondary_task = asyncio.create_task(self._call_provider(secondary, body, request_id))
        tasks = {primary_task, secondary_task}
        results: dict[asyncio.Task[_CallResult], _CallResult] = {}
        winner: _CallResult | None = None
        while tasks and winner is None:
            done, tasks = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                try:
                    result = task.result()
                except asyncio.CancelledError:
                    continue
                results[task] = result
                if result.error is None and winner is None:
                    winner = result
        loser_task: asyncio.Task[_CallResult] | None = None
        loser_cancelled = False
        if winner is not None and tasks:
            loser_task = next(iter(tasks))
            loser_task.cancel()
            loser_cancelled = True
            await asyncio.gather(loser_task, return_exceptions=True)
            results[loser_task] = _CallResult(
                deployment=secondary if loser_task is not primary_task else primary,
                result=None,
                error=None,
                latency_ms=(time.perf_counter() - started) * 1000,
                chaos=False,
            )
        records: list[AttemptRecord] = []
        for task, result in results.items():
            is_secondary = task is secondary_task
            is_hedge = hedge_raced and is_secondary and result.deployment.name == secondary.name
            if result.result is None and result.error is None and result is not winner:
                cancelled_usage = self._failed_attempt_usage(body)
                records.append(
                    AttemptRecord(
                        provider=result.deployment.name,
                        attempt=2 if is_secondary else 1,
                        outcome="cancelled",
                        latency_ms=round(result.latency_ms, 2),
                        is_hedge=is_hedge,
                        detail="hedged loser cancelled after first valid response",
                        model=result.deployment.model,
                        usage=cancelled_usage,
                        cost=estimate_cost(result.deployment, cancelled_usage),
                    )
                )
                UPSTREAM_ATTEMPTS.labels(
                    provider=result.deployment.name, outcome="cancelled", error_class=""
                ).inc()
            else:
                records.append(
                    await self._record_hedge_call(
                        result, 2 if is_secondary else 1, is_hedge=is_hedge, body=body
                    )
                )
        records.sort(key=lambda record: (record.attempt, record.provider))
        if winner is None:
            last_error = next(
                (result.error for result in reversed(list(results.values())) if result.error),
                None,
            )
            return None, records, last_error, len(records)
        winner_was_secondary = winner.deployment.name == secondary.name
        loser_result: _CallResult | None = None
        if loser_task is not None:
            loser_result = results.get(loser_task)
        elif winner_was_secondary:
            loser_result = results.get(primary_task)
        else:
            loser_result = results.get(secondary_task)
        if winner_was_secondary and not hedge_raced:
            # The primary had already failed before the secondary launched. Its
            # cost belongs to retry accounting; there is no concurrent hedge.
            loser_result = None
        return (
            self._hedge_outcome(
                body=body,
                winner=winner,
                loser=loser_result,
                loser_cancelled=loser_cancelled,
                request_id=request_id,
                started=started,
                started_at=started_at,
                class_policy=class_policy,
                candidates=candidates,
                winner_was_secondary=winner_was_secondary,
                attempts=len(records),
            ),
            records,
            None,
            len(records),
        )

    async def _check_budget(
        self,
        session: AsyncSession,
        auth: AuthContext,
        body: ChatCompletionRequest,
        candidates: list[Deployment],
        *,
        attempt_bound: int = 1,
    ) -> BudgetReservation:
        """Reserve a conservative upper bound before any provider call.

        The reservation and the committed request ledger live in PostgreSQL, so a
        Redis flush cannot silently reset spend. The hold is released in the same
        transaction that records the final cost.
        """
        started = mark()
        reservation = await reserve_budget(session, auth, body, candidates, attempt_bound=attempt_bound)
        phase("budget", started)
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
        if outcome.hedge is not None and outcome.hedge.usage.total_tokens > 0:
            TOKENS_TOTAL.labels(
                provider=outcome.hedge.provider, model=outcome.served_model, direction="input"
            ).inc(outcome.hedge.usage.input_tokens)
            TOKENS_TOTAL.labels(
                provider=outcome.hedge.provider, model=outcome.served_model, direction="output"
            ).inc(outcome.hedge.usage.output_tokens)
            if outcome.hedge.cost.usd > 0:
                ESTIMATED_COST.labels(
                    provider=outcome.hedge.provider,
                    model=outcome.served_model,
                    tenant=auth.tenant_name,
                ).inc(outcome.hedge.cost.usd)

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
        persist_started = mark()
        hedge = outcome.hedge
        hedge_input = hedge.usage.input_tokens if hedge else 0
        hedge_output = hedge.usage.output_tokens if hedge else 0
        hedge_cost = hedge.cost.usd if hedge else 0.0
        retry_cost, retry_input, retry_output, retry_total, retry_provider = self._retry_accounting(
            attempt_records,
            hedge_provider=hedge.provider if hedge else None,
            exclude_success=True,
        )
        outcome.retry_cost_usd = retry_cost
        outcome.retry_tokens = retry_total
        combined_cost_source = _combined_cost_source(outcome.cost, hedge.cost if hedge else None)
        if retry_cost > 0:
            # Every retry/failed leg is priced from configured list prices, so a
            # request containing one is an estimate even if the winner reported
            # provider cost or the only hedge leg was free.
            combined_cost_source = "gateway_estimate"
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
            usage_estimated=outcome.usage.estimated
            or bool(hedge and hedge.usage.estimated)
            or retry_cost > 0,
            cost_usd=outcome.cost.usd,
            cost_source=combined_cost_source,
            retry_cost_usd=retry_cost,
            retry_provider=retry_provider,
            retry_input_tokens=retry_input,
            retry_output_tokens=retry_output,
            retry_total_tokens=retry_total,
            # Base token fields stay winner-only (hedge tokens live in hedge_*),
            # so cached input must not exceed the winner's input count either.
            cached_input_tokens=outcome.usage.cached_input_tokens,
            pricing_version=(
                PRICING_VERSION
                if retry_cost > 0 or combined_cost_source == "gateway_estimate"
                else outcome.cost.pricing_version
            ),
            budget_reserved_usd=budget_hold.amount_usd if budget_hold else 0.0,
            hedge_provider=hedge.provider if hedge else None,
            hedge_outcome=hedge.outcome if hedge else None,
            hedge_latency_ms=hedge.latency_ms if hedge else None,
            hedge_cost_usd=hedge_cost,
            hedge_input_tokens=hedge_input,
            hedge_output_tokens=hedge_output,
            hedge_total_tokens=hedge.usage.total_tokens if hedge else 0,
            hedge_cost_source=hedge.cost.source if hedge else None,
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
        write_started = mark()
        # The attempt ledger and routing events carry a real FK to the request on
        # PostgreSQL. Flush the parent row before adding children; otherwise
        # autoflush during budget release attempts to insert them first.
        await session.flush()
        self._add_attempt_ledger(
            session,
            request_id=outcome.request_id,
            tenant_id=auth.tenant_id,
            feature=body.feature,
            request_class=outcome.request_class,
            records=attempt_records,
        )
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
                    is_hedge=attempt.is_hedge,
                    detail=attempt.detail,
                )
            )
        await release_budget(session, budget_hold)
        phase("persist_write", write_started)
        commit_started = mark()
        try:
            await session.commit()
        except Exception:
            await session.rollback()
            log.exception("failed to persist request record", extra={"request_id": outcome.request_id})
        else:
            if budget_hold is not None:
                budget_hold.ids.clear()
                budget_hold.released = True
        phase("persist_commit", commit_started)
        phase("persist", persist_started)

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
        persist_started = mark()
        last_attempted_provider = next(
            (attempt.provider for attempt in reversed(attempt_records) if attempt.outcome != "breaker_open"),
            None,
        )
        retry_cost, retry_input, retry_output, retry_total, retry_provider = self._retry_accounting(
            attempt_records,
            hedge_provider=None,
            exclude_success=False,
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
            cost_usd=0.0,
            cost_source="gateway_estimate" if retry_cost > 0 else "unavailable",
            retry_cost_usd=retry_cost,
            retry_provider=retry_provider,
            retry_input_tokens=retry_input,
            retry_output_tokens=retry_output,
            retry_total_tokens=retry_total,
            pricing_version=PRICING_VERSION if retry_cost > 0 else None,
            budget_reserved_usd=budget_hold.amount_usd if budget_hold else 0.0,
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
        write_started = mark()
        # The attempt ledger and routing events carry a real FK to the request on
        # PostgreSQL. Flush the parent row before adding children; otherwise
        # autoflush during budget release attempts to insert them first.
        await session.flush()
        self._add_attempt_ledger(
            session,
            request_id=request_id,
            tenant_id=auth.tenant_id,
            feature=body.feature,
            request_class=body.request_class.lower(),
            records=attempt_records,
        )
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
                    is_hedge=attempt.is_hedge,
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
        phase("persist_write", write_started)
        commit_started = mark()
        try:
            await session.commit()
        except Exception:
            await session.rollback()
            log.exception("failed to persist failed request record", extra={"request_id": request_id})
        else:
            if budget_hold is not None:
                budget_hold.ids.clear()
                budget_hold.released = True
        phase("persist_commit", commit_started)
        phase("persist", persist_started)

    @staticmethod
    def _attempt_usage(record: AttemptRecord) -> Usage:
        return record.usage or Usage()

    def _retry_accounting(
        self,
        records: list[AttemptRecord],
        *,
        hedge_provider: str | None,
        exclude_success: bool,
    ) -> tuple[float, int, int, int, str | None]:
        cost = 0.0
        input_tokens = 0
        output_tokens = 0
        total_tokens = 0
        providers: set[str] = set()
        for record in records:
            if record.provider == "cache" or record.cost is None:
                continue
            if exclude_success and record.outcome in {"success", "cancelled"}:
                continue
            if hedge_provider is not None and record.provider == hedge_provider:
                continue
            usage = self._attempt_usage(record)
            cost += record.cost.usd
            input_tokens += usage.input_tokens
            output_tokens += usage.output_tokens
            total_tokens += usage.total_tokens
            providers.add(record.provider)
        # A single column cannot truthfully name several providers. Leave it unset;
        # the per-attempt ledger still attributes every failed call exactly.
        provider = next(iter(providers)) if len(providers) == 1 else None
        return cost, input_tokens, output_tokens, total_tokens, provider

    @staticmethod
    def _add_attempt_ledger(
        session: AsyncSession,
        *,
        request_id: str,
        tenant_id: str,
        feature: str | None,
        request_class: str | None,
        records: list[AttemptRecord],
    ) -> None:
        from app.models import ProviderAttempt

        for record in records:
            if record.provider == "cache" or record.attempt <= 0:
                continue
            usage = record.usage or Usage()
            cost = record.cost
            session.add(
                ProviderAttempt(
                    request_id=request_id,
                    tenant_id=tenant_id,
                    feature=feature,
                    request_class=request_class,
                    provider=record.provider,
                    model=record.model,
                    attempt_number=record.attempt,
                    is_hedge=record.is_hedge,
                    outcome=record.outcome,
                    error_class=record.error_class,
                    latency_ms=record.latency_ms,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cached_input_tokens=usage.cached_input_tokens,
                    total_tokens=usage.total_tokens,
                    usage_estimated=usage.estimated,
                    provider_reported_cost_usd=usage.provider_cost_usd,
                    gateway_estimated_cost_usd=cost.gateway_estimated_usd if cost else 0.0,
                    cost_usd=cost.usd if cost else 0.0,
                    cost_source=cost.source if cost else "unavailable",
                    pricing_version=cost.pricing_version if cost else None,
                )
            )

    @staticmethod
    def _preview_request(body: ChatCompletionRequest) -> str:
        for message in body.messages:
            if message.role == "user" and isinstance(message.content, str):
                return redact(message.content)[:500]
        return ""
