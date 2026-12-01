from __future__ import annotations

import hashlib
from typing import Any

from punty.errors import InvalidDefinition, PolicyDenied
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.hooks.dispatch import (
    HookDispatch,
    HookProducerHealth,
    dispatch_before,
    dispatch_observer,
    producer_health,
)
from punty.hooks.models import HookInvocationContext, LifecyclePoint
from punty.ids import event_causation_id
from punty.memory.lance import LanceMemoryIndex
from punty.memory.policy import MemoryPolicy, resolve_memory_policy
from punty.store.base import SqlStore
from punty.store.executor import offload
from punty.workspace.authority import require_active_trusted_workspace

#: The governance state machine for a memory item. The public API, the agent tool
#: path, and the store facade all validate against this one set.
MEMORY_STATES: frozenset[str] = frozenset({"candidate", "accepted", "rejected", "archived"})

#: Canonical event kind for each state a memory transitions *into*. Kinds outside this
#: mapping fall back to ``memory.version_created``; every kind here is already part of
#: the closed vocabulary in ``schemas/event-vocabulary.json``.
_TRANSITION_EVENT_KINDS: dict[str, str] = {
    "accepted": "memory.approved",
    "rejected": "memory.rejected",
}

#: Memory content is operator/agent free text. Events must record *that* it changed and
#: enough to correlate it, never the text itself.
_CONTENT_DIGEST_PREFIX = 16

#: How far a state-filtered search over-fetches so ``limit`` counts matching rows.
_STATE_OVERFETCH = 5
_MIN_OVERFETCH = 50

#: Upper bound on rows pulled per workspace when rebuilding the derived index.
_REBUILD_PAGE_SIZE = 100_000


def content_digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:_CONTENT_DIGEST_PREFIX]


def validate_memory_state(state: str) -> str:
    if state not in MEMORY_STATES:
        raise InvalidDefinition(
            "memory state must be one of " + ", ".join(sorted(MEMORY_STATES)),
            {"state": state, "allowed": sorted(MEMORY_STATES)},
        )
    return state


class MemoryStore:
    def __init__(
        self,
        store: SqlStore,
        index: LanceMemoryIndex | None = None,
        hooks: HookDispatch | None = None,
        journal: EventJournal | None = None,
    ) -> None:
        self.store = store
        self.index = index
        self.hooks = hooks
        self.journal = journal

    def bind_journal(self, journal: EventJournal) -> None:
        self.journal = journal

    def policy(self, workspace_id: str) -> MemoryPolicy:
        """Effective knowledge-base-derived governance for this workspace's memory."""

        return resolve_memory_policy(self.store, workspace_id)

    async def _emit(
        self,
        event_kind: str,
        *,
        memory_id: str,
        authority: HookInvocationContext,
        payload: dict[str, Any],
        causation_id: str | None = None,
    ) -> None:
        if self.journal is None:
            return
        # A general cause reference (a tool call, an approval) is not a link into the
        # event journal, so it cannot live in ``causation_id``. Keep it as payload
        # provenance instead of discarding it.
        raw_cause = causation_id or authority.causation_id
        linked_cause = event_causation_id(raw_cause)
        if raw_cause is not None and linked_cause is None:
            payload = {**payload, "cause_ref": raw_cause}
        await self.journal.append(
            EventAppend(
                event_kind=event_kind,
                workspace_id=authority.workspace_id,
                run_id=authority.run_id,
                turn_id=authority.turn_id,
                task_id=authority.task_id,
                agent_instance_id=authority.agent_instance_id,
                aggregate=AggregateRef(type="memory", id=memory_id),
                actor=Actor(
                    type="system" if authority.actor_type == "service" else authority.actor_type,
                    id=authority.actor_id,
                ),
                payload=payload,
                correlation_id=authority.correlation_id,
                causation_id=linked_cause,
            )
        )

    def bind_hook_dispatcher(self, hooks: HookDispatch) -> None:
        self.hooks = hooks

    def hook_producer_health(self) -> list[HookProducerHealth]:
        unavailable = "MemoryStore has not been bound to the application Hook authority"
        degraded = (
            "governed async memory operations are covered; legacy synchronous reads "
            "remain available for context assembly"
        )
        return [
            producer_health(
                point,
                "MemoryStore governed async facade",
                self.hooks,
                unavailable_reason=unavailable,
                degraded_reason=degraded,
            )
            for point in (
                LifecyclePoint.MEMORY_BEFORE_WRITE,
                LifecyclePoint.MEMORY_AFTER_WRITE,
                LifecyclePoint.MEMORY_AFTER_RETRIEVE,
            )
        ]

    @staticmethod
    def _operation_context(
        authority: HookInvocationContext,
        payload: dict[str, Any],
    ) -> HookInvocationContext:
        return authority.model_copy(update={"payload": payload})

    async def create_candidate_governed(
        self,
        workspace_id: str,
        namespace: str,
        kind: str,
        content: str,
        source_refs: list[str],
        metadata: dict[str, Any] | None = None,
        *,
        authority: HookInvocationContext,
        causation_id: str | None = None,
    ) -> dict[str, Any]:
        if authority.workspace_id != workspace_id:
            raise PolicyDenied("memory write is outside the Hook authority workspace")
        require_active_trusted_workspace(
            self.store,
            workspace_id,
            operation="memory write",
        )
        policy = self.policy(workspace_id)
        if not policy.writable:
            raise PolicyDenied(
                "workspace memory is read-only under its attached knowledge bases",
                {
                    "memory_write_mode": policy.write_mode,
                    "governing_knowledge_bases": list(policy.governing_knowledge_base_ids),
                },
            )
        before = self._operation_context(
            authority,
            {
                "operation": "create",
                "namespace": namespace,
                "kind": kind,
                "content_bytes": len(content.encode("utf-8")),
                "source_ref_count": len(source_refs),
                "metadata_key_count": len(metadata or {}),
                "memory_write_mode": policy.write_mode,
            },
        )
        await dispatch_before(self.hooks, LifecyclePoint.MEMORY_BEFORE_WRITE, before)
        require_active_trusted_workspace(
            self.store,
            workspace_id,
            operation="memory write",
        )
        item = self.create_candidate(
            workspace_id,
            namespace,
            kind,
            content,
            source_refs,
            metadata,
            state=policy.new_memory_state,
        )
        await self._emit(
            "memory.candidate_created",
            memory_id=str(item["id"]),
            authority=authority,
            causation_id=causation_id,
            payload={
                "memory_id": item["id"],
                "namespace": item["namespace"],
                "kind": item["kind"],
                "state": item["state"],
                "content_bytes": len(content.encode("utf-8")),
                "content_digest": content_digest(content),
                "source_refs": list(source_refs),
                "memory_write_mode": policy.write_mode,
                "governing_knowledge_bases": list(policy.governing_knowledge_base_ids),
            },
        )
        await dispatch_observer(
            self.hooks,
            LifecyclePoint.MEMORY_AFTER_WRITE,
            self._operation_context(
                authority,
                {
                    "operation": "create",
                    "memory_id": str(item["id"]),
                    "state": str(item["state"]),
                    "content_bytes": len(content.encode("utf-8")),
                },
            ),
        )
        return item

    async def search_governed(
        self,
        workspace_id: str,
        query: str,
        namespace: str | None = None,
        limit: int = 20,
        *,
        authority: HookInvocationContext,
        states: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        if authority.workspace_id != workspace_id:
            raise PolicyDenied("memory retrieval is outside the Hook authority workspace")
        require_active_trusted_workspace(
            self.store,
            workspace_id,
            operation="memory retrieval",
        )
        items = self.search(workspace_id, query, namespace, limit, states=states)
        await dispatch_observer(
            self.hooks,
            LifecyclePoint.MEMORY_AFTER_RETRIEVE,
            self._operation_context(
                authority,
                {
                    "operation": "search",
                    "namespace": namespace,
                    "query_bytes": len(query.encode("utf-8")),
                    "requested_limit": limit,
                    "result_count": len(items),
                },
            ),
        )
        return items

    async def update_governed(
        self,
        memory_id: str,
        *,
        content: str,
        namespace: str,
        kind: str,
        state: str,
        authority: HookInvocationContext,
        causation_id: str | None = None,
    ) -> dict[str, Any]:
        validate_memory_state(state)
        current = await offload(self.store.get_memory_item, memory_id)
        if current["workspace_id"] != authority.workspace_id:
            raise PolicyDenied("memory write is outside the Hook authority workspace")
        require_active_trusted_workspace(
            self.store,
            authority.workspace_id,
            operation="memory write",
        )
        policy = self.policy(authority.workspace_id)
        if not policy.writable:
            raise PolicyDenied(
                "workspace memory is read-only under its attached knowledge bases",
                {
                    "memory_write_mode": policy.write_mode,
                    "governing_knowledge_bases": list(policy.governing_knowledge_base_ids),
                },
            )
        before = self._operation_context(
            authority,
            {
                "operation": "update",
                "memory_id": memory_id,
                "previous_state": str(current["state"]),
                "requested_state": state,
                "namespace": namespace,
                "kind": kind,
                "content_bytes": len(content.encode("utf-8")),
            },
        )
        await dispatch_before(self.hooks, LifecyclePoint.MEMORY_BEFORE_WRITE, before)
        require_active_trusted_workspace(
            self.store,
            authority.workspace_id,
            operation="memory write",
        )
        item = self.update(
            memory_id,
            content=content,
            namespace=namespace,
            kind=kind,
            state=state,
        )
        previous_state = str(current["state"])
        event_kind = (
            _TRANSITION_EVENT_KINDS[state]
            if state != previous_state and state in _TRANSITION_EVENT_KINDS
            else "memory.version_created"
        )
        await self._emit(
            event_kind,
            memory_id=memory_id,
            authority=authority,
            causation_id=causation_id,
            payload={
                "memory_id": memory_id,
                "namespace": item["namespace"],
                "kind": item["kind"],
                "state": item["state"],
                "previous_state": previous_state,
                "content_bytes": len(content.encode("utf-8")),
                "content_digest": content_digest(content),
                "previous_content_digest": content_digest(str(current["content"])),
                "content_changed": str(current["content"]) != content,
            },
        )
        await dispatch_observer(
            self.hooks,
            LifecyclePoint.MEMORY_AFTER_WRITE,
            self._operation_context(
                authority,
                {
                    "operation": "update",
                    "memory_id": memory_id,
                    "state": str(item["state"]),
                    "content_bytes": len(content.encode("utf-8")),
                },
            ),
        )
        return item

    async def delete_governed(
        self,
        memory_id: str,
        *,
        authority: HookInvocationContext,
        causation_id: str | None = None,
    ) -> dict[str, Any]:
        current = await offload(self.store.get_memory_item, memory_id)
        if current["workspace_id"] != authority.workspace_id:
            raise PolicyDenied("memory delete is outside the Hook authority workspace")
        require_active_trusted_workspace(
            self.store,
            authority.workspace_id,
            operation="memory delete",
        )
        policy = self.policy(authority.workspace_id)
        if not policy.writable:
            raise PolicyDenied(
                "workspace memory is read-only under its attached knowledge bases",
                {
                    "memory_write_mode": policy.write_mode,
                    "governing_knowledge_bases": list(policy.governing_knowledge_base_ids),
                },
            )
        before = self._operation_context(
            authority,
            {
                "operation": "delete",
                "memory_id": memory_id,
                "previous_state": str(current["state"]),
            },
        )
        await dispatch_before(self.hooks, LifecyclePoint.MEMORY_BEFORE_WRITE, before)
        require_active_trusted_workspace(
            self.store,
            authority.workspace_id,
            operation="memory delete",
        )
        item = self.delete(memory_id)
        # The row is gone from SQL, so this event is the only durable record that the
        # memory ever existed and was retracted. It carries the identifying metadata and
        # a content digest, never the content itself.
        await self._emit(
            "memory.deleted",
            memory_id=memory_id,
            authority=authority,
            causation_id=causation_id,
            payload={
                "memory_id": memory_id,
                "namespace": item["namespace"],
                "kind": item["kind"],
                "previous_state": item["state"],
                "content_digest": content_digest(str(item["content"])),
                "content_bytes": len(str(item["content"]).encode("utf-8")),
                "source_refs": list(item.get("source_refs", [])),
                "created_at": item["created_at"],
                "tombstone": True,
            },
        )
        await dispatch_observer(
            self.hooks,
            LifecyclePoint.MEMORY_AFTER_WRITE,
            self._operation_context(
                authority,
                {
                    "operation": "delete",
                    "memory_id": memory_id,
                    "deleted": True,
                },
            ),
        )
        return item

    def create_candidate(
        self,
        workspace_id: str,
        namespace: str,
        kind: str,
        content: str,
        source_refs: list[str],
        metadata: dict[str, Any] | None = None,
        state: str = "candidate",
    ) -> dict[str, Any]:
        item = self.store.create_memory_item(
            workspace_id=workspace_id,
            namespace=namespace,
            kind=kind,
            content=content,
            metadata=metadata or {},
            source_refs=source_refs,
            state=validate_memory_state(state),
        )
        if self.index is not None:
            self.index.upsert(item)
        return item

    def search(
        self,
        workspace_id: str,
        query: str,
        namespace: str | None = None,
        limit: int = 20,
        states: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Return memories for ``query``.

        When ``states`` is given the state filter is part of retrieval, not a post-filter
        applied to an already-truncated page: the underlying index/table is over-fetched
        so that ``limit`` counts *matching* rows. Without that, a page of candidates
        starves accepted memories that match the query just as well.
        """

        fetch = limit if states is None else max(limit * _STATE_OVERFETCH, _MIN_OVERFETCH)
        rows: list[dict[str, Any]] = []
        if self.index is not None:
            indexed = self.index.search(workspace_id, query, namespace, fetch)
            if indexed:
                rows = [self.store.get_memory_item(str(item["id"])) for item in indexed]
        if not rows:
            rows = self.store.search_memory(workspace_id, query, namespace, fetch)
        if states is not None:
            rows = [row for row in rows if str(row.get("state")) in states]
        return rows[:limit]

    def update(
        self, memory_id: str, *, content: str, namespace: str, kind: str, state: str
    ) -> dict[str, Any]:
        item = self.store.update_memory_item(
            memory_id,
            content=content,
            namespace=namespace,
            kind=kind,
            state=validate_memory_state(state),
        )
        if self.index is not None:
            self.index.upsert(item)
        return item

    def delete(self, memory_id: str) -> dict[str, Any]:
        item = self.store.delete_memory_item(memory_id)
        if self.index is not None:
            self.index.delete(memory_id)
        return item

    # Derived index lifecycle ------------------------------------------------------
    def all_memory_items(self, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """Every authoritative memory row, from SQL, for index rebuild and audit."""

        workspace_ids = (
            [workspace_id]
            if workspace_id is not None
            else [workspace.id for workspace in self.store.list_workspaces()]
        )
        items: list[dict[str, Any]] = []
        for identifier in workspace_ids:
            items.extend(self.store.search_memory(identifier, "", None, _REBUILD_PAGE_SIZE))
        return items

    def rebuild_index(self, workspace_id: str | None = None) -> dict[str, Any]:
        """Repopulate the derived LanceDB index from the authoritative SQL rows.

        LanceDB is derived and rebuildable: losing the Lance directory, or running with
        ``LANCEDB_URI`` unset and then setting it, must never leave retrieval permanently
        degraded. This is the recovery path for both.
        """

        items = self.all_memory_items(workspace_id)
        if self.index is None or not self.index.configured:
            return {
                "rebuilt": False,
                "reason": "no LanceDB index is configured; SQL retrieval is authoritative",
                "authoritative_rows": len(items),
                "indexed_rows": 0,
                "scope": workspace_id or "all-workspaces",
            }
        result = self.index.rebuild(items, workspace_id=workspace_id)
        result["scope"] = workspace_id or "all-workspaces"
        result["authoritative_rows"] = len(items)
        return result

    def index_health(self, workspace_id: str | None = None) -> dict[str, Any]:
        """Index health plus the staleness that makes a rebuild necessary."""

        health: dict[str, Any] = {
            "derived": True,
            "rebuildable": True,
            "authority": "sql",
            "rebuild_command": "punty memory reindex",
        }
        if self.index is not None:
            health.update(self.index.health())
        else:  # pragma: no cover - the app always constructs an index object
            health.update(
                {"configured": False, "connected": False, "uri": None, "last_error": None}
            )
        authoritative = len(self.all_memory_items(workspace_id))
        health["authoritative_rows"] = authoritative
        if not health.get("connected"):
            health["stale"] = bool(health.get("configured"))
            health["staleness_reason"] = (
                "configured index is not connected; retrieval falls back to SQL"
                if health.get("configured")
                else "no index configured; SQL retrieval is authoritative"
            )
            return health
        indexed = self.index.row_count() if self.index is not None else 0
        health["indexed_rows"] = indexed
        health["stale"] = indexed != authoritative
        health["staleness_reason"] = (
            None
            if indexed == authoritative
            else f"index holds {indexed} rows for {authoritative} authoritative rows"
        )
        return health
