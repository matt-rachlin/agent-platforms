"""Pipeline abstraction — spec, registry, budget (ADR-065 §1)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from loom.pipeline import (
    BudgetExceeded,
    CloudBudget,
    PipelineRegistry,
    PipelineSpec,
    Resources,
    register_recipe,
    resolve_recipe,
)


def test_pipeline_spec_is_frozen() -> None:
    spec = PipelineSpec(name="p", input_schema={"type": "object"})
    assert spec.version == "0.1.0"
    assert spec.trust_ceiling == "validity_passed"
    with pytest.raises(ValidationError):
        spec.name = "other"  # type: ignore[misc]


def test_registry_register_get_names_and_version_pin() -> None:
    reg = PipelineRegistry()
    reg.register(PipelineSpec(name="alpha", version="1.2.3"))
    reg.register(PipelineSpec(name="beta"))
    assert reg.names() == ["alpha", "beta"]
    assert reg.get("alpha").version == "1.2.3"
    assert reg.get("alpha", version="1.2.3").name == "alpha"
    with pytest.raises(ValueError, match=r"not 9\.9\.9"):
        reg.get("alpha", version="9.9.9")
    with pytest.raises(KeyError, match="unknown pipeline"):
        reg.get("missing")


def test_recipe_registry_resolves() -> None:
    def _r(job_input: dict, ctx: object) -> object:  # pragma: no cover - not run
        return None

    register_recipe("test-recipe", _r)  # type: ignore[arg-type]
    assert resolve_recipe("test-recipe") is _r
    with pytest.raises(KeyError, match="unknown recipe"):
        resolve_recipe("nope")


def test_budget_from_resources_and_role_breakdown() -> None:
    budget = CloudBudget.from_resources(Resources(max_tokens=100))
    budget.charge(role="decompose", tokens=10)
    budget.charge(role="gather", tokens=20, dollars=0.5)
    assert budget.tokens == 30
    assert budget.by_role["gather"]["tokens"] == 20
    cost = budget.to_cost()
    assert cost.tokens == 30
    assert "decompose" in cost.by_role


def test_budget_token_cap_raises() -> None:
    budget = CloudBudget(max_tokens=5)
    with pytest.raises(BudgetExceeded, match="token cap"):
        budget.charge(role="gather", tokens=6)


def test_budget_dollar_cap_raises() -> None:
    budget = CloudBudget(max_dollars=1.0)
    with pytest.raises(BudgetExceeded, match="dollar cap"):
        budget.charge(role="synthesize", dollars=1.5)


def test_budget_time_cap_raises() -> None:
    budget = CloudBudget(max_seconds=-1.0)  # already "over" — deterministic
    with pytest.raises(BudgetExceeded, match="time cap"):
        budget.check_time()
