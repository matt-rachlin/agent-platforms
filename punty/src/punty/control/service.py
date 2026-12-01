from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from punty.agents.builtins import builtins
from punty.agents.registry import AgentRegistry
from punty.control.lifecycle_states import CANCELLABLE_RUN_STATES
from punty.control.run_termination import terminate_run
from punty.control.task_state import require_open_run, require_task_transition
from punty.domain import (
    TERMINAL_RUN_STATES,
    ApprovalDecision,
    ApprovalState,
    ApprovalView,
    MessageCreate,
    RunCreate,
    RunState,
    TaskState,
    TaskView,
    WorkspaceCreate,
    WorkspaceState,
    WorkspaceTrustDecision,
    WorkspaceTrustState,
    WorkspaceUpdate,
    WorkspaceView,
    approval_decided_event_payload,
)
from punty.errors import Conflict, PolicyDenied
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.hooks.enforcement import require_hook_continuation
from punty.hooks.models import HookInvocationContext, LifecyclePoint
from punty.hooks.service import HookService
from punty.ids import new_id
from punty.runtime import RuntimeAdapter
from punty.store.base import SqlStore
from punty.store.executor import offload, offload_in_transaction
from punty.workspace.authority import require_active_trusted_workspace
from punty.workspace.git_models import (
    GitActor,
    GitActorRole,
    GitRepositoryCreateRequest,
)
from punty.workspace.git_service import GitWorkspaceService
from punty.workspace.manager import WorkspaceManager


class ControlService:
    def __init__(
        self,
        store: SqlStore,
        journal: EventJournal,
        runtime: RuntimeAdapter,
        agent_registry: AgentRegistry,
        workspace: WorkspaceManager,
        hooks: HookService | None = None,
        git: GitWorkspaceService | None = None,
    ) -> None:
        self.store = store
        self.journal = journal
        self.runtime = runtime
        self.agent_registry = agent_registry
        self.workspace = workspace
        self.hooks = hooks
        self.git = git
        self._approval_handlers: dict[str, Callable[[str], Awaitable[Any]]] = {
            "runtime": runtime.resume_after_approval
        }

    def bind_approval_continuation(
        self,
        continuation_kind: str,
        handler: Callable[[str], Awaitable[Any]],
    ) -> None:
        if continuation_kind not in {"tool", "hook", "skill", "runtime"}:
            raise ValueError("unsupported approval continuation kind")
        self._approval_handlers[continuation_kind] = handler

    async def dispatch_approval_continuation(self, approval_id: str) -> ApprovalView:
        """Claim and dispatch one decided approval from the durable inbox."""

        approval = await offload(self.store.get_approval, approval_id)
        if approval.state is ApprovalState.PENDING:
            raise Conflict("Approval continuation cannot dispatch before a decision")
        if approval.continuation_id is None:
            return approval
        if approval.continuation_dispatch_state in {"none", "dispatched"}:
            return approval
        owner = f"{approval.continuation_kind}:{approval.continuation_id}:{new_id('lease')}"
        claimed = self.store.claim_approval_continuation(
            approval.id,
            owner=owner,
            lease_seconds=300,
        )
        if claimed is None:
            # Another process owns an unexpired lease, or this continuation completed
            # between the read and claim. Either state is safe for at-least-once inbox
            # delivery and must not trigger a second handler.
            return await offload(self.store.get_approval, approval.id)
        handler = self._approval_handlers.get(claimed.continuation_kind)
        if handler is None:
            self.store.release_approval_continuation(
                claimed.id,
                owner=owner,
                error_code="continuation_handler_unavailable",
            )
            raise Conflict(
                f"No continuation handler is bound for {claimed.continuation_kind!r} approvals"
            )
        dispatch: asyncio.Task[Any] | None = None
        try:

            async def invoke_handler() -> Any:
                return await handler(claimed.id)

            dispatch = asyncio.create_task(
                invoke_handler(),
                name=f"approval-continuation-{claimed.id}",
            )
            while not dispatch.done():
                done, _pending = await asyncio.wait({dispatch}, timeout=30)
                if done:
                    break
                self.store.renew_approval_continuation(
                    claimed.id,
                    owner=owner,
                    lease_seconds=300,
                )
            await dispatch
        except Exception as error:
            if dispatch is not None and not dispatch.done():
                dispatch.cancel()
                await asyncio.gather(dispatch, return_exceptions=True)
            self.store.release_approval_continuation(
                claimed.id,
                owner=owner,
                error_code=type(error).__name__,
            )
            raise
        return self.store.finish_approval_continuation(claimed.id, owner=owner)

    async def recover_approval_continuations(self, *, limit: int = 100) -> None:
        """Drain decisions committed before a previous process could dispatch them."""

        logger = logging.getLogger(__name__)
        for approval in await offload(
            self.store.list_recoverable_approval_continuations, limit=limit
        ):
            try:
                await self.dispatch_approval_continuation(approval.id)
            except Exception as error:  # noqa: BLE001 - retain for a later recovery pass
                logger.error(
                    "Approval continuation recovery failed for %s (%s)",
                    approval.id,
                    type(error).__name__,
                )

    def _activate_git_workspace(
        self,
        workspace_id: str,
        *,
        confirm_non_empty: bool,
        idempotency_key: str,
        actor_id: str,
    ) -> None:
        if self.git is None:
            return
        existing = self.git.records.get_workspace_repository(workspace_id)
        if existing is not None:
            return
        self.git.register_workspace(
            workspace_id,
            GitRepositoryCreateRequest(
                mode="auto",
                trust_confirmed=True,
                confirm_non_empty=confirm_non_empty,
                create_initial_commit=True,
                idempotency_key=idempotency_key,
            ),
            actor=GitActor(role=GitActorRole.SYSTEM, actor_id=actor_id),
        )

    def ensure_trusted_git_repositories(self) -> None:
        """Bring previously trusted active workspaces under Git authority.

        Both persisted ``trusted`` state and durable Git-activation evidence are
        required. Migration-default trust alone never baselines existing content;
        confirmed workspaces are imported or initialized with contents preserved.
        """

        for workspace in self.store.list_workspaces():
            if (
                workspace.state is not WorkspaceState.ACTIVE
                or workspace.trust_state is not WorkspaceTrustState.TRUSTED
                or not bool(workspace.trust_evidence.get("git_activation_confirmed"))
            ):
                continue
            root = Path(workspace.root_path)
            self._activate_git_workspace(
                workspace.id,
                confirm_non_empty=root.exists() and any(root.iterdir()),
                idempotency_key=f"workspace-bootstrap:{workspace.id}",
                actor_id="startup_workspace_bootstrap",
            )

    async def _dispatch_hooks(
        self,
        lifecycle_point: LifecyclePoint,
        *,
        workspace_id: str,
        payload: dict[str, Any],
        correlation_id: str,
        run_id: str | None = None,
    ) -> None:
        if self.hooks is None:
            return
        outcome = await self.hooks.dispatch(
            lifecycle_point,
            HookInvocationContext(
                workspace_id=workspace_id,
                run_id=run_id,
                payload=payload,
                actor_type="operator",
                actor_id="user_local",
                correlation_id=correlation_id,
            ),
        )
        require_hook_continuation(
            outcome,
            operation=lifecycle_point.value,
        )

    async def create_workspace(
        self, request: WorkspaceCreate, correlation_id: str | None = None
    ) -> Any:
        correlation_id = correlation_id or new_id("corr")
        temp_id = new_id("ws")
        requested_root = request.root_path
        explicit_root = requested_root is not None
        root = self.workspace.authorize_workspace_root(
            Path(requested_root).expanduser().resolve()
            if requested_root is not None
            else self.workspace.workspace_path(temp_id)
        )
        requires_trust = explicit_root and root.exists() and any(root.iterdir())
        workspace = self.store.create_workspace(
            request.name,
            str(root),
            workspace_id=temp_id,
            trust_state=(
                WorkspaceTrustState.PENDING if requires_trust else WorkspaceTrustState.TRUSTED
            ),
            trust_evidence={
                "source": "operator_selected" if explicit_root else "harness_created",
                "requires_confirmation": requires_trust,
                "git_activation_confirmed": not requires_trust,
            },
        )
        await self.journal.append(
            EventAppend(
                event_kind="workspace.created",
                workspace_id=workspace.id,
                aggregate=AggregateRef(type="workspace", id=workspace.id),
                actor=Actor(type="operator", id="user_local"),
                payload=workspace.model_dump(mode="json"),
                correlation_id=correlation_id,
            )
        )
        if not requires_trust:
            self._activate_git_workspace(
                workspace.id,
                confirm_non_empty=False,
                idempotency_key=f"workspace-create:{workspace.id}",
                actor_id="control_service",
            )
        if requires_trust:
            await self.journal.append(
                EventAppend(
                    event_kind="workspace.trust_requested",
                    workspace_id=workspace.id,
                    aggregate=AggregateRef(type="workspace", id=workspace.id),
                    actor=Actor(type="system", id="control_service"),
                    payload={
                        "trust_state": workspace.trust_state.value,
                        "root_path": workspace.root_path,
                        "reason": "operator selected an existing non-empty directory",
                    },
                    correlation_id=correlation_id,
                )
            )
        return workspace

    async def decide_workspace_trust(
        self,
        workspace_id: str,
        request: WorkspaceTrustDecision,
        correlation_id: str | None = None,
    ) -> Any:
        correlation_id = correlation_id or new_id("corr")
        before = await offload(self.store.get_workspace, workspace_id)
        if request.decision == "trust":
            await self._dispatch_hooks(
                LifecyclePoint.WORKSPACE_BEFORE_TRUST,
                workspace_id=workspace_id,
                payload={
                    "decision": request.decision,
                    "root_path": before.root_path,
                    "reason": request.reason,
                    "evidence_refs": request.evidence_refs,
                },
                correlation_id=correlation_id,
            )
        state = (
            WorkspaceTrustState.TRUSTED
            if request.decision == "trust"
            else WorkspaceTrustState.BLOCKED
        )
        updated = self.store.update_workspace_trust(
            workspace_id,
            state,
            {
                "reason": request.reason,
                "evidence_refs": request.evidence_refs,
                "previous_state": before.trust_state.value,
                "actor": "user_local",
                "git_activation_confirmed": state is WorkspaceTrustState.TRUSTED,
            },
        )
        await self.journal.append(
            EventAppend(
                event_kind=(
                    "workspace.trust_granted"
                    if state is WorkspaceTrustState.TRUSTED
                    else "workspace.trust_blocked"
                ),
                workspace_id=workspace_id,
                aggregate=AggregateRef(type="workspace", id=workspace_id),
                actor=Actor(type="operator", id="user_local"),
                payload={
                    "trust_state": updated.trust_state.value,
                    "evidence_refs": request.evidence_refs,
                    "reason": request.reason,
                },
                correlation_id=correlation_id,
            )
        )
        if state is WorkspaceTrustState.TRUSTED:
            root = Path(updated.root_path)
            self._activate_git_workspace(
                workspace_id,
                confirm_non_empty=root.exists() and any(root.iterdir()),
                idempotency_key=f"workspace-trust:{workspace_id}:{updated.version}",
                actor_id="control_service",
            )
        await self._dispatch_hooks(
            LifecyclePoint.WORKSPACE_AFTER_TRUST,
            workspace_id=workspace_id,
            payload={
                "decision": request.decision,
                "trust_state": updated.trust_state.value,
                "reason": request.reason,
                "evidence_refs": request.evidence_refs,
            },
            correlation_id=correlation_id,
        )
        return updated

    async def update_workspace(
        self,
        workspace_id: str,
        request: WorkspaceUpdate,
        correlation_id: str | None = None,
    ) -> Any:
        correlation_id = correlation_id or new_id("corr")
        before = await offload(self.store.get_workspace, workspace_id)
        if request.name is None and request.state is None:
            return before
        updated = self.store.update_workspace(
            workspace_id,
            name=request.name,
            state=request.state,
        )
        archived = (
            before.state is not WorkspaceState.ARCHIVED and updated.state is WorkspaceState.ARCHIVED
        )
        await self.journal.append(
            EventAppend(
                event_kind="workspace.archived" if archived else "workspace.updated",
                workspace_id=workspace_id,
                aggregate=AggregateRef(type="workspace", id=workspace_id),
                actor=Actor(type="operator", id="user_local"),
                payload={
                    "name": updated.name,
                    "state": updated.state.value,
                    "previous_name": before.name,
                    "previous_state": before.state.value,
                    "recoverable": True,
                },
                correlation_id=correlation_id,
            )
        )
        return updated

    @staticmethod
    def _require_workspace_open_for_a_new_run(workspace: WorkspaceView) -> None:
        """The two conditions a workspace must meet to receive a new run."""

        if workspace.state is WorkspaceState.ARCHIVED:
            raise ValueError("Cannot create a run in an archived workspace; restore it first")
        if workspace.trust_state is not WorkspaceTrustState.TRUSTED:
            raise ValueError("Cannot create a run until workspace trust is granted")

    async def create_run(
        self, workspace_id: str, request: RunCreate, correlation_id: str | None = None
    ) -> Any:
        correlation_id = correlation_id or new_id("corr")
        # Checked twice, on purpose. Once here, so an archived or untrusted workspace
        # never gets as far as running an operator's hook...
        workspace = await offload(self.store.get_workspace, workspace_id)
        self._require_workspace_open_for_a_new_run(workspace)
        await self._dispatch_hooks(
            LifecyclePoint.RUN_BEFORE_START,
            workspace_id=workspace_id,
            payload=request.model_dump(mode="json"),
            correlation_id=correlation_id,
        )
        root_agent = request.root_agent
        if request.root_agent_definition_id:
            definition = self.agent_registry.get(request.root_agent_definition_id)
            if definition.get("status", "active") != "active":
                raise ValueError("The root agent definition must be active")
            root_agent = str(definition["name"])
        # ...and again immediately before the insert, because RUN_BEFORE_START is not
        # an observer point (hooks/enforcement.py OBSERVER_LIFECYCLE_POINTS): the
        # dispatch above is awaited to completion, and with a hook bound it runs a
        # hook command, which is a multi-second window. An operator who archived the
        # workspace or revoked its trust inside that window would otherwise get a run
        # created in it -- store.create_run resolves the workspace for existence and
        # re-validates neither state nor trust. This narrows the window to the
        # offloaded read's own resume latency; closing it entirely needs the check
        # inside the INSERT's transaction, which is a store-layer change.
        still_open = await offload(self.store.get_workspace, workspace_id)
        self._require_workspace_open_for_a_new_run(still_open)
        run = self.store.create_run(
            workspace_id=workspace_id,
            title=request.title,
            root_agent=root_agent,
            model_profile=request.model_profile,
            budget_usd=request.budget_usd,
            root_agent_definition_id=request.root_agent_definition_id,
        )
        await self.journal.append(
            EventAppend(
                event_kind="run.created",
                workspace_id=workspace_id,
                run_id=run.id,
                aggregate=AggregateRef(type="run", id=run.id),
                actor=Actor(type="operator", id="user_local"),
                payload=run.model_dump(mode="json"),
                correlation_id=correlation_id,
            )
        )
        if request.initial_message:
            self.runtime.submit_message(run.id, request.initial_message)
        return run

    async def send_message(self, run_id: str, request: MessageCreate) -> dict[str, Any]:
        run = await offload(self.store.get_run, run_id)
        if run.state in {RunState.CANCELLED, RunState.COMPLETED, RunState.FAILED}:
            raise ValueError(f"Cannot send a message to a {run.state} run")
        require_active_trusted_workspace(
            self.store,
            run.workspace_id,
            operation="message submission",
        )
        if request.addressed_agent_id is not None:
            # An empty string is a client bug, not "address the root agent": every
            # other malformed value is rejected, and silently redirecting this one
            # sends the turn to a different agent than the caller asked for.
            if not request.addressed_agent_id.strip():
                raise ValueError(
                    "addressed_agent_id must be an agent instance ID; omit it to "
                    "address the root agent"
                )
            addressed = await offload(self.store.get_agent_instance, request.addressed_agent_id)
            if addressed.run_id != run_id:
                raise ValueError("addressed agent does not belong to this run")
        self.runtime.validate_reasoning_effort(
            run_id,
            request.reasoning_effort,
            request.addressed_agent_id,
        )
        self.runtime.submit_message(
            run_id,
            request.content,
            request.mode,
            model_profile_override=request.model_profile_override,
            addressed_agent_id=request.addressed_agent_id,
            reasoning_effort=request.reasoning_effort,
        )
        return {"accepted": True, "run_id": run_id, "queued_at": new_id("queue")}

    async def update_run_model_profile(
        self, run_id: str, model_profile: str, model_selection: str | None = None
    ) -> Any:
        """Repoint a run's model route, and record who did it.

        Which model a run is allowed to use is authority, so the change belongs in the
        journal. Previously the row's version was bumped with nothing appended, which
        left no answer to "who repointed this run, and when".
        """
        before = await offload(self.store.get_run, run_id)
        correlation_id = new_id("corr")
        updated = self.store.update_run_model_profile(run_id, model_profile, model_selection)
        await self.journal.append(
            EventAppend(
                event_kind="run.updated",
                workspace_id=updated.workspace_id,
                run_id=updated.id,
                aggregate=AggregateRef(type="run", id=updated.id),
                actor=Actor(type="operator", id="user_local"),
                payload={
                    "model_profile": updated.model_profile,
                    "model_selection": updated.model_selection,
                    "previous_model_profile": before.model_profile,
                    "previous_model_selection": before.model_selection,
                    "version": updated.version,
                },
                correlation_id=correlation_id,
            )
        )
        return updated

    async def update_task(
        self,
        task_id: str,
        changes: dict[str, Any],
        correlation_id: str | None = None,
    ) -> Any:
        """Update task authority and its lifecycle event in one transaction."""

        correlation_id = correlation_id or new_id("corr")
        # The whole transactional body is offloaded as one unit. SqlStore keeps its
        # connection in a threading.local, so offloading the individual calls inside
        # this block would put each on a different worker thread, each seeing no open
        # transaction and opening its own — turning one atomic commit into several,
        # silently. See punty.store.executor.offload.
        task, event = await offload_in_transaction(
            self.store, self._update_task_atomically, task_id, changes, correlation_id
        )
        if event is not None:
            await self.journal.hub.publish(event)
        return task

    def _update_task_atomically(
        self,
        task_id: str,
        changes: dict[str, Any],
        correlation_id: str,
    ) -> tuple[Any, Any | None]:
        """Synchronous body of :meth:`update_task`; runs entirely on one thread."""

        event: Any | None = None
        with self.store.unit_of_work():
            current = self.store.get_task(task_id)
            require_open_run(self.store.get_run(current.run_id).state, "update a task")
            state_value = require_task_transition(
                current.state, TaskState(str(changes.get("state", current.state.value)))
            )
            assignee = changes.get("assignee_agent_instance_id", current.assignee_agent_instance_id)
            if assignee is not None:
                agent = self.store.get_agent_instance(str(assignee))
                if agent.run_id != current.run_id:
                    raise ValueError("task assignee must belong to the same run")
            if "state" not in changes and "assignee_agent_instance_id" in changes:
                if assignee and current.state is TaskState.QUEUED:
                    state_value = TaskState.ASSIGNED
                elif assignee is None and current.state is TaskState.ASSIGNED:
                    state_value = TaskState.QUEUED
                state_value = require_task_transition(current.state, state_value)
            title = str(changes.get("title", current.title)).strip()
            if not title:
                raise ValueError("task title is required")
            task = self.store.update_task(
                task_id,
                title=title,
                description=str(changes.get("description", current.description)),
                state=state_value,
                assignee_agent_instance_id=str(assignee) if assignee else None,
            )
            kind = {
                TaskState.QUEUED: "task.queued",
                TaskState.ASSIGNED: "task.assigned",
                TaskState.RUNNING: "task.started",
                TaskState.BLOCKED: "task.blocked",
                TaskState.COMPLETED: "task.completed",
                TaskState.FAILED: "task.failed",
                TaskState.CANCELLED: "task.cancelled",
            }.get(state_value)
            if kind:
                run = self.store.get_run(task.run_id)
                event = self.journal.append_sync(
                    EventAppend(
                        event_kind=kind,
                        workspace_id=run.workspace_id,
                        run_id=run.id,
                        task_id=task.id,
                        agent_instance_id=task.assignee_agent_instance_id,
                        aggregate=AggregateRef(type="task", id=task.id),
                        actor=Actor(type="operator", id="user_local"),
                        payload=task.model_dump(mode="json"),
                        correlation_id=correlation_id,
                    )
                )
        return task, event

    async def delete_task(
        self,
        task_id: str,
        correlation_id: str | None = None,
    ) -> TaskView:
        """Atomically remove a safe task and append its durable audit tombstone."""

        correlation_id = correlation_id or new_id("corr")
        # Offloaded whole, not per call: the transaction is thread-local, so moving
        # the individual statements would give each its own transaction and the
        # tombstone would no longer be atomic with the removal.
        task, event = await offload_in_transaction(
            self.store, self._delete_task_atomically, task_id, correlation_id
        )
        await self.journal.hub.publish(event)
        return task

    def _delete_task_atomically(self, task_id: str, correlation_id: str) -> tuple[TaskView, Any]:
        """Synchronous body of :meth:`delete_task`; runs entirely on one thread."""

        event: Any
        with self.store.unit_of_work():
            task = self.store.delete_task(task_id)
            run = self.store.get_run(task.run_id)
            event = self.journal.append_sync(
                EventAppend(
                    event_kind="task.removed",
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    task_id=task.id,
                    agent_instance_id=task.assignee_agent_instance_id,
                    aggregate=AggregateRef(type="task", id=task.id),
                    actor=Actor(type="operator", id="user_local"),
                    payload={
                        **task.model_dump(mode="json"),
                        "removed": True,
                        "removal_policy": "hard_delete_with_audit_tombstone",
                    },
                    correlation_id=correlation_id,
                )
            )
        return task, event

    async def decide_approval(self, approval_id: str, request: ApprovalDecision) -> Any:
        if request.decision == "approve" and request.scope != "once":
            raise PolicyDenied(
                "Reusable approval grants are unavailable; choose 'once' for this "
                "exact continuation"
            )
        correlation_id = new_id("corr")
        target_state = (
            ApprovalState.APPROVED if request.decision == "approve" else ApprovalState.DENIED
        )

        def _decide_atomically() -> tuple[Any, Any | None]:
            """The decision and its event commit together, or neither does."""

            try:
                with self.store.unit_of_work():
                    decided = self.store.decide_approval(
                        approval_id,
                        approved=request.decision == "approve",
                        comment=request.comment,
                        scope=request.scope,
                    )
                    appended = self.journal.append_sync(
                        EventAppend(
                            event_kind="approval.decided",
                            workspace_id=decided.workspace_id,
                            run_id=decided.run_id,
                            aggregate=AggregateRef(type="approval", id=decided.id),
                            actor=Actor(type="operator", id="user_local"),
                            payload=approval_decided_event_payload(decided),
                            correlation_id=correlation_id,
                        )
                    )
                return decided, appended
            except Conflict:
                # Another decider won the race; re-read rather than reporting ours.
                return self.store.get_approval(approval_id), None

        event: Any | None = None
        existing = await offload(self.store.get_approval, approval_id)
        if existing.state is ApprovalState.PENDING:
            approval, event = await offload_in_transaction(self.store, _decide_atomically)
        else:
            approval = existing
        if approval.state is not target_state or approval.decision_scope != request.scope:
            raise Conflict(f"Approval is already {approval.state.value} with a different decision")
        if event is not None:
            await self.journal.hub.publish(event)
            await self._dispatch_hooks(
                LifecyclePoint.APPROVAL_DECIDED,
                workspace_id=approval.workspace_id,
                run_id=approval.run_id,
                payload={
                    "approval_id": approval.id,
                    "kind": approval.kind,
                    "state": approval.state.value,
                    "scope": request.scope,
                    "continuation_kind": approval.continuation_kind,
                    "continuation_id": approval.continuation_id,
                },
                correlation_id=correlation_id,
            )
        approval = await self.dispatch_approval_continuation(approval.id)
        return approval

    async def cancel_run(self, run_id: str) -> Any:
        run = await offload(self.store.get_run, run_id)
        if run.state in TERMINAL_RUN_STATES:
            # A terminal run has no work left to stop, and re-terminating it would
            # rewrite a decided outcome: a failed run must not become a cancelled one.
            return run
        correlation_id = new_id("corr")
        await self._dispatch_hooks(
            LifecyclePoint.RUN_ON_CANCEL,
            workspace_id=run.workspace_id,
            run_id=run.id,
            payload={
                "run_id": run.id,
                "state": run.state.value,
                "reason": "operator cancelled the run",
            },
            correlation_id=correlation_id,
        )
        # Cancellation is cooperative: the control plane records intent and sets the
        # runtime token. Runtimes that do not expose one simply transition immediately.
        request_cancellation = getattr(self.runtime, "request_cancellation", None)
        if callable(request_cancellation):
            request_cancellation(run_id, "operator cancelled the run")
        # The guard above read the run before the hook dispatch and the runtime's
        # cancellation callback; both can finish the run underneath it. Writing
        # cancel_requested unconditionally therefore dragged a completed run back out
        # of its outcome, and terminate_run below then re-terminated it as cancelled.
        # Losing that race is not an error -- it is the same "nothing left to stop"
        # the guard already returns for, just discovered a few awaits later.
        claimed = await offload(
            self.store.try_update_run_state,
            run_id,
            RunState.CANCEL_REQUESTED,
            expected=CANCELLABLE_RUN_STATES,
        )
        if claimed is None:
            return await offload(self.store.get_run, run_id)
        cancel_requested = await self.journal.append(
            EventAppend(
                event_kind="run.cancel_requested",
                workspace_id=run.workspace_id,
                run_id=run.id,
                aggregate=AggregateRef(type="run", id=run.id),
                actor=Actor(type="operator", id="user_local"),
                payload={},
                correlation_id=correlation_id,
            )
        )
        # Every in-flight task and agent instance is resolved *before* the run becomes
        # terminal, by the one path that is allowed to write a terminal run state.
        # Doing it afterwards would mean appending lifecycle events to a terminal run;
        # not doing it at all leaves instances "running" forever.
        await terminate_run(
            self.store,
            self.journal,
            run_id,
            RunState.CANCELLED,
            correlation_id=correlation_id,
            actor=Actor(type="system", id="control_plane"),
            reason="operator cancelled the run",
            # The cancellation was caused by the operator's request event.
            causation_id=cancel_requested.event_id,
        )
        return await offload(self.store.get_run, run_id)

    def seed_definitions(self) -> None:
        for definition in builtins():
            self.agent_registry.register(definition)

    async def seed_demo(self) -> dict[str, Any]:
        self.seed_definitions()
        workspaces = await offload(self.store.list_workspaces)
        if workspaces:
            workspace = workspaces[0]
        else:
            workspace = await self.create_workspace(WorkspaceCreate(name="harness-core"))
        runs = await offload(self.store.list_runs, workspace.id)
        if runs:
            return {"workspace": workspace, "run": runs[0]}
        run = await self.create_run(
            workspace.id,
            RunCreate(
                title="Build execution broker",
                initial_message=(
                    "Implement the execution broker from the architecture. I want isolated jobs, scoped mounts "
                    "and secrets, structured results, and support for local and remote workers. Build it behind "
                    "stable interfaces so the sandbox backend can change later."
                ),
                root_agent="root-architect",
                model_profile="logical/reasoning-large",
                budget_usd=5.0,
            ),
        )
        return {"workspace": workspace, "run": run}
