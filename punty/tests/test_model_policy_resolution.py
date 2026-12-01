from __future__ import annotations

from copy import deepcopy

from punty.agents.builtins import builtins
from punty.runtime.model_policy import (
    requirements_from_model_policy,
    resolve_model_policy,
)


def test_agent_without_exact_selection_inherits_run_model_and_profile() -> None:
    definition = deepcopy(builtins()[1])
    definition["model_policy"]["profile"] = "logical/reasoning-medium"
    definition["model_policy"]["model_selection"] = None

    resolved = resolve_model_policy(
        definition,
        run_profile="logical/general",
        run_selection="ollama:qwen3:8b",
    )

    assert resolved.profile == "logical/general"
    assert resolved.selection == "ollama:qwen3:8b"
    assert resolved.selection_source == "run"


def test_agent_exact_selection_uses_its_compatible_profile_and_disables_fallback() -> None:
    definition = deepcopy(builtins()[1])
    definition["model_policy"]["profile"] = "logical/reasoning-medium"
    definition["model_policy"]["model_selection"] = "anthropic:claude-sonnet"

    resolved = resolve_model_policy(
        definition,
        run_profile="logical/general",
        run_selection="ollama:qwen3:8b",
    )

    assert resolved.profile == "logical/reasoning-medium"
    assert resolved.selection == "anthropic:claude-sonnet"
    assert resolved.selection_source == "agent"
    assert resolved.fallback_allowed is False


def test_definition_model_requirements_are_enforced_by_gateway_contract() -> None:
    definition = deepcopy(builtins()[0])
    definition["model_policy"].update(
        {
            "required_capabilities": ["tool_calling", "structured_output"],
            "provider_allow": ["ollama"],
            "provider_deny": ["remote-test"],
            "remote_allowed": False,
            "privacy_class": "restricted",
            "min_context_tokens": 65_536,
        }
    )

    requirements = requirements_from_model_policy(definition)

    assert requirements.capabilities == {"tools", "structured_output"}
    assert requirements.provider_allow == {"ollama"}
    assert requirements.provider_deny == {"remote-test"}
    assert requirements.local_only is True
    assert requirements.privacy_class == "restricted"
    assert requirements.min_context_tokens == 65_536
