"""Resolve an agent definition's model policy against a run configuration.

Runs own the normal model choice.  An agent definition may deliberately pin an
exact ``provider:model`` route, but a logical profile by itself is not an override.
Keeping this rule in one module prevents addressed turns and graph branches from
silently routing differently.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from punty.models.base import ModelRequirements


@dataclass(frozen=True, slots=True)
class EffectiveModelPolicy:
    profile: str
    selection: str | None
    selection_source: Literal["agent", "run"]
    fallback_allowed: bool


def resolve_model_policy(
    definition: Mapping[str, Any],
    *,
    run_profile: str,
    run_selection: str | None,
    profile_override: str | None = None,
) -> EffectiveModelPolicy:
    """Return the exact route and compatible profile for one model request.

    ``model_policy.profile`` remains an internal requirement for an exact agent
    override.  When no exact override is present, the run profile wins even for an
    addressed child agent.
    """

    policy = _policy(definition)
    raw_selection = policy.get("model_selection")
    agent_selection = (
        raw_selection.strip() if isinstance(raw_selection, str) and raw_selection.strip() else None
    )
    if agent_selection is not None:
        profile = profile_override or _text(policy.get("profile")) or run_profile
        return EffectiveModelPolicy(
            profile=profile,
            selection=agent_selection,
            selection_source="agent",
            fallback_allowed=False,
        )
    return EffectiveModelPolicy(
        profile=profile_override
        or run_profile
        or _text(policy.get("profile"))
        or "logical/general",
        selection=run_selection,
        selection_source="run",
        fallback_allowed=bool(policy.get("fallback_allowed", True)),
    )


def requirements_from_model_policy(
    definition: Mapping[str, Any],
    *,
    additional_capabilities: set[str] | None = None,
    default_min_context_tokens: int = 32_000,
) -> ModelRequirements:
    """Compile definition policy fields into gateway-enforced requirements."""

    policy = _policy(definition)
    capabilities = {
        "tools" if str(value) == "tool_calling" else str(value)
        for value in policy.get("required_capabilities", [])
    }
    capabilities.update(additional_capabilities or set())
    if bool(policy.get("structured_output_required", False)):
        capabilities.add("structured_output")
    modalities = {str(value) for value in policy.get("required_modalities", ["text"])}
    min_context = policy.get("min_context_tokens")
    max_cost = policy.get("max_cost_usd_per_call")
    max_latency = policy.get("max_latency_ms")
    return ModelRequirements(
        modalities=modalities or {"text"},
        capabilities=capabilities,
        min_context_tokens=(
            int(min_context)
            if isinstance(min_context, int) and not isinstance(min_context, bool)
            else default_min_context_tokens
        ),
        privacy_class=_text(policy.get("privacy_class")) or "workspace",
        max_cost_usd=(
            float(max_cost)
            if isinstance(max_cost, int | float) and not isinstance(max_cost, bool)
            else None
        ),
        max_latency_ms=(
            int(max_latency)
            if isinstance(max_latency, int) and not isinstance(max_latency, bool)
            else None
        ),
        local_only=bool(policy.get("local_only", False)) or policy.get("remote_allowed") is False,
        provider_allow={str(value) for value in policy.get("provider_allow", [])},
        provider_deny={str(value) for value in policy.get("provider_deny", [])},
    )


def model_request_metadata(
    policy: EffectiveModelPolicy,
    **metadata: Any,
) -> dict[str, Any]:
    """Stamp route provenance and fallback semantics on a request."""

    return {
        **metadata,
        "model_selection": policy.selection,
        "model_selection_source": policy.selection_source,
        "fallback_allowed": policy.fallback_allowed,
    }


def _policy(definition: Mapping[str, Any]) -> Mapping[str, Any]:
    value = definition.get("model_policy", {})
    return value if isinstance(value, Mapping) else {}


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


__all__ = [
    "EffectiveModelPolicy",
    "model_request_metadata",
    "requirements_from_model_policy",
    "resolve_model_policy",
]
