from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from punty.errors import PolicyDenied
from punty.ids import new_id
from punty.skills.compiler import SkillCompiler
from punty.skills.models import (
    CompiledSkill,
    SkillEvaluationStatus,
    SkillInvocationState,
    SkillPackagePayload,
    SkillReference,
    SkillResolveContext,
    SkillScope,
)
from punty.skills.repository import SkillRepository
from punty.skills.resolver import SkillResolver
from punty.store.sqlite import LocalStore

WORKSPACE_ID = "ws_skill_identity"
RUN_ONE = "run_skill_identity_one"
RUN_TWO = "run_skill_identity_two"


def _compiled_run_skill(owner: str) -> CompiledSkill:
    payload = SkillPackagePayload(
        manifest={
            "schema_version": 1,
            "name": "private-review",
            "title": "Private review",
            "description": "Review only within the owning run.",
            "version": "1.0.0",
            "command": "private-review",
            "aliases": [],
            "namespace": "run",
            "scope": "run",
            "owner": owner,
            "status": "enabled",
            "execution": {"mode": "inline"},
            "instructions": {"entrypoint": "instructions.md"},
            "capability_policy": {
                "required": ["workspace.read"],
                "maximum_side_effect": "read_only",
                "allow_network": False,
                "readable_paths": ["workspace:**"],
                "approval_class": "none",
            },
            "arguments_schema": {
                "type": "object",
                "additionalProperties": False,
            },
            "result_schema": {
                "type": "object",
                "required": ["ok"],
                "properties": {"ok": {"type": "boolean"}},
                "additionalProperties": False,
            },
            "provenance": {"source": "run-identity-test"},
        },
        files={"instructions.md": f"Review only for {owner}."},
    )
    return SkillCompiler().compile_payload(
        payload,
        source_scope=SkillScope.RUN,
        workspace_trusted=True,
    )


def _seed_authority(store: LocalStore, tmp_path: Path) -> SkillRepository:
    store.create_workspace(
        "Skill identity",
        str(tmp_path / "workspace"),
        workspace_id=WORKSPACE_ID,
    )
    for run_id in (RUN_ONE, RUN_TWO):
        store.create_run(
            WORKSPACE_ID,
            run_id,
            "root",
            "logical/general",
            1.0,
            run_id=run_id,
        )
    return SkillRepository(store)


def _index_shapes(database: Path) -> dict[str, tuple[Any, ...]]:
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    try:
        return {
            str(row["name"]): tuple(
                item["name"]
                for item in connection.execute(
                    "SELECT name FROM pragma_index_info(?) ORDER BY seqno",
                    (str(row["name"]),),
                ).fetchall()
            )
            for row in connection.execute(
                "SELECT name FROM pragma_index_list('skill_definitions') "
                'WHERE "unique"=1 AND partial=0'
            ).fetchall()
        }
    finally:
        connection.close()


def _assert_owner_aware_identity(database: Path) -> None:
    shapes = _index_shapes(database)
    assert ("scope", "workspace_id", "name") not in shapes.values()
    assert ("scope", None, "owner", "name") in shapes.values()


def _assert_run_resolution_is_private(
    repository: SkillRepository,
    first_skill_id: str,
    second_skill_id: str,
) -> None:
    resolver = SkillResolver(repository)
    for run_id, owned_skill_id, foreign_skill_id in (
        (RUN_ONE, first_skill_id, second_skill_id),
        (RUN_TWO, second_skill_id, first_skill_id),
    ):
        context = SkillResolveContext(
            workspace_id=WORKSPACE_ID,
            run_id=run_id,
            workspace_trusted=True,
        )
        resolution = resolver.resolve("/private-review", context)
        assert resolution.selected is not None
        assert resolution.selected.entry.definition.id == owned_skill_id
        assert [item.entry.definition.id for item in resolution.candidates] == [owned_skill_id]
        with pytest.raises(PolicyDenied, match="another run"):
            resolver.resolve_reference(
                SkillReference(skill_id=foreign_skill_id),
                context,
            )


def _install_inline_legacy_identity(database: Path) -> None:
    connection = sqlite3.connect(database)
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """
            CREATE TABLE skill_definitions_legacy (
              id TEXT PRIMARY KEY,
              name TEXT NOT NULL,
              title TEXT NOT NULL,
              description TEXT NOT NULL,
              scope TEXT NOT NULL,
              workspace_id TEXT REFERENCES workspaces(id) ON DELETE CASCADE,
              owner TEXT NOT NULL,
              status TEXT NOT NULL,
              version INTEGER NOT NULL DEFAULT 1,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              UNIQUE(scope, workspace_id, name)
            )
            """
        )
        connection.execute(
            """
            INSERT INTO skill_definitions_legacy(
              id,name,title,description,scope,workspace_id,owner,status,
              version,created_at,updated_at
            )
            SELECT id,name,title,description,scope,workspace_id,owner,status,
                   version,created_at,updated_at
            FROM skill_definitions
            """
        )
        connection.execute("DROP TABLE skill_definitions")
        connection.execute("ALTER TABLE skill_definitions_legacy RENAME TO skill_definitions")
        connection.execute(
            "CREATE INDEX idx_skill_definitions_catalog "
            "ON skill_definitions(scope, workspace_id, status, name)"
        )
        connection.execute(
            "CREATE INDEX idx_skill_definitions_owner_probe ON skill_definitions(owner)"
        )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.close()


def test_fresh_sqlite_allows_same_run_local_name_and_resolves_only_owner(
    tmp_path: Path,
) -> None:
    database = tmp_path / "fresh-owner-identity.db"
    repository = _seed_authority(LocalStore(database), tmp_path)

    first = repository.create(_compiled_run_skill(RUN_ONE), workspace_id=WORKSPACE_ID)
    second = repository.create(_compiled_run_skill(RUN_TWO), workspace_id=WORKSPACE_ID)

    assert first.definition.id != second.definition.id
    _assert_owner_aware_identity(database)
    _assert_run_resolution_is_private(repository, first.definition.id, second.definition.id)


def test_existing_sqlite_identity_rebuild_preserves_skill_history_and_is_idempotent(
    tmp_path: Path,
) -> None:
    database = tmp_path / "legacy-owner-identity.db"
    repository = _seed_authority(LocalStore(database), tmp_path)
    first = repository.create(_compiled_run_skill(RUN_ONE), workspace_id=WORKSPACE_ID)
    invocation = repository.create_invocation(
        skill_id=first.definition.id,
        skill_version_id=first.version.id,
        workspace_id=WORKSPACE_ID,
        run_id=RUN_ONE,
        agent_instance_id=None,
        state=SkillInvocationState.COMPLETED,
        arguments={"source": "legacy"},
        effective_capabilities={"tools": ["workspace.read"]},
        approval_id=None,
        correlation_id=new_id("corr"),
    )
    evaluation = repository.create_evaluation(
        skill_version_id=first.version.id,
        status=SkillEvaluationStatus.PASSED,
        result={"ok": True},
        evidence_refs=["event:legacy"],
    )
    _install_inline_legacy_identity(database)
    assert ("scope", "workspace_id", "name") in _index_shapes(database).values()

    migrated_store = LocalStore(database)
    migrated = SkillRepository(migrated_store)
    _assert_owner_aware_identity(database)
    assert migrated.get_definition(first.definition.id) == first.definition
    assert migrated.get_version_by_id(first.version.id) == first.version
    assert migrated.get_invocation(invocation.id) == invocation
    assert migrated.get_evaluation(evaluation.id) == evaluation

    with migrated_store.read_connection() as connection:
        counts = {
            table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in (
                "skill_definitions",
                "skill_versions",
                "skill_invocations",
                "skill_evaluations",
            )
        }
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        definition_foreign_keys = connection.execute(
            "PRAGMA foreign_key_list(skill_definitions)"
        ).fetchall()
        version_foreign_keys = connection.execute(
            "PRAGMA foreign_key_list(skill_versions)"
        ).fetchall()
        indexes = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM pragma_index_list('skill_definitions')"
            ).fetchall()
        }
    assert counts == {
        "skill_definitions": 1,
        "skill_versions": 1,
        "skill_invocations": 1,
        "skill_evaluations": 1,
    }
    assert any(
        row["table"] == "workspaces" and row["on_delete"] == "CASCADE"
        for row in definition_foreign_keys
    )
    assert any(
        row["table"] == "skill_definitions" and row["on_delete"] == "RESTRICT"
        for row in version_foreign_keys
    )
    assert "idx_skill_definitions_catalog" in indexes
    assert "idx_skill_definitions_owner_probe" in indexes

    second = migrated.create(_compiled_run_skill(RUN_TWO), workspace_id=WORKSPACE_ID)
    _assert_run_resolution_is_private(migrated, first.definition.id, second.definition.id)

    reopened = LocalStore(database)
    _assert_owner_aware_identity(database)
    with reopened.read_connection() as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT COUNT(*) FROM skill_definitions").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM skill_versions").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM skill_invocations").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM skill_evaluations").fetchone()[0] == 1


def test_existing_sqlite_explicit_legacy_identity_index_is_replaced(
    tmp_path: Path,
) -> None:
    database = tmp_path / "explicit-legacy-owner-identity.db"
    _seed_authority(LocalStore(database), tmp_path)
    connection = sqlite3.connect(database)
    try:
        connection.execute("DROP INDEX idx_skill_definitions_scope_name")
        connection.execute(
            "CREATE UNIQUE INDEX uq_skill_definitions_scope_name "
            "ON skill_definitions(scope, workspace_id, name)"
        )
        connection.commit()
    finally:
        connection.close()

    migrated = SkillRepository(LocalStore(database))
    first = migrated.create(_compiled_run_skill(RUN_ONE), workspace_id=WORKSPACE_ID)
    second = migrated.create(_compiled_run_skill(RUN_TWO), workspace_id=WORKSPACE_ID)
    _assert_owner_aware_identity(database)
    _assert_run_resolution_is_private(migrated, first.definition.id, second.definition.id)

    LocalStore(database)
    _assert_owner_aware_identity(database)
