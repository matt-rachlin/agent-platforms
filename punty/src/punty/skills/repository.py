from __future__ import annotations

from typing import Any

from punty.errors import Conflict, NotFound
from punty.ids import new_id
from punty.skills.models import (
    CompiledSkill,
    SkillCatalogEntry,
    SkillCatalogSummary,
    SkillDefinitionRecord,
    SkillEvaluationRecord,
    SkillEvaluationStatus,
    SkillExecutionMode,
    SkillInvocationRecord,
    SkillInvocationState,
    SkillScope,
    SkillStatus,
    SkillVersionRecord,
    semver_sort_key,
)
from punty.store.base import Row, SqlStore, loads
from punty.time import iso_now


class SkillRepository:
    """SQL-backed Skills authority using only the backend-neutral SqlStore API."""

    def __init__(self, store: SqlStore) -> None:
        self.store = store

    def create(self, compiled: CompiledSkill, *, workspace_id: str | None) -> SkillCatalogEntry:
        manifest = compiled.manifest
        self._validate_workspace_binding(manifest.scope, workspace_id)
        skill_id = manifest.skill_id or new_id("skill")
        version_id = new_id("skillver")
        now = iso_now()
        with self.store.transaction() as connection:
            duplicate = self.store.fetchone(
                connection,
                """SELECT id FROM skill_definitions
                   WHERE scope=? AND COALESCE(workspace_id,'')=COALESCE(?,'')
                     AND owner=? AND name=?""",
                (manifest.scope.value, workspace_id, manifest.owner, manifest.name),
            )
            if duplicate is not None:
                raise Conflict("a skill with this scope, workspace, owner, and name already exists")
            existing_id = self.store.fetchone(
                connection, "SELECT id FROM skill_definitions WHERE id=?", (skill_id,)
            )
            if existing_id is not None:
                raise Conflict(f"skill ID {skill_id!r} already exists")
            self.store.execute(
                connection,
                """INSERT INTO skill_definitions(
                       id,name,title,description,scope,workspace_id,owner,status,version,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    skill_id,
                    manifest.name,
                    manifest.title,
                    manifest.description,
                    manifest.scope.value,
                    workspace_id,
                    manifest.owner,
                    manifest.status.value,
                    1,
                    now,
                    now,
                ),
            )
            self._insert_version(connection, version_id, skill_id, compiled, now)
        return self.get_catalog_entry(skill_id, manifest.version)

    def add_version(
        self,
        skill_id: str,
        compiled: CompiledSkill,
        *,
        workspace_id: str | None,
        expected_version: int | None = None,
    ) -> SkillCatalogEntry:
        current = self.get_definition(skill_id)
        manifest = compiled.manifest
        if manifest.skill_id is not None and manifest.skill_id != skill_id:
            raise Conflict("manifest skill_id does not match the version target")
        identity = (manifest.name, manifest.scope, manifest.owner, workspace_id)
        expected_identity = (current.name, current.scope, current.owner, current.workspace_id)
        if identity != expected_identity:
            raise Conflict("a new skill version cannot change definition identity or scope")
        existing = self.find_version(skill_id, manifest.version)
        if existing is not None:
            if existing.content_hash == compiled.content_hash:
                return SkillCatalogEntry(definition=current, version=existing)
            raise Conflict(
                f"semantic version {manifest.version!r} already exists with different content"
            )
        version_id = new_id("skillver")
        now = iso_now()
        expected = expected_version or current.version
        with self.store.transaction() as connection:
            cursor = self.store.execute(
                connection,
                """UPDATE skill_definitions
                   SET title=?,description=?,version=version+1,updated_at=?
                   WHERE id=? AND version=?""",
                (manifest.title, manifest.description, now, skill_id, expected),
            )
            if cursor.rowcount != 1:
                raise Conflict("skill definition was updated concurrently")
            self._insert_version(connection, version_id, skill_id, compiled, now)
        return self.get_catalog_entry(skill_id, manifest.version)

    def _insert_version(
        self, connection: Any, version_id: str, skill_id: str, compiled: CompiledSkill, now: str
    ) -> None:
        manifest = compiled.manifest
        self.store.execute(
            connection,
            """INSERT INTO skill_versions(
                   id,skill_id,semantic_version,command,aliases_json,execution_mode,
                   manifest_json,compiled_manifest_json,content_hash,provenance_json,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                version_id,
                skill_id,
                manifest.version,
                manifest.command,
                self.store.json_param(manifest.aliases),
                manifest.execution.mode.value,
                self.store.json_param(manifest.model_dump(mode="json")),
                self.store.json_param(compiled.model_dump(mode="json")),
                compiled.content_hash,
                self.store.json_param(manifest.provenance),
                now,
            ),
        )

    def list_definitions(
        self,
        *,
        workspace_id: str | None = None,
        user_id: str | None = None,
        run_id: str | None = None,
        statuses: set[SkillStatus] | None = None,
    ) -> list[SkillDefinitionRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("(workspace_id IS NULL OR workspace_id=?)")
            params.append(workspace_id)
        else:
            clauses.append("workspace_id IS NULL")
        if user_id is not None:
            clauses.append("(scope!='user' OR owner=?)")
            params.append(user_id)
        else:
            clauses.append("scope!='user'")
        if run_id is not None:
            clauses.append("(scope!='run' OR owner=?)")
            params.append(run_id)
        else:
            clauses.append("scope!='run'")
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(sorted(item.value for item in statuses))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.store.read_connection() as connection:
            rows = self.store.fetchall(
                connection,
                f"SELECT * FROM skill_definitions{where} ORDER BY scope,name,created_at",
                params,
            )
        return [self._definition(row) for row in rows]

    def list_catalog(
        self,
        *,
        workspace_id: str | None = None,
        user_id: str | None = None,
        run_id: str | None = None,
        statuses: set[SkillStatus] | None = None,
    ) -> list[SkillCatalogEntry]:
        return [
            SkillCatalogEntry(definition=definition, version=self.latest_version(definition.id))
            for definition in self.list_definitions(
                workspace_id=workspace_id,
                user_id=user_id,
                run_id=run_id,
                statuses=statuses,
            )
        ]

    def list_catalog_summaries(
        self,
        *,
        workspace_id: str | None = None,
        user_id: str | None = None,
        run_id: str | None = None,
        statuses: set[SkillStatus] | None = None,
    ) -> list[SkillCatalogSummary]:
        """Project catalog metadata without loading manifests or instructions."""

        summaries: list[SkillCatalogSummary] = []
        for definition in self.list_definitions(
            workspace_id=workspace_id,
            user_id=user_id,
            run_id=run_id,
            statuses=statuses,
        ):
            with self.store.read_connection() as connection:
                rows = self.store.fetchall(
                    connection,
                    """SELECT id,semantic_version,command,aliases_json,execution_mode,
                              content_hash,provenance_json
                       FROM skill_versions WHERE skill_id=?""",
                    (definition.id,),
                )
            if not rows:
                raise NotFound("skill version", definition.id)
            latest = max(
                rows,
                key=lambda row: (
                    semver_sort_key(str(row["semantic_version"])),
                    str(row["semantic_version"]),
                    str(row["id"]),
                ),
            )
            summaries.append(
                SkillCatalogSummary(
                    definition=definition,
                    skill_version_id=str(latest["id"]),
                    semantic_version=str(latest["semantic_version"]),
                    command=str(latest["command"]),
                    aliases=loads(latest["aliases_json"], []),
                    execution_mode=SkillExecutionMode(str(latest["execution_mode"])),
                    content_hash=str(latest["content_hash"]),
                    provenance=loads(latest["provenance_json"], {}),
                )
            )
        return summaries

    def get_definition(self, skill_id: str) -> SkillDefinitionRecord:
        with self.store.read_connection() as connection:
            row = self.store.fetchone(
                connection, "SELECT * FROM skill_definitions WHERE id=?", (skill_id,)
            )
        if row is None:
            raise NotFound("skill", skill_id)
        return self._definition(row)

    def get_catalog_entry(
        self, skill_id: str, semantic_version: str | None = None
    ) -> SkillCatalogEntry:
        definition = self.get_definition(skill_id)
        version = (
            self.get_version(skill_id, semantic_version)
            if semantic_version is not None
            else self.latest_version(skill_id)
        )
        return SkillCatalogEntry(definition=definition, version=version)

    def list_versions(self, skill_id: str) -> list[SkillVersionRecord]:
        self.get_definition(skill_id)
        with self.store.read_connection() as connection:
            rows = self.store.fetchall(
                connection,
                "SELECT * FROM skill_versions WHERE skill_id=?",
                (skill_id,),
            )
        return sorted(
            (self._version(row) for row in rows),
            key=lambda item: (
                semver_sort_key(item.semantic_version),
                item.semantic_version,
                item.created_at,
            ),
            reverse=True,
        )

    def latest_version(self, skill_id: str) -> SkillVersionRecord:
        versions = self.list_versions(skill_id)
        if not versions:
            raise NotFound("skill version", skill_id)
        return versions[0]

    def find_version(self, skill_id: str, semantic_version: str) -> SkillVersionRecord | None:
        with self.store.read_connection() as connection:
            row = self.store.fetchone(
                connection,
                "SELECT * FROM skill_versions WHERE skill_id=? AND semantic_version=?",
                (skill_id, semantic_version),
            )
        return None if row is None else self._version(row)

    def get_version(self, skill_id: str, semantic_version: str) -> SkillVersionRecord:
        version = self.find_version(skill_id, semantic_version)
        if version is None:
            raise NotFound("skill version", f"{skill_id}@{semantic_version}")
        return version

    def get_version_by_id(self, skill_version_id: str) -> SkillVersionRecord:
        with self.store.read_connection() as connection:
            row = self.store.fetchone(
                connection, "SELECT * FROM skill_versions WHERE id=?", (skill_version_id,)
            )
        if row is None:
            raise NotFound("skill version", skill_version_id)
        return self._version(row)

    def set_status(
        self,
        skill_id: str,
        status: SkillStatus,
        *,
        expected_version: int | None = None,
    ) -> SkillDefinitionRecord:
        current = self.get_definition(skill_id)
        if current.status is SkillStatus.DEPRECATED and status is not SkillStatus.DEPRECATED:
            raise Conflict("a deprecated skill cannot be re-enabled")
        expected = expected_version or current.version
        with self.store.transaction() as connection:
            cursor = self.store.execute(
                connection,
                """UPDATE skill_definitions SET status=?,version=version+1,updated_at=?
                   WHERE id=? AND version=?""",
                (status.value, iso_now(), skill_id, expected),
            )
            if cursor.rowcount != 1:
                raise Conflict("skill definition was updated concurrently")
        return self.get_definition(skill_id)

    def delete_or_deprecate(
        self, skill_id: str, *, expected_version: int | None = None
    ) -> tuple[SkillDefinitionRecord | None, bool]:
        current = self.get_definition(skill_id)
        with self.store.read_connection() as connection:
            refs = self.store.fetchone(
                connection,
                """SELECT
                     (SELECT COUNT(*) FROM skill_invocations WHERE skill_id=?) AS invocations,
                     (SELECT COUNT(*) FROM skill_evaluations e JOIN skill_versions v
                        ON e.skill_version_id=v.id WHERE v.skill_id=?) AS evaluations""",
                (skill_id, skill_id),
            )
        if refs is None or int(refs["invocations"]) or int(refs["evaluations"]):
            return self.set_status(
                skill_id, SkillStatus.DEPRECATED, expected_version=expected_version
            ), False
        expected = expected_version or current.version
        with self.store.transaction() as connection:
            row = self.store.fetchone(
                connection, "SELECT version FROM skill_definitions WHERE id=?", (skill_id,)
            )
            if row is None or int(row["version"]) != expected:
                raise Conflict("skill definition was updated concurrently")
            self.store.execute(
                connection, "DELETE FROM skill_versions WHERE skill_id=?", (skill_id,)
            )
            cursor = self.store.execute(
                connection,
                "DELETE FROM skill_definitions WHERE id=? AND version=?",
                (skill_id, expected),
            )
            if cursor.rowcount != 1:
                raise Conflict("skill definition was updated concurrently")
        return None, True

    def create_invocation(
        self,
        *,
        skill_id: str,
        skill_version_id: str,
        workspace_id: str,
        run_id: str | None,
        agent_instance_id: str | None,
        state: SkillInvocationState,
        arguments: dict[str, Any],
        effective_capabilities: dict[str, Any],
        approval_id: str | None,
        correlation_id: str,
    ) -> SkillInvocationRecord:
        invocation_id = new_id("skillinv")
        now = iso_now()
        with self.store.transaction() as connection:
            self.store.execute(
                connection,
                """INSERT INTO skill_invocations(
                       id,skill_id,skill_version_id,workspace_id,run_id,agent_instance_id,state,
                       arguments_json,result_json,effective_capabilities_json,approval_id,error,
                       correlation_id,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    invocation_id,
                    skill_id,
                    skill_version_id,
                    workspace_id,
                    run_id,
                    agent_instance_id,
                    state.value,
                    self.store.json_param(arguments),
                    None,
                    self.store.json_param(effective_capabilities),
                    approval_id,
                    None,
                    correlation_id,
                    now,
                    now,
                ),
            )
        return self.get_invocation(invocation_id)

    def transition_invocation(
        self,
        invocation_id: str,
        *,
        from_states: set[SkillInvocationState],
        to_state: SkillInvocationState,
        result: dict[str, Any] | None = None,
        effective_capabilities: dict[str, Any] | None = None,
        approval_id: str | None = None,
        error: str | None = None,
    ) -> SkillInvocationRecord:
        if not from_states:
            raise ValueError("at least one source invocation state is required")
        placeholders = ",".join("?" for _ in from_states)
        ordered = sorted(state.value for state in from_states)
        current = self.get_invocation(invocation_id)
        next_result = result if result is not None else current.result
        next_capabilities = (
            effective_capabilities
            if effective_capabilities is not None
            else current.effective_capabilities
        )
        next_approval = approval_id if approval_id is not None else current.approval_id
        with self.store.transaction() as connection:
            cursor = self.store.execute(
                connection,
                f"""UPDATE skill_invocations
                    SET state=?,result_json=?,effective_capabilities_json=?,approval_id=?,error=?,updated_at=?
                    WHERE id=? AND state IN ({placeholders})""",
                (
                    to_state.value,
                    self.store.json_param(next_result) if next_result is not None else None,
                    self.store.json_param(next_capabilities),
                    next_approval,
                    error,
                    iso_now(),
                    invocation_id,
                    *ordered,
                ),
            )
            if cursor.rowcount != 1:
                raise Conflict(
                    f"skill invocation cannot transition from {current.state.value} to {to_state.value}"
                )
        return self.get_invocation(invocation_id)

    def get_invocation(self, invocation_id: str) -> SkillInvocationRecord:
        with self.store.read_connection() as connection:
            row = self.store.fetchone(
                connection, "SELECT * FROM skill_invocations WHERE id=?", (invocation_id,)
            )
        if row is None:
            raise NotFound("skill invocation", invocation_id)
        return self._invocation(row)

    def list_invocations(
        self, *, workspace_id: str | None = None, run_id: str | None = None, limit: int = 100
    ) -> list[SkillInvocationRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id=?")
            params.append(workspace_id)
        if run_id is not None:
            clauses.append("run_id=?")
            params.append(run_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self.store.read_connection() as connection:
            rows = self.store.fetchall(
                connection,
                f"SELECT * FROM skill_invocations{where} ORDER BY created_at DESC LIMIT ?",
                params,
            )
        return [self._invocation(row) for row in rows]

    def create_evaluation(
        self,
        *,
        skill_version_id: str,
        status: SkillEvaluationStatus,
        result: dict[str, Any],
        evidence_refs: list[str],
    ) -> SkillEvaluationRecord:
        evaluation_id = new_id("skilleval")
        now = iso_now()
        with self.store.transaction() as connection:
            self.store.execute(
                connection,
                """INSERT INTO skill_evaluations(
                       id,skill_version_id,status,result_json,evidence_refs_json,created_at
                   ) VALUES(?,?,?,?,?,?)""",
                (
                    evaluation_id,
                    skill_version_id,
                    status.value,
                    self.store.json_param(result),
                    self.store.json_param(evidence_refs),
                    now,
                ),
            )
        return self.get_evaluation(evaluation_id)

    def get_evaluation(self, evaluation_id: str) -> SkillEvaluationRecord:
        with self.store.read_connection() as connection:
            row = self.store.fetchone(
                connection, "SELECT * FROM skill_evaluations WHERE id=?", (evaluation_id,)
            )
        if row is None:
            raise NotFound("skill evaluation", evaluation_id)
        return self._evaluation(row)

    def list_evaluations(self, skill_version_id: str) -> list[SkillEvaluationRecord]:
        with self.store.read_connection() as connection:
            rows = self.store.fetchall(
                connection,
                """SELECT * FROM skill_evaluations
                   WHERE skill_version_id=? ORDER BY created_at""",
                (skill_version_id,),
            )
        return [self._evaluation(row) for row in rows]

    @staticmethod
    def _validate_workspace_binding(scope: SkillScope, workspace_id: str | None) -> None:
        if scope in {SkillScope.WORKSPACE, SkillScope.RUN} and workspace_id is None:
            raise ValueError("workspace and run-local skills require workspace_id")

    @staticmethod
    def _definition(row: Row) -> SkillDefinitionRecord:
        return SkillDefinitionRecord(
            id=row["id"],
            name=row["name"],
            title=row["title"],
            description=row["description"],
            scope=SkillScope(row["scope"]),
            workspace_id=row["workspace_id"],
            owner=row["owner"],
            status=SkillStatus(row["status"]),
            version=int(row["version"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _version(row: Row) -> SkillVersionRecord:
        return SkillVersionRecord(
            id=row["id"],
            skill_id=row["skill_id"],
            semantic_version=row["semantic_version"],
            command=row["command"],
            aliases=loads(row["aliases_json"], []),
            execution_mode=row["execution_mode"],
            manifest=loads(row["manifest_json"], {}),
            compiled=loads(row["compiled_manifest_json"], {}),
            content_hash=row["content_hash"],
            provenance=loads(row["provenance_json"], {}),
            created_at=row["created_at"],
        )

    @staticmethod
    def _invocation(row: Row) -> SkillInvocationRecord:
        return SkillInvocationRecord(
            id=row["id"],
            skill_id=row["skill_id"],
            skill_version_id=row["skill_version_id"],
            workspace_id=row["workspace_id"],
            run_id=row["run_id"],
            agent_instance_id=row["agent_instance_id"],
            state=row["state"],
            arguments=loads(row["arguments_json"], {}),
            result=loads(row["result_json"], None),
            effective_capabilities=loads(row["effective_capabilities_json"], {}),
            approval_id=row["approval_id"],
            error=row["error"],
            correlation_id=row["correlation_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _evaluation(row: Row) -> SkillEvaluationRecord:
        return SkillEvaluationRecord(
            id=row["id"],
            skill_version_id=row["skill_version_id"],
            status=row["status"],
            result=loads(row["result_json"], {}),
            evidence_refs=loads(row["evidence_refs_json"], []),
            created_at=row["created_at"],
        )


__all__ = ["SkillRepository"]
