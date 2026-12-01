from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import Field, model_validator

from punty.domain import StrictModel


class LifecyclePoint(StrEnum):
    WORKSPACE_BEFORE_TRUST = "workspace.before_trust"
    WORKSPACE_AFTER_TRUST = "workspace.after_trust"
    WORKSPACE_BEFORE_OPEN = "workspace.before_open"
    WORKSPACE_AFTER_OPEN = "workspace.after_open"
    WORKSPACE_BEFORE_CLOSE = "workspace.before_close"
    COMMAND_BEFORE_VALIDATE = "command.before_validate"
    COMMAND_AFTER_ACCEPT = "command.after_accept"
    RUN_BEFORE_START = "run.before_start"
    RUN_AFTER_FINISH = "run.after_finish"
    RUN_ON_ERROR = "run.on_error"
    RUN_ON_CANCEL = "run.on_cancel"
    AGENT_BEFORE_INSTANTIATE = "agent.before_instantiate"
    AGENT_AFTER_INSTANTIATE = "agent.after_instantiate"
    AGENT_BEFORE_TURN = "agent.before_turn"
    AGENT_AFTER_TURN = "agent.after_turn"
    AGENT_AFTER_FINISH = "agent.after_finish"
    TEAM_AFTER_COMPOSE = "team.after_compose"
    CONTEXT_BEFORE_BUILD = "context.before_build"
    CONTEXT_AFTER_BUILD = "context.after_build"
    MEMORY_BEFORE_WRITE = "memory.before_write"
    MEMORY_AFTER_WRITE = "memory.after_write"
    MEMORY_AFTER_RETRIEVE = "memory.after_retrieve"
    MODEL_BEFORE_ROUTE = "model.before_route"
    MODEL_BEFORE_CALL = "model.before_call"
    MODEL_AFTER_CALL = "model.after_call"
    MODEL_ON_ERROR = "model.on_error"
    TOOL_BEFORE_AUTHORIZE = "tool.before_authorize"
    TOOL_BEFORE_EXECUTE = "tool.before_execute"
    TOOL_AFTER_EXECUTE = "tool.after_execute"
    TOOL_ON_ERROR = "tool.on_error"
    PROCESS_BEFORE_SPAWN = "process.before_spawn"
    PROCESS_AFTER_SPAWN = "process.after_spawn"
    PROCESS_ON_EXIT = "process.on_exit"
    ARTIFACT_BEFORE_PROMOTE = "artifact.before_promote"
    ARTIFACT_AFTER_PROMOTE = "artifact.after_promote"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_DECIDED = "approval.decided"
    GIT_BEFORE_COMMIT = "git.before_commit"
    GIT_AFTER_COMMIT = "git.after_commit"
    GIT_BEFORE_INTEGRATE = "git.before_integrate"
    GIT_AFTER_INTEGRATE = "git.after_integrate"
    GIT_BEFORE_PUSH = "git.before_push"
    GIT_AFTER_PUSH = "git.after_push"
    EVENT_AFTER_APPEND = "event.after_append"


class HookKind(StrEnum):
    OBSERVER = "observer"
    VALIDATOR = "validator"
    TRANSFORMER = "transformer"
    WRAPPER = "wrapper"
    ACTION = "action"


class HookScope(StrEnum):
    SYSTEM = "system"
    USER = "user"
    WORKSPACE = "workspace"


class HookStatus(StrEnum):
    DRAFT = "draft"
    ENABLED = "enabled"
    DISABLED = "disabled"
    DEPRECATED = "deprecated"


class ExecutionMode(StrEnum):
    BUILTIN = "builtin"
    SERVICE = "service"
    SANDBOXED = "sandboxed"


class FailurePolicy(StrEnum):
    FAIL_CLOSED = "fail_closed"
    FAIL_OPEN = "fail_open"
    APPROVAL = "approval"


class HookExecution(StrictModel):
    mode: ExecutionMode
    handler_ref: str = Field(min_length=1, max_length=300)
    handler_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    handler_git_blob: str | None = Field(default=None, pattern=r"^[a-f0-9]{40,64}$")
    handler_git_commit: str | None = Field(default=None, pattern=r"^[a-f0-9]{40,64}$")
    synchronous: bool = True
    timeout_ms: int = Field(default=2_000, ge=1, le=300_000)


class RetryPolicy(StrictModel):
    max_attempts: int = Field(default=1, ge=1, le=10)
    backoff_ms: int = Field(default=0, ge=0, le=60_000)


class MutationPolicy(StrictModel):
    allowed: bool = False
    paths: list[str] = Field(default_factory=list)


class HookManifest(StrictModel):
    hook_id: str = Field(pattern=r"^hook_[A-Za-z0-9_-]+$")
    name: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=200)
    version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?$")
    lifecycle_point: LifecyclePoint
    kind: HookKind
    scope: HookScope
    status: HookStatus
    priority: int = 100
    before: list[str] = Field(default_factory=list)
    after: list[str] = Field(default_factory=list)
    conditions: dict[str, Any] = Field(default_factory=dict)
    execution: HookExecution
    failure_policy: FailurePolicy
    retry_policy: RetryPolicy = Field(default_factory=RetryPolicy)
    required_capabilities: list[str] = Field(default_factory=list)
    secret_refs: list[str] = Field(default_factory=list)
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})
    output_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})
    mutation_policy: MutationPolicy = Field(default_factory=MutationPolicy)
    provenance: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_kind_contract(self) -> HookManifest:
        if (
            self.lifecycle_point is LifecyclePoint.EVENT_AFTER_APPEND
            and self.kind is not HookKind.OBSERVER
        ):
            raise ValueError("event.after_append is observer-only")
        if self.mutation_policy.allowed and self.kind not in {
            HookKind.TRANSFORMER,
            HookKind.WRAPPER,
        }:
            raise ValueError("only transformer and wrapper hooks may return patches")
        if self.scope is HookScope.WORKSPACE and self.execution.mode is not ExecutionMode.SANDBOXED:
            raise ValueError("workspace hooks must use the sandboxed execution mode")
        if self.execution.mode is ExecutionMode.BUILTIN and self.scope is not HookScope.SYSTEM:
            raise ValueError("only system hooks may use an in-process builtin handler")
        return self


class HookInvocationContext(StrictModel):
    workspace_id: str
    payload: dict[str, Any] = Field(default_factory=dict)
    run_id: str | None = None
    turn_id: str | None = None
    task_id: str | None = None
    agent_instance_id: str | None = None
    actor_type: Literal["operator", "agent", "system", "service"] = "system"
    actor_id: str = "hook_service"
    correlation_id: str
    causation_id: str | None = None
    effective_capabilities: list[str] = Field(default_factory=list)


class HookResult(StrictModel):
    decision: Literal["continue", "deny", "approval_required", "retry"] = "continue"
    patch: list[dict[str, Any]] = Field(default_factory=list)
    annotations: dict[str, Any] = Field(default_factory=dict)
    messages: list[str] = Field(default_factory=list)
    artifact_refs: list[str] = Field(default_factory=list)
    reason: str = ""
    evidence_refs: list[str] = Field(default_factory=list)
    approval_id: str | None = None


class HookDispatchResult(StrictModel):
    lifecycle_point: LifecyclePoint
    decision: Literal["continue", "deny", "approval_required", "retry"]
    results: list[HookResult] = Field(default_factory=list)
    patch: list[dict[str, Any]] = Field(default_factory=list)
    annotations: dict[str, Any] = Field(default_factory=dict)
    approval_id: str | None = None


class HookRecord(StrictModel):
    id: str
    name: str
    title: str
    scope: HookScope
    workspace_id: str | None
    status: HookStatus
    ordering_class: str
    trust_class: str
    revision: int
    version_id: str
    manifest: HookManifest
    content_hash: str
    created_at: str
    updated_at: str


class HookInvocationRecord(StrictModel):
    id: str
    hook_id: str
    hook_version_id: str
    workspace_id: str
    run_id: str | None
    lifecycle_point: LifecyclePoint
    state: str
    input: dict[str, Any]
    result: dict[str, Any] | None
    decision: str | None
    approval_id: str | None
    error: str | None
    correlation_id: str
    recursion_depth: int
    created_at: str
    updated_at: str


class HookStateChangeRequest(StrictModel):
    expected_revision: int = Field(ge=1)


class HookSimulationRequest(StrictModel):
    manifest: HookManifest
    context: HookInvocationContext


__all__ = [
    "ExecutionMode",
    "FailurePolicy",
    "HookDispatchResult",
    "HookExecution",
    "HookInvocationContext",
    "HookInvocationRecord",
    "HookKind",
    "HookManifest",
    "HookRecord",
    "HookResult",
    "HookScope",
    "HookSimulationRequest",
    "HookStateChangeRequest",
    "HookStatus",
    "LifecyclePoint",
    "MutationPolicy",
    "RetryPolicy",
]
