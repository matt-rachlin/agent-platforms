from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from time import monotonic, perf_counter
from typing import Any, cast

from punty.domain import ReasoningEffort, RunView
from punty.errors import PolicyDenied
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.hooks.dispatch import (
    HookDispatch,
    HookProducerHealth,
    dispatch_before,
    producer_health,
)
from punty.hooks.models import HookInvocationContext, LifecyclePoint
from punty.models.base import (
    ModelCatalogEntry,
    ModelProvider,
    ModelRequest,
    ModelRequirements,
    ModelResponse,
)
from punty.models.leases import (
    LeaseMode,
    LocalInferenceLeaseManager,
    LocalResourceUnavailable,
)
from punty.models.reasoning import (
    ReasoningConfigurationError,
    validate_reasoning_effort,
)
from punty.models.redaction import redact
from punty.models.routing import (
    BACKOFF_CLASSES,
    CLIENT_REQUEST_CLASSES,
    RETRYABLE_CLASSES,
    AttemptOutcome,
    ModelErrorClass,
    ModelRoutingExhausted,
    RouteAttempt,
    classify_error,
    entry_privacy_class,
    estimated_max_cost_usd,
    fallback_eligibility,
    fallback_permitted,
    normalise_provider_error,
    privacy_permits,
)
from punty.models.tokens import (
    ESTIMATOR_ID,
    OVERESTIMATE_TOLERANCE,
    estimate_request_tokens,
    within_tolerance,
)
from punty.store.base import SqlStore
from punty.workspace.authority import require_active_trusted_workspace


@dataclass(slots=True)
class _AttemptLedger:
    """Attempt numbering and the attempt list, shared across retry cycles.

    A retry cycle is a second walk of the same ranked routes, so its attempts have to
    continue the same numbering and land in the same ledger — otherwise the response's
    ``route_attempts`` would contain two attempts numbered 1 and an operator could not
    tell a retry from a first try.
    """

    attempts: list[RouteAttempt] = field(default_factory=list)
    attempt_number: int = 0


class ModelGateway:
    """The only supported path from runtime code to an inference provider.

    Responsibilities beyond dispatch: it explains the route it chose, records every
    attempt as a canonical event, attributes usage and cost to the run, holds a local
    inference lease for the duration of any local model call, and guarantees that no
    credential reaches an event payload.
    """

    def __init__(
        self,
        store: SqlStore,
        journal: EventJournal,
        leases: LocalInferenceLeaseManager | None = None,
        hooks: HookDispatch | None = None,
        *,
        max_route_retries: int = 2,
        retry_backoff_seconds: float = 1.5,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.store: SqlStore = store
        self.journal = journal
        self.providers: dict[str, ModelProvider] = {}
        self.catalog: list[ModelCatalogEntry] = []
        self.leases = leases if leases is not None else LocalInferenceLeaseManager()
        self.hooks = hooks
        self._provider_failures: dict[str, int] = defaultdict(int)
        self._provider_healthy: dict[str, bool] = {}
        self._residency_cache: dict[str, tuple[float, dict[str, dict[str, int]]]] = {}
        self._residency_ttl = 5.0
        # A retryable refusal — a busy GPU, a daemon that briefly went away — is not a
        # reason to end a run. The gateway absorbs a bounded number of them on the same
        # route before it lets the failure reach the caller.
        self.max_route_retries = max(0, int(max_route_retries))
        self.retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))
        self._sleep = sleep if sleep is not None else asyncio.sleep

    def bind_hook_dispatcher(self, hooks: HookDispatch) -> None:
        self.hooks = hooks

    def hook_producer_health(self) -> list[HookProducerHealth]:
        return [
            producer_health(
                LifecyclePoint.MODEL_BEFORE_ROUTE,
                "ModelGateway.invoke",
                self.hooks,
                unavailable_reason=(
                    "ModelGateway has not been bound to the application Hook authority"
                ),
            )
        ]

    def register_provider(self, provider: ModelProvider) -> None:
        self.providers[provider.name] = provider

    def register_model(self, entry: ModelCatalogEntry) -> None:
        self.catalog = [
            item
            for item in self.catalog
            if not (item.provider == entry.provider and item.model == entry.model)
        ]
        self.catalog.append(entry)

    def list_catalog(self) -> list[ModelCatalogEntry]:
        return sorted(self.catalog, key=lambda item: (item.priority, item.provider, item.model))

    async def health(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for name, provider in sorted(self.providers.items()):
            try:
                result = await provider.health()
            except Exception as exc:  # noqa: BLE001 - health reports, it never raises
                result = {"provider": name, "healthy": False, "error": type(exc).__name__}
            results.append(redact(result))
        return results

    def lease_status(self) -> dict[str, Any]:
        """Operator-facing view of local inference admission control."""
        return self.leases.snapshot()

    # -- routing -------------------------------------------------------------

    def _vram_requirement(self, entry: ModelCatalogEntry) -> int:
        """VRAM this route will occupy, in MiB.

        A catalog entry may declare ``vram_mib: 0`` to state that it uses no
        accelerator at all — the deterministic fake provider, or a CPU-only local
        model. Anything else that is marked local and does *not* declare a footprint
        is charged the conservative default rather than being waved through, because
        an unknown local model is far more likely to load weights onto the GPU than not.
        """
        declared = entry.metadata.get("vram_mib")
        if isinstance(declared, (int, float)) and declared >= 0 and not isinstance(declared, bool):
            return int(declared)
        return self.leases.default_model_vram_mib

    def requires_lease(self, entry: ModelCatalogEntry) -> bool:
        """Whether invoking this route must hold a local inference lease."""
        return entry.local and self._vram_requirement(entry) > 0

    async def _local_residency(
        self, provider: ModelProvider, *, refresh: bool = False
    ) -> dict[str, dict[str, int]]:
        """What the local runtime currently holds, per model.

        Each entry carries ``vram_mib`` (what the lease manager budgets in) and
        ``context_length`` (the window the daemon really loaded, which is not always the
        one we asked for). Answered from the adapter's existing ``health()`` contract —
        no new provider method — and cached briefly, because a health round trip per
        request would be wasteful for something that changes on the scale of minutes.
        """
        cached = self._residency_cache.get(provider.name)
        now = monotonic()
        if not refresh and cached is not None and now - cached[0] <= self._residency_ttl:
            return cached[1]
        try:
            report = await provider.health()
        except Exception:  # noqa: BLE001 - residency is an optimisation, never fatal
            report = {}
        resident: dict[str, dict[str, int]] = {}
        for item in report.get("models_resident", []) or []:
            if not isinstance(item, dict):
                continue
            name = item.get("model")
            if not name:
                continue
            resident[str(name)] = {
                "vram_mib": int(item.get("vram_mib") or 0),
                "context_length": int(item.get("context_length") or 0),
            }
        self._residency_cache[provider.name] = (now, resident)
        return resident

    async def _local_vram_state(self, provider: ModelProvider) -> dict[str, int]:
        """Models the local runtime currently holds in VRAM, mapped to their MiB."""

        return {
            model: facts["vram_mib"]
            for model, facts in (await self._local_residency(provider)).items()
        }

    async def reconcile_loaded_window(
        self, entry: ModelCatalogEntry, provider: ModelProvider, *, refresh: bool = False
    ) -> tuple[ModelCatalogEntry, dict[str, Any] | None]:
        """Correct a route's window from what the daemon *loaded*, not what we asked for.

        Ollama shrinks ``num_ctx`` under VRAM pressure without reporting an error: a
        route asking for 40 960 has been observed running against a runner loaded at
        6 850, and every prompt over that was truncated in silence while ``/api/ps`` said
        so plainly the whole time. Requested size is a wish; loaded size is a fact, and
        the budget has to be built from the fact.

        Call this only *after* an invocation on this route. Before one, a small loaded
        window may simply belong to somebody else's request — ours states its own
        ``num_ctx`` and makes the daemon reload — so reading it early would refuse turns
        the route can serve. Afterwards, the loaded window is the daemon's answer to the
        window we asked for, which is exactly the fact worth keeping.

        The observation is recorded as a cap, not as the route's window, so it moves in
        both directions: a route whose daemon later honours the full request lifts its
        own cap on the next call.
        """

        if not entry.local:
            return entry, None
        residency = await self._local_residency(provider, refresh=refresh)
        facts = residency.get(entry.model)
        if not facts:
            return entry, None
        loaded = facts.get("context_length") or 0
        if loaded <= 0 or loaded == entry.loaded_context_tokens:
            return entry, None
        requested = entry.provider_context_request
        corrected = entry.model_copy(update={"loaded_context_tokens": loaded})
        self.register_model(corrected)
        if loaded >= requested:
            # The daemon honoured the request. Recorded so a previous shrink is lifted,
            # but there is nothing here for an operator to act on.
            return corrected, None
        return corrected, {
            "context_window_corrected": "provider_loaded_less_than_requested",
            "requested_context_tokens": requested,
            "loaded_context_tokens": loaded,
            "context_window_source": corrected.context_window_source,
            "corrected_context_window_tokens": corrected.effective_context_tokens,
        }

    async def _admission_facts(
        self, provider: ModelProvider, entry: ModelCatalogEntry
    ) -> tuple[bool, int]:
        """``(already_resident, reclaimable_mib)`` for a local route.

        Reclaimable memory is what the local runtime holds for *its own* idle models,
        which it will evict to load ours. Counting it is what lets a warm daemon on a
        busy card still serve a new model, without ever counting memory belonging to
        another process.
        """
        resident = await self._local_vram_state(provider)
        if not resident:
            return False, 0
        if entry.model in resident:
            return True, 0
        leased = self.leases.leased_models
        reclaimable = sum(mib for model, mib in resident.items() if model not in leased)
        return False, reclaimable

    def candidates(self, request: ModelRequest) -> list[tuple[ModelCatalogEntry, list[str]]]:
        """Ranked routes that satisfy every hard constraint of the request.

        Filtering is identical for the primary route and for fallbacks: a fallback is
        drawn from this same list, so a privacy or provider restriction cannot be
        escaped by failing over.
        """
        ranked: list[tuple[ModelCatalogEntry, list[str]]] = []
        requirements = request.requirements
        selected_model = request.metadata.get("model_selection")
        for entry in self.catalog:
            reasons: list[str] = []
            model_references = {
                entry.model,
                f"{entry.provider}/{entry.model}",
                f"{entry.provider}:{entry.model}",
            }
            if requirements.model_allow and not (requirements.model_allow & model_references):
                continue
            if selected_model and selected_model != f"{entry.provider}:{entry.model}":
                continue
            if not entry.enabled or not entry.healthy:
                continue
            if request.profile not in entry.profiles:
                continue
            if requirements.local_only and not entry.local:
                continue
            if requirements.provider_allow and entry.provider not in requirements.provider_allow:
                continue
            if entry.provider in requirements.provider_deny:
                continue
            if not requirements.modalities.issubset(entry.modalities):
                continue
            if not requirements.capabilities.issubset(entry.capabilities):
                continue
            if request.reasoning_effort is not None:
                try:
                    validate_reasoning_effort(entry, request.reasoning_effort)
                except ReasoningConfigurationError:
                    continue
            # Eligibility asks whether the model is large enough; the per-request window
            # it is served through is a budgeting concern, handled by
            # ``context_window_fits`` once there is a prompt to measure.
            if entry.advertised_context_tokens < requirements.min_context_tokens:
                continue
            if not privacy_permits(request, entry):
                continue
            if (
                requirements.max_cost_usd is not None
                and estimated_max_cost_usd(request, entry) > requirements.max_cost_usd
            ):
                continue
            reasons.append(f"matches logical profile {request.profile}")
            if entry.local:
                reasons.append("local/private provider, prompt does not leave the host")
            else:
                reasons.append("remote provider")
            reasons.append(
                f"data class {entry_privacy_class(entry)} covers request "
                f"{requirements.privacy_class}"
            )
            reasons.append(f"priority {entry.priority}")
            if request.reasoning_effort is not None:
                reasons.append(f"native reasoning effort {request.reasoning_effort!r} is supported")
            observed_failures = self._provider_failures[entry.provider]
            if observed_failures:
                reasons.append(f"{observed_failures} recent consecutive failure(s) deprioritised")
            ranked.append((entry, reasons))
        ranked.sort(
            key=lambda item: (
                self._provider_failures[item[0].provider],
                item[0].priority,
                item[0].provider,
                item[0].model,
            )
        )
        return ranked

    def planned_route(
        self,
        *,
        profile: str,
        requirements: ModelRequirements | None = None,
        selection: str | None = None,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> ModelCatalogEntry | None:
        """The route :meth:`invoke` would try first, without a prompt in hand.

        Context assembly has to know the window before it can build the prompt that
        would be routed, so this answers from the constraints alone. The synthetic
        request carries no messages, which only affects the cost ceiling — an estimate
        that is a lower bound here and re-checked for real at dispatch.
        """

        probe = ModelRequest(
            request_id="modelreq_route_probe",
            workspace_id="",
            run_id="",
            agent_instance_id="",
            profile=profile,
            messages=[],
            requirements=requirements or ModelRequirements(),
            metadata={"model_selection": selection} if selection else {},
            reasoning_effort=reasoning_effort,
        )
        ranked = self.candidates(probe)
        for entry, _ in ranked:
            if entry.provider in self.providers:
                return entry
        return ranked[0][0] if ranked else None

    def context_window_fits(
        self, entry: ModelCatalogEntry, request: ModelRequest
    ) -> tuple[bool, dict[str, Any]]:
        """Whether ``request``'s prompt can be evaluated whole by ``entry``.

        The provider will not say no. Ollama silently drops the overflow and returns a
        ``prompt_eval_count`` for the part it kept, which is how a turn could lose its
        tool catalog mid-sentence and emit malformed calls. Refusing the route here
        turns that into a recorded routing decision instead.
        """

        window = entry.effective_context_tokens
        estimated = estimate_request_tokens(
            request.messages, request.tools, request.response_schema
        )
        facts = {
            "estimated_prompt_tokens": estimated,
            "context_window_tokens": window,
            "context_window_source": entry.context_window_source,
            "estimator": ESTIMATOR_ID,
        }
        return estimated <= window, facts

    def validate_reasoning_selection(self, selection: str, effort: ReasoningEffort) -> None:
        """Fail clearly before an async turn is queued for an exact model route."""

        entry = next(
            (item for item in self.catalog if f"{item.provider}:{item.model}" == selection),
            None,
        )
        if entry is None:
            raise ReasoningConfigurationError(f"Unknown model route: {selection}")
        validate_reasoning_effort(entry, effort)

    def explain(self, request: ModelRequest) -> dict[str, Any]:
        """Route explanation without invoking anything."""
        ranked = self.candidates(request)
        return {
            "profile": request.profile,
            "requirements": request.requirements.model_dump(mode="json"),
            "fallback_allowed": fallback_permitted(request),
            "candidates": [
                {
                    "provider": entry.provider,
                    "model": entry.model,
                    "local": entry.local,
                    "privacy_class": entry_privacy_class(entry),
                    "priority": entry.priority,
                    "reasons": reasons,
                    "provider_registered": entry.provider in self.providers,
                }
                for entry, reasons in ranked
            ],
            "leases": self.leases.snapshot(),
        }

    # -- events --------------------------------------------------------------

    async def _emit(
        self,
        *,
        kind: str,
        run: RunView,
        request: ModelRequest,
        actor: Actor,
        payload: dict[str, Any],
        correlation_id: str,
    ) -> None:
        """Append a canonical event with the payload unconditionally redacted."""
        await self.journal.append(
            EventAppend(
                event_kind=kind,
                workspace_id=run.workspace_id,
                run_id=run.id,
                agent_instance_id=request.agent_instance_id,
                aggregate=AggregateRef(type="model_request", id=request.request_id),
                actor=actor,
                payload=redact(payload),
                correlation_id=correlation_id,
            )
        )

    async def _record_health(
        self,
        *,
        provider: str,
        healthy: bool,
        run: RunView,
        request: ModelRequest,
        correlation_id: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Emit ``model.health_changed`` only on an actual transition."""
        previous = self._provider_healthy.get(provider)
        if previous == healthy:
            return
        self._provider_healthy[provider] = healthy
        if previous is None and healthy:
            return  # first successful observation is the assumed baseline
        await self._emit(
            kind="model.health_changed",
            run=run,
            request=request,
            actor=Actor(type="system", id="model_gateway"),
            payload={
                "provider": provider,
                "healthy": healthy,
                "previous_healthy": previous,
                **(detail or {}),
            },
            correlation_id=correlation_id,
        )

    # -- invocation ----------------------------------------------------------

    async def invoke(self, request: ModelRequest, correlation_id: str) -> ModelResponse:
        run: RunView = self.store.get_run(request.run_id)
        if request.workspace_id != run.workspace_id:
            raise PolicyDenied("model request workspace is outside the current run")
        require_active_trusted_workspace(
            self.store,
            run.workspace_id,
            operation="model invocation",
        )
        allow_fallback = fallback_permitted(request)
        await dispatch_before(
            self.hooks,
            LifecyclePoint.MODEL_BEFORE_ROUTE,
            HookInvocationContext(
                workspace_id=run.workspace_id,
                run_id=run.id,
                agent_instance_id=request.agent_instance_id,
                actor_type="agent",
                actor_id=request.agent_instance_id,
                correlation_id=correlation_id,
                causation_id=request.request_id,
                payload={
                    "request_id": request.request_id,
                    "profile": request.profile,
                    "message_count": len(request.messages),
                    "tool_count": len(request.tools),
                    "has_response_schema": request.response_schema is not None,
                    "privacy_class": request.requirements.privacy_class,
                    "local_only": request.requirements.local_only,
                    "required_capability_count": len(request.requirements.capabilities),
                    "provider_allow_count": len(request.requirements.provider_allow),
                    "provider_deny_count": len(request.requirements.provider_deny),
                    "model_allow_count": len(request.requirements.model_allow),
                    "fallback_allowed": allow_fallback,
                },
            ),
        )
        require_active_trusted_workspace(
            self.store,
            run.workspace_id,
            operation="model invocation",
        )
        await self._emit(
            kind="model.route_requested",
            run=run,
            request=request,
            actor=Actor(type="agent", id=request.agent_instance_id),
            payload={
                "profile": request.profile,
                "requirements": request.requirements.model_dump(mode="json"),
                "fallback_allowed": allow_fallback,
                "message_count": len(request.messages),
                "has_tools": bool(request.tools),
                "has_response_schema": request.response_schema is not None,
                "reasoning_effort": request.reasoning_effort,
            },
            correlation_id=correlation_id,
        )
        candidates = self.candidates(request)
        if not candidates:
            await self._emit(
                kind="model.request_failed",
                run=run,
                request=request,
                actor=Actor(type="system", id="model_gateway"),
                payload={
                    "error_class": str(ModelErrorClass.POLICY_DENIAL),
                    "detail": "no catalog entry satisfies the request constraints",
                    "route_attempts": [],
                    "reasoning_effort": request.reasoning_effort,
                    "reasoning_detail": (
                        "no enabled route advertises this exact native effort"
                        if request.reasoning_effort is not None
                        else None
                    ),
                },
                correlation_id=correlation_id,
            )
            raise ModelRoutingExhausted(
                "no catalog entry satisfies the request constraints",
                error_class=ModelErrorClass.POLICY_DENIAL,
                profile=request.profile,
                extra={
                    "requirements": request.requirements.model_dump(mode="json"),
                    "reasoning_effort": request.reasoning_effort,
                    "catalog_size": len(self.catalog),
                },
            )

        attempts_state = _AttemptLedger()
        for retry_cycle in range(self.max_route_retries + 1):
            if retry_cycle:
                # Falling over to another route is always tried first, and is the right
                # first move. Only once there is nothing left to fall over *to* is it
                # worth spending wall-clock waiting for this same set of routes to
                # recover. A busy GPU on a single-route deployment is the case that
                # matters: without this, a 120 s lease queue timeout ends the run.
                await self._sleep(self.retry_backoff_seconds * (2 ** (retry_cycle - 1)))
                candidates = self.candidates(request)
            response = await self._try_candidates(
                candidates=candidates,
                request=request,
                run=run,
                correlation_id=correlation_id,
                allow_fallback=allow_fallback,
                ledger=attempts_state,
                retry_cycle=retry_cycle,
            )
            if response is not None:
                response.raw_metadata["route_attempts"] = [
                    item.as_dict() for item in attempts_state.attempts
                ]
                return response
            if not self._should_wait_and_retry(attempts_state.attempts):
                break

        attempts = attempts_state.attempts
        error_class, detail = self._exhaustion_cause(attempts)
        await self._emit(
            kind="model.request_failed",
            run=run,
            request=request,
            actor=Actor(type="system", id="model_gateway"),
            payload={
                "detail": detail,
                "error_class": str(error_class),
                "route_attempts": [item.as_dict() for item in attempts],
            },
            correlation_id=correlation_id,
        )
        raise ModelRoutingExhausted(
            detail,
            error_class=error_class,
            profile=request.profile,
            route_attempts=[item.as_dict() for item in attempts],
        )

    async def _try_candidates(
        self,
        *,
        candidates: list[tuple[ModelCatalogEntry, list[str]]],
        request: ModelRequest,
        run: RunView,
        correlation_id: str,
        allow_fallback: bool,
        ledger: _AttemptLedger,
        retry_cycle: int,
    ) -> ModelResponse | None:
        """Walk the ranked routes once. Returns a response, or ``None`` if all failed.

        Every refusal is appended to ``ledger`` and emitted, so a caller that runs this
        more than once still sees one continuous, correctly numbered attempt ledger.
        """

        attempts = ledger.attempts
        window_refusal: dict[str, Any] | None = None
        for index, (entry, reasons) in enumerate(candidates):
            ledger.attempt_number += 1
            attempt_number = ledger.attempt_number
            is_fallback = index > 0
            if retry_cycle:
                reasons = [*reasons, f"retry cycle {retry_cycle} after a retryable refusal"]

            if is_fallback and not allow_fallback:
                attempts.append(
                    RouteAttempt(
                        attempt=attempt_number,
                        provider=entry.provider,
                        model=entry.model,
                        outcome=AttemptOutcome.SKIPPED,
                        reasons=reasons,
                        detail={"skip_reason": "fallback_not_permitted_by_request_policy"},
                    )
                )
                break

            eligible, refusal = fallback_eligibility(request, entry)
            if not eligible:
                attempts.append(
                    RouteAttempt(
                        attempt=attempt_number,
                        provider=entry.provider,
                        model=entry.model,
                        outcome=AttemptOutcome.SKIPPED,
                        reasons=reasons,
                        detail={"skip_reason": refusal},
                    )
                )
                await self._emit(
                    kind="model.request_failed",
                    run=run,
                    request=request,
                    actor=Actor(type="system", id="model_gateway"),
                    payload={
                        "provider": entry.provider,
                        "model": entry.model,
                        "attempt": attempt_number,
                        "error_class": str(ModelErrorClass.POLICY_DENIAL),
                        "detail": refusal,
                    },
                    correlation_id=correlation_id,
                )
                continue

            provider = self.providers.get(entry.provider)
            if provider is None:
                attempts.append(
                    RouteAttempt(
                        attempt=attempt_number,
                        provider=entry.provider,
                        model=entry.model,
                        outcome=AttemptOutcome.SKIPPED,
                        reasons=reasons,
                        detail={"skip_reason": "provider_adapter_not_registered"},
                    )
                )
                continue

            if window_refusal is not None:
                escalation = self._window_fallback_refusal(request, window_refusal, entry)
                if escalation is not None:
                    # A prompt that overflowed a private or free route must not reach a
                    # remote or paid one just because it was too big. That is the same
                    # escape a fallback is forbidden from taking, arriving by a different
                    # door.
                    attempts.append(
                        RouteAttempt(
                            attempt=attempt_number,
                            provider=entry.provider,
                            model=entry.model,
                            outcome=AttemptOutcome.SKIPPED,
                            reasons=reasons,
                            detail={"skip_reason": escalation, **window_refusal},
                        )
                    )
                    await self._emit(
                        kind="model.request_failed",
                        run=run,
                        request=request,
                        actor=Actor(type="system", id="model_gateway"),
                        payload={
                            "provider": entry.provider,
                            "model": entry.model,
                            "attempt": attempt_number,
                            "error_class": str(ModelErrorClass.POLICY_DENIAL),
                            "detail": escalation,
                            **window_refusal,
                        },
                        correlation_id=correlation_id,
                    )
                    continue

            # Any cap a previous call on this route learned from ``/api/ps`` is already
            # on the entry, so the fits check below is measured against what the daemon
            # really served rather than what the route asked for.
            if entry.loaded_context_tokens:
                reasons = [
                    *reasons,
                    f"provider last loaded {entry.loaded_context_tokens} tokens for this model",
                ]

            fits, window_facts = self.context_window_fits(entry, request)
            if not fits:
                window_refusal = {
                    "window_refused_provider": entry.provider,
                    "window_refused_model": entry.model,
                    "window_refused_local": entry.local,
                    "window_refused_privacy_class": entry_privacy_class(entry),
                    "window_refused_estimated_cost_usd": estimated_max_cost_usd(request, entry),
                }
                # The prompt was budgeted against some route's window; this one is
                # smaller. Sending it anyway would be answered by a truncated prompt
                # rather than an error, so the route is refused and said so.
                attempts.append(
                    RouteAttempt(
                        attempt=attempt_number,
                        provider=entry.provider,
                        model=entry.model,
                        outcome=AttemptOutcome.SKIPPED,
                        reasons=reasons,
                        detail={"skip_reason": "context_window_exceeded", **window_facts},
                    )
                )
                await self._emit(
                    kind="model.request_failed",
                    run=run,
                    request=request,
                    actor=Actor(type="system", id="model_gateway"),
                    payload={
                        "provider": entry.provider,
                        "model": entry.model,
                        "attempt": attempt_number,
                        "error_class": str(ModelErrorClass.POLICY_DENIAL),
                        "detail": (
                            "prompt exceeds this route's context window; refusing rather "
                            "than letting the provider truncate it"
                        ),
                        **window_facts,
                    },
                    correlation_id=correlation_id,
                )
                continue

            if is_fallback:
                await self._emit(
                    kind="model.fallback_started",
                    run=run,
                    request=request,
                    actor=Actor(type="system", id="model_gateway"),
                    payload={
                        "attempt": attempt_number,
                        "provider": entry.provider,
                        "model": entry.model,
                        "previous_attempts": [item.as_dict() for item in attempts],
                    },
                    correlation_id=correlation_id,
                )

            await self._emit(
                kind="model.route_selected",
                run=run,
                request=request,
                actor=Actor(type="system", id="model_gateway"),
                payload={
                    "provider": entry.provider,
                    "model": entry.model,
                    "local": entry.local,
                    "privacy_class": entry_privacy_class(entry),
                    "reasons": reasons,
                    "attempt": attempt_number,
                    "is_fallback": is_fallback,
                    "reasoning_effort": request.reasoning_effort,
                    "reasoning_control": entry.metadata.get("reasoning_control"),
                    "reasoning_source": entry.metadata.get("reasoning_source"),
                },
                correlation_id=correlation_id,
            )

            response = await self._attempt(
                entry=entry,
                provider=provider,
                request=request,
                run=run,
                correlation_id=correlation_id,
                attempt_number=attempt_number,
                reasons=reasons,
                attempts=attempts,
            )
            if response is not None:
                return response

            last = attempts[-1]
            if last.error_class is not None and last.error_class not in RETRYABLE_CLASSES:
                break
        return None

    def _should_wait_and_retry(self, attempts: list[RouteAttempt]) -> bool:
        """Whether waiting is the right response to how this cycle ended.

        A local lease refusal is not one condition but two, and they want opposite
        treatment. ``queue_timeout`` means the request *did* wait its turn and the wait
        ran out — retrying is the whole point, and not retrying is what let a busy GPU
        end a run. ``concurrency_limit`` and ``queued_behind`` come from a deployment
        configured in ``refuse`` mode, which is an operator saying "do not wait, go
        somewhere else"; converting that into a wait here would quietly repeal the
        setting.
        """

        error_class, _ = self._exhaustion_cause(attempts)
        if error_class not in BACKOFF_CLASSES:
            return False
        if error_class is not ModelErrorClass.LOCAL_RESOURCE_UNAVAILABLE:
            return True
        for attempt in reversed(attempts):
            if attempt.error_class is ModelErrorClass.LOCAL_RESOURCE_UNAVAILABLE:
                return bool(attempt.detail.get("reason") == "queue_timeout")
        return False

    @staticmethod
    def _exhaustion_cause(attempts: list[RouteAttempt]) -> tuple[ModelErrorClass, str]:
        """The class and message a caller should be told when every route is gone.

        The last attempt that actually reached a provider is the informative one. When
        nothing did — every candidate was skipped by policy, an unregistered adapter, or
        a window refusal — the cause is that policy, not a phantom provider fault, and
        saying ``transient_provider`` there sends an operator to look at a healthy
        daemon.
        """

        for attempt in reversed(attempts):
            if attempt.outcome in (AttemptOutcome.FAILED, AttemptOutcome.REFUSED):
                return (
                    attempt.error_class or ModelErrorClass.UNKNOWN,
                    (
                        f"{attempt.provider}/{attempt.model} "
                        f"{attempt.outcome}: {attempt.error_message or 'no detail reported'}"
                    ),
                )
        for attempt in reversed(attempts):
            if attempt.outcome is AttemptOutcome.SKIPPED:
                reason = attempt.detail.get("skip_reason", "route was skipped")
                return (
                    ModelErrorClass.POLICY_DENIAL,
                    f"{attempt.provider}/{attempt.model} skipped: {reason}",
                )
        return ModelErrorClass.POLICY_DENIAL, "no candidate route was attempted"

    def _window_fallback_refusal(
        self,
        request: ModelRequest,
        window_refusal: dict[str, Any],
        entry: ModelCatalogEntry,
    ) -> str | None:
        """Why this route may not inherit a prompt another route refused on size.

        Privacy and cost restrictions are enforced against a *fallback*; a route refused
        for window size falls through the same door and must meet the same bar. Without
        this, an oversized prompt on a ``workspace``-class request silently leaves a
        local model for a hosted one — the request never asked to go off-host, it merely
        got too long. An operator who does want that states it.
        """

        if request.metadata.get("window_fallback_allowed"):
            return None
        if window_refusal.get("window_refused_local") and not entry.local:
            return (
                "context_window_fallback_would_leave_the_host: the route that could not "
                "hold this prompt was local, and a size refusal is not a licence to send "
                "the prompt to a remote provider"
            )
        refused_cost = float(window_refusal.get("window_refused_estimated_cost_usd") or 0.0)
        if estimated_max_cost_usd(request, entry) > refused_cost:
            return (
                "context_window_fallback_would_increase_cost: the route that could not "
                "hold this prompt was cheaper, and a size refusal is not a licence to "
                "spend more"
            )
        return None

    def _prompt_accounting(
        self, entry: ModelCatalogEntry, request: ModelRequest, response: ModelResponse
    ) -> dict[str, Any]:
        """Reconcile the estimated prompt against the tokens the provider evaluated.

        Providers that report ``input_tokens`` report ground truth. Comparing it to the
        estimate the budget was built from is the only way the harness can tell that a
        prompt was cut before the model read it — the condition that let a 15 280-token
        manifest sit next to a 2 050-token wire prompt without a single failing check.
        """

        estimated = estimate_request_tokens(
            request.messages, request.tools, request.response_schema
        )
        actual = response.usage.input_tokens
        window = entry.effective_context_tokens
        accounting: dict[str, Any] = {
            "estimated_prompt_tokens": estimated,
            "context_window_tokens": window,
            "context_window_source": entry.context_window_source,
            "estimator": ESTIMATOR_ID,
        }
        if actual <= 0:
            # Not every provider reports prompt tokens; absence is not evidence.
            accounting["prompt_accounting_status"] = "provider_reported_no_input_tokens"
            return accounting
        accounting["estimate_error_pct"] = round(100 * (estimated - actual) / actual, 1)
        if actual > window:
            accounting["prompt_accounting_status"] = "window_exceeded"
        elif not within_tolerance(estimated, actual):
            # Far fewer tokens evaluated than were sent: the provider kept part of the
            # prompt. That is a defect in budgeting, not an acceptable fallback.
            accounting["prompt_accounting_status"] = (
                "provider_truncation_suspected" if actual < estimated else "estimate_below_actual"
            )
        else:
            accounting["prompt_accounting_status"] = "within_tolerance"
        return accounting

    @staticmethod
    def _attribute_cost(entry: ModelCatalogEntry, response: ModelResponse) -> dict[str, Any]:
        """Price this call from the catalog and say which basis produced the number.

        ``ollama-cloud`` calls were recorded at ``estimated_cost_usd: 0.0`` on prompts
        of nine thousand tokens, so ``budget_usd`` could never bind on hosted spend. The
        immediate cause is that the route carries no rates; the deeper one is that a
        zero was indistinguishable from a free local call.

        The catalog is therefore authoritative whenever it states rates. An adapter that
        reports a figure of its own — a hosted API returning what it actually billed —
        is still believed when the catalog is silent, because that is better evidence
        than nothing. Only when neither has anything to say is the call recorded as
        ``unpriced_remote_route``, with the tokens that went unpriced named, so hosted
        spend is never invisible.
        """

        usage = response.usage
        priced = entry.cost_input_per_million > 0 or entry.cost_output_per_million > 0
        if priced:
            usage.estimated_cost_usd = (
                usage.input_tokens * entry.cost_input_per_million / 1_000_000
                + usage.output_tokens * entry.cost_output_per_million / 1_000_000
            )
            basis = "catalog_rates"
        elif usage.estimated_cost_usd > 0:
            basis = "provider_reported"
        elif entry.local:
            usage.estimated_cost_usd = 0.0
            basis = "local_route_no_marginal_cost"
        else:
            # No rates and no adapter figure. The tokens are real spend somewhere, so
            # they are named rather than rounded to free.
            usage.estimated_cost_usd = 0.0
            basis = "unpriced_remote_route"
        return {
            "cost_basis": basis,
            "cost_input_per_million": entry.cost_input_per_million,
            "cost_output_per_million": entry.cost_output_per_million,
            "unpriced_billable_tokens": (
                usage.total_tokens if basis == "unpriced_remote_route" else 0
            ),
        }

    def _learn_context_slots(
        self, entry: ModelCatalogEntry, request: ModelRequest, response: ModelResponse
    ) -> int | None:
        """Correct a route's usable window from evidence that it was truncated.

        A provider that divides its loaded window between sequences gives one request a
        clean fraction of it. When the tokens actually evaluated land on
        ``requested / k`` for a small integer ``k`` — and we demonstrably sent more than
        that — the route's window is that fraction, not the whole thing.

        The proof that "we sent more than that" is the estimate, and it has to be a
        *lower* bound to be worth anything: the estimator can run
        :data:`~punty.models.tokens.OVERESTIMATE_TOLERANCE` high, so the smallest
        prompt consistent with an estimate of ``E`` is ``E / (1 + tolerance)``. Only when
        that floor still exceeds what the provider evaluated has truncation actually been
        demonstrated.

        This is where the previous implementation could not fire. It was gated behind
        :func:`~punty.models.tokens.within_tolerance` at a tolerance of 0.85,
        which needs an estimate above ``0.925 x window`` to call a halving suspicious —
        while the budget caps every estimate at ``window / 1.1 = 0.909 x window``. The
        threshold sat above the ceiling, so a two-slot daemon truncated every prompt and
        was certified ``within_tolerance`` each time. Recalibrating the estimator and
        tightening the tolerance to 0.38 puts the threshold at ``0.69 x window``, which a
        budgeted prompt does reach — confirmed against a live 2-slot daemon, where an
        estimate of 28 877 against a ``prompt_eval_count`` of 20 301 correctly yielded
        ``context_slots = 2``.

        Only the conservative direction is ever applied: this can shrink a route's
        assumed window, never grow it.
        """

        requested = entry.provider_context_request
        actual = response.usage.input_tokens
        if requested <= 0 or actual <= 0 or actual >= requested:
            return None
        estimated = estimate_request_tokens(
            request.messages, request.tools, request.response_schema
        )
        if estimated / (1 + OVERESTIMATE_TOLERANCE) <= actual:
            # The prompt may genuinely have been this small. Nothing is proved.
            return None
        ratio = requested / actual
        candidate = round(ratio)
        if candidate < 2 or candidate > 16:
            return None
        if abs(ratio - candidate) / candidate > 0.02:
            # Not a clean division: something else shortened the prompt.
            return None
        if candidate <= entry.context_slots:
            return None
        return candidate

    async def _attempt(
        self,
        *,
        entry: ModelCatalogEntry,
        provider: ModelProvider,
        request: ModelRequest,
        run: RunView,
        correlation_id: str,
        attempt_number: int,
        reasons: list[str],
        attempts: list[RouteAttempt],
        retry_of: dict[str, Any] | None = None,
    ) -> ModelResponse | None:
        """Run one route. Returns the response, or ``None`` after recording a failure.

        A local route holds an inference lease for exactly the duration of the
        provider call. Lease refusal is recorded as an attempt in its own right —
        it is a real routing outcome, not an absence of one.
        """
        grant = None
        started = perf_counter()
        if self.requires_lease(entry):
            try:
                already_resident, reclaimable_mib = await self._admission_facts(provider, entry)
                grant = await self.leases.acquire(
                    provider=entry.provider,
                    model=entry.model,
                    vram_mib=self._vram_requirement(entry),
                    already_resident=already_resident,
                    reclaimable_mib=reclaimable_mib,
                )
            except LocalResourceUnavailable as exc:
                latency_ms = int((perf_counter() - started) * 1000)
                detail = dict(exc.extra or {})
                attempts.append(
                    RouteAttempt(
                        attempt=attempt_number,
                        provider=entry.provider,
                        model=entry.model,
                        outcome=AttemptOutcome.REFUSED,
                        latency_ms=latency_ms,
                        error_class=ModelErrorClass.LOCAL_RESOURCE_UNAVAILABLE,
                        error_message=exc.detail,
                        reasons=reasons,
                        detail=detail,
                    )
                )
                # A capacity refusal is a throttle, not a provider defect: it must not
                # count against provider health.
                await self._emit(
                    kind="model.rate_limited",
                    run=run,
                    request=request,
                    actor=Actor(type="system", id="model_gateway"),
                    payload={
                        "provider": entry.provider,
                        "model": entry.model,
                        "attempt": attempt_number,
                        "scope": "local_inference_lease",
                        "error_class": str(ModelErrorClass.LOCAL_RESOURCE_UNAVAILABLE),
                        **detail,
                    },
                    correlation_id=correlation_id,
                )
                await self._emit(
                    kind="model.request_failed",
                    run=run,
                    request=request,
                    actor=Actor(type="system", id="model_gateway"),
                    payload={
                        "provider": entry.provider,
                        "model": entry.model,
                        "attempt": attempt_number,
                        "error_class": str(ModelErrorClass.LOCAL_RESOURCE_UNAVAILABLE),
                        "detail": exc.detail,
                        "latency_ms": latency_ms,
                    },
                    correlation_id=correlation_id,
                )
                return None

        await self._emit(
            kind="model.request_started",
            run=run,
            request=request,
            actor=Actor(type="system", id="model_gateway"),
            payload={
                "provider": entry.provider,
                "model": entry.model,
                "attempt": attempt_number,
                "lease": grant.as_dict() if grant else None,
                "reasoning_effort": request.reasoning_effort,
                "reasoning_control": entry.metadata.get("reasoning_control"),
                "reasoning_source": entry.metadata.get("reasoning_source"),
                **(retry_of or {}),
            },
            correlation_id=correlation_id,
        )

        started = perf_counter()
        try:
            response = await provider.invoke(entry, request)
        except BaseException as exc:  # noqa: BLE001 - normalised and re-raised below
            latency_ms = int((perf_counter() - started) * 1000)
            error_class = classify_error(exc)
            if error_class is ModelErrorClass.CANCELLATION:
                await self._emit(
                    kind="model.request_cancelled",
                    run=run,
                    request=request,
                    actor=Actor(type="system", id="model_gateway"),
                    payload={
                        "provider": entry.provider,
                        "model": entry.model,
                        "attempt": attempt_number,
                        "latency_ms": latency_ms,
                    },
                    correlation_id=correlation_id,
                )
                raise
            normalised = normalise_provider_error(entry.provider, exc)
            # A 4xx caused by our own payload says nothing about the route's health.
            provider_at_fault = error_class not in CLIENT_REQUEST_CLASSES
            if provider_at_fault:
                self._provider_failures[entry.provider] += 1
            attempts.append(
                RouteAttempt(
                    attempt=attempt_number,
                    provider=entry.provider,
                    model=entry.model,
                    outcome=AttemptOutcome.FAILED,
                    latency_ms=latency_ms,
                    error_class=error_class,
                    error_message=normalised.safe_message,
                    reasons=reasons,
                    detail={"status_code": normalised.status_code},
                )
            )
            if error_class is ModelErrorClass.RATE_LIMITED:
                await self._emit(
                    kind="model.rate_limited",
                    run=run,
                    request=request,
                    actor=Actor(type="provider", id=entry.provider),
                    payload={
                        "provider": entry.provider,
                        "model": entry.model,
                        "attempt": attempt_number,
                        "scope": "provider",
                        "status_code": normalised.status_code,
                    },
                    correlation_id=correlation_id,
                )
            await self._emit(
                kind="model.request_failed",
                run=run,
                request=request,
                actor=Actor(type="provider", id=entry.provider),
                payload={
                    "provider": entry.provider,
                    "model": entry.model,
                    "attempt": attempt_number,
                    "error_class": str(error_class),
                    "error_type": type(exc).__name__,
                    "error_message": normalised.safe_message,
                    "status_code": normalised.status_code,
                    "latency_ms": latency_ms,
                },
                correlation_id=correlation_id,
            )
            if provider_at_fault:
                await self._record_health(
                    provider=entry.provider,
                    healthy=False,
                    run=run,
                    request=request,
                    correlation_id=correlation_id,
                    detail={
                        "consecutive_failures": self._provider_failures[entry.provider],
                        "error_class": str(error_class),
                    },
                )
            return None
        finally:
            if grant is not None:
                await self.leases.release(grant)

        latency_ms = response.latency_ms or int((perf_counter() - started) * 1000)
        response.latency_ms = latency_ms
        response.route_explanation = reasons
        # Cost is the catalog's business, not the adapter's. An adapter that computes it
        # from the same entry gets the same answer; one that forgets, or that has no
        # rates to hand, silently reports a hosted call as free and ``budget_usd`` never
        # moves. Recomputing here makes the catalog the single source of the number.
        cost = self._attribute_cost(entry, response)
        accounting = self._prompt_accounting(entry, request, response)
        accounting.update(cost)
        if accounting.get("prompt_accounting_status") == "provider_truncation_suspected":
            learned = self._learn_context_slots(entry, request, response)
            if learned is not None:
                corrected = entry.model_copy(
                    update={
                        "discovered_context_tokens": entry.provider_context_request,
                        "context_slots": learned,
                    }
                )
                self.register_model(corrected)
                entry = corrected
                accounting["context_slots_corrected_to"] = learned
                accounting["corrected_context_window_tokens"] = corrected.effective_context_tokens
        # The load happened during this call, so what the daemon settled on is only
        # observable now. Reading it here is what stops the *next* turn on this route
        # from being budgeted against a window that no longer exists.
        entry, loaded_correction = await self.reconcile_loaded_window(entry, provider, refresh=True)
        if loaded_correction is not None:
            accounting.update(loaded_correction)
        response.raw_metadata["prompt_accounting"] = accounting
        if grant is not None:
            response.raw_metadata["lease"] = grant.as_dict()
        response.raw_metadata = cast(dict[str, Any], redact(response.raw_metadata))
        self._provider_failures[entry.provider] = 0
        self.store.add_run_cost(run.id, response.usage.estimated_cost_usd)
        attempts.append(
            RouteAttempt(
                attempt=attempt_number,
                provider=entry.provider,
                model=entry.model,
                outcome=AttemptOutcome.SUCCEEDED,
                latency_ms=latency_ms,
                reasons=reasons,
            )
        )
        completed_payload = response.model_dump(mode="json")
        completed_payload["attempt"] = attempt_number
        completed_payload["reasoning_effort"] = request.reasoning_effort
        completed_payload["reasoning_control"] = entry.metadata.get("reasoning_control")
        completed_payload["reasoning_source"] = entry.metadata.get("reasoning_source")
        await self._emit(
            kind="model.request_completed",
            run=run,
            request=request,
            actor=Actor(type="provider", id=entry.provider),
            payload=completed_payload,
            correlation_id=correlation_id,
        )
        await self._emit(
            kind="model.usage_recorded",
            run=run,
            request=request,
            actor=Actor(type="system", id="model_gateway"),
            payload={
                # Usage is attributed to the run, the agent instance, and the model
                # request, not merely to the provider.
                "request_id": request.request_id,
                "run_id": run.id,
                "agent_instance_id": request.agent_instance_id,
                "provider": entry.provider,
                "model": entry.model,
                "local": entry.local,
                "latency_ms": latency_ms,
                **response.usage.model_dump(mode="json"),
                # What the prompt was estimated to cost against what the provider says
                # it did. Without this pair, an estimate and a truncated wire prompt
                # can disagree for months and nothing in the journal shows it.
                **accounting,
            },
            correlation_id=correlation_id,
        )
        await self._record_health(
            provider=entry.provider,
            healthy=True,
            run=run,
            request=request,
            correlation_id=correlation_id,
        )
        return response


__all__ = ["ModelGateway", "LeaseMode", "LocalInferenceLeaseManager"]
