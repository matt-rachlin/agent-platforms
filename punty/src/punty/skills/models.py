from __future__ import annotations

import re
from enum import StrEnum
from typing import Any, Literal

from pydantic import ConfigDict, Field, model_validator

from punty.domain import StrictModel
from punty.policy.models import GrantSet

_SEMVER = re.compile(
    r"^(0|[1-9][0-9]*)\."
    r"(0|[1-9][0-9]*)\."
    r"(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_COMMAND = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


class SkillScope(StrEnum):
    SYSTEM = "system"
    USER = "user"
    WORKSPACE = "workspace"
    RUN = "run"


class SkillStatus(StrEnum):
    DRAFT = "draft"
    ENABLED = "enabled"
    DISABLED = "disabled"
    DEPRECATED = "deprecated"


class SkillExecutionMode(StrEnum):
    INLINE = "inline"
    DELEGATE = "delegate"
    WORKFLOW = "workflow"


class SkillInvocationState(StrEnum):
    REQUESTED = "requested"
    RESOLVED = "resolved"
    VALIDATED = "validated"
    AUTHORIZED = "authorized"
    APPROVAL_REQUIRED = "approval_required"
    DENIED = "denied"
    CONTEXT_BUILT = "context_built"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    EVALUATED = "evaluated"


class SkillEvaluationStatus(StrEnum):
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"


class FrozenSkillModel(StrictModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SkillExecution(FrozenSkillModel):
    mode: SkillExecutionMode
    workflow_ref: str | None = Field(default=None, max_length=500)
    agent_profile_ref: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_mode_reference(self) -> SkillExecution:
        if self.mode is SkillExecutionMode.WORKFLOW and not self.workflow_ref:
            raise ValueError("workflow skills require execution.workflow_ref")
        if self.mode is SkillExecutionMode.DELEGATE and not self.agent_profile_ref:
            raise ValueError("delegate skills require execution.agent_profile_ref")
        if self.mode is SkillExecutionMode.INLINE and (
            self.workflow_ref is not None or self.agent_profile_ref is not None
        ):
            raise ValueError("inline skills cannot declare delegate/workflow references")
        if self.mode is SkillExecutionMode.DELEGATE and self.workflow_ref is not None:
            raise ValueError("delegate skills cannot declare execution.workflow_ref")
        if self.mode is SkillExecutionMode.WORKFLOW and self.agent_profile_ref is not None:
            raise ValueError("workflow skills cannot declare execution.agent_profile_ref")
        return self


class SkillInstructions(FrozenSkillModel):
    entrypoint: str = Field(min_length=1, max_length=500)
    modules: list[str] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def require_unique_modules(self) -> SkillInstructions:
        if len(self.modules) != len(set(self.modules)):
            raise ValueError("instructions.modules contains duplicates")
        return self


class SkillCapabilityPolicy(FrozenSkillModel):
    """The maximum authority a skill is allowed to retain from its invoker.

    ``required`` contains registered tool/capability identifiers. The remaining
    fields mirror the durable GrantSet dimensions so intersection cannot
    accidentally attenuate only tools while retaining broader network, path, or
    delegation authority.
    """

    required: list[str] = Field(default_factory=list, max_length=256)
    mcp_servers: list[str] = Field(default_factory=list, max_length=128)
    api_scopes: list[str] = Field(default_factory=list, max_length=128)
    connection_ids: list[str] = Field(default_factory=list, max_length=128)
    maximum_side_effect: Literal[
        "read_only",
        "workspace_write",
        "external_read",
        "external_write",
        "host_control",
        "credentialed_action",
        "destructive",
    ] = "read_only"
    allow_network: bool = False
    readable_paths: list[str] = Field(default_factory=lambda: ["workspace:**"], max_length=128)
    writable_paths: list[str] = Field(default_factory=list, max_length=128)
    may_spawn_agents: bool = False
    max_children: int = Field(default=0, ge=0, le=128)
    approval_class: str = Field(default="none", min_length=1, max_length=120)

    @model_validator(mode="after")
    def require_unique_capabilities(self) -> SkillCapabilityPolicy:
        for label, values in (
            ("required", self.required),
            ("mcp_servers", self.mcp_servers),
            ("api_scopes", self.api_scopes),
            ("connection_ids", self.connection_ids),
            ("readable_paths", self.readable_paths),
            ("writable_paths", self.writable_paths),
        ):
            if len(values) != len(set(values)):
                raise ValueError(f"capability_policy.{label} contains duplicates")
        return self

    def as_grants(self) -> GrantSet:
        return GrantSet(
            tools=set(self.required),
            mcp_servers=set(self.mcp_servers),
            api_scopes=set(self.api_scopes),
            connection_ids=set(self.connection_ids),
            max_side_effect=self.maximum_side_effect,
            allow_network=self.allow_network,
            readable_paths=set(self.readable_paths),
            writable_paths=set(self.writable_paths),
            may_spawn_agents=self.may_spawn_agents,
            max_children=self.max_children,
        )


class SkillLimits(FrozenSkillModel):
    max_cost_usd: float = Field(default=0.0, ge=0.0, le=100_000.0)
    max_seconds: int = Field(default=1_200, ge=1, le=86_400)
    max_tool_calls: int = Field(default=30, ge=0, le=10_000)
    max_argument_bytes: int = Field(default=100_000, ge=1, le=2_000_000)
    max_result_bytes: int = Field(default=2_000_000, ge=1, le=10_000_000)


SchemaValue = dict[str, Any] | str


class SkillConsentProjection(FrozenSkillModel):
    """Declarative safe argument selectors for side-effecting Skill consent."""

    target_type: Literal[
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
    selector_paths: tuple[str, ...] = Field(default=(), max_length=4)
    context: Literal["workspace", "run", "agent"] | None = None
    operation_path: str | None = None
    fingerprint_paths: tuple[str, ...] = Field(default=(), max_length=8)
    target_label: str = Field(min_length=1, max_length=160)
    review_summary: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def validate_projection(self) -> SkillConsentProjection:
        if bool(self.selector_paths) == bool(self.context):
            raise ValueError("Skill consent requires selectors or one context target")
        pattern = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+))*$")
        paths = (*self.selector_paths, *self.fingerprint_paths)
        if self.operation_path is not None:
            paths = (*paths, self.operation_path)
        if len(paths) != len(set(paths)):
            raise ValueError("Skill consent selector paths must be unique")
        if any(pattern.fullmatch(item) is None for item in paths):
            raise ValueError("Skill consent selector paths are invalid")
        for value in (self.target_label, self.review_summary):
            if any(ord(character) < 32 or 127 <= ord(character) <= 159 for character in value):
                raise ValueError("Skill consent display evidence contains control characters")
        return self


class SkillManifest(FrozenSkillModel):
    schema_version: Literal[1] = 1
    skill_id: str | None = Field(default=None, pattern=r"^skill_[A-Za-z0-9_-]+$")
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{1,62}$")
    title: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=1_000)
    version: str
    command: str
    aliases: list[str] = Field(default_factory=list, max_length=64)
    namespace: SkillScope | None = None
    scope: SkillScope
    owner: str = Field(min_length=1, max_length=200)
    status: SkillStatus = SkillStatus.DRAFT
    tags: list[str] = Field(default_factory=list, max_length=64)
    execution: SkillExecution
    instructions: SkillInstructions
    capability_policy: SkillCapabilityPolicy
    allowed_models: list[str] = Field(default_factory=list, max_length=128)
    tool_policy_ref: str | None = Field(default=None, max_length=500)
    context_policy_ref: str | None = Field(default=None, max_length=500)
    memory_policy_ref: str | None = Field(default=None, max_length=500)
    hook_bindings: list[str] = Field(default_factory=list, max_length=128)
    arguments_schema: SchemaValue
    result_schema: SchemaValue
    limits: SkillLimits = Field(default_factory=SkillLimits)
    compatibility: dict[str, Any] = Field(default_factory=dict)
    evaluations: list[str] = Field(default_factory=list, max_length=128)
    examples: list[str] = Field(default_factory=list, max_length=128)
    provenance: dict[str, Any] = Field(min_length=1)
    signature: dict[str, Any] | None = None
    consent_projection: SkillConsentProjection | None = None

    @model_validator(mode="after")
    def validate_identity(self) -> SkillManifest:
        if _SEMVER.fullmatch(self.version) is None:
            raise ValueError("version must be valid Semantic Versioning 2.0.0")
        semver_sort_key(self.version)
        commands = [self.command, *self.aliases]
        invalid = [value for value in commands if _COMMAND.fullmatch(value) is None]
        if invalid:
            raise ValueError(f"invalid slash command or alias: {invalid[0]!r}")
        if len(commands) != len(set(commands)):
            raise ValueError("command and aliases must be unique")
        if len(self.tags) != len(set(self.tags)):
            raise ValueError("tags must be unique")
        if len(self.allowed_models) != len(set(self.allowed_models)):
            raise ValueError("allowed_models must be unique")
        for label, values in (
            ("hook_bindings", self.hook_bindings),
            ("evaluations", self.evaluations),
            ("examples", self.examples),
        ):
            if len(values) != len(set(values)):
                raise ValueError(f"{label} must be unique")
        if (
            self.capability_policy.approval_class != "none"
            and self.capability_policy.maximum_side_effect != "read_only"
            and self.consent_projection is None
        ):
            raise ValueError("side-effecting approval-gated Skills require a consent_projection")
        return self

    @property
    def effective_namespace(self) -> SkillScope:
        return self.namespace or self.scope


class CompiledSkill(FrozenSkillModel):
    manifest: SkillManifest
    instruction_text: str
    modules: dict[str, str] = Field(default_factory=dict)
    arguments_schema: dict[str, Any]
    result_schema: dict[str, Any]
    file_hashes: dict[str, str]
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class SkillDefinitionRecord(FrozenSkillModel):
    id: str
    name: str
    title: str
    description: str
    scope: SkillScope
    workspace_id: str | None
    owner: str
    status: SkillStatus
    version: int
    created_at: str
    updated_at: str


class SkillVersionRecord(FrozenSkillModel):
    id: str
    skill_id: str
    semantic_version: str
    command: str
    aliases: list[str]
    execution_mode: SkillExecutionMode
    manifest: SkillManifest
    compiled: CompiledSkill
    content_hash: str
    provenance: dict[str, Any]
    created_at: str


class SkillCatalogEntry(FrozenSkillModel):
    definition: SkillDefinitionRecord
    version: SkillVersionRecord


class SkillCatalogSummary(FrozenSkillModel):
    definition: SkillDefinitionRecord
    skill_version_id: str
    semantic_version: str
    command: str
    aliases: list[str]
    execution_mode: SkillExecutionMode
    content_hash: str
    provenance: dict[str, Any]
    available: bool = True
    unavailable_reason: str | None = None

    @classmethod
    def from_entry(
        cls,
        entry: SkillCatalogEntry,
        *,
        available: bool = True,
        unavailable_reason: str | None = None,
    ) -> SkillCatalogSummary:
        return cls(
            definition=entry.definition,
            skill_version_id=entry.version.id,
            semantic_version=entry.version.semantic_version,
            command=entry.version.command,
            aliases=entry.version.aliases,
            execution_mode=entry.version.execution_mode,
            content_hash=entry.version.content_hash,
            provenance=entry.version.provenance,
            available=available,
            unavailable_reason=unavailable_reason,
        )


class SkillDeleteResult(FrozenSkillModel):
    skill_id: str
    deleted: bool
    definition: SkillDefinitionRecord | None


class SkillResolutionCandidate(FrozenSkillModel):
    entry: SkillCatalogEntry
    matched_name: str
    matched_alias: bool


class SkillResolution(FrozenSkillModel):
    command: str
    arguments_text: str
    selected: SkillResolutionCandidate | None
    candidates: list[SkillResolutionCandidate]
    collision: bool
    unavailable_reasons: list[str] = Field(default_factory=list)


class SkillResolveContext(FrozenSkillModel):
    workspace_id: str
    run_id: str | None = None
    user_id: str = "user_local"
    workspace_trusted: bool = False


class SkillInvocationRecord(FrozenSkillModel):
    id: str
    skill_id: str
    skill_version_id: str
    workspace_id: str
    run_id: str | None
    agent_instance_id: str | None
    state: SkillInvocationState
    arguments: dict[str, Any]
    result: dict[str, Any] | None
    effective_capabilities: dict[str, Any]
    approval_id: str | None
    error: str | None
    correlation_id: str
    created_at: str
    updated_at: str


class SkillEvaluationRecord(FrozenSkillModel):
    id: str
    skill_version_id: str
    status: SkillEvaluationStatus
    result: dict[str, Any]
    evidence_refs: list[str]
    created_at: str


class SkillReference(FrozenSkillModel):
    command: str | None = None
    skill_id: str | None = None
    scope: SkillScope | None = None
    version: str | None = None

    @model_validator(mode="after")
    def require_reference(self) -> SkillReference:
        if bool(self.command) == bool(self.skill_id):
            raise ValueError("exactly one of command or skill_id is required")
        if self.command is not None and _COMMAND.fullmatch(self.command) is None:
            raise ValueError("invalid skill command")
        if self.version is not None and _SEMVER.fullmatch(self.version) is None:
            raise ValueError("invalid skill version")
        return self


class SkillInvokeRequest(FrozenSkillModel):
    workspace_id: str
    run_id: str | None = None
    agent_instance_id: str | None = None
    skill_ref: SkillReference
    arguments: dict[str, Any] = Field(default_factory=dict)
    correlation_id: str | None = None
    causation_id: str | None = None


class SkillExecutionContext(FrozenSkillModel):
    invocation_id: str
    workspace_id: str
    run_id: str | None
    agent_instance_id: str | None
    compiled: CompiledSkill
    arguments: dict[str, Any]
    effective_grants: GrantSet
    correlation_id: str
    causation_id: str | None = None


class SkillExecutionResult(FrozenSkillModel):
    value: dict[str, Any]
    artifact_refs: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    usage: dict[str, Any] = Field(default_factory=dict)


class SkillAuthorization(FrozenSkillModel):
    allowed: bool
    requires_approval: bool = False
    reason: str
    effective_grants: GrantSet
    missing_capabilities: list[str] = Field(default_factory=list)


class SkillEvaluationResult(FrozenSkillModel):
    status: SkillEvaluationStatus
    result: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: list[str] = Field(default_factory=list)


class SkillEvaluationContext(FrozenSkillModel):
    """Server-derived authority supplied to a deployment evaluation adapter."""

    workspace_id: str
    run_id: str | None = None
    agent_instance_id: str | None = None
    correlation_id: str
    causation_id: str | None = None
    effective_grants: GrantSet = Field(default_factory=GrantSet)


class SkillPackagePayload(FrozenSkillModel):
    """Transport-safe representation of a declarative package.

    Values are UTF-8 text files. Binary assets are intentionally accepted only
    through the filesystem/archive import adapter, never embedded in management
    API JSON.
    """

    manifest: dict[str, Any]
    files: dict[str, str] = Field(default_factory=dict)


class SkillCreateRequest(FrozenSkillModel):
    workspace_id: str
    run_id: str | None = None
    correlation_id: str | None = Field(default=None, min_length=4, max_length=200)
    causation_id: str | None = Field(default=None, min_length=4, max_length=200)
    package: SkillPackagePayload


class SkillVersionCreateRequest(FrozenSkillModel):
    workspace_id: str
    run_id: str | None = None
    correlation_id: str | None = Field(default=None, min_length=4, max_length=200)
    causation_id: str | None = Field(default=None, min_length=4, max_length=200)
    package: SkillPackagePayload
    expected_version: int = Field(ge=1)


class SkillResolveRequest(FrozenSkillModel):
    workspace_id: str
    command_text: str = Field(min_length=1, max_length=100_000)
    run_id: str | None = None
    correlation_id: str | None = Field(default=None, min_length=4, max_length=200)
    causation_id: str | None = Field(default=None, min_length=4, max_length=200)


class SkillApiInvokeRequest(FrozenSkillModel):
    workspace_id: str
    run_id: str | None = None
    agent_instance_id: str | None = None
    skill_ref: SkillReference
    arguments: dict[str, Any] = Field(default_factory=dict)
    correlation_id: str | None = Field(default=None, min_length=4, max_length=200)
    causation_id: str | None = Field(default=None, min_length=4, max_length=200)


class SkillTestRequest(FrozenSkillModel):
    workspace_id: str
    run_id: str | None = None
    agent_instance_id: str | None = None
    suite_ref: str | None = Field(default=None, max_length=500)
    correlation_id: str | None = Field(default=None, min_length=4, max_length=200)
    causation_id: str | None = Field(default=None, min_length=4, max_length=200)


class SkillStateChangeRequest(FrozenSkillModel):
    workspace_id: str
    run_id: str | None = None
    expected_version: int = Field(ge=1)
    correlation_id: str | None = Field(default=None, min_length=4, max_length=200)
    causation_id: str | None = Field(default=None, min_length=4, max_length=200)


def semver_sort_key(value: str) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
    """Return an ascending SemVer precedence key; build metadata is ignored."""

    match = _SEMVER.fullmatch(value)
    if match is None:
        raise ValueError(f"invalid semantic version: {value!r}")
    major, minor, patch = (int(match.group(index)) for index in (1, 2, 3))
    prerelease = match.group(4)
    if prerelease is None:
        return major, minor, patch, 1, ()
    identifiers: list[tuple[int, int | str]] = []
    for identifier in prerelease.split("."):
        if identifier.isdigit():
            if len(identifier) > 1 and identifier.startswith("0"):
                raise ValueError("numeric prerelease identifiers cannot contain leading zeroes")
            identifiers.append((0, int(identifier)))
        else:
            identifiers.append((1, identifier))
    return major, minor, patch, 0, tuple(identifiers)
