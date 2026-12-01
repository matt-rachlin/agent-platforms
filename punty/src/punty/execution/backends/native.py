from __future__ import annotations

import hashlib
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Any

from punty.agents.factory import AgentFactory, CompiledAgent
from punty.agents.registry import AgentRegistry
from punty.control.task_state import require_task_transition
from punty.domain import TaskState, WorkspaceState
from punty.errors import PolicyDenied
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.execution.backends.base import ExecutionBackend
from punty.execution.models import ExecutionEnvelope, ExecutionResult, ExecutionState
from punty.hooks.models import HookInvocationContext, LifecyclePoint
from punty.hooks.service import HookService
from punty.ids import event_causation_id
from punty.memory.store import MemoryStore
from punty.policy.models import GrantSet
from punty.runtime.spawning import ChildAgentRequest, DynamicAgentSpawner
from punty.store.base import SqlStore, loads
from punty.store.executor import offload, offload_in_transaction
from punty.time import iso_now
from punty.tools.native_handlers import NativeToolDispatcher
from punty.workspace.git_models import GitActor, GitActorRole, GitCommitRequest
from punty.workspace.git_service import GitWorkspaceService
from punty.workspace.manager import WorkspaceManager

if TYPE_CHECKING:
    from punty.control.service import ControlService
    from punty.scheduling.service import ScheduleService


def _create_task_with_next_ordinal(
    store: SqlStore, run_id: str, title: str, description: str
) -> Any:
    """Count and insert inside one transaction, on one thread.

    A plain ``def`` because ``SqlStore`` keeps its connection and unit of work in a
    ``threading.local``: offloading the individual calls would run each on a
    different pool thread, each opening its own transaction. The caller offloads
    this whole function once instead.

    What this closes: the event-loop window that commit 2c81f49 opened by putting
    an ``await`` between the count and the insert. What it does *not* close: under
    PostgreSQL READ COMMITTED two overlapping transactions can still both read the
    same MAX and both insert. Allocating the ordinal in the INSERT itself, plus a
    unique index on ``(run_id, ordinal)``, is a store-layer change -- migration
    0001 creates only a non-unique ``idx_tasks_run_ordinal``.
    """

    with store.unit_of_work():
        ordinal = len(store.list_tasks(run_id)) + 1
        return store.create_task(run_id, title, description, ordinal)


class NativeToolExecutor(ExecutionBackend):
    """Trusted in-process adapter for narrow harness-owned operations.

    This backend is not available to arbitrary plugin code. Every supported tool name is
    explicitly dispatched below and still arrives through ToolBroker policy preflight.
    """

    name = "native"

    def __init__(
        self,
        store: SqlStore,
        workspace: WorkspaceManager,
        memory: MemoryStore,
        registry: AgentRegistry,
        factory: AgentFactory,
        *,
        git: GitWorkspaceService | None = None,
        hooks: HookService | None = None,
        allow_development_host_execution: bool = False,
        allow_container_control: bool = False,
    ) -> None:
        self.store = store
        self.workspace = workspace
        self.memory = memory
        self.registry = registry
        self.factory = factory
        self.git = git
        self.hooks = hooks
        self.spawner = DynamicAgentSpawner(store, registry, factory, factory.journal)
        self.dispatcher = NativeToolDispatcher(
            store,
            workspace,
            memory,
            registry,
            factory,
            allow_development_host_execution=allow_development_host_execution,
            allow_container_control=allow_container_control,
        )
        self._control_service: ControlService | None = None

    def bind_control_service(self, service: ControlService) -> None:
        """Bind the canonical task lifecycle service after runtime construction."""

        self._control_service = service

    def bind_schedule_service(self, service: ScheduleService) -> None:
        self.dispatcher.bind_schedule_service(service)

    def _task_metadata(self, task_id: str) -> dict[str, Any]:
        with self.store.read_connection() as conn:
            row = self.store.fetchone(
                conn, "SELECT metadata_json FROM tasks WHERE id=?", (task_id,)
            )
        return {} if row is None else dict(loads(row["metadata_json"], {}))

    def _task_value(self, task_id: str) -> dict[str, Any]:
        task = self.store.get_task(task_id)
        metadata = self._task_metadata(task_id)
        return {
            **task.model_dump(mode="json"),
            "depends_on_task_ids": [str(item) for item in metadata.get("depends_on_task_ids", [])],
        }

    async def _record_task_plan_update(
        self, envelope: ExecutionEnvelope, action: str, payload: dict[str, Any]
    ) -> None:
        await self.factory.journal.append(
            EventAppend(
                event_kind="plan.updated",
                workspace_id=envelope.workspace_id,
                run_id=envelope.run_id,
                task_id=(str(payload["id"]) if isinstance(payload.get("id"), str) else None),
                agent_instance_id=envelope.agent_instance_id,
                aggregate=AggregateRef(type="run", id=envelope.run_id),
                actor=Actor(type="agent", id=envelope.agent_instance_id),
                payload={"action": action, "tool_call_id": envelope.tool_call_id, **payload},
                correlation_id=envelope.correlation_id,
                # The causing *event* is the tool call's tool.requested, not the
                # toolcall_ aggregate id, which is not a journal reference.
                causation_id=(
                    (
                        await offload(
                            self.factory.journal.latest_event_id,
                            envelope.run_id,
                            "tool.requested",
                            aggregate_id=envelope.tool_call_id,
                        )
                    )
                    or event_causation_id(envelope.causation_id)
                ),
            )
        )

    async def execute(self, envelope: ExecutionEnvelope) -> ExecutionResult:
        started_at = iso_now()
        started = perf_counter()
        try:
            value = await self._dispatch(envelope)
            return ExecutionResult(
                execution_id=envelope.execution_id,
                tool_call_id=envelope.tool_call_id,
                status=ExecutionState.SUCCEEDED,
                structured_value=value,
                trust="untrusted",
                started_at=started_at,
                completed_at=iso_now(),
                duration_ms=int((perf_counter() - started) * 1000),
                resource_usage={
                    "backend": self.name,
                    "instruction_authority": "content_only",
                    "data_taint": "workspace_or_operator_controlled",
                },
            )
        except Exception as exc:
            return ExecutionResult(
                execution_id=envelope.execution_id,
                tool_call_id=envelope.tool_call_id,
                status=ExecutionState.FAILED,
                trust="untrusted",
                started_at=started_at,
                completed_at=iso_now(),
                duration_ms=int((perf_counter() - started) * 1000),
                error={"code": type(exc).__name__, "detail": str(exc)},
                resource_usage={
                    "backend": self.name,
                    "instruction_authority": "content_only",
                    "data_taint": "workspace_or_operator_controlled",
                },
            )

    async def _git_hook(
        self,
        lifecycle_point: LifecyclePoint,
        envelope: ExecutionEnvelope,
        payload: dict[str, Any],
    ) -> None:
        if self.hooks is None:
            return
        outcome = await self.hooks.dispatch(
            lifecycle_point,
            HookInvocationContext(
                workspace_id=envelope.workspace_id,
                run_id=envelope.run_id,
                agent_instance_id=envelope.agent_instance_id,
                payload=payload,
                actor_type="agent",
                actor_id=envelope.agent_instance_id,
                correlation_id=envelope.correlation_id,
            ),
        )
        if outcome.decision != "continue":
            raise PolicyDenied(f"{lifecycle_point.value} Hook decision: {outcome.decision}")

    async def _governed_git_commit(self, envelope: ExecutionEnvelope) -> dict[str, Any]:
        agent = await offload(self.store.get_agent_instance, envelope.agent_instance_id)
        worktree_id = envelope.workspace_mount.worktree_id or agent.worktree_id
        if worktree_id is None or worktree_id != agent.worktree_id:
            raise PolicyDenied("Git commit requires the caller's governed worktree identity")
        worktree = self.git.get_worktree(worktree_id) if self.git is not None else None
        if (
            worktree is None
            or Path(worktree.path).resolve() != Path(envelope.workspace_mount.source).resolve()
        ):
            raise PolicyDenied("Git commit workspace does not match its authority record")
        message = str(envelope.arguments["message"])
        subject, _, remainder = message.partition("\n")
        payload = {"worktree_id": worktree_id, "subject": subject[:200]}
        await self._git_hook(LifecyclePoint.GIT_BEFORE_COMMIT, envelope, payload)
        assert self.git is not None
        # The SQLite adapter uses a thread-owned re-entrant authority lock. This
        # bounded Git mutation must stay on the request thread so it can join any
        # enclosing authority operation instead of deadlocking in a worker thread.
        result = self.git.commit_worktree(
            worktree_id,
            GitCommitRequest(
                subject=subject[:200],
                body=remainder[:20_000] or None,
                evidence_refs=[f"tool_call:{envelope.tool_call_id}"],
                expected_parent=worktree.current_commit,
                expected_version=worktree.version,
                idempotency_key=f"tool-commit:{envelope.tool_call_id}",
            ),
            actor=GitActor(
                role=GitActorRole.AGENT,
                actor_id=envelope.agent_instance_id,
                run_id=envelope.run_id,
                task_id=worktree.task_id,
                agent_instance_id=envelope.agent_instance_id,
            ),
        )
        await self._git_hook(
            LifecyclePoint.GIT_AFTER_COMMIT,
            envelope,
            {**payload, "commit": result.commit},
        )
        return {"result": {"commit": result.commit, "trailers": result.trailers}}

    async def _dispatch(self, envelope: ExecutionEnvelope) -> Any:
        args = envelope.arguments
        root = Path(envelope.workspace_mount.source)
        if envelope.tool_name == "git.commit" and self.git is not None:
            return await self._governed_git_commit(envelope)
        if envelope.tool_name in self.dispatcher.registered_names():
            return await self.dispatcher.dispatch(envelope)
        if envelope.tool_name == "workspace.list":
            return {"items": self.workspace.list_files(root, str(args.get("path", ".")))}
        if envelope.tool_name == "workspace.read":
            path = str(args["path"])
            return {"path": path, "content": self.workspace.read_text(root, path)}
        if envelope.tool_name in {
            "workspace.shared_list",
            "workspace.shared_read",
            "workspace.promote",
        }:
            run = await offload(self.store.get_run, envelope.run_id)
            agent = await offload(self.store.get_agent_instance, envelope.agent_instance_id)
            if run.workspace_id != envelope.workspace_id or agent.run_id != run.id:
                raise PolicyDenied("Shared workspace access is outside the current run")
            if (
                agent.workspace_path is None
                or Path(agent.workspace_path).resolve() != root.resolve()
            ):
                raise PolicyDenied("Tool workspace mount is not the caller's isolated workspace")
            managed_workspace = await offload(self.store.get_workspace, run.workspace_id)
            shared_root = Path(managed_workspace.root_path)
            if envelope.tool_name == "workspace.shared_list":
                return {"items": self.workspace.list_files(shared_root, str(args.get("path", ".")))}
            if envelope.tool_name == "workspace.shared_read":
                path = str(args["path"])
                return {
                    "path": path,
                    "content": self.workspace.read_text(shared_root, path),
                }
            if managed_workspace.state is WorkspaceState.ARCHIVED:
                raise PolicyDenied(
                    "Archived workspaces are read-only; restore the workspace before promoting files"
                )
            raise PolicyDenied(
                "Agents cannot promote files directly into the authoritative Git workspace; "
                "commit the linked agent worktree and use governed integration"
            )
        if envelope.tool_name == "workspace.write":
            return self.workspace.write_text(root, str(args["path"]), str(args["content"]))
        if envelope.tool_name == "agent.catalog":
            query = str(args.get("query", "")).casefold()
            items = self.registry.list()
            if query:
                items = [
                    item
                    for item in items
                    if query in str(item.get("name", "")).casefold()
                    or query in str(item.get("description", "")).casefold()
                ]
            return {"definitions": items}
        if envelope.tool_name == "agent.spawn":
            grants = GrantSet.model_validate(envelope.metadata["effective_grants"])
            parent_instance = await offload(
                self.store.get_agent_instance, envelope.agent_instance_id
            )
            if parent_instance.run_id != envelope.run_id:
                raise PolicyDenied("Parent agent is outside the current run")
            parent = CompiledAgent(
                (await offload(self.store.get_agent_definition, parent_instance.definition_id)),
                parent_instance,
                grants,
            )
            base_template = args.get("base_template")
            if base_template is not None:
                template = self.registry.by_name(str(base_template))
                if template.get("status") != "active":
                    raise ValueError("base_template must identify an active agent definition")
            requested_tools = frozenset(str(item) for item in args["requested_tools"])
            if "agent.spawn" in requested_tools:
                raise PolicyDenied(
                    "Delegated children are leaf agents and cannot receive agent.spawn"
                )
            task = dict(args["task"])
            semantic_name = str(args["name"])
            suffix = hashlib.sha256(
                f"{envelope.run_id}:{envelope.tool_call_id}".encode()
            ).hexdigest()[:8]
            unique_name = f"{semantic_name[:47]}-{suffix}"
            compiled = await self.spawner.spawn(
                run_id=envelope.run_id,
                parent=parent,
                request=ChildAgentRequest(
                    name=unique_name,
                    title=str(args.get("title") or semantic_name.replace("-", " ").title()),
                    purpose=str(args["purpose"]),
                    base_template=str(base_template) if base_template is not None else None,
                    requested_tools=requested_tools,
                    requested_side_effect=str(args.get("requested_side_effect", "read_only")),
                    requested_network=bool(args.get("requested_network", False)),
                    requested_may_spawn=False,
                    requested_max_children=0,
                    attachment_mode="tool_subagent",
                    instructions=str(args.get("instructions") or args["purpose"]),
                    reason_existing_insufficient=str(args["purpose"]),
                    metadata={
                        "task_title": str(task["title"]),
                        "task_instructions": str(task["instructions"]),
                        "tool_call_id": envelope.tool_call_id,
                    },
                ),
                workspace_grants=grants,
                operator_grants=grants,
                correlation_id=envelope.correlation_id,
            )
            return {
                "instance": (
                    await offload(self.store.get_agent_instance, compiled.instance.id)
                ).model_dump(mode="json"),
                "effective_grants": compiled.grants.model_dump(mode="json"),
                "delegation": {
                    "accepted": True,
                    "attachment_mode": "tool_subagent",
                },
            }
        if envelope.tool_name == "task.list":
            return {
                "tasks": [
                    self._task_value(item.id)
                    for item in (await offload(self.store.list_tasks, envelope.run_id))
                ]
            }
        if envelope.tool_name == "task.manage":
            action = str(args.get("action", "list"))
            if action == "list":
                return {
                    "tasks": [
                        self._task_value(item.id)
                        for item in (await offload(self.store.list_tasks, envelope.run_id))
                    ]
                }
            if action == "get":
                current = await offload(self.store.get_task, str(args["task_id"]))
                if current.run_id != envelope.run_id:
                    raise PolicyDenied("Task is outside the current run")
                return self._task_value(current.id)
            if action == "delete":
                task_id = str(args["task_id"])
                current = await offload(self.store.get_task, task_id)
                if current.run_id != envelope.run_id:
                    raise PolicyDenied("Task is outside the current run")
                if self._control_service is None:
                    raise RuntimeError("task deletion service is unavailable")
                removed = await self._control_service.delete_task(
                    task_id,
                    correlation_id=envelope.correlation_id,
                )
                return {**removed.model_dump(mode="json"), "removed": True}
            if action == "create":
                # The count and the insert are one offloaded transaction. Split
                # across an await they were not: four concurrent fan-out branches
                # calling task.manage{create} all read the same list and all claimed
                # ordinal N+1 (measured: [1, 1, 1, 1]), leaving the plan with no
                # total order for context/engine.py to render or list_tasks to sort
                # by. See ``_create_task_with_next_ordinal`` for what this still
                # does not fix.
                item = await offload_in_transaction(
                    self.store,
                    _create_task_with_next_ordinal,
                    self.store,
                    envelope.run_id,
                    str(args["title"]),
                    str(args.get("description", "")),
                )
                return self._task_value(item.id)
            if action == "update_state":
                task_id = str(args["task_id"])
                current = await offload(self.store.get_task, task_id)
                if current.run_id != envelope.run_id:
                    raise PolicyDenied("Task is outside the current run")
                assignee = args.get("assignee_agent_instance_id")
                if assignee is not None:
                    agent = await offload(self.store.get_agent_instance, str(assignee))
                    if agent.run_id != envelope.run_id:
                        raise PolicyDenied("Task assignee is outside the current run")
                # An agent gets the same state machine as an operator: the sibling
                # "assign" action already guards its transitions, this one did not.
                # This pre-check produces the better error message, but it is no
                # longer the guard: ``current`` was read before two awaits, so two
                # fan-out branches calling task.manage on one task both validate
                # against the same stale row and both used to write. ``expected``
                # and ``expected_version`` re-decide it under the row lock, so the
                # branch that lost the race is refused instead of overwriting a
                # terminal outcome that TASK_TRANSITIONS[COMPLETED] forbids.
                requested = require_task_transition(current.state, TaskState(str(args["state"])))
                item = await offload(
                    self.store.update_task_state,
                    task_id,
                    requested,
                    str(assignee) if assignee is not None else None,
                    current.version,
                    expected=current.state,
                )
                return self._task_value(item.id)
            if action == "assign":
                task_id = str(args["task_id"])
                current = await offload(self.store.get_task, task_id)
                if current.run_id != envelope.run_id:
                    raise PolicyDenied("Task is outside the current run")
                if current.state not in {TaskState.QUEUED, TaskState.ASSIGNED}:
                    raise ValueError("only queued or assigned tasks may be reassigned")
                assignee = args["assignee_agent_instance_id"]
                if assignee is not None:
                    agent = await offload(self.store.get_agent_instance, str(assignee))
                    if agent.run_id != envelope.run_id:
                        raise PolicyDenied("Task assignee is outside the current run")
                # This was the last hand-rolled lifecycle UPDATE in src/. It carried
                # a version guard but bypassed the transition table entirely, so the
                # machine never saw an (un)assignment; the store's own write applies
                # the table *and* the compare-and-set in one locked transaction.
                # ``expected`` restates the queued/assigned precondition checked
                # above against the pre-await read, so losing the race is a refusal
                # rather than a silent overwrite.
                if assignee is not None:
                    await offload(
                        self.store.update_task_state,
                        task_id,
                        TaskState.ASSIGNED,
                        str(assignee),
                        current.version,
                        expected=(TaskState.QUEUED, TaskState.ASSIGNED),
                    )
                else:
                    await offload(
                        self.store.update_task_state,
                        task_id,
                        TaskState.QUEUED,
                        expected_version=current.version,
                        expected=(TaskState.QUEUED, TaskState.ASSIGNED),
                        clear_assignee=True,
                    )
                return self._task_value(task_id)
            if action in {"link", "unlink"}:
                task_id = str(args["task_id"])
                dependency_id = str(args["depends_on_task_id"])
                if task_id == dependency_id:
                    raise ValueError("a task cannot depend on itself")
                task_map = {
                    item.id: item
                    for item in (await offload(self.store.list_tasks, envelope.run_id))
                }
                if task_id not in task_map or dependency_id not in task_map:
                    raise PolicyDenied("Task dependency is outside the current run")
                graph = {
                    identifier: set(
                        str(item)
                        for item in self._task_metadata(identifier).get("depends_on_task_ids", [])
                    )
                    for identifier in task_map
                }
                dependencies = graph[task_id]
                if action == "link":
                    frontier = [dependency_id]
                    visited: set[str] = set()
                    while frontier:
                        candidate = frontier.pop()
                        if candidate == task_id:
                            raise ValueError("task dependency would introduce a cycle")
                        if candidate not in visited:
                            visited.add(candidate)
                            frontier.extend(graph.get(candidate, set()))
                    dependencies.add(dependency_id)
                else:
                    dependencies.discard(dependency_id)
                metadata = self._task_metadata(task_id)
                metadata["depends_on_task_ids"] = sorted(dependencies)
                with self.store.transaction() as conn:
                    updated = self.store.execute(
                        conn,
                        "UPDATE tasks SET metadata_json=?, version=version+1, "
                        "updated_at=? WHERE id=? AND version=?",
                        (
                            self.store.json_param(metadata),
                            iso_now(),
                            task_id,
                            task_map[task_id].version,
                        ),
                    )
                    if updated.rowcount != 1:
                        raise ValueError("task changed concurrently; retry dependency update")
                value = self._task_value(task_id)
                await self._record_task_plan_update(envelope, action, value)
                return value
            if action == "reorder":
                task_ids = [str(item) for item in args["task_ids"]]
                tasks = await offload(self.store.list_tasks, envelope.run_id)
                current_ids = [item.id for item in tasks]
                if set(task_ids) != set(current_ids) or len(task_ids) != len(current_ids):
                    raise ValueError("task_ids must contain every current-run task exactly once")
                versions = {item.id: item.version for item in tasks}
                with self.store.transaction() as conn:
                    for ordinal, task_id in enumerate(task_ids, 1):
                        updated = self.store.execute(
                            conn,
                            "UPDATE tasks SET ordinal=?, version=version+1, updated_at=? "
                            "WHERE id=? AND run_id=? AND version=?",
                            (
                                ordinal,
                                iso_now(),
                                task_id,
                                envelope.run_id,
                                versions[task_id],
                            ),
                        )
                        if updated.rowcount != 1:
                            raise ValueError("task changed concurrently; retry reorder")
                value = {
                    "tasks": [self._task_value(task_id) for task_id in task_ids],
                    "task_ids": task_ids,
                }
                await self._record_task_plan_update(envelope, action, value)
                return value
            raise ValueError(f"unsupported task action {action!r}")
        if envelope.tool_name == "memory.search":
            return {
                "items": self.memory.search(
                    envelope.workspace_id,
                    str(args["query"]),
                    args.get("namespace"),
                    int(args.get("limit", 20)),
                )
            }
        if envelope.tool_name == "artifact.state":
            artifact_id = str(args["artifact_id"])
            artifact = await offload(self.store.get_artifact, artifact_id)
            if artifact.workspace_id != envelope.workspace_id or artifact.run_id != envelope.run_id:
                raise ValueError("artifact is outside this run")
            values: dict[str, Any] = {}
            interactions: list[dict[str, Any]] = []
            for event in await offload(self.store.list_events, envelope.run_id, limit=1_000_000):
                if (
                    event.event_kind != "artifact.interaction_recorded"
                    or event.payload.get("artifact_id") != artifact_id
                ):
                    continue
                patch = event.payload.get("patch", {})
                if isinstance(patch, dict):
                    values.update(patch)
                interactions.append(
                    {
                        "sequence": event.sequence,
                        "occurred_at": event.occurred_at,
                        "patch": patch,
                        "interaction": event.payload.get("interaction", {}),
                    }
                )
            return {
                "artifact_id": artifact_id,
                "values": values,
                "interactions": interactions[-100:],
            }
        raise ValueError(f"native tool {envelope.tool_name!r} is not implemented")

    async def health(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "healthy": True,
            "production_safe": True,
            "scope": "explicit harness-owned tool adapters only",
            **self.dispatcher.health(),
        }
