from __future__ import annotations

import hashlib
import inspect
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from punty.errors import Conflict, NotFound, PolicyDenied
from punty.execution.models import ExecutionResult, ExecutionState
from punty.skills.models import SkillExecutionContext, SkillExecutionResult
from punty.tools.models import ToolRequest

WorkflowHandler = Callable[
    [SkillExecutionContext],
    SkillExecutionResult | Awaitable[SkillExecutionResult],
]


@dataclass(frozen=True, slots=True)
class SkillRuntimeAvailability:
    """Deployment readiness for one registered Skill runtime adapter."""

    configured: bool
    available: bool
    reasons: tuple[str, ...] = ()


class BrokeredToolAuthority(Protocol):
    """The narrow Tool Broker surface consumed by Skills-owned orchestrators."""

    store: Any
    registry: Any
    execution: Any
    sandbox_backend: str

    async def invoke(
        self,
        request: ToolRequest,
        grants: Any,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class _WorkflowRegistration:
    handler: WorkflowHandler
    availability: Callable[[], SkillRuntimeAvailability]


class SkillWorkflowRegistry:
    """Exact, deployment-owned registry for declarative Skill workflow references.

    Skill packages name a reference; they never contribute executable workflow code.
    Every registered handler is supplied by the deployment and receives the already
    attenuated invocation context.
    """

    def __init__(self) -> None:
        self._registrations: dict[str, _WorkflowRegistration] = {}

    def register(
        self,
        reference: str,
        handler: WorkflowHandler,
        *,
        availability: Callable[[], SkillRuntimeAvailability] | None = None,
    ) -> None:
        if not reference.startswith("workflow://") or len(reference) > 500:
            raise ValueError("Skill workflow references must use bounded workflow:// URIs")
        if reference in self._registrations:
            raise Conflict(f"Skill workflow {reference!r} is already registered")
        self._registrations[reference] = _WorkflowRegistration(
            handler=handler,
            availability=availability
            or (lambda: SkillRuntimeAvailability(configured=True, available=True)),
        )

    def register_many(self, handlers: Mapping[str, WorkflowHandler]) -> None:
        for reference, handler in handlers.items():
            self.register(reference, handler)

    @property
    def refs(self) -> set[str]:
        return set(self._registrations)

    def availability(self, reference: str) -> SkillRuntimeAvailability:
        registration = self._registrations.get(reference)
        if registration is None:
            return SkillRuntimeAvailability(
                configured=False,
                available=False,
                reasons=(f"Skill workflow {reference!r} is not registered.",),
            )
        return registration.availability()

    async def execute(
        self,
        reference: str,
        context: SkillExecutionContext,
    ) -> SkillExecutionResult:
        registration = self._registrations.get(reference)
        if registration is None:
            raise PolicyDenied(f"Skill workflow {reference!r} is not registered in this deployment")
        readiness = registration.availability()
        if not readiness.available:
            reason = "; ".join(readiness.reasons) or "runtime adapter is unavailable"
            raise PolicyDenied(f"Skill workflow {reference!r} is unavailable: {reason}")
        result = registration.handler(context)
        if inspect.isawaitable(result):
            result = await result
        return SkillExecutionResult.model_validate(result)


def brokered_tool_availability(
    broker: BrokeredToolAuthority,
    tool_name: str,
) -> SkillRuntimeAvailability:
    """Inspect configured authority only; never probe or start an external service."""

    try:
        manifest = broker.registry.get(tool_name)
    except NotFound:
        return SkillRuntimeAvailability(
            configured=False,
            available=False,
            reasons=(f"Required Tool Broker capability {tool_name!r} is not registered.",),
        )
    reasons: list[str] = []
    if not manifest.enabled:
        reasons.append(f"Required Tool Broker capability {tool_name!r} is disabled.")
    if manifest.execution_backend == "sandbox":
        if broker.sandbox_backend != "podman":
            reasons.append("The validated Podman sandbox is not selected.")
        backend = broker.execution.backends.get(broker.sandbox_backend)
        if backend is None:
            reasons.append("The selected sandbox backend is not registered.")
        else:
            if not bool(getattr(backend, "enabled", True)):
                reasons.append("The validated Podman sandbox is disabled.")
            if getattr(backend, "binary", object()) is None:
                reasons.append("The Podman executable is unavailable.")
    return SkillRuntimeAvailability(
        configured=True,
        available=not reasons,
        reasons=tuple(reasons),
    )


async def invoke_brokered_skill_tool(
    broker: BrokeredToolAuthority,
    context: SkillExecutionContext,
    *,
    tool_name: str,
    arguments: dict[str, Any],
    purpose: str,
) -> tuple[ToolRequest, ExecutionResult]:
    """Run one exact tool through ordinary agent/run/workspace Tool authority."""

    if context.run_id is None or context.agent_instance_id is None:
        raise PolicyDenied(f"{purpose} requires a run-scoped invoking agent")
    if tool_name not in context.effective_grants.tools:
        raise PolicyDenied(
            f"{purpose} cannot use {tool_name!r} outside the Skill's effective grants"
        )
    digest = hashlib.sha256(
        f"{purpose}\0{context.invocation_id}\0{tool_name}".encode()
    ).hexdigest()[:32]
    request = ToolRequest(
        tool_call_id=f"tool_skill_{digest}",
        workspace_id=context.workspace_id,
        run_id=context.run_id,
        agent_instance_id=context.agent_instance_id,
        tool_name=tool_name,
        arguments=arguments,
        correlation_id=context.correlation_id,
        causation_id=context.causation_id or context.invocation_id,
    )
    response = await broker.invoke(request, context.effective_grants)
    decision = response.get("decision")
    if not isinstance(decision, dict):
        raise RuntimeError("Tool Broker returned no typed authorization decision")
    if decision.get("requires_approval") is True:
        # A nested Tool approval has its own durable continuation. Workflow execution
        # must not pretend the Skill completed while that continuation is outstanding.
        raise PolicyDenied(f"{purpose} is suspended on a separate Tool approval")
    if decision.get("allowed") is not True:
        raise PolicyDenied(str(decision.get("reason") or f"{purpose} was denied"))
    payload = response.get("result")
    if not isinstance(payload, dict):
        raise RuntimeError("Tool Broker returned no typed execution result")
    return request, ExecutionResult.model_validate(payload)


_PYTEST_COUNT = re.compile(
    r"(?<![A-Za-z0-9_])(\d+)\s+"
    r"(passed|failed|errors?|skipped|xfailed|xpassed)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


def pytest_test_count(result: ExecutionResult) -> int:
    """Derive a bounded collected-test count from pytest's terminal summary."""

    counts: dict[str, int] = {}
    summary = f"{result.stdout[-20_000:]}\n{result.stderr[-20_000:]}"
    for match in _PYTEST_COUNT.finditer(summary):
        label = match.group(2).casefold()
        if label == "error":
            label = "errors"
        counts[label] = int(match.group(1))
    return sum(counts.values())


class BrokeredFocusedTestWorkflow:
    """Deployment workflow behind ``workflow://focused-test``.

    Selection is deliberately bounded and declarative. ``changed=true`` currently
    broadens to the full suite because no changed-test mapper is registered; it never
    guesses paths or runs Git/subprocesses outside the Tool Broker.
    """

    reference = "workflow://focused-test"
    tool_name = "test.run"

    def __init__(self, broker: BrokeredToolAuthority) -> None:
        self.broker = broker

    def availability(self) -> SkillRuntimeAvailability:
        return brokered_tool_availability(self.broker, self.tool_name)

    async def __call__(self, context: SkillExecutionContext) -> SkillExecutionResult:
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "workflow_ref": self.reference,
                    "skill_content_hash": context.compiled.content_hash,
                    "workspace_id": context.workspace_id,
                    "run_id": context.run_id,
                    "agent_instance_id": context.agent_instance_id,
                    "arguments": context.arguments,
                    "effective_grants": context.effective_grants.model_dump(mode="json"),
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        scope = f"skill.workflow:{self.reference}"
        key = context.invocation_id
        state, cached = self.broker.store.claim_idempotent_command(
            scope,
            key,
            fingerprint,
            {
                "command_type": "skill.workflow.execute",
                "workflow_ref": self.reference,
                "skill_invocation_id": context.invocation_id,
                "skill_content_hash": context.compiled.content_hash,
                "workspace_id": context.workspace_id,
                "run_id": context.run_id,
                "agent_instance_id": context.agent_instance_id,
            },
        )
        if state == "completed":
            if cached is None:
                raise Conflict("stored Skill workflow result is invalid")
            return SkillExecutionResult.model_validate(cached)
        if state == "mismatch":
            raise Conflict("Skill workflow invocation identity was reused with different input")
        if state != "claimed":
            raise Conflict("Skill workflow is already running or indeterminate")

        tool_arguments: dict[str, Any] = {
            "max_failures": 1,
            "timeout_seconds": min(
                300,
                context.compiled.manifest.limits.max_seconds,
            ),
        }
        pattern = context.arguments.get("pattern")
        if isinstance(pattern, str) and pattern:
            tool_arguments["keyword"] = pattern
        request, execution = await invoke_brokered_skill_tool(
            self.broker,
            context,
            tool_name=self.tool_name,
            arguments=tool_arguments,
            purpose=self.reference,
        )
        passed = execution.status is ExecutionState.SUCCEEDED and execution.exit_code in {None, 0}
        evidence_refs = [
            f"tool_call:{request.tool_call_id}",
            f"execution:{execution.execution_id}",
        ]
        result = SkillExecutionResult(
            value={
                "status": "passed" if passed else "failed",
                "test_count": pytest_test_count(execution),
                "evidence_refs": evidence_refs,
            },
            artifact_refs=list(execution.artifacts),
            evidence_refs=evidence_refs,
            usage={
                "workflow_ref": self.reference,
                "tool_name": self.tool_name,
                "tool_call_id": request.tool_call_id,
                "execution_id": execution.execution_id,
                "exit_code": execution.exit_code,
                "selection": (
                    "full_suite_safe_fallback"
                    if context.arguments.get("changed") is True
                    else "keyword"
                    if pattern
                    else "full_suite"
                ),
            },
        )
        self.broker.store.complete_idempotent_command(
            scope,
            key,
            fingerprint,
            result.model_dump(mode="json"),
        )
        return result


__all__ = [
    "BrokeredFocusedTestWorkflow",
    "BrokeredToolAuthority",
    "SkillRuntimeAvailability",
    "SkillWorkflowRegistry",
    "WorkflowHandler",
    "brokered_tool_availability",
    "invoke_brokered_skill_tool",
    "pytest_test_count",
]
