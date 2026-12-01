"""Route attempts, error classification, and fallback eligibility.

Section 9 of the Model Gateway specification permits a fallback only when the
request policy allows it *and* the privacy, capability, and cost constraints of the
original request still hold for the replacement route. Those checks live here so
that they are testable independently of the gateway's event plumbing, and so that a
future adapter cannot accidentally relax them by taking a different code path.

Every attempt — successful, failed, refused before it ever reached a provider — is
represented by a :class:`RouteAttempt`. The gateway emits one canonical event per
attempt and additionally carries the full ledger on the returned response.
"""

from __future__ import annotations

import asyncio
import json
from enum import StrEnum
from typing import Any, Final

import httpx

from punty.errors import PuntyError
from punty.models.base import ModelCatalogEntry, ModelRequest
from punty.models.leases import LocalResourceUnavailable
from punty.models.redaction import redact, redact_text


class ModelErrorClass(StrEnum):
    """Normalised error classes from specification section 9.

    ``LOCAL_RESOURCE_UNAVAILABLE`` is an additional class covering GPU/VRAM lease
    refusal. It is a payload discriminator, not an event kind, so it introduces no
    new vocabulary.
    """

    TRANSIENT_PROVIDER = "transient_provider"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    OVERLOADED = "overloaded"
    INVALID_REQUEST = "invalid_request"
    POLICY_DENIAL = "policy_denial"
    CONTENT_POLICY = "content_policy"
    CONTEXT_OVERFLOW = "context_overflow"
    SCHEMA_VALIDATION = "schema_validation"
    CANCELLATION = "cancellation"
    LOCAL_RESOURCE_UNAVAILABLE = "local_resource_unavailable"
    UNKNOWN = "unknown"


#: Error classes worth trying a different route for. Anything else is a property of
#: the request itself and will fail identically everywhere.
RETRYABLE_CLASSES: Final[frozenset[ModelErrorClass]] = frozenset(
    {
        ModelErrorClass.TRANSIENT_PROVIDER,
        ModelErrorClass.RATE_LIMITED,
        ModelErrorClass.TIMEOUT,
        ModelErrorClass.OVERLOADED,
        ModelErrorClass.LOCAL_RESOURCE_UNAVAILABLE,
        ModelErrorClass.CONTEXT_OVERFLOW,
        ModelErrorClass.UNKNOWN,
    }
)

#: Failures where the *same* route may succeed if it is simply attempted again later:
#: a GPU that is busy now, a provider that is throttling or overloaded now. These are
#: the only classes worth spending wall-clock on, and they are the ones that must not
#: end a run — a 120 s local-lease queue timeout on a single-route deployment is a
#: reason to wait, not a reason to fail the run. Everything else in
#: :data:`RETRYABLE_CLASSES` is worth trying a *different* route for but not worth
#: re-attempting the same one.
BACKOFF_CLASSES: Final[frozenset[ModelErrorClass]] = frozenset(
    {
        ModelErrorClass.LOCAL_RESOURCE_UNAVAILABLE,
        ModelErrorClass.RATE_LIMITED,
        ModelErrorClass.OVERLOADED,
        ModelErrorClass.TIMEOUT,
    }
)

#: Failures that are properties of the request the harness sent, not of the route's
#: health. A malformed body returns 4xx from a perfectly healthy provider, so counting
#: one as a provider failure emits a false ``model.health_changed`` and deprioritises
#: that route for every other run on the box.
CLIENT_REQUEST_CLASSES: Final[frozenset[ModelErrorClass]] = frozenset(
    {
        ModelErrorClass.INVALID_REQUEST,
        ModelErrorClass.SCHEMA_VALIDATION,
        ModelErrorClass.CONTENT_POLICY,
    }
)

#: Ordered least- to most-sensitive, matching schemas/model-policy.schema.json.
PRIVACY_ORDER: Final[dict[str, int]] = {
    "public": 0,
    "workspace": 1,
    "sensitive": 2,
    "restricted": 3,
}


def entry_privacy_class(entry: ModelCatalogEntry) -> str:
    """The most sensitive data class a catalog entry is cleared to receive.

    Local models default to ``restricted`` because the prompt never leaves the host.
    Remote models default to ``workspace``; an operator must state a higher clearance
    explicitly in catalog metadata rather than inheriting one.
    """
    declared = entry.metadata.get("privacy_class")
    if isinstance(declared, str) and declared in PRIVACY_ORDER:
        return declared
    return "restricted" if entry.local else "workspace"


def privacy_permits(request: ModelRequest, entry: ModelCatalogEntry) -> bool:
    requested = request.requirements.privacy_class
    if requested not in PRIVACY_ORDER:
        # Unknown class: treat as the most sensitive rather than the least.
        return entry.local
    return PRIVACY_ORDER[requested] <= PRIVACY_ORDER[entry_privacy_class(entry)]


def estimated_max_cost_usd(request: ModelRequest, entry: ModelCatalogEntry) -> float:
    """A cheap upper-bound cost estimate used for pre-flight ceiling checks.

    Input tokens are estimated from the prompt at four characters per token; output is
    bounded by the caller's declared ``max_output_tokens`` hint, defaulting to 1024.
    """
    prompt_chars = sum(len(message.content) for message in request.messages)
    input_tokens = max(1, prompt_chars // 4)
    hint = request.metadata.get("max_output_tokens")
    output_tokens = int(hint) if isinstance(hint, (int, float)) and hint > 0 else 1024
    return (
        input_tokens * entry.cost_input_per_million / 1_000_000
        + output_tokens * entry.cost_output_per_million / 1_000_000
    )


def fallback_permitted(request: ModelRequest) -> bool:
    """Whether the request policy allows trying another route at all."""
    value = request.metadata.get("fallback_allowed")
    return True if value is None else bool(value)


def structured_output_compatible(request: ModelRequest, entry: ModelCatalogEntry) -> bool:
    """A fallback route must still be able to honour the request's output contract."""
    if request.response_schema and "structured_output" not in entry.capabilities:
        return False
    return not (request.tools and "tools" not in entry.capabilities)


def fallback_eligibility(
    request: ModelRequest, entry: ModelCatalogEntry
) -> tuple[bool, str | None]:
    """Return ``(eligible, refusal_reason)`` for using ``entry`` as a fallback route.

    These are the four conditions listed in specification section 9. They are checked
    again at fallback time, not only during initial candidate filtering, so a route
    can never be reached by a path that skipped them.
    """
    if request.requirements.local_only and not entry.local:
        return False, "local_only_request_cannot_use_remote_route"
    if (
        request.requirements.provider_allow
        and entry.provider not in request.requirements.provider_allow
    ):
        return False, "provider_not_in_allow_list"
    if entry.provider in request.requirements.provider_deny:
        return False, "provider_in_deny_list"
    if not privacy_permits(request, entry):
        return False, (
            f"privacy_class_{request.requirements.privacy_class}_exceeds_route_clearance_"
            f"{entry_privacy_class(entry)}"
        )
    if not structured_output_compatible(request, entry):
        return False, "structured_output_or_tool_capability_missing"
    ceiling = request.requirements.max_cost_usd
    if ceiling is not None and estimated_max_cost_usd(request, entry) > ceiling:
        return False, "estimated_cost_exceeds_ceiling"
    return True, None


def classify_error(exc: BaseException) -> ModelErrorClass:
    """Map a provider exception onto a normalised error class."""
    if isinstance(exc, asyncio.CancelledError):
        return ModelErrorClass.CANCELLATION
    if isinstance(exc, LocalResourceUnavailable):
        return ModelErrorClass.LOCAL_RESOURCE_UNAVAILABLE
    if isinstance(exc, ProviderCallError):
        return exc.error_class
    if isinstance(exc, httpx.TimeoutException):
        return ModelErrorClass.TIMEOUT
    if isinstance(exc, httpx.HTTPStatusError):
        return classify_status(exc.response.status_code)
    if isinstance(exc, httpx.TransportError):
        return ModelErrorClass.TRANSIENT_PROVIDER
    if isinstance(exc, (json.JSONDecodeError, KeyError, ValueError, TypeError)):
        return ModelErrorClass.SCHEMA_VALIDATION
    return ModelErrorClass.UNKNOWN


def classify_status(status_code: int) -> ModelErrorClass:
    if status_code == 429:
        return ModelErrorClass.RATE_LIMITED
    if status_code in (408, 504):
        return ModelErrorClass.TIMEOUT
    if status_code in (502, 503, 529):
        return ModelErrorClass.OVERLOADED
    if status_code in (401, 403):
        return ModelErrorClass.POLICY_DENIAL
    if status_code == 413:
        return ModelErrorClass.CONTEXT_OVERFLOW
    if status_code == 422:
        return ModelErrorClass.SCHEMA_VALIDATION
    if 400 <= status_code < 500:
        return ModelErrorClass.INVALID_REQUEST
    if status_code >= 500:
        return ModelErrorClass.TRANSIENT_PROVIDER
    return ModelErrorClass.UNKNOWN


class ProviderCallError(RuntimeError):
    """A provider failure normalised and stripped of credentials.

    Adapters raise this instead of letting a raw transport exception escape, because
    a raw exception's string form can contain the request URL — and a URL can carry
    userinfo or an ``api_key`` query parameter.
    """

    def __init__(
        self,
        provider: str,
        error_class: ModelErrorClass,
        message: str,
        *,
        status_code: int | None = None,
    ) -> None:
        self.provider = provider
        self.error_class = error_class
        self.status_code = status_code
        self.safe_message = redact_text(message)
        super().__init__(f"{provider}: {error_class}: {self.safe_message}")


def normalise_provider_error(provider: str, exc: BaseException) -> ProviderCallError:
    """Wrap any adapter exception into a redacted :class:`ProviderCallError`."""
    if isinstance(exc, ProviderCallError):
        return exc
    error_class = classify_error(exc)
    status_code: int | None = None
    detail = f"{type(exc).__name__}: {exc}"
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        try:
            body = exc.response.text[:500]
        except Exception:  # noqa: BLE001 - a body we cannot read must not mask the error
            body = ""
        detail = f"HTTP {status_code}: {body}"
    return ProviderCallError(provider, error_class, detail, status_code=status_code)


class ModelRoutingExhausted(PuntyError, RuntimeError):
    """No route could serve a request, carrying *why* rather than only *that*.

    The gateway already classifies every refusal — ``policy_denial`` for a request no
    catalog entry satisfies, ``local_resource_unavailable`` for a lease queue timeout,
    ``transient_provider`` for a daemon that went away. Raising a bare ``RuntimeError``
    threw all of it away one frame below the run boundary, so ``run.failed`` recorded
    ``{"error": "Runtime execution failed", "error_type": "RuntimeError"}`` and the
    operator was left to reconstruct the cause from the model events by hand.

    ``retryable`` distinguishes a permanent misconfiguration (a profile no model
    satisfies) from a condition that would succeed if attempted again (a busy GPU). The
    gateway re-attempts the :data:`BACKOFF_CLASSES` itself before ever raising, so an
    error of this class reaching a caller means those were exhausted too.

    It is deliberately also a :class:`RuntimeError`: callers that already handle the
    untyped failure keep working, and gain the typed detail without a migration.
    """

    def __init__(
        self,
        detail: str,
        *,
        error_class: ModelErrorClass,
        profile: str,
        route_attempts: list[dict[str, Any]] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self.error_class = error_class
        self.profile = profile
        self.route_attempts = route_attempts or []
        self.retryable = error_class in RETRYABLE_CLASSES
        super().__init__(
            code="model_routing_exhausted",
            title="No model route could serve the request",
            detail=detail,
            status_code=503 if self.retryable else 422,
            extra={
                "error_class": str(error_class),
                "profile": profile,
                "retryable": self.retryable,
                "route_attempts": self.route_attempts,
                **(extra or {}),
            },
        )

    #: Attempts carried into a run-failure record. The full ledger is already on the
    #: gateway's own ``model.request_failed``; a run failure needs enough to name the
    #: cause without turning one event into a transcript of a large catalog.
    FAILURE_PAYLOAD_ATTEMPTS = 5

    def as_failure_payload(self) -> dict[str, Any]:
        """The fields a run-failure record needs to name the cause."""

        return {
            "error_code": self.code,
            "error_class": str(self.error_class),
            "detail": self.detail,
            "profile": self.profile,
            "retryable": self.retryable,
            "route_attempt_count": len(self.route_attempts),
            "route_attempts": self.route_attempts[-self.FAILURE_PAYLOAD_ATTEMPTS :],
        }


def model_failure_detail(error: BaseException) -> dict[str, Any]:
    """Typed cause for a run-failure payload, or an empty dict for anything else.

    Lets a runtime enrich ``run.failed`` without importing gateway internals or
    reaching into exception attributes it cannot type-check.
    """

    if isinstance(error, ModelRoutingExhausted):
        return error.as_failure_payload()
    if isinstance(error, ProviderCallError):
        return {
            "error_code": "provider_call_failed",
            "error_class": str(error.error_class),
            "detail": error.safe_message,
            "provider": error.provider,
            "status_code": error.status_code,
            "retryable": error.error_class in RETRYABLE_CLASSES,
        }
    if isinstance(error, PuntyError):
        return {"error_code": error.code, "detail": error.detail}
    return {}


class AttemptOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    REFUSED = "refused"
    SKIPPED = "skipped"


class RouteAttempt:
    """One entry in the route-attempt ledger.

    ``skipped`` means the candidate was rejected before any provider call — an
    unregistered provider, or a fallback-eligibility refusal. ``refused`` means the
    local inference lease denied admission. Both are recorded: the point of the
    ledger is that no attempt is invisible.
    """

    __slots__ = (
        "attempt",
        "provider",
        "model",
        "outcome",
        "error_class",
        "error_message",
        "latency_ms",
        "reasons",
        "detail",
    )

    def __init__(
        self,
        *,
        attempt: int,
        provider: str,
        model: str,
        outcome: AttemptOutcome,
        latency_ms: int = 0,
        error_class: ModelErrorClass | None = None,
        error_message: str | None = None,
        reasons: list[str] | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        self.attempt = attempt
        self.provider = provider
        self.model = model
        self.outcome = outcome
        self.latency_ms = latency_ms
        self.error_class = error_class
        self.error_message = redact_text(error_message) if error_message else None
        self.reasons = reasons or []
        self.detail = redact(detail or {})

    def as_dict(self) -> dict[str, Any]:
        return {
            "attempt": self.attempt,
            "provider": self.provider,
            "model": self.model,
            "outcome": str(self.outcome),
            "latency_ms": self.latency_ms,
            "error_class": str(self.error_class) if self.error_class else None,
            "error_message": self.error_message,
            "reasons": list(self.reasons),
            "detail": self.detail,
        }
