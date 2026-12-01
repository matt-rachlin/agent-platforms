"""Native, capability-gated per-request reasoning controls.

The harness deliberately has no prompt-based approximation for reasoning effort.  A
route is controllable only when its catalog metadata names a native provider control
and enumerates the exact values accepted by that model.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from importlib import import_module
from typing import Any

from punty.domain import ReasoningEffort
from punty.models.base import ModelCatalogEntry

REASONING_EFFORTS: tuple[ReasoningEffort, ...] = (
    "none",
    "enabled",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
_REASONING_EFFORT_SET = set(REASONING_EFFORTS)

_PROFILE_MODULES = {
    "openai": "langchain_openai.data._profiles",
    "anthropic": "langchain_anthropic.data._profiles",
    "google_genai": "langchain_google_genai.data._profiles",
    "bedrock_converse": "langchain_aws.data._profiles",
}
_LANGCHAIN_CONTROLS = {
    "openai": "openai_reasoning_effort",
    "anthropic": "anthropic_output_config_effort",
    "google_genai": "google_thinking_level",
    "bedrock_converse": "bedrock_reasoning_effort",
}


class ReasoningConfigurationError(ValueError):
    """The requested native reasoning value is unsupported by a model route."""


def _clean_efforts(values: object) -> list[ReasoningEffort]:
    if not isinstance(values, (list, tuple, set)):
        return []
    result: list[ReasoningEffort] = []
    for value in values:
        text = str(value).strip().lower()
        if text in _REASONING_EFFORT_SET and text not in result:
            result.append(text)
    return result


def langchain_profile_reasoning_metadata(provider: str, model: str) -> dict[str, Any]:
    """Read the installed integration's non-network model capability registry.

    LangChain's concrete provider packages use these same profiles to validate and
    translate ``reasoning_effort``.  Import failures and unknown model IDs resolve to
    no capability, which is the conservative result for an optional integration.
    """

    module_name = _PROFILE_MODULES.get(provider)
    control = _LANGCHAIN_CONTROLS.get(provider)
    if module_name is None or control is None:
        return {}
    try:
        profiles = getattr(import_module(module_name), "_PROFILES", {})
    except (ImportError, AttributeError):
        return {}
    profile = profiles.get(model) if isinstance(profiles, Mapping) else None
    if provider == "bedrock_converse" and not isinstance(profile, Mapping):
        regional_prefixes = (
            "eu.",
            "us.",
            "us-gov.",
            "apac.",
            "sa.",
            "amer.",
            "global.",
            "jp.",
            "au.",
        )
        base_model = model.partition(".")[2] if model.startswith(regional_prefixes) else model
        profile = profiles.get(base_model) if isinstance(profiles, Mapping) else None
    if not isinstance(profile, Mapping):
        return {}
    efforts = _clean_efforts(profile.get("reasoning_effort_levels"))
    if not efforts:
        return {}
    metadata: dict[str, Any] = {
        "reasoning_control": control,
        "reasoning_efforts": efforts,
        "reasoning_source": "langchain_model_profile",
    }
    default = str(profile.get("reasoning_effort_default") or "").strip().lower()
    if default in efforts:
        metadata["reasoning_default"] = default
    return metadata


def ollama_reasoning_metadata(model: str, *, native_capabilities: Iterable[str]) -> dict[str, Any]:
    """Translate Ollama's native ``thinking`` capability without bool/level coercion."""

    if "thinking" not in {str(value).lower() for value in native_capabilities}:
        return {}
    normalized = model.lower().rsplit("/", 1)[-1]
    if normalized.startswith("gpt-oss"):
        # Ollama explicitly documents that GPT-OSS ignores booleans and cannot
        # disable its trace; only these three native values are valid.
        efforts: list[ReasoningEffort] = ["low", "medium", "high"]
    else:
        # Other thinking-capable Ollama models expose the native boolean switch.
        # We intentionally do not pretend that boolean true means "medium".
        efforts = ["none", "enabled"]
    return {
        "reasoning_control": "ollama_think",
        "reasoning_efforts": efforts,
        "reasoning_source": "ollama_show",
    }


def openrouter_reasoning_metadata(item: Mapping[str, Any]) -> dict[str, Any]:
    """Read exact per-model effort facts returned by OpenRouter's model catalog."""

    reasoning = item.get("reasoning")
    if not isinstance(reasoning, Mapping) or "supported_efforts" not in reasoning:
        return {}
    raw_efforts = reasoning.get("supported_efforts")
    # OpenRouter documents null as accepting every gateway effort value.  ``enabled``
    # is a separate boolean control, not an effort, so it is not included here.
    efforts: list[ReasoningEffort]
    if raw_efforts is None:
        efforts = [value for value in REASONING_EFFORTS if value != "enabled"]
    else:
        efforts = _clean_efforts(raw_efforts)
    mandatory = bool(reasoning.get("mandatory"))
    if mandatory:
        efforts = [value for value in efforts if value != "none"]
    if not efforts:
        return {}
    metadata: dict[str, Any] = {
        "reasoning_control": "openrouter_reasoning",
        "reasoning_efforts": efforts,
        "reasoning_source": "openrouter_catalog",
        "reasoning_mandatory": mandatory,
    }
    default = str(reasoning.get("default_effort") or "").strip().lower()
    if default in efforts:
        metadata["reasoning_default"] = default
    return metadata


def registration_reasoning_metadata(
    provider: str,
    model: str,
    capabilities: set[str],
    supplied_metadata: object,
) -> dict[str, Any]:
    """Return sanitized server-owned reasoning facts for an operator route."""

    if provider in _PROFILE_MODULES:
        return langchain_profile_reasoning_metadata(provider, model)
    supplied = supplied_metadata if isinstance(supplied_metadata, Mapping) else {}
    supplied_efforts = _clean_efforts(supplied.get("reasoning_efforts"))
    if provider in {"ollama", "ollama-cloud"}:
        if "reasoning" not in capabilities:
            return {}
        expected = ollama_reasoning_metadata(model, native_capabilities={"thinking"})
        allowed = set(expected.get("reasoning_efforts", []))
        if supplied_efforts and not set(supplied_efforts).issubset(allowed):
            return {}
        return {**expected, "reasoning_source": "operator_attestation"}
    if provider == "openrouter":
        efforts = [value for value in supplied_efforts if value != "enabled"]
        if "reasoning" not in capabilities or not efforts:
            return {}
        return {
            "reasoning_control": "openrouter_reasoning",
            "reasoning_efforts": efforts,
            "reasoning_source": "operator_attestation",
            "reasoning_mandatory": bool(supplied.get("reasoning_mandatory")),
        }
    # A generic OpenAI-wire endpoint has no discoverable universal model contract.
    # An operator may explicitly attest the endpoint's exact values.
    if (
        provider in {"openai-compatible", "openai-compatible-local"}
        and "reasoning" in capabilities
        and supplied.get("reasoning_control") == "openai_reasoning_effort"
        and supplied_efforts
        and "enabled" not in supplied_efforts
    ):
        return {
            "reasoning_control": "openai_reasoning_effort",
            "reasoning_efforts": supplied_efforts,
            "reasoning_source": "operator_endpoint_contract",
        }
    return {}


def supported_reasoning_efforts(entry: ModelCatalogEntry) -> tuple[str, ...]:
    if "reasoning" not in entry.capabilities:
        return ()
    control = entry.metadata.get("reasoning_control")
    if not isinstance(control, str) or not control:
        return ()
    return tuple(_clean_efforts(entry.metadata.get("reasoning_efforts")))


def validate_reasoning_effort(entry: ModelCatalogEntry, effort: ReasoningEffort) -> None:
    supported = supported_reasoning_efforts(entry)
    if effort not in supported:
        selection = f"{entry.provider}:{entry.model}"
        if not supported:
            raise ReasoningConfigurationError(
                f"Model route {selection} does not expose a native reasoning control"
            )
        raise ReasoningConfigurationError(
            f"Reasoning effort {effort!r} is not supported by {selection}; "
            f"choose one of {list(supported)} or use Automatic"
        )


def reasoning_request_kwargs(entry: ModelCatalogEntry, effort: ReasoningEffort) -> dict[str, Any]:
    """Provider-construction kwargs for LangChain's native translation layer."""

    validate_reasoning_effort(entry, effort)
    control = entry.metadata.get("reasoning_control")
    if control in {
        "openai_reasoning_effort",
        "anthropic_output_config_effort",
        "google_thinking_level",
        "bedrock_reasoning_effort",
    }:
        return {"reasoning_effort": effort}
    raise ReasoningConfigurationError(
        f"Reasoning control {control!r} is not a LangChain native request control"
    )


__all__ = [
    "REASONING_EFFORTS",
    "ReasoningConfigurationError",
    "langchain_profile_reasoning_metadata",
    "ollama_reasoning_metadata",
    "openrouter_reasoning_metadata",
    "reasoning_request_kwargs",
    "registration_reasoning_metadata",
    "supported_reasoning_efforts",
    "validate_reasoning_effort",
]
