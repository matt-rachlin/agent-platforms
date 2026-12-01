from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from pydantic import ConfigDict, Field

from punty.domain import StrictModel
from punty.errors import Conflict, PolicyDenied
from punty.events.models import Actor, EventEnvelope
from punty.ids import new_id
from punty.policy.models import GrantSet
from punty.skills.authority import load_context_bound_entry
from punty.skills.capabilities import authorize_skill
from punty.skills.eventing import SkillEventEmitter
from punty.skills.models import (
    SkillCatalogEntry,
    SkillEvaluationContext,
    SkillEvaluationRecord,
    SkillEvaluationResult,
    SkillEvaluationStatus,
    SkillExecutionContext,
    SkillResolveContext,
)
from punty.skills.repository import SkillRepository
from punty.skills.security import reject_sensitive_keys
from punty.skills.workflows import (
    BrokeredToolAuthority,
    SkillRuntimeAvailability,
    brokered_tool_availability,
    invoke_brokered_skill_tool,
    pytest_test_count,
)
from punty.workspace.authority import require_active_trusted_workspace

SkillEvaluator = Callable[
    [SkillCatalogEntry, str | None, SkillEvaluationContext],
    SkillEvaluationResult | Awaitable[SkillEvaluationResult],
]


class SkillEvaluationSuite(StrictModel):
    """A deployment-owned, declarative mapping to one registered brokered tool."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reference: str = Field(pattern=r"^eval://[^\s]{1,492}$", max_length=500)
    tool_name: str = Field(min_length=3, max_length=200)
    arguments: dict[str, Any] = Field(default_factory=dict)


class SkillEvaluationSuiteRegistry:
    """Exact evaluation references; Skill packages cannot contribute handlers."""

    def __init__(self, suites: Iterable[SkillEvaluationSuite] = ()) -> None:
        self._suites: dict[str, SkillEvaluationSuite] = {}
        for suite in suites:
            self.register(suite)

    def register(self, suite: SkillEvaluationSuite) -> None:
        if suite.reference in self._suites:
            raise Conflict(f"Skill evaluation suite {suite.reference!r} is already registered")
        self._suites[suite.reference] = suite

    @property
    def refs(self) -> set[str]:
        return set(self._suites)

    def get(self, reference: str) -> SkillEvaluationSuite:
        try:
            return self._suites[reference]
        except KeyError as exc:
            raise PolicyDenied(f"Skill evaluation suite {reference!r} is not registered") from exc

    def resolve(
        self,
        entry: SkillCatalogEntry,
        requested: str | None,
    ) -> SkillEvaluationSuite:
        declared = list(entry.version.manifest.evaluations)
        if requested is None:
            if not declared:
                raise PolicyDenied("Skill version declares no evaluation suite")
            if len(declared) != 1:
                raise Conflict("Skill version declares multiple suites; select one exact suite_ref")
            requested = declared[0]
        if requested not in declared:
            raise PolicyDenied(
                f"evaluation suite {requested!r} is not declared by this immutable Skill version"
            )
        suite = self._suites.get(requested)
        if suite is None:
            raise PolicyDenied(
                f"Skill evaluation suite {requested!r} is not registered in this deployment"
            )
        return suite


class BrokeredSkillEvaluator:
    """Run exact evaluation suites exclusively through the ordinary Tool Broker."""

    requires_agent_context = True

    def __init__(
        self,
        broker: BrokeredToolAuthority,
        suites: SkillEvaluationSuiteRegistry,
    ) -> None:
        self.broker = broker
        self.suites = suites

    def availability(self) -> SkillRuntimeAvailability:
        if not self.suites.refs:
            return SkillRuntimeAvailability(
                configured=False,
                available=False,
                reasons=("No Skill evaluation suites are registered.",),
            )
        checks = [
            brokered_tool_availability(
                self.broker,
                self.suites.get(reference).tool_name,
            )
            for reference in sorted(self.suites.refs)
        ]
        reasons = tuple(reason for check in checks for reason in check.reasons)
        return SkillRuntimeAvailability(
            configured=True,
            available=all(check.available for check in checks),
            reasons=tuple(dict.fromkeys(reasons)),
        )

    async def __call__(
        self,
        entry: SkillCatalogEntry,
        suite_ref: str | None,
        authority: SkillEvaluationContext,
    ) -> SkillEvaluationResult:
        if authority.run_id is None or authority.agent_instance_id is None:
            raise PolicyDenied("brokered Skill evaluation requires a run-scoped agent")
        suite = self.suites.resolve(entry, suite_ref)
        if suite.tool_name not in entry.version.manifest.capability_policy.required:
            raise PolicyDenied(
                f"evaluation suite tool {suite.tool_name!r} is not declared by the Skill"
            )
        invocation_digest = hashlib.sha256(
            f"{authority.correlation_id}\0{entry.version.id}\0{suite.reference}".encode()
        ).hexdigest()[:32]
        execution_context = SkillExecutionContext(
            invocation_id=f"skilleval_{invocation_digest}",
            workspace_id=authority.workspace_id,
            run_id=authority.run_id,
            agent_instance_id=authority.agent_instance_id,
            compiled=entry.version.compiled,
            arguments={},
            effective_grants=authority.effective_grants,
            correlation_id=authority.correlation_id,
            causation_id=authority.causation_id,
        )
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "skill_version_id": entry.version.id,
                    "skill_content_hash": entry.version.content_hash,
                    "suite_ref": suite.reference,
                    "suite": suite.model_dump(mode="json"),
                    "workspace_id": authority.workspace_id,
                    "run_id": authority.run_id,
                    "agent_instance_id": authority.agent_instance_id,
                    "effective_grants": authority.effective_grants.model_dump(mode="json"),
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        scope = f"skill.evaluation.suite:{suite.reference}"
        key = authority.correlation_id
        state, cached = self.broker.store.claim_idempotent_command(
            scope,
            key,
            fingerprint,
            {
                "command_type": "skill.evaluation.execute",
                "skill_id": entry.definition.id,
                "skill_version_id": entry.version.id,
                "suite_ref": suite.reference,
                "workspace_id": authority.workspace_id,
                "run_id": authority.run_id,
                "agent_instance_id": authority.agent_instance_id,
            },
        )
        if state == "completed":
            if cached is None:
                raise Conflict("stored Skill evaluation result is invalid")
            return SkillEvaluationResult.model_validate(cached)
        if state == "mismatch":
            raise Conflict("Skill evaluation identity was reused with different authority")
        if state != "claimed":
            raise Conflict("Skill evaluation is already running or indeterminate")

        request, execution = await invoke_brokered_skill_tool(
            self.broker,
            execution_context,
            tool_name=suite.tool_name,
            arguments=dict(suite.arguments),
            purpose=suite.reference,
        )
        passed = execution.status.value == "succeeded" and execution.exit_code in {None, 0}
        evidence_refs = [
            f"tool_call:{request.tool_call_id}",
            f"execution:{execution.execution_id}",
        ]
        result = SkillEvaluationResult(
            status=(SkillEvaluationStatus.PASSED if passed else SkillEvaluationStatus.FAILED),
            result={
                "suite_ref": suite.reference,
                "tool_name": suite.tool_name,
                "tool_call_id": request.tool_call_id,
                "execution_id": execution.execution_id,
                "execution_status": execution.status.value,
                "exit_code": execution.exit_code,
                "test_count": pytest_test_count(execution),
            },
            evidence_refs=evidence_refs,
        )
        self.broker.store.complete_idempotent_command(
            scope,
            key,
            fingerprint,
            result.model_dump(mode="json"),
        )
        return result


class SkillEvaluationService:
    """Runs injected, brokered evaluation logic and retains immutable evidence."""

    def __init__(
        self,
        repository: SkillRepository,
        events: SkillEventEmitter,
        trust_provider: Callable[[str], bool],
        evaluator: SkillEvaluator,
    ) -> None:
        self.repository = repository
        self.events = events
        self.trust_provider = trust_provider
        self.evaluator = evaluator

    async def evaluate(
        self,
        skill_id: str,
        *,
        workspace_id: str,
        run_id: str | None,
        agent_instance_id: str | None = None,
        suite_ref: str | None,
        actor: Actor,
        invoker_grants: GrantSet | None = None,
        workspace_grants: GrantSet | None = None,
        correlation_id: str | None = None,
        causation_id: str | None = None,
    ) -> SkillEvaluationRecord:
        require_active_trusted_workspace(
            self.repository.store,
            workspace_id,
            operation="Skill evaluation",
        )
        trusted = self.trust_provider(workspace_id)
        if not trusted:
            raise PolicyDenied("current workspace trust is required before evaluating a Skill")
        entry = load_context_bound_entry(
            self.repository,
            skill_id,
            SkillResolveContext(
                workspace_id=workspace_id,
                run_id=run_id,
                user_id=actor.id,
                workspace_trusted=trusted,
            ),
            operation="Skill evaluation",
        )

        effective = GrantSet()
        if bool(getattr(self.evaluator, "requires_agent_context", False)):
            if run_id is None or agent_instance_id is None:
                raise PolicyDenied("brokered Skill evaluation requires a run-scoped agent")
            if invoker_grants is None or workspace_grants is None:
                raise PolicyDenied("Skill evaluation authority was not derived by the platform")
            decision = authorize_skill(
                entry.version.manifest,
                invoker_grants=invoker_grants,
                workspace_grants=workspace_grants,
            )
            if decision.requires_approval:
                raise PolicyDenied(
                    "Skill evaluation cannot consume invocation approval as Tool authority"
                )
            if not decision.allowed:
                raise PolicyDenied(
                    decision.reason,
                    {"missing_capabilities": decision.missing_capabilities},
                )
            effective = decision.effective_grants
        command_correlation_id = correlation_id or new_id("corr")
        authority = SkillEvaluationContext(
            workspace_id=workspace_id,
            run_id=run_id,
            agent_instance_id=agent_instance_id,
            correlation_id=command_correlation_id,
            causation_id=causation_id,
            effective_grants=effective,
        )
        result = self.evaluator(entry, suite_ref, authority)
        if inspect.isawaitable(result):
            result = await result
        validated = SkillEvaluationResult.model_validate(result)
        reject_sensitive_keys(validated.model_dump(mode="json"), label="skill evaluation")
        if validated.status not in {
            SkillEvaluationStatus.PASSED,
            SkillEvaluationStatus.FAILED,
        }:
            raise ValueError("a completed skill evaluation must be passed or failed")
        resolved_suite_ref = validated.result.get("suite_ref", suite_ref)
        if resolved_suite_ref is not None and not isinstance(resolved_suite_ref, str):
            resolved_suite_ref = suite_ref

        def _unit() -> tuple[Any, EventEnvelope]:
            with self.repository.store.unit_of_work():
                record = self.repository.create_evaluation(
                    skill_version_id=entry.version.id,
                    status=validated.status,
                    result=validated.result,
                    evidence_refs=validated.evidence_refs,
                )
                event = self.events.append(
                    "skill.evaluation_completed",
                    workspace_id=workspace_id,
                    aggregate_type="skill_definition",
                    aggregate_id=skill_id,
                    actor=actor,
                    run_id=run_id,
                    agent_instance_id=agent_instance_id,
                    correlation_id=command_correlation_id,
                    causation_id=causation_id,
                    payload={
                        "skill_id": skill_id,
                        "skill_version_id": entry.version.id,
                        "skill_evaluation_id": record.id,
                        "semantic_version": entry.version.semantic_version,
                        "definition_version": entry.definition.version,
                        "status": record.status.value,
                        "suite_ref": resolved_suite_ref,
                        "evidence_refs": record.evidence_refs,
                        "workspace_trusted": trusted,
                        "effective_capabilities": effective.model_dump(mode="json"),
                    },
                )
            return record, event

        return await self.events.commit_and_publish(self.repository.store, _unit)


__all__ = [
    "BrokeredSkillEvaluator",
    "SkillEvaluationService",
    "SkillEvaluationSuite",
    "SkillEvaluationSuiteRegistry",
    "SkillEvaluator",
]
