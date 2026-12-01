from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from punty.agents.registry import AgentRegistry
from punty.control.lifecycle_states import NON_TERMINAL_AGENT_STATES
from punty.domain import AgentInstanceView, AgentState, RunState, RunView
from punty.errors import Conflict
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.hooks.enforcement import require_hook_continuation
from punty.hooks.models import HookInvocationContext, LifecyclePoint
from punty.hooks.service import HookService
from punty.ids import new_id
from punty.policy.engine import PolicyEngine
from punty.policy.models import GrantSet, SideEffectLevel
from punty.runtime.model_policy import resolve_model_policy
from punty.store.base import SqlStore
from punty.store.executor import offload
from punty.workspace.authority import require_active_trusted_workspace
from punty.workspace.git_models import (
    GitActor,
    GitActorRole,
    GitRepositoryCreateRequest,
    GitWorktreeAllocateRequest,
)
from punty.workspace.git_service import GitWorkspaceService
from punty.workspace.manager import WorkspaceManager

_logger = logging.getLogger(__name__)

#: The run states that may still gain an agent instance.
#:
#: Creating an instance is not a *transition*, so the run state machine in
#: ``punty.control.lifecycle_states`` does not cover it and the store accepts the
#: INSERT against a run of any state. Two things go wrong when it does.
#:
#: On a terminal run the new instance is an immediate breach of the invariant
#: ``run_termination`` exists to hold -- "no run may be terminal while any of its
#: tasks or agent instances is not" -- and it is invisible: nothing re-sweeps a run
#: that has already ended, so the instance stays non-terminal forever and
#: ``GET /runs/{id}/agents`` reports it as live under a finished run.
#:
#: ``cancel_requested`` is excluded for a sharper reason. ``ControlService.cancel_run``
#: writes that state and *then* calls ``terminate_run``, which resolves participants,
#: re-reads them, and refuses to finish if a new one appeared. An instance created
#: during that sweep therefore makes the cancellation itself raise Conflict, leaving
#: the run parked at ``cancel_requested`` with a live agent instance -- the operator
#: asked to stop the run and got a 409 and a run that neither stopped nor continued.
INSTANTIABLE_RUN_STATES: frozenset[RunState] = frozenset(
    {RunState.CREATED, RunState.RUNNING, RunState.INTERRUPTED}
)


def _require_instantiable_run(run: RunView) -> None:
    """Refuse to attach a new agent instance to a run that is ending or ended."""

    if run.state in INSTANTIABLE_RUN_STATES:
        return
    raise Conflict(
        f"run {run.id} is {run.state.value} and cannot gain an agent instance; "
        "legal states are " + ", ".join(sorted(s.value for s in INSTANTIABLE_RUN_STATES))
    )


@dataclass(frozen=True, slots=True)
class CompiledAgent:
    definition: dict[str, Any]
    instance: AgentInstanceView
    grants: GrantSet


class AgentFactory:
    """Compile definitions and provision governed linked Git worktrees."""

    MAX_WORKSPACE_ENTRIES = 50_000
    MAX_WORKSPACE_BYTES = 512 * 1024 * 1024

    def __init__(
        self,
        store: SqlStore,
        registry: AgentRegistry,
        policy: PolicyEngine,
        journal: EventJournal,
        workspace: WorkspaceManager,
        git: GitWorkspaceService,
        hooks: HookService | None = None,
    ) -> None:
        self.store = store
        self.registry = registry
        self.policy = policy
        self.journal = journal
        self.workspace_manager = workspace
        self.workspace_root = workspace.root
        self.git = git
        self.hooks = hooks

    @staticmethod
    def grants_from_definition(definition: dict[str, Any]) -> GrantSet:
        capabilities = definition.get("capabilities", {})
        workspace = definition.get("workspace", {})
        delegation = definition.get("delegation", {})
        mounts = workspace.get("mounts", [])
        readable = {
            str(item.get("path")) for item in mounts if item.get("access") in {"read", "write"}
        }
        writable = {str(item.get("path")) for item in mounts if item.get("access") == "write"}
        maximum_side_effect = capabilities.get("maximum_side_effect", "read_only")
        if SideEffectLevel.parse(maximum_side_effect) < SideEffectLevel.WORKSPACE_WRITE:
            writable = set()
        return GrantSet(
            tools=set(capabilities.get("tools", [])),
            mcp_servers=set(capabilities.get("mcp_servers", [])),
            api_scopes=set(capabilities.get("api_scopes", [])),
            connection_ids=set(capabilities.get("connection_ids", [])),
            max_side_effect=maximum_side_effect,
            allow_network=workspace.get("network_profile", "deny") != "deny",
            readable_paths=readable or {"workspace:**"},
            writable_paths=writable,
            may_spawn_agents=bool(delegation.get("may_spawn", False)),
            max_children=int(delegation.get("max_children", 0)),
        )

    async def instantiate(
        self,
        *,
        run_id: str,
        definition: dict[str, Any],
        parent_agent_instance_id: str | None,
        workspace_grants: GrantSet,
        parent_grants: GrantSet,
        operator_grants: GrantSet,
        correlation_id: str,
        task_id: str | None = None,
        causation_id: str | None = None,
    ) -> CompiledAgent:
        run = await offload(self.store.get_run, run_id)
        # Fail fast. This read is four awaits older than the INSERT it precedes, so
        # it is *not* the guard -- ``_create_instance_on_a_live_run`` is. It is here
        # because everything between the two writes to the world on the way: a
        # lifecycle hook is dispatched, the definition is registered, and
        # ``agent.validated`` is appended to the canonical journal. Appending that
        # to a run that has already ended puts an agent event after the run's
        # terminal event, for an instance that will never exist.
        _require_instantiable_run(run)
        managed_workspace = require_active_trusted_workspace(
            self.store,
            run.workspace_id,
            operation="agent instantiation",
        )
        proposed = self.grants_from_definition(definition)
        await self._dispatch_hooks(
            LifecyclePoint.AGENT_BEFORE_INSTANTIATE,
            workspace_id=run.workspace_id,
            run_id=run_id,
            task_id=task_id,
            agent_instance_id=parent_agent_instance_id,
            correlation_id=correlation_id,
            payload={
                "definition": definition,
                "parent_agent_instance_id": parent_agent_instance_id,
                "task_id": task_id,
                "proposed_grants": proposed.model_dump(mode="json"),
            },
            operation="agent instantiation",
        )
        self.policy.validate_global_references(proposed)
        registered = self.registry.register(definition)
        decision = self.policy.compile_child_grants(
            proposed, workspace_grants, parent_grants, operator_grants
        )
        if not decision.allowed or decision.effective_grants is None:
            await self.journal.append(
                EventAppend(
                    event_kind="agent.rejected",
                    workspace_id=(await offload(self.store.get_run, run_id)).workspace_id,
                    run_id=run_id,
                    aggregate=AggregateRef(type="agent_definition", id=registered["id"]),
                    actor=Actor(type="system", id="agent_factory"),
                    payload={"name": registered["name"], "reason": decision.reason},
                    correlation_id=correlation_id,
                    causation_id=causation_id,
                )
            )
            raise ValueError(decision.reason)
        await self.journal.append(
            EventAppend(
                event_kind="agent.validated",
                workspace_id=(await offload(self.store.get_run, run_id)).workspace_id,
                run_id=run_id,
                aggregate=AggregateRef(type="agent_definition", id=registered["id"]),
                actor=Actor(type="system", id="agent_factory"),
                payload={
                    "name": registered["name"],
                    "effective_grants": decision.effective_grants.model_dump(mode="json"),
                },
                correlation_id=correlation_id,
                causation_id=causation_id,
            )
        )
        managed_workspace = require_active_trusted_workspace(
            self.store,
            run.workspace_id,
            operation="agent instantiation",
        )
        instance_id = new_id("agentinst")
        if task_id is not None and (await offload(self.store.get_task, task_id)).run_id != run_id:
            raise ValueError("agent worktree task must belong to the same run")
        # The projection must show the profile this instance will actually be routed
        # with, which is the run's route unless the definition pins an override.
        # Echoing the declared profile made the inspector disagree with every
        # ``model.route_selected`` event for the same instance.
        effective_profile = resolve_model_policy(
            registered,
            run_profile=run.model_profile,
            run_selection=run.model_selection,
        ).profile
        instance = self._create_instance_on_a_live_run(
            run_id=run_id,
            definition_id=registered["id"],
            name=registered["name"],
            title=registered.get("title", registered["name"]),
            model_profile=effective_profile,
            effective_grants=decision.effective_grants.tools,
            parent_agent_instance_id=parent_agent_instance_id,
            instance_id=instance_id,
        )
        try:
            repository = self.git.records.get_workspace_repository(run.workspace_id)
            if repository is None:
                if not bool(managed_workspace.trust_evidence.get("git_activation_confirmed")):
                    raise ValueError("workspace has no durable confirmation for Git activation")
                root = Path(managed_workspace.root_path)
                repository = self.git.register_workspace(
                    managed_workspace.id,
                    GitRepositoryCreateRequest(
                        mode="auto",
                        trust_confirmed=True,
                        confirm_non_empty=root.exists() and any(root.iterdir()),
                        create_initial_commit=True,
                        idempotency_key=(f"agent-repository:{managed_workspace.id}"),
                    ),
                    actor=GitActor(
                        role=GitActorRole.SYSTEM,
                        actor_id="agent_factory",
                        run_id=run_id,
                        agent_instance_id=instance.id,
                    ),
                )
            writable = bool(decision.effective_grants.writable_paths) and (
                SideEffectLevel.parse(decision.effective_grants.max_side_effect)
                >= SideEffectLevel.WORKSPACE_WRITE
            )
            worktree = self.git.allocate_worktree(
                repository.id,
                GitWorktreeAllocateRequest(
                    run_id=run_id,
                    agent_instance_id=instance.id,
                    task_id=task_id,
                    purpose="agent" if writable else "reviewer",
                    writable=writable,
                    idempotency_key=f"agent-worktree:{instance.id}",
                ),
                actor=GitActor(
                    role=GitActorRole.SYSTEM,
                    actor_id="agent_factory",
                    run_id=run_id,
                    task_id=task_id,
                    agent_instance_id=instance.id,
                ),
            )
            instance = self.store.bind_agent_worktree(
                instance.id,
                worktree.id,
                worktree.path,
                expected_version=instance.version,
            )
            await self._dispatch_hooks(
                LifecyclePoint.AGENT_AFTER_INSTANTIATE,
                workspace_id=run.workspace_id,
                run_id=run_id,
                task_id=task_id,
                agent_instance_id=instance.id,
                correlation_id=correlation_id,
                payload={
                    "definition_id": registered["id"],
                    "definition_version": registered.get("version"),
                    "agent_instance_id": instance.id,
                    "parent_agent_instance_id": parent_agent_instance_id,
                    "effective_grants": decision.effective_grants.model_dump(mode="json"),
                    "worktree": {
                        "id": worktree.id,
                        "branch": worktree.branch,
                        "base_commit": worktree.base_commit,
                        "writable": worktree.writable,
                        "task_id": worktree.task_id,
                    },
                },
                operation="agent instantiation completion",
            )
        except BaseException:
            # Bookkeeping, in a handler whose job is to re-raise something else.
            # Since the store began enforcing the agent state machine,
            # ``update_agent_state`` raises Conflict when the row has moved -- and
            # it can have moved, because a cancellation sweeping this run resolves
            # its instances. Raising here would *replace* the provisioning failure
            # the operator needs to see with a state-machine error about the
            # bookkeeping. ``try_`` treats a lost race as the no-op it is, and the
            # surrounding except covers everything else: "the database went away"
            # is a very plausible reason the provisioning above failed at all.
            #
            # Stays on the event loop rather than being offloaded (it was already
            # in the offload baseline as ``update_agent_state``). This is an
            # ``except BaseException``, so the in-flight exception can be
            # ``CancelledError``; an ``await`` inside a cancelled task is not
            # guaranteed to resume, which would leave the instance stranded in
            # ``created`` -- exactly the state this handler exists to replace.
            try:
                self.store.try_update_agent_state(
                    instance.id, AgentState.FAILED, expected=NON_TERMINAL_AGENT_STATES
                )
            except Exception:
                _logger.exception(
                    "could not record agent instance %s as failed after a provisioning failure",
                    instance.id,
                )
            raise
        workspace_path = worktree.path
        materialization = {
            "mode": "linked_worktree",
            "requested_mode": str(registered.get("workspace", {}).get("mode", "isolated_copy")),
            "worktree_id": worktree.id,
            "branch": worktree.branch,
            "base_commit": worktree.base_commit,
            "writable": worktree.writable,
            "task_id": worktree.task_id,
        }
        await self.journal.append(
            EventAppend(
                event_kind="agent.instance_created",
                workspace_id=(await offload(self.store.get_run, run_id)).workspace_id,
                run_id=run_id,
                agent_instance_id=instance.id,
                aggregate=AggregateRef(type="agent_instance", id=instance.id),
                actor=Actor(type="system", id="agent_factory"),
                payload={
                    "definition_id": registered["id"],
                    "definition_version": registered.get("version"),
                    "name": instance.name,
                    "title": instance.title,
                    "parent_agent_instance_id": parent_agent_instance_id,
                    "model_profile": instance.model_profile,
                    "workspace_path": workspace_path,
                    "workspace_materialization": materialization,
                },
                correlation_id=correlation_id,
                causation_id=causation_id,
            )
        )
        return CompiledAgent(registered, instance, decision.effective_grants)

    def _create_instance_on_a_live_run(
        self,
        *,
        run_id: str,
        definition_id: str,
        name: str,
        title: str,
        model_profile: str,
        effective_grants: set[str],
        parent_agent_instance_id: str | None,
        instance_id: str,
    ) -> AgentInstanceView:
        """Re-read the run's state and create the instance without yielding between.

        Deliberately synchronous, and deliberately called with no ``await``
        anywhere between the read and the INSERT. Both statements therefore run in
        one uninterrupted slice of the event loop thread, so no other coroutine --
        in particular ``terminate_run``, whose own check-and-set is likewise two
        synchronous statements -- can move the run in the gap. The proven failure
        is exactly that interleaving: an ``instantiate`` that spans four awaits
        landing between a cancellation's participant sweep and its verification.

        Checking once at the top of ``instantiate`` cannot do this. The run is read
        there, then a hook is dispatched, two more reads are offloaded and the
        journal is appended to; by the INSERT the state observed is four awaits
        old.

        What this does *not* close: another process, or a store worker thread,
        writing the run state between the SELECT and the INSERT. Only a store-level
        conditional INSERT -- the run's state re-checked under the row lock inside
        ``create_agent_instance``'s own transaction -- can close that. The service
        logs ``single_instance: True`` at startup, so the in-process window is the
        one that exists today.

        Cost, stated rather than hidden: this blocks the event loop for a read plus
        an INSERT instead of an INSERT alone. ``create_agent_instance`` was already
        a blocking call here (it is in the offload baseline); the added ``get_run``
        is a single indexed row read, and it cannot be offloaded without
        reintroducing the suspension point that is the whole defect. Because the
        pair now lives in a plain ``def``, ``scripts/check_offload_boundary.py`` no
        longer counts either of them -- it matches only ``async def`` scopes -- so
        this paragraph is the record of that.
        """

        _require_instantiable_run(self.store.get_run(run_id))
        return self.store.create_agent_instance(
            run_id=run_id,
            definition_id=definition_id,
            name=name,
            title=title,
            model_profile=model_profile,
            effective_grants=effective_grants,
            parent_agent_instance_id=parent_agent_instance_id,
            workspace_path=None,
            state=AgentState.CREATED,
            instance_id=instance_id,
        )

    async def _dispatch_hooks(
        self,
        lifecycle_point: LifecyclePoint,
        *,
        workspace_id: str,
        run_id: str,
        task_id: str | None,
        agent_instance_id: str | None,
        correlation_id: str,
        payload: dict[str, Any],
        operation: str,
    ) -> None:
        if self.hooks is None:
            return
        outcome = await self.hooks.dispatch(
            lifecycle_point,
            HookInvocationContext(
                workspace_id=workspace_id,
                run_id=run_id,
                task_id=task_id,
                agent_instance_id=agent_instance_id,
                payload=payload,
                actor_type="system",
                actor_id="agent_factory",
                correlation_id=correlation_id,
            ),
        )
        require_hook_continuation(outcome, operation=operation)
