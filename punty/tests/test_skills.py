from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from punty.api.routers.skills import router as skills_router
from punty.app_state import AppState
from punty.domain import (
    ApprovalAuthoritySummary,
    ApprovalIntent,
    ApprovalResource,
    approval_request_sha256,
)
from punty.errors import Conflict, InvalidDefinition, PolicyDenied
from punty.events.models import Actor, EventAppend, EventEnvelope
from punty.ids import new_id
from punty.policy.models import GrantSet
from punty.skills.capabilities import authorize_skill
from punty.skills.compiler import SkillCompiler
from punty.skills.evaluation import SkillEvaluationService
from punty.skills.eventing import SkillEventEmitter
from punty.skills.invocation import (
    DelegateSkillAdapter,
    InlineSkillAdapter,
    SkillInvocationService,
    WorkflowSkillAdapter,
)
from punty.skills.models import (
    CompiledSkill,
    SkillCatalogEntry,
    SkillEvaluationResult,
    SkillEvaluationStatus,
    SkillExecutionMode,
    SkillExecutionResult,
    SkillInvocationRecord,
    SkillInvocationState,
    SkillInvokeRequest,
    SkillManifest,
    SkillPackagePayload,
    SkillReference,
    SkillResolveContext,
    SkillScope,
    SkillStatus,
)
from punty.skills.platform import SkillPlatform
from punty.skills.registry import SkillRegistry
from punty.skills.repository import SkillRepository
from punty.skills.resolver import SkillResolver, SlashCommandParser
from punty.store.sqlite import LocalStore

SKILL_TABLES = """
CREATE TABLE skill_definitions (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
 scope TEXT NOT NULL, workspace_id TEXT, owner TEXT NOT NULL, status TEXT NOT NULL,
 version INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX uq_skill_definition_identity
 ON skill_definitions(scope, COALESCE(workspace_id, ''), owner, name);
CREATE TABLE skill_versions (
 id TEXT PRIMARY KEY, skill_id TEXT NOT NULL, semantic_version TEXT NOT NULL,
 command TEXT NOT NULL, aliases_json TEXT NOT NULL, execution_mode TEXT NOT NULL,
 manifest_json TEXT NOT NULL, compiled_manifest_json TEXT NOT NULL,
 content_hash TEXT NOT NULL, provenance_json TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(skill_id, semantic_version)
);
CREATE TABLE skill_invocations (
 id TEXT PRIMARY KEY, skill_id TEXT NOT NULL, skill_version_id TEXT NOT NULL,
 workspace_id TEXT NOT NULL, run_id TEXT, agent_instance_id TEXT, state TEXT NOT NULL,
 arguments_json TEXT NOT NULL, result_json TEXT, effective_capabilities_json TEXT NOT NULL,
 approval_id TEXT, error TEXT, correlation_id TEXT NOT NULL,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE skill_evaluations (
 id TEXT PRIMARY KEY, skill_version_id TEXT NOT NULL, status TEXT NOT NULL,
 result_json TEXT NOT NULL, evidence_refs_json TEXT NOT NULL, created_at TEXT NOT NULL
);
"""


class RecordingHub:
    def __init__(self) -> None:
        self.events: list[EventEnvelope] = []

    async def publish(self, event: EventEnvelope) -> None:
        self.events.append(event)


class RecordingJournal:
    def __init__(self) -> None:
        self.hub = RecordingHub()
        self.appended: list[EventEnvelope] = []

    def append_sync(self, request: EventAppend) -> EventEnvelope:
        sequence = len(self.appended) + 1
        event = EventEnvelope(
            event_id=new_id("evt"),
            event_kind=request.event_kind,
            event_version=request.event_version,
            sequence=sequence,
            global_sequence=sequence,
            occurred_at="2026-08-10T00:00:00Z",
            workspace_id=request.workspace_id,
            run_id=request.run_id,
            turn_id=request.turn_id,
            task_id=request.task_id,
            agent_instance_id=request.agent_instance_id,
            aggregate=request.aggregate,
            actor=request.actor,
            correlation_id=request.correlation_id or new_id("corr"),
            causation_id=request.causation_id,
            payload=request.payload,
            metadata=request.metadata,
            previous_hash=None,
            event_hash=f"hash-{sequence}",
        )
        self.appended.append(event)
        return event


@pytest.fixture
def repository(tmp_path: Path) -> SkillRepository:
    store = LocalStore(tmp_path / "skills.db")
    with store.transaction() as connection:
        # The combined platform schema owns these tables.  Keep this focused suite
        # runnable against the pre-foundation Skills branch as well, but do not
        # create a second test-only schema when LocalStore has already installed the
        # authoritative contract.
        existing = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='skill_definitions'"
        ).fetchone()
        if existing is None:
            connection.executescript(SKILL_TABLES)
    # The production tables enforce workspace ownership.  Seed the real parent
    # instead of weakening foreign keys in the focused fixture.
    store.create_workspace(
        "Skills contract",
        str(tmp_path / "workspace"),
        workspace_id="ws_example",
    )
    return SkillRepository(store)


def package(
    *,
    name: str = "review",
    command: str | None = None,
    version: str = "1.0.0",
    scope: SkillScope = SkillScope.SYSTEM,
    owner: str = "punty",
    mode: SkillExecutionMode = SkillExecutionMode.INLINE,
    required: list[str] | None = None,
    approval_class: str = "none",
    result_schema: dict[str, Any] | None = None,
) -> SkillPackagePayload:
    execution: dict[str, Any] = {"mode": mode.value}
    if mode is SkillExecutionMode.DELEGATE:
        execution["agent_profile_ref"] = "agent://reviewer"
    if mode is SkillExecutionMode.WORKFLOW:
        execution["workflow_ref"] = "workflow://review"
    return SkillPackagePayload(
        manifest={
            "schema_version": 1,
            "name": name,
            "title": name.title(),
            "description": f"Run the {name} procedure.",
            "version": version,
            "command": command or name,
            "aliases": [f"{name}-alias"],
            "namespace": scope.value,
            "scope": scope.value,
            "owner": owner,
            "status": "enabled",
            "execution": execution,
            "instructions": {"entrypoint": "instructions.md"},
            "capability_policy": {
                "required": required or ["workspace.read"],
                "maximum_side_effect": "read_only",
                "allow_network": False,
                "readable_paths": ["workspace:**"],
                "approval_class": approval_class,
            },
            "arguments_schema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "additionalProperties": False,
            },
            "result_schema": result_schema
            or {
                "type": "object",
                "required": ["ok"],
                "properties": {"ok": {"type": "boolean"}},
                "additionalProperties": False,
            },
            "provenance": {"source": scope.value},
        },
        files={"instructions.md": f"Perform {name} without expanding authority."},
    )


def compile_package(value: SkillPackagePayload) -> CompiledSkill:
    scope = SkillScope(value.manifest["scope"])
    return SkillCompiler().compile_payload(
        value,
        source_scope=scope,
        workspace_trusted=scope not in {SkillScope.WORKSPACE, SkillScope.RUN},
    )


def insert(
    repository: SkillRepository, value: SkillPackagePayload, workspace_id: str | None = None
) -> SkillCatalogEntry:
    return repository.create(compile_package(value), workspace_id=workspace_id)


def grants(*tools: str) -> GrantSet:
    return GrantSet(tools=set(tools), readable_paths={"workspace:**"})


def test_root_schema_and_examples_are_wired_to_runtime_models() -> None:
    root = Path(__file__).parents[1]
    schema = json.loads((root / "schemas/skill-definition.schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    for example in ("review", "test"):
        document = yaml.safe_load((root / f"examples/skills/{example}.yaml").read_text())
        assert not list(validator.iter_errors(document))
        assert SkillManifest.model_validate(document).name == example


def test_typed_router_exposes_the_required_contract_and_idempotency_header() -> None:
    app = FastAPI()
    app.include_router(skills_router)
    document = app.openapi()
    paths = document["paths"]
    assert {
        "/api/v1/skills",
        "/api/v1/skills/resolve",
        "/api/v1/skills/invoke",
        "/api/v1/skills/{skill_id}",
        "/api/v1/skills/{skill_id}/versions",
        "/api/v1/skills/{skill_id}/enable",
        "/api/v1/skills/{skill_id}/disable",
        "/api/v1/skills/{skill_id}/deprecate",
        "/api/v1/skills/{skill_id}/test",
    } <= set(paths)
    create_parameters = paths["/api/v1/skills"]["post"]["parameters"]
    assert any(item["name"] == "Idempotency-Key" and item["required"] for item in create_parameters)
    schemas = document["components"]["schemas"]
    for request_name in ("SkillVersionCreateRequest", "SkillStateChangeRequest"):
        request_schema = schemas[request_name]
        assert "expected_version" in request_schema["required"]
        assert request_schema["properties"]["expected_version"]["minimum"] == 1


def test_skill_mutation_routes_reject_missing_expected_version_before_platform(
    state: AppState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def platform_must_not_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("mutation platform must not run without expected_version")

    def compiler_must_not_run(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Skill compiler must not parse a blind mutation")

    monkeypatch.setattr(state.skill_platform, "create_version", platform_must_not_run)
    monkeypatch.setattr(state.skill_platform, "set_status", platform_must_not_run)
    monkeypatch.setattr(state.skill_platform, "delete_skill", platform_must_not_run)
    monkeypatch.setattr(
        state.skill_platform.registry.compiler,
        "compile_payload",
        compiler_must_not_run,
    )
    app = FastAPI()
    app.state.harness = state
    app.include_router(skills_router)
    headers = {"Idempotency-Key": "definition-cas"}
    requests = [
        (
            "POST",
            "/api/v1/skills/skill_missing/versions",
            {
                "workspace_id": "ws_missing",
                "package": package().model_dump(mode="json"),
            },
        ),
        *[
            ("POST", f"/api/v1/skills/skill_missing/{action}", {"workspace_id": "ws_missing"})
            for action in ("enable", "disable", "deprecate")
        ],
        ("DELETE", "/api/v1/skills/skill_missing", {"workspace_id": "ws_missing"}),
    ]

    with TestClient(app) as client:
        for method, path, body in requests:
            response = client.request(method, path, json=body, headers=headers)
            assert response.status_code == 422
            assert any(
                item.get("loc", [])[-1:] == ["expected_version"]
                for item in response.json()["detail"]
            )


def test_live_application_composes_skills_into_state_and_openapi(
    state: AppState,
) -> None:
    from punty.api.app import create_app

    assert isinstance(state.skill_platform, SkillPlatform)
    paths = create_app().openapi()["paths"]
    assert "/api/v1/skills" in paths
    assert "/api/v1/skills/invoke" in paths
    assert "/api/v1/skills/resolve" in paths


def test_compiler_blocks_untrusted_workspace_before_io_and_rejects_executables(
    tmp_path: Path,
) -> None:
    compiler = SkillCompiler()
    with pytest.raises(PolicyDenied):
        compiler.compile_directory(
            tmp_path / "does-not-exist",
            source_scope=SkillScope.WORKSPACE,
            workspace_trusted=False,
        )

    root = tmp_path / "package"
    root.mkdir()
    (root / "skill.yaml").write_text(yaml.safe_dump(package().manifest))
    (root / "instructions.md").write_text("safe instructions")
    (root / "helper.sh").write_text("#!/bin/sh\nexit 0\n")
    with pytest.raises(InvalidDefinition, match="executable material"):
        compiler.compile_directory(root, source_scope=SkillScope.SYSTEM, workspace_trusted=False)


def test_compiler_rejects_symlink_and_unsafe_yaml(tmp_path: Path) -> None:
    root = tmp_path / "package"
    root.mkdir()
    (root / "skill.yaml").write_text(yaml.safe_dump(package().manifest))
    (root / "instructions.md").write_text("safe instructions")
    os.symlink(root / "instructions.md", root / "linked.md")
    with pytest.raises(InvalidDefinition, match="symbolic links"):
        SkillCompiler().compile_directory(
            root, source_scope=SkillScope.SYSTEM, workspace_trusted=False
        )
    (root / "linked.md").unlink()
    (root / "skill.yaml").write_text("!!python/object/apply:os.system ['echo unsafe']")
    with pytest.raises(InvalidDefinition, match="safe UTF-8 YAML"):
        SkillCompiler().compile_directory(
            root, source_scope=SkillScope.SYSTEM, workspace_trusted=False
        )


def test_compiler_rejects_secret_bearing_argument_contract() -> None:
    unsafe = package()
    unsafe.manifest["arguments_schema"] = {
        "type": "object",
        "properties": {"access_token": {"type": "string"}},
    }
    with pytest.raises(InvalidDefinition, match="secret-bearing field"):
        compile_package(unsafe)


@pytest.mark.parametrize(
    "unsafe_schema",
    [
        {"$ref": "https://example.invalid/schema.json"},
        {"$dynamicRef": "file:///etc/passwd"},
        {"$recursiveRef": "data:application/schema+json,%7B%7D"},
        {"$id": "https://example.invalid/base", "type": "object"},
        {"type": "string", "pattern": "^(a+)+$"},
        {"type": "object", "patternProperties": {"^(a+)+$": {"type": "string"}}},
    ],
)
def test_skill_schema_contract_rejects_retrieval_and_regex_keywords(
    unsafe_schema: dict[str, Any],
) -> None:
    unsafe = package()
    unsafe.manifest["arguments_schema"] = unsafe_schema

    with pytest.raises(InvalidDefinition):
        compile_package(unsafe)


def test_skill_schema_runtime_revalidates_persisted_contract_and_allows_local_defs() -> None:
    local_schema = {
        "type": "object",
        "$defs": {"path": {"type": "string", "maxLength": 128}},
        "required": ["path"],
        "properties": {"path": {"$ref": "#/$defs/path"}},
        "additionalProperties": False,
    }
    SkillInvocationService._validate_json(
        local_schema,
        {"path": "reports/review.md"},
        "skill arguments",
        1_024,
    )
    with pytest.raises(InvalidDefinition, match="local fragment"):
        SkillInvocationService._validate_json(
            {"$dynamicRef": "file:///etc/passwd"},
            {},
            "skill arguments",
            1_024,
        )


@pytest.mark.parametrize(
    "schema",
    [
        {"$defs": {"node": {"$ref": "#/$defs/node"}}, "$ref": "#/$defs/node"},
        {
            "$defs": {
                "left": {"$ref": "#/$defs/right"},
                "right": {"$ref": "#/$defs/left"},
            },
            "$ref": "#/$defs/left",
        },
    ],
)
def test_skill_schema_rejects_local_reference_cycles(schema: dict[str, Any]) -> None:
    unsafe = package()
    unsafe.manifest["arguments_schema"] = schema

    with pytest.raises(InvalidDefinition, match="local reference cycle"):
        compile_package(unsafe)
    with pytest.raises(InvalidDefinition, match="local reference cycle"):
        SkillInvocationService._validate_json(schema, {}, "skill arguments", 1_024)


def test_skill_schema_rejects_exponential_local_reference_expansion() -> None:
    definitions: dict[str, Any] = {"level_0": {"type": "string"}}
    for level in range(1, 16):
        reference = {"$ref": f"#/$defs/level_{level - 1}"}
        definitions[f"level_{level}"] = {"anyOf": [reference, dict(reference)]}
    schema = {"$defs": definitions, "$ref": "#/$defs/level_15"}
    unsafe = package()
    unsafe.manifest["arguments_schema"] = schema

    with pytest.raises(InvalidDefinition, match="expanded-reference cost"):
        compile_package(unsafe)


def test_repository_versions_are_immutable_and_semver_sorted(
    repository: SkillRepository,
) -> None:
    first = insert(repository, package(version="1.0.0"))
    second_compiled = compile_package(package(version="1.1.0"))
    second = repository.add_version(
        first.definition.id,
        second_compiled,
        workspace_id=None,
        expected_version=1,
    )
    versions = repository.list_versions(first.definition.id)
    assert [item.semantic_version for item in versions] == ["1.1.0", "1.0.0"]
    assert second.definition.version == 2
    assert repository.get_version(first.definition.id, "1.0.0").content_hash == (
        first.version.content_hash
    )
    assert (
        repository.add_version(first.definition.id, second_compiled, workspace_id=None).version.id
        == second.version.id
    )
    changed = package(version="1.1.0")
    changed.files["instructions.md"] = "different immutable content"
    with pytest.raises(Conflict, match="different content"):
        repository.add_version(first.definition.id, compile_package(changed), workspace_id=None)


def test_skill_definition_mutations_reject_stale_expected_version(
    repository: SkillRepository,
) -> None:
    first = insert(repository, package(name="cas", version="1.0.0"))
    second = repository.add_version(
        first.definition.id,
        compile_package(package(name="cas", version="2.0.0")),
        workspace_id=None,
        expected_version=first.definition.version,
    )
    assert second.definition.version == first.definition.version + 1

    with pytest.raises(Conflict, match="updated concurrently"):
        repository.add_version(
            first.definition.id,
            compile_package(package(name="cas", version="3.0.0")),
            workspace_id=None,
            expected_version=first.definition.version,
        )
    with pytest.raises(Conflict, match="updated concurrently"):
        repository.set_status(
            first.definition.id,
            SkillStatus.DISABLED,
            expected_version=first.definition.version,
        )
    with pytest.raises(Conflict, match="updated concurrently"):
        repository.delete_or_deprecate(
            first.definition.id,
            expected_version=first.definition.version,
        )


def test_delete_deprecates_referenced_history_but_removes_unreferenced_skill(
    repository: SkillRepository,
) -> None:
    unreferenced = insert(repository, package(name="throwaway"))
    definition, deleted = repository.delete_or_deprecate(unreferenced.definition.id)
    assert deleted and definition is None

    referenced = insert(repository, package(name="historical"))
    repository.create_invocation(
        skill_id=referenced.definition.id,
        skill_version_id=referenced.version.id,
        workspace_id="ws_example",
        run_id=None,
        agent_instance_id=None,
        state=SkillInvocationState.REQUESTED,
        arguments={},
        effective_capabilities={},
        approval_id=None,
        correlation_id=new_id("corr"),
    )
    definition, deleted = repository.delete_or_deprecate(referenced.definition.id)
    assert not deleted
    assert definition is not None and definition.status.value == "deprecated"
    assert repository.get_version(referenced.definition.id, "1.0.0").id == referenced.version.id


def test_resolver_exposes_collisions_aliases_and_namespaces(
    repository: SkillRepository,
) -> None:
    workspace_id = "ws_example"
    insert(repository, package(scope=SkillScope.SYSTEM, owner="punty"))
    insert(repository, package(scope=SkillScope.USER, owner="alice"))
    workspace_package = package(scope=SkillScope.WORKSPACE, owner="workspace")
    repository.create(
        SkillCompiler().compile_payload(
            workspace_package,
            source_scope=SkillScope.WORKSPACE,
            workspace_trusted=True,
        ),
        workspace_id=workspace_id,
    )
    resolver = SkillResolver(repository)
    context = SkillResolveContext(
        workspace_id=workspace_id, user_id="alice", workspace_trusted=True
    )
    resolution = resolver.resolve('/review "src/runtime file.py"', context)
    assert resolution.collision is True
    assert len(resolution.candidates) == 3
    assert resolution.selected is not None
    assert resolution.selected.entry.definition.scope is SkillScope.WORKSPACE
    explicit = resolver.resolve("/skill:system/review", context)
    assert explicit.collision is False
    assert explicit.selected is not None
    assert explicit.selected.entry.definition.scope is SkillScope.SYSTEM
    alias = resolver.resolve("/review-alias", context)
    assert alias.selected is not None and alias.selected.matched_alias
    with pytest.raises(Conflict, match="ambiguous slash command"):
        resolver.resolve_reference(SkillReference(command="review"), context)
    assert (
        resolver.resolve_reference(
            SkillReference(command="review", scope=SkillScope.WORKSPACE), context
        ).definition.scope
        is SkillScope.WORKSPACE
    )
    parsed = SlashCommandParser().parse('/review "src/runtime file.py" --changed')
    assert parsed.arguments == ("src/runtime file.py", "--changed")


def test_untrusted_workspace_skill_is_unavailable(repository: SkillRepository) -> None:
    value = package(scope=SkillScope.WORKSPACE, owner="workspace")
    repository.create(
        SkillCompiler().compile_payload(
            value,
            source_scope=SkillScope.WORKSPACE,
            workspace_trusted=True,
        ),
        workspace_id="ws_example",
    )
    resolution = SkillResolver(repository).resolve(
        "/review",
        SkillResolveContext(workspace_id="ws_example", workspace_trusted=False),
    )
    assert resolution.selected is None
    assert resolution.candidates == []
    assert resolution.unavailable_reasons == ["workspace:review requires a trusted workspace"]


@pytest.mark.asyncio
async def test_resolution_event_never_persists_raw_argument_text(
    repository: SkillRepository,
) -> None:
    insert(repository, package())
    journal = RecordingJournal()
    registry = SkillRegistry(
        repository,
        SkillCompiler(),
        SkillResolver(repository),
        SkillEventEmitter(journal),
        lambda _: True,
    )
    sentinel = "operator-private-resolution-value"

    await registry.resolve(
        f"/review --note {sentinel}",
        SkillResolveContext(workspace_id="ws_example", workspace_trusted=True),
        Actor(type="operator", id="user_local"),
    )

    requested = journal.appended[0]
    assert requested.payload["command"] == "/review"
    assert sentinel not in requested.model_dump_json()


def test_capability_intersection_never_expands_grants() -> None:
    compiled = compile_package(package(required=["workspace.read", "test.run"]))
    decision = authorize_skill(
        compiled.manifest,
        invoker_grants=GrantSet(
            tools={"workspace.read", "test.run", "secret.tool"},
            allow_network=False,
            readable_paths={"workspace:**"},
        ),
        workspace_grants=GrantSet(
            tools={"workspace.read", "test.run"},
            allow_network=True,
            readable_paths={"workspace:**"},
        ),
        approval_grants=GrantSet(
            tools={"workspace.read", "test.run", "approval.cannot.add"},
            allow_network=True,
            readable_paths={"workspace:**"},
        ),
    )
    assert decision.allowed
    assert decision.effective_grants.tools == {"workspace.read", "test.run"}
    assert decision.effective_grants.allow_network is False
    denied = authorize_skill(
        compiled.manifest,
        invoker_grants=grants("workspace.read"),
        workspace_grants=grants("workspace.read", "test.run"),
    )
    assert not denied.allowed
    assert denied.missing_capabilities == ["test.run"]


@pytest.mark.parametrize("mode", list(SkillExecutionMode))
async def test_invocation_executes_all_adapters_and_emits_ordered_events(
    repository: SkillRepository, mode: SkillExecutionMode
) -> None:
    entry = insert(repository, package(name=f"review-{mode.value}", mode=mode))
    journal = RecordingJournal()

    async def handler(context):  # type: ignore[no-untyped-def]
        assert context.effective_grants.tools == {"workspace.read"}
        return SkillExecutionResult(value={"ok": True}, evidence_refs=["event:1"])

    service = SkillInvocationService(
        repository,
        SkillResolver(repository),
        SkillEventEmitter(journal),
        lambda _workspace_id: True,
        {
            SkillExecutionMode.INLINE: InlineSkillAdapter(handler),
            SkillExecutionMode.DELEGATE: DelegateSkillAdapter(handler),
            SkillExecutionMode.WORKFLOW: WorkflowSkillAdapter(handler),
        },
    )
    record = await service.invoke(
        SkillInvokeRequest(
            workspace_id="ws_example",
            skill_ref=SkillReference(skill_id=entry.definition.id),
            arguments={"path": "src"},
        ),
        actor=Actor(type="operator", id="user_local"),
        invoker_grants=grants("workspace.read", "not-retained"),
        workspace_grants=grants("workspace.read"),
    )
    assert record.state is SkillInvocationState.COMPLETED
    assert record.effective_capabilities["tools"] == ["workspace.read"]
    assert [item.event_kind for item in journal.appended] == [
        "skill.resolution_requested",
        "skill.resolved",
        "skill.invocation_requested",
        "skill.invocation_resolved",
        "skill.invocation_validated",
        "skill.invocation_authorized",
        "skill.invocation_context_built",
        "skill.invocation_started",
        "skill.invocation_completed",
    ]
    assert journal.hub.events == journal.appended


async def test_approval_resume_remains_attenuated(repository: SkillRepository) -> None:
    entry = insert(repository, package(approval_class="operator.external"))
    journal = RecordingJournal()

    class Requester:
        async def request(
            self,
            invocation: SkillInvocationRecord,
            entry: SkillCatalogEntry,
            effective_grants: GrantSet,
            approval_class: str,
        ) -> str:
            intent = ApprovalIntent(
                producer="skill_platform",
                kind="skill_invocation",
                continuation_kind="skill",
                continuation_id=invocation.id,
                actor_type="operator",
                actor_id="user_local",
                workspace_id=invocation.workspace_id,
                run_id=invocation.run_id,
                agent_instance_id=invocation.agent_instance_id,
                action="skill.invoke",
                resource=ApprovalResource(
                    type="skill_version",
                    id=entry.version.id,
                    name=f"/{entry.version.command}",
                    version=entry.version.semantic_version,
                    operation="skill.invoke",
                    side_effect="read_only",
                    authority_class=approval_class,
                    invocation_id=invocation.id,
                    arguments_sha256=approval_request_sha256(invocation.arguments),
                    authority=ApprovalAuthoritySummary(
                        tools=tuple(sorted(effective_grants.tools)),
                        max_side_effect="read_only",
                        allow_network=effective_grants.allow_network,
                        readable_scopes=tuple(sorted(effective_grants.readable_paths)),
                        writable_scopes=tuple(sorted(effective_grants.writable_paths)),
                        connection_refs=tuple(sorted(effective_grants.connection_ids)),
                        network_scope=("allowed" if effective_grants.allow_network else "deny"),
                    ),
                ),
                request_sha256=approval_request_sha256({"skill_invocation_id": invocation.id}),
            )
            return repository.store.create_approval(
                invocation.workspace_id,
                invocation.run_id,
                "skill_invocation",
                "Approve Skill invocation",
                "Attenuated capability review",
                intent.model_dump(mode="json"),
                approval_id="approval_example",
                continuation_kind="skill",
                continuation_id=invocation.id,
            ).id

    async def handler(context):  # type: ignore[no-untyped-def]
        assert context.effective_grants.tools == {"workspace.read"}
        return SkillExecutionResult(value={"ok": True})

    service = SkillInvocationService(
        repository,
        SkillResolver(repository),
        SkillEventEmitter(journal),
        lambda _workspace_id: True,
        {
            SkillExecutionMode.INLINE: InlineSkillAdapter(handler),
            SkillExecutionMode.DELEGATE: DelegateSkillAdapter(handler),
            SkillExecutionMode.WORKFLOW: WorkflowSkillAdapter(handler),
        },
        Requester(),
    )
    pending = await service.invoke(
        SkillInvokeRequest(
            workspace_id="ws_example",
            skill_ref=SkillReference(skill_id=entry.definition.id),
        ),
        actor=Actor(type="operator", id="user_local"),
        invoker_grants=grants("workspace.read", "invoker.extra"),
        workspace_grants=grants("workspace.read", "workspace.extra"),
    )
    assert pending.state is SkillInvocationState.APPROVAL_REQUIRED
    repository.store.decide_approval(
        pending.approval_id or "",
        approved=True,
        comment="approved for focused contract test",
        scope="once",
    )

    async def evaluator(_entry, _suite_ref, _authority):  # type: ignore[no-untyped-def]
        return SkillEvaluationResult(status=SkillEvaluationStatus.FAILED)

    platform = SkillPlatform(
        SkillRegistry(
            repository,
            SkillCompiler(),
            SkillResolver(repository),
            SkillEventEmitter(journal),
            lambda _workspace_id: True,
        ),
        service,
        SkillEvaluationService(
            repository,
            SkillEventEmitter(journal),
            lambda _workspace_id: True,
            evaluator,
        ),
        lambda _agent_id: grants("workspace.read", "invoker.extra"),
        lambda _workspace_id: grants("workspace.read", "workspace.extra"),
    )
    completed = await platform.resolve_approval(pending.approval_id or "")
    assert completed.state is SkillInvocationState.COMPLETED
    assert completed.effective_capabilities["tools"] == ["workspace.read"]


async def test_invalid_output_is_durable_failure(repository: SkillRepository) -> None:
    entry = insert(repository, package())
    journal = RecordingJournal()

    async def invalid(_context):  # type: ignore[no-untyped-def]
        return SkillExecutionResult(value={"unexpected": True})

    service = SkillInvocationService(
        repository,
        SkillResolver(repository),
        SkillEventEmitter(journal),
        lambda _workspace_id: True,
        {
            SkillExecutionMode.INLINE: InlineSkillAdapter(invalid),
            SkillExecutionMode.DELEGATE: DelegateSkillAdapter(invalid),
            SkillExecutionMode.WORKFLOW: WorkflowSkillAdapter(invalid),
        },
    )
    record = await service.invoke(
        SkillInvokeRequest(
            workspace_id="ws_example",
            skill_ref=SkillReference(skill_id=entry.definition.id),
        ),
        actor=Actor(type="operator", id="user_local"),
        invoker_grants=grants("workspace.read"),
        workspace_grants=grants("workspace.read"),
    )
    assert record.state is SkillInvocationState.FAILED
    assert "schema validation" in (record.error or "")


async def test_evaluation_records_evidence_and_canonical_event(
    repository: SkillRepository,
) -> None:
    entry = insert(repository, package())
    journal = RecordingJournal()

    async def evaluator(_entry, suite_ref, _authority):  # type: ignore[no-untyped-def]
        assert suite_ref == "eval://review-contract"
        return SkillEvaluationResult(
            status=SkillEvaluationStatus.PASSED,
            result={"fixtures": 4},
            evidence_refs=["artifact_eval_report"],
        )

    service = SkillEvaluationService(
        repository,
        SkillEventEmitter(journal),
        lambda _workspace_id: True,
        evaluator,
    )
    record = await service.evaluate(
        entry.definition.id,
        workspace_id="ws_example",
        run_id=None,
        suite_ref="eval://review-contract",
        actor=Actor(type="operator", id="user_local"),
    )
    assert record.status is SkillEvaluationStatus.PASSED
    assert record.evidence_refs == ["artifact_eval_report"]
    assert journal.appended[-1].event_kind == "skill.evaluation_completed"
