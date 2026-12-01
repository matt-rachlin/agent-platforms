"""Derive a context budget from the route a turn will actually use.

A prompt budget is only meaningful next to the window it is measured against. Before
this module the two were unrelated: the context engine defaulted to 120 000 tokens, no
caller overrode it, and the provider loaded a 4 096-token window — so the manifest
described a prompt three times larger than the one the model read.

The budget is therefore derived here, from the catalog entry the gateway would pick,
and threaded into :meth:`ContextEngine.assemble` by every production call site.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from punty.domain import ReasoningEffort
from punty.models.base import ModelCatalogEntry, ModelRequirements
from punty.models.tokens import UNDERESTIMATE_TOLERANCE

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from punty.models.gateway import ModelGateway

#: Share of the input budget held back for the model's own reply. Applied as a fraction
#: rather than a constant so a small local window is not consumed entirely by the
#: reservation: a fixed 8 000 tokens leaves a 4 096-token route with nothing at all.
OUTPUT_RESERVATION_FRACTION = 0.25

#: Ceiling on that reservation. Large windows do not need a quarter of themselves held
#: back for a reply that will not approach it.
MAX_RESERVED_OUTPUT_TOKENS = 8_000

#: Floor for the reservation, so a reply always has somewhere to go.
MIN_RESERVED_OUTPUT_TOKENS = 512

#: Last-resort window when no route can be resolved at all — a catalog with nothing
#: eligible, or a caller with no gateway bound. Deliberately small and always labelled
#: in the manifest, because an unresolved budget is a defect to notice, not a default
#: to rely on.
UNRESOLVED_WINDOW_TOKENS = 8_000


@dataclass(frozen=True, slots=True)
class ContextBudget:
    """The token budget for one assembly, and the evidence behind it."""

    max_input_tokens: int
    reserved_output_tokens: int
    #: Per-request window of the route this was derived from, before headroom.
    window_tokens: int
    #: ``provider:model`` the window came from, or ``None`` when nothing resolved.
    route: str | None
    #: ``provider_probe``, ``operator_declared``, or ``unresolved``.
    window_source: str
    #: ``context_policy.max_input_tokens`` when it bound the result, else ``None``.
    policy_ceiling_tokens: int | None

    def as_metadata(self) -> dict[str, Any]:
        return {
            "max_input_tokens": self.max_input_tokens,
            "reserved_output_tokens": self.reserved_output_tokens,
            "window_tokens": self.window_tokens,
            "route": self.route,
            "window_source": self.window_source,
            "policy_ceiling_tokens": self.policy_ceiling_tokens,
            "estimator_headroom": UNDERESTIMATE_TOLERANCE,
        }


def budget_for_window(
    window_tokens: int,
    *,
    route: str | None,
    window_source: str,
    policy_ceiling: int | None = None,
    reserved_tool_tokens: int = 0,
) -> ContextBudget:
    """Turn a real context window into an input budget and an output reservation.

    Two deductions separate the window from the budget. The first is estimator
    headroom: the prompt is measured by an estimate that can run up to
    :data:`~punty.models.tokens.UNDERESTIMATE_TOLERANCE` low, so a budget equal
    to the window would let a prompt that "fits" overflow it. The second is the reply,
    which shares the same window as the prompt on every provider that reports one.
    """

    # Tool definitions are sent alongside the messages and occupy the same window,
    # but they never pass through context assembly, so the space they will take has to
    # be withheld from the budget before the packer starts filling it.
    usable = max(
        1, int(window_tokens / (1 + UNDERESTIMATE_TOLERANCE)) - max(0, reserved_tool_tokens)
    )
    applied_ceiling: int | None = None
    if policy_ceiling is not None and policy_ceiling > 0 and policy_ceiling < usable:
        usable = policy_ceiling
        applied_ceiling = policy_ceiling
    reserved = int(
        min(
            MAX_RESERVED_OUTPUT_TOKENS,
            max(MIN_RESERVED_OUTPUT_TOKENS, usable * OUTPUT_RESERVATION_FRACTION),
        )
    )
    # A window too small to hold both still has to leave room for a reply.
    reserved = min(reserved, max(1, usable // 2))
    return ContextBudget(
        max_input_tokens=usable,
        reserved_output_tokens=reserved,
        window_tokens=window_tokens,
        route=route,
        window_source=window_source,
        policy_ceiling_tokens=applied_ceiling,
    )


def context_policy_ceiling(definition: Mapping[str, Any] | None) -> int | None:
    """Read ``context_policy.max_input_tokens`` from an agent definition.

    The field has existed in every built-in definition and was read by nothing. It is
    a ceiling, never a grant: an agent may ask for less of the window than the route
    offers, but declaring 120 000 against a 20 480-token route does not create tokens.
    """

    if not isinstance(definition, Mapping):
        return None
    policy = definition.get("context_policy")
    if not isinstance(policy, Mapping):
        return None
    value = policy.get("max_input_tokens")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def resolve_context_budget(
    gateway: ModelGateway | None,
    *,
    profile: str,
    requirements: ModelRequirements | None = None,
    selection: str | None = None,
    definition: Mapping[str, Any] | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    reserved_tool_tokens: int = 0,
) -> ContextBudget:
    """The budget for a turn that is about to be routed on ``profile``.

    Derived from the highest-ranked eligible route, which is the one the gateway will
    try first. A fallback to a route with a smaller window is not silently accepted:
    the gateway re-checks each candidate against the prompt it was handed and refuses
    any that cannot hold it.
    """

    entry = (
        gateway.planned_route(
            profile=profile,
            requirements=requirements,
            selection=selection,
            reasoning_effort=reasoning_effort,
        )
        if gateway is not None
        else None
    )
    ceiling = context_policy_ceiling(definition)
    if entry is None:
        return budget_for_window(
            UNRESOLVED_WINDOW_TOKENS,
            route=None,
            window_source="unresolved",
            policy_ceiling=ceiling,
            reserved_tool_tokens=reserved_tool_tokens,
        )
    return budget_for_window(
        entry.effective_context_tokens,
        route=f"{entry.provider}:{entry.model}",
        window_source=entry.context_window_source,
        policy_ceiling=ceiling,
        reserved_tool_tokens=reserved_tool_tokens,
    )


def entry_budget(
    entry: ModelCatalogEntry, *, definition: Mapping[str, Any] | None = None
) -> ContextBudget:
    """The budget an exact catalog entry supports. Used by tests and diagnostics."""

    return budget_for_window(
        entry.effective_context_tokens,
        route=f"{entry.provider}:{entry.model}",
        window_source=entry.context_window_source,
        policy_ceiling=context_policy_ceiling(definition),
    )


__all__ = [
    "MAX_RESERVED_OUTPUT_TOKENS",
    "MIN_RESERVED_OUTPUT_TOKENS",
    "OUTPUT_RESERVATION_FRACTION",
    "UNRESOLVED_WINDOW_TOKENS",
    "ContextBudget",
    "budget_for_window",
    "context_policy_ceiling",
    "entry_budget",
    "resolve_context_budget",
]
