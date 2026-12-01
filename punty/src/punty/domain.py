from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

ReasoningEffort = Literal[
    "none",
    "enabled",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WorkspaceState(StrEnum):
    ACTIVE = "active"
    ARCHIVED = "archived"


class WorkspaceTrustState(StrEnum):
    UNTRUSTED = "untrusted"
    PENDING = "pending"
    TRUSTED = "trusted"
    BLOCKED = "blocked"


class RunState(StrEnum):
    CREATED = "created"
    RUNNING = "running"
    INTERRUPTED = "interrupted"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"


TERMINAL_RUN_STATES: frozenset[RunState] = frozenset(
    {RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED}
)
"""Run states after which no further canonical lifecycle event may be appended.

``INTERRUPTED`` is deliberately absent: it is a resumable pause, not an end state.
``CANCEL_REQUESTED`` is likewise in-flight — the run has not stopped yet.
"""


class TaskState(StrEnum):
    QUEUED = "queued"
    ASSIGNED = "assigned"
    RUNNING = "running"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AgentState(StrEnum):
    CREATED = "created"
    RUNNING = "running"
    WAITING = "waiting"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class MessageState(StrEnum):
    QUEUED = "queued"
    DELIVERED = "delivered"
    FAILED = "failed"
    EXPIRED = "expired"


class TeamState(StrEnum):
    CREATED = "created"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ApprovalState(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"


class WorkspaceCreate(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    root_path: str | None = None


class WorkspaceUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    state: WorkspaceState | None = None


class WorkspaceTrustDecision(StrictModel):
    decision: Literal["trust", "block"]
    reason: str = Field(min_length=1, max_length=2_000)
    evidence_refs: list[str] = Field(default_factory=list, max_length=100)


class KnowledgeBaseCreate(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    kind: str = Field(default="memory", min_length=1, max_length=80)
    source: str = Field(default="workspace-memory", min_length=1, max_length=500)
    permissions: list[str] = Field(default_factory=lambda: ["read"], max_length=32)
    retrieval: dict[str, Any] = Field(default_factory=lambda: {"limit": 20})
    memory_write_mode: Literal["read_only", "candidate", "accepted"] = "candidate"


class KnowledgeBaseUpdate(StrictModel):
    attached: bool | None = None
    retrieval: dict[str, Any] | None = None
    memory_write_mode: Literal["read_only", "candidate", "accepted"] | None = None
    reindex: bool = False


class WorkspaceView(StrictModel):
    id: str
    name: str
    root_path: str
    state: WorkspaceState
    trust_state: WorkspaceTrustState = WorkspaceTrustState.TRUSTED
    trust_evidence: dict[str, Any] = Field(default_factory=dict)
    trusted_at: str | None = None
    version: int
    created_at: str
    updated_at: str


class RunCreate(StrictModel):
    title: str = Field(min_length=1, max_length=200)
    initial_message: str | None = Field(default=None, max_length=100_000)
    root_agent: str = "root-architect"
    root_agent_definition_id: str | None = Field(default=None, max_length=200)
    model_profile: str = "logical/reasoning-large"
    budget_usd: float = Field(default=5.0, ge=0.0, le=100_000.0)


class RunView(StrictModel):
    id: str
    workspace_id: str
    title: str
    state: RunState
    root_agent: str
    root_agent_definition_id: str | None = None
    model_profile: str
    model_selection: str | None = None
    budget_usd: float
    spent_usd: float
    version: int
    created_at: str
    updated_at: str


class MessageCreate(StrictModel):
    content: str = Field(min_length=1, max_length=100_000)
    mode: Literal["discuss", "plan", "execute", "review"] = "execute"
    addressed_agent_id: str | None = None
    model_profile_override: str | None = None
    # ``None`` deliberately means "use the provider/model native default".  The
    # remaining values are sent only when the selected route advertises that exact
    # native control.  In particular, ``enabled`` is the boolean Ollama control; it
    # is never silently translated to an arbitrary low/medium/high effort level.
    reasoning_effort: ReasoningEffort | None = None


class MessageReceipt(StrictModel):
    accepted: bool
    run_id: str
    queued_at: str


EVENT_SNAPSHOT_MAX_PAGE_SIZE = 1000
EVENT_SNAPSHOT_LIMIT_PARAMETER = "limit"
EVENT_SNAPSHOT_LIMIT_HEADER = "X-Snapshot-Limit"
EVENT_SNAPSHOT_COUNT_HEADER = "X-Snapshot-Count"
EVENT_SNAPSHOT_HAS_MORE_HEADER = "X-Snapshot-Has-More"
EVENT_SNAPSHOT_NEXT_CURSOR_HEADER = "X-Snapshot-Next-Cursor"
EVENT_SNAPSHOT_HEADERS = (
    EVENT_SNAPSHOT_LIMIT_HEADER,
    EVENT_SNAPSHOT_COUNT_HEADER,
    EVENT_SNAPSHOT_HAS_MORE_HEADER,
    EVENT_SNAPSHOT_NEXT_CURSOR_HEADER,
)


class EventStreamCursorView(StrictModel):
    field: Literal["sequence"] = "sequence"
    scope: Literal["run"] = "run"
    initial_value: int = 0
    snapshot_page_size: int = EVENT_SNAPSHOT_MAX_PAGE_SIZE
    sse_query_parameter: Literal["after_sequence"] = "after_sequence"
    last_event_id_is_cursor: bool = False
    # Snapshot pagination is signalled out of band so the response body stays a bare
    # array: a client reads has-more/next-cursor from the headers named here.
    snapshot_limit_parameter: str = EVENT_SNAPSHOT_LIMIT_PARAMETER
    snapshot_max_page_size: int = EVENT_SNAPSHOT_MAX_PAGE_SIZE
    snapshot_limit_header: str = EVENT_SNAPSHOT_LIMIT_HEADER
    snapshot_count_header: str = EVENT_SNAPSHOT_COUNT_HEADER
    snapshot_has_more_header: str = EVENT_SNAPSHOT_HAS_MORE_HEADER
    snapshot_next_cursor_header: str = EVENT_SNAPSHOT_NEXT_CURSOR_HEADER


class EventContractView(StrictModel):
    api_version: str
    envelope_version: int
    vocabulary_schema_version: int
    vocabulary_closed: bool
    event_kinds: list[str]
    cursor: EventStreamCursorView


class RunUpdate(StrictModel):
    model_profile: str = Field(min_length=1, max_length=200)
    model_selection: str | None = Field(default=None, max_length=300)


class TaskView(StrictModel):
    id: str
    run_id: str
    title: str
    description: str
    state: TaskState
    assignee_agent_instance_id: str | None
    ordinal: int
    version: int = 1
    created_at: str
    updated_at: str


class AgentInstanceView(StrictModel):
    id: str
    run_id: str
    definition_id: str
    name: str
    title: str
    state: AgentState
    parent_agent_instance_id: str | None
    model_profile: str
    workspace_path: str | None
    worktree_id: str | None = None
    version: int = 1
    created_at: str
    updated_at: str


class AgentMessageCreate(StrictModel):
    run_id: str
    sender_agent_instance_id: str
    recipient_agent_instance_id: str | None = None
    task_id: str | None = None
    message_type: Literal[
        "request",
        "reply",
        "delegate",
        "inform",
        "challenge",
        "review",
        "handoff",
        "broadcast",
        "final",
    ]
    content: str = Field(min_length=1, max_length=200_000)
    refs: list[dict[str, Any]] = Field(default_factory=list)
    correlation_id: str | None = None
    causation_id: str | None = None


class AgentMessageView(StrictModel):
    id: str
    workspace_id: str
    run_id: str
    task_id: str | None
    sender_agent_instance_id: str
    recipient_agent_instance_id: str | None
    message_type: str
    state: MessageState
    content: str
    refs: list[dict[str, Any]]
    correlation_id: str
    causation_id: str | None
    created_at: str
    delivered_at: str | None
    expires_at: str | None


class TeamInstanceView(StrictModel):
    id: str
    run_id: str
    topology: str
    state: TeamState
    root_agent_instance_id: str | None
    member_ids: list[str]
    definition: dict[str, Any]
    created_at: str
    updated_at: str


class ApprovalDecision(StrictModel):
    decision: Literal["approve", "deny"]
    comment: str | None = Field(default=None, max_length=10_000)
    scope: Literal["once", "run", "workspace"] = "once"


class ApprovalResource(StrictModel):
    """Bounded, display-safe identity for the resource awaiting consent.

    Approval evidence deliberately cannot carry arbitrary dictionaries. Exact Tool
    and Skill arguments, runtime results, and final prose remain in their protected
    continuation stores; the operator-facing contract receives only stable identity
    fields and cryptographic fingerprints.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["tool", "skill_version", "network_destination", "run"]
    id: str = Field(min_length=1, max_length=300, pattern=r"^[^\x00-\x1f\x7f-\x9f]+$")
    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=160,
        pattern=r"^[^\x00-\x1f\x7f-\x9f]+$",
    )
    version: str | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        pattern=r"^[^\x00-\x1f\x7f-\x9f]+$",
    )
    operation: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        pattern=r"^[a-z][a-z0-9_.-]*$",
    )
    side_effect: str | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        pattern=r"^[a-z][a-z0-9_]*$",
    )
    authority_class: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$",
    )
    destination: str | None = Field(
        default=None,
        min_length=1,
        max_length=300,
        pattern=r"^[^\x00-\x1f\x7f-\x9f]+$",
    )
    invocation_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        pattern=r"^[^\x00-\x1f\x7f-\x9f]+$",
    )
    arguments_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    affected_target: ApprovalTarget | None = None
    authority: ApprovalAuthoritySummary | None = None


class ApprovalTarget(StrictModel):
    """A safe affected-target selector compiled from a manifest declaration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal[
        "workspace_path",
        "workspace",
        "run",
        "agent",
        "task",
        "schedule",
        "process",
        "command",
        "external_destination",
        "external_account",
        "external_entity",
        "ref",
    ]
    id: str = Field(min_length=1, max_length=500, pattern=r"^[^\x00-\x1f\x7f-\x9f]+$")
    label: str | None = Field(
        default=None,
        min_length=1,
        max_length=160,
        pattern=r"^[^\x00-\x1f\x7f-\x9f]+$",
    )
    operation: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$",
    )
    selector_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class ApprovalAuthoritySummary(StrictModel):
    """Bounded effective authority relevant to the exact requested action."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tools: tuple[str, ...] = Field(default=(), max_length=64)
    max_side_effect: Literal[
        "read_only",
        "workspace_write",
        "external_read",
        "external_write",
        "host_control",
        "credentialed_action",
        "destructive",
    ]
    allow_network: bool
    readable_scopes: tuple[str, ...] = Field(default=(), max_length=64)
    writable_scopes: tuple[str, ...] = Field(default=(), max_length=64)
    connection_refs: tuple[str, ...] = Field(default=(), max_length=64)
    network_scope: str = Field(
        min_length=1,
        max_length=120,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$",
    )

    @model_validator(mode="after")
    def bounded_unique_authority(self) -> ApprovalAuthoritySummary:
        for label, values in (
            ("tools", self.tools),
            ("readable_scopes", self.readable_scopes),
            ("writable_scopes", self.writable_scopes),
            ("connection_refs", self.connection_refs),
        ):
            if len(values) != len(set(values)):
                raise ValueError(f"approval authority {label} must be unique")
            if any(
                not value
                or len(value) > 300
                or any(ord(character) < 32 or 127 <= ord(character) <= 159 for character in value)
                for value in values
            ):
                raise ValueError(f"approval authority {label} contains unsafe evidence")
        return self


class ApprovalIntent(StrictModel):
    """Immutable informed-consent contract shared by executable producers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    producer: Literal["tool_broker", "skill_platform", "demo_runtime", "graph_runtime"]
    kind: Literal["tool_execution", "skill_invocation", "network_egress", "runtime_review"]
    continuation_kind: Literal["tool", "skill", "runtime"]
    continuation_id: str = Field(
        min_length=1,
        max_length=300,
        pattern=r"^[^\x00-\x1f\x7f-\x9f]+$",
    )
    actor_type: Literal["operator", "agent", "system", "tool", "provider", "worker"]
    actor_id: str = Field(
        min_length=1,
        max_length=200,
        pattern=r"^[^\x00-\x1f\x7f-\x9f]+$",
    )
    workspace_id: str = Field(
        min_length=1,
        max_length=200,
        pattern=r"^[^\x00-\x1f\x7f-\x9f]+$",
    )
    run_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        pattern=r"^[^\x00-\x1f\x7f-\x9f]+$",
    )
    task_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        pattern=r"^[^\x00-\x1f\x7f-\x9f]+$",
    )
    agent_instance_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        pattern=r"^[^\x00-\x1f\x7f-\x9f]+$",
    )
    action: str = Field(
        min_length=1,
        max_length=120,
        pattern=r"^[a-z][a-z0-9_.-]*$",
    )
    resource: ApprovalResource
    requested_scope: Literal["once"] = "once"
    duration: Literal["single_execution"] = "single_execution"
    request_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    resumable: Literal[True] = True

    @model_validator(mode="after")
    def producer_owns_continuation(self) -> ApprovalIntent:
        expected = {
            "tool_broker": ("tool_execution", "tool", "tool"),
            "skill_platform": ("skill_invocation", "skill", "skill_version"),
            "demo_runtime": ("runtime_review", "runtime", "run"),
            "graph_runtime": ("runtime_review", "runtime", "run"),
        }[self.producer]
        actual = (self.kind, self.continuation_kind, self.resource.type)
        if actual != expected:
            raise ValueError("approval producer, kind, continuation, and resource do not match")
        if self.producer in {"demo_runtime", "graph_runtime"} and self.run_id is None:
            raise ValueError("runtime approval intents require a run_id")
        if self.producer == "tool_broker" and self.agent_instance_id is None:
            raise ValueError("Tool approval intents require an agent_instance_id")
        if self.producer == "tool_broker" and self.resource.affected_target is None:
            raise ValueError("Tool approval intents require an affected-target projection")
        if self.producer == "tool_broker" and self.resource.authority is None:
            raise ValueError("Tool approval intents require effective authority evidence")
        if self.producer == "skill_platform" and self.resource.arguments_sha256 is None:
            raise ValueError("Skill approval intents require an arguments fingerprint")
        if (
            self.producer == "skill_platform"
            and self.resource.side_effect not in {None, "read_only"}
            and self.resource.affected_target is None
        ):
            raise ValueError("Side-effecting Skill approval intents require an affected target")
        if self.producer == "skill_platform" and self.resource.authority is None:
            raise ValueError("Skill approval intents require effective authority evidence")
        return self


def approval_request_sha256(value: Any) -> str:
    """Fingerprint an exact JSON request without retaining its content in consent evidence."""

    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class ApprovalView(StrictModel):
    id: str
    workspace_id: str
    run_id: str | None
    state: ApprovalState
    kind: str
    title: str
    summary: str
    details: dict[str, Any]
    continuation_kind: str = "runtime"
    continuation_id: str | None = None
    version: int = 1
    created_at: str
    decided_at: str | None
    decision_comment: str | None
    decision_scope: Literal["once", "run", "workspace"] | None = None
    continuation_dispatch_state: Literal["none", "pending", "dispatching", "dispatched"] = "none"
    continuation_attempt_count: int = 0
    continuation_dispatched_at: str | None = None


def approval_requested_event_payload(
    approval: ApprovalView,
    intent: ApprovalIntent,
) -> dict[str, Any]:
    """Canonical bounded request event; intentionally excludes decision prose."""

    if (
        approval.details != intent.model_dump(mode="json")
        or approval.kind != intent.kind
        or approval.continuation_kind != intent.continuation_kind
        or approval.continuation_id != intent.continuation_id
    ):
        raise ValueError("approval record does not match its immutable intent")
    return {
        "id": approval.id,
        "workspace_id": approval.workspace_id,
        "run_id": approval.run_id,
        "state": approval.state.value,
        "title": approval.title,
        "summary": approval.summary,
        **intent.model_dump(mode="json"),
        "details": intent.model_dump(mode="json"),
        "version": approval.version,
        "created_at": approval.created_at,
    }


def approval_decided_event_payload(approval: ApprovalView) -> dict[str, Any]:
    """Structural decision event without raw details or free-form operator comment."""

    identity: dict[str, Any] = {}
    try:
        intent = ApprovalIntent.model_validate(approval.details)
    except ValueError:
        # Command Hook approvals use an equivalent independently bounded contract.
        # Their continuation identity is still safe to project, while arbitrary
        # legacy details are never copied into a canonical decision event.
        pass
    else:
        identity = {
            "producer": intent.producer,
            "action": intent.action,
            "request_sha256": intent.request_sha256,
        }
    return {
        "id": approval.id,
        "workspace_id": approval.workspace_id,
        "run_id": approval.run_id,
        "state": approval.state.value,
        "kind": approval.kind,
        "continuation_kind": approval.continuation_kind,
        "continuation_id": approval.continuation_id,
        "decision_scope": approval.decision_scope,
        "version": approval.version,
        "decided_at": approval.decided_at,
        **identity,
    }


class CommandActor(StrictModel):
    type: Literal["operator", "service", "agent", "system"]
    id: str


class CommandEnvelope(StrictModel):
    """Authenticated mutation envelope shared by platform subsystems.

    API handlers construct this envelope from the authenticated principal and request
    context. Callers never get to assert a different actor identity.
    """

    command_id: str
    command_type: str = Field(pattern=r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")
    workspace_id: str
    actor: CommandActor
    idempotency_key: str = Field(min_length=8, max_length=256)
    correlation_id: str
    session_id: str | None = None
    run_id: str | None = None
    task_id: str | None = None
    agent_instance_id: str | None = None
    expected_version: int | None = Field(default=None, ge=0)
    causation_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    submitted_at: str


class ArtifactView(StrictModel):
    id: str
    workspace_id: str
    run_id: str | None
    name: str
    media_type: str
    sha256: str
    size_bytes: int
    storage_path: str
    metadata: dict[str, Any]
    created_at: str


class ProblemDetails(StrictModel):
    type: str = "about:blank"
    title: str
    status: int
    detail: str
    code: str
    instance: str | None = None
    extra: dict[str, Any] | None = None
