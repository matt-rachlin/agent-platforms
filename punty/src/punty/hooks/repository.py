from __future__ import annotations

import builtins
from typing import Any

from punty.errors import Conflict, NotFound
from punty.hooks.compiler import HookCompiler
from punty.hooks.models import (
    HookInvocationContext,
    HookInvocationRecord,
    HookManifest,
    HookRecord,
    HookScope,
    HookStatus,
    LifecyclePoint,
)
from punty.ids import new_id
from punty.store.base import Row, SqlStore, loads
from punty.time import iso_now


class HookRepository:
    """Immutable Hook versions backed by the shared authority store."""

    def __init__(self, store: SqlStore, compiler: HookCompiler | None = None) -> None:
        self.store = store
        self.compiler = compiler or HookCompiler()

    def create(
        self,
        manifest: HookManifest,
        content_hash: str,
        *,
        workspace_id: str | None = None,
    ) -> HookRecord:
        if manifest.scope is HookScope.WORKSPACE and workspace_id is None:
            raise ValueError("workspace_id is required for a workspace-scoped Hook")
        if manifest.scope is not HookScope.WORKSPACE and workspace_id is not None:
            raise ValueError("workspace_id is only valid for workspace-scoped Hooks")
        now = iso_now()
        version_id = new_id("hookver")
        with self.store.transaction() as connection:
            try:
                self.store.execute(
                    connection,
                    """INSERT INTO hook_definitions(
                       id,name,title,scope,workspace_id,status,ordering_class,trust_class,
                       version,created_at,updated_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        manifest.hook_id,
                        manifest.name,
                        manifest.title,
                        manifest.scope.value,
                        workspace_id,
                        manifest.status.value,
                        self.compiler.ordering_class(manifest),
                        self.compiler.trust_class(manifest),
                        1,
                        now,
                        now,
                    ),
                )
                self._insert_version(connection, version_id, manifest, content_hash, now)
            except Exception as exc:
                if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
                    raise Conflict(
                        f"Hook {manifest.hook_id} or name {manifest.name!r} exists"
                    ) from exc
                raise
        return self.get(manifest.hook_id)

    def add_version(
        self,
        hook_id: str,
        manifest: HookManifest,
        content_hash: str,
        *,
        expected_revision: int | None = None,
    ) -> HookRecord:
        current = self.get(hook_id)
        if manifest.hook_id != hook_id:
            raise ValueError("A Hook version cannot change hook_id")
        if manifest.scope is not current.scope:
            raise ValueError("A Hook version cannot change scope")
        expected_revision = current.revision if expected_revision is None else expected_revision
        now = iso_now()
        with self.store.transaction() as connection:
            cursor = self.store.execute(
                connection,
                """UPDATE hook_definitions
                   SET name=?,title=?,status=?,ordering_class=?,trust_class=?,
                       version=version+1,updated_at=? WHERE id=? AND version=?""",
                (
                    manifest.name,
                    manifest.title,
                    manifest.status.value,
                    self.compiler.ordering_class(manifest),
                    self.compiler.trust_class(manifest),
                    now,
                    hook_id,
                    expected_revision,
                ),
            )
            if cursor.rowcount != 1:
                raise Conflict("Hook was updated concurrently")
            self._insert_version(connection, new_id("hookver"), manifest, content_hash, now)
        return self.get(hook_id)

    def list(
        self,
        *,
        workspace_id: str | None = None,
        lifecycle_point: LifecyclePoint | None = None,
        include_disabled: bool = True,
    ) -> list[HookRecord]:
        clauses = ["(d.scope!='workspace' OR d.workspace_id=?)"]
        params: list[Any] = [workspace_id]
        if not include_disabled:
            clauses.append("d.status='enabled'")
        if lifecycle_point is not None:
            clauses.append("v.lifecycle_point=?")
            params.append(lifecycle_point.value)
        statement = f"""
            SELECT d.*,v.id AS version_id,v.manifest_json,v.content_hash
              FROM hook_definitions d
              JOIN hook_versions v ON v.id=(
                SELECT latest.id FROM hook_versions latest
                 WHERE latest.hook_id=d.id
                 ORDER BY latest.created_at DESC,latest.id DESC LIMIT 1
              )
             WHERE {" AND ".join(clauses)}
             ORDER BY d.ordering_class,d.name,d.id
        """
        with self.store.read_connection() as connection:
            rows = self.store.fetchall(connection, statement, params)
        return [self._record(row) for row in rows]

    def get(self, hook_id: str) -> HookRecord:
        with self.store.read_connection() as connection:
            row = self.store.fetchone(
                connection,
                """SELECT d.*,v.id AS version_id,v.manifest_json,v.content_hash
                     FROM hook_definitions d
                     JOIN hook_versions v ON v.id=(
                       SELECT latest.id FROM hook_versions latest
                        WHERE latest.hook_id=d.id
                        ORDER BY latest.created_at DESC,latest.id DESC LIMIT 1
                     ) WHERE d.id=?""",
                (hook_id,),
            )
        if row is None:
            raise NotFound("hook", hook_id)
        return self._record(row)

    def get_binding(self, hook_id: str) -> tuple[HookScope, str | None]:
        """Read only the authority binding before any manifest is parsed."""

        with self.store.read_connection() as connection:
            row = self.store.fetchone(
                connection,
                "SELECT scope,workspace_id FROM hook_definitions WHERE id=?",
                (hook_id,),
            )
        if row is None:
            raise NotFound("hook", hook_id)
        return HookScope(row["scope"]), row["workspace_id"]

    def get_version(self, hook_version_id: str) -> HookRecord:
        """Load the immutable Hook version pinned by an invocation."""

        with self.store.read_connection() as connection:
            row = self.store.fetchone(
                connection,
                """SELECT d.*,v.id AS version_id,v.manifest_json,v.content_hash
                     FROM hook_versions v
                     JOIN hook_definitions d ON d.id=v.hook_id
                    WHERE v.id=?""",
                (hook_version_id,),
            )
        if row is None:
            raise NotFound("hook version", hook_version_id)
        return self._record(row)

    def set_status(
        self,
        hook_id: str,
        status: HookStatus,
        *,
        expected_revision: int | None = None,
    ) -> HookRecord:
        current = self.get(hook_id)
        expected_revision = current.revision if expected_revision is None else expected_revision
        with self.store.transaction() as connection:
            cursor = self.store.execute(
                connection,
                """UPDATE hook_definitions SET status=?,version=version+1,updated_at=?
                   WHERE id=? AND version=?""",
                (status.value, iso_now(), hook_id, expected_revision),
            )
            if cursor.rowcount != 1:
                raise Conflict("Hook was updated concurrently")
        return self.get(hook_id)

    def create_invocation(
        self,
        record: HookRecord,
        context: HookInvocationContext,
        recursion_depth: int,
    ) -> HookInvocationRecord:
        _claimed, invocation = self.claim_invocation(
            record,
            context,
            recursion_depth,
            invocation_id=new_id("hookinv"),
        )
        return invocation

    def claim_invocation(
        self,
        record: HookRecord,
        context: HookInvocationContext,
        recursion_depth: int,
        *,
        invocation_id: str,
    ) -> tuple[bool, HookInvocationRecord]:
        """Create a stable invocation identity or return its durable prior state."""

        now = iso_now()
        with self.store.transaction() as connection:
            cursor = self.store.execute(
                connection,
                """INSERT INTO hook_invocations(
                   id,hook_id,hook_version_id,workspace_id,run_id,lifecycle_point,state,
                   input_json,correlation_id,recursion_depth,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (id) DO NOTHING""",
                (
                    invocation_id,
                    record.id,
                    record.version_id,
                    context.workspace_id,
                    context.run_id,
                    record.manifest.lifecycle_point.value,
                    "requested",
                    self.store.json_param(context.model_dump(mode="json")),
                    context.correlation_id,
                    recursion_depth,
                    now,
                    now,
                ),
            )
        invocation = self.get_invocation(invocation_id)
        if invocation.hook_id != record.id or invocation.hook_version_id != record.version_id:
            raise Conflict("Hook invocation idempotency identity changed")
        return cursor.rowcount == 1, invocation

    def update_invocation(
        self,
        invocation_id: str,
        *,
        state: str,
        result: dict[str, Any] | None = None,
        decision: str | None = None,
        approval_id: str | None = None,
        error: str | None = None,
        expected_states: set[str] | None = None,
    ) -> HookInvocationRecord:
        with self.store.transaction() as connection:
            statement = (
                "UPDATE hook_invocations "
                "SET state=?,result_json=?,decision=?,approval_id=?,error=?,updated_at=? "
                "WHERE id=?"
            )
            params: list[Any] = [
                state,
                None if result is None else self.store.json_param(result),
                decision,
                approval_id,
                error,
                iso_now(),
                invocation_id,
            ]
            if expected_states:
                ordered_states = sorted(expected_states)
                statement += " AND state IN (" + ",".join("?" for _ in ordered_states) + ")"
                params.extend(ordered_states)
            cursor = self.store.execute(
                connection,
                statement,
                params,
            )
            if cursor.rowcount != 1:
                current = self.store.fetchone(
                    connection,
                    "SELECT state FROM hook_invocations WHERE id=?",
                    (invocation_id,),
                )
                if current is None:
                    raise NotFound("hook invocation", invocation_id)
                raise Conflict(
                    f"Hook invocation state changed concurrently from {str(current['state'])!r}"
                )
        return self.get_invocation(invocation_id)

    def get_invocation(self, invocation_id: str) -> HookInvocationRecord:
        with self.store.read_connection() as connection:
            row = self.store.fetchone(
                connection, "SELECT * FROM hook_invocations WHERE id=?", (invocation_id,)
            )
        if row is None:
            raise NotFound("hook invocation", invocation_id)
        return self._invocation(row)

    def list_invocations(
        self, *, workspace_id: str, limit: int = 100
    ) -> builtins.list[HookInvocationRecord]:
        with self.store.read_connection() as connection:
            rows = self.store.fetchall(
                connection,
                """SELECT * FROM hook_invocations WHERE workspace_id=?
                   ORDER BY created_at DESC,id DESC LIMIT ?""",
                (workspace_id, limit),
            )
        return [self._invocation(row) for row in rows]

    def _insert_version(
        self,
        connection: Any,
        version_id: str,
        manifest: HookManifest,
        content_hash: str,
        now: str,
    ) -> None:
        self.store.execute(
            connection,
            """INSERT INTO hook_versions(
               id,hook_id,semantic_version,lifecycle_point,kind,priority,before_json,
               after_json,manifest_json,content_hash,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                version_id,
                manifest.hook_id,
                manifest.version,
                manifest.lifecycle_point.value,
                manifest.kind.value,
                manifest.priority,
                self.store.json_param(manifest.before),
                self.store.json_param(manifest.after),
                self.store.json_param(manifest.model_dump(mode="json")),
                content_hash,
                now,
            ),
        )

    @staticmethod
    def _record(row: Row) -> HookRecord:
        manifest = HookManifest.model_validate(loads(row["manifest_json"], {})).model_copy(
            update={"status": HookStatus(row["status"])}
        )
        return HookRecord(
            id=row["id"],
            name=row["name"],
            title=row["title"],
            scope=HookScope(row["scope"]),
            workspace_id=row["workspace_id"],
            status=HookStatus(row["status"]),
            ordering_class=row["ordering_class"],
            trust_class=row["trust_class"],
            revision=int(row["version"]),
            version_id=row["version_id"],
            manifest=manifest,
            content_hash=row["content_hash"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _invocation(row: Row) -> HookInvocationRecord:
        return HookInvocationRecord(
            id=row["id"],
            hook_id=row["hook_id"],
            hook_version_id=row["hook_version_id"],
            workspace_id=row["workspace_id"],
            run_id=row["run_id"],
            lifecycle_point=LifecyclePoint(row["lifecycle_point"]),
            state=row["state"],
            input=dict(loads(row["input_json"], {})),
            result=None if row["result_json"] is None else dict(loads(row["result_json"], {})),
            decision=row["decision"],
            approval_id=row["approval_id"],
            error=row["error"],
            correlation_id=row["correlation_id"],
            recursion_depth=int(row["recursion_depth"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


__all__ = ["HookRepository"]
