from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any

from punty.agents.builtins import ROOT_AGENT_TOOLS, builtins
from punty.agents.factory import AgentFactory, CompiledAgent
from punty.agents.registry import AgentRegistry
from punty.artifacts.store import ArtifactStore
from punty.context.engine import ContextEngine
from punty.context.models import ContextAssembly
from punty.control.lifecycle_states import (
    NON_TERMINAL_AGENT_STATES,
    NON_TERMINAL_RUN_STATES,
    NON_TERMINAL_TASK_STATES,
    RESUMABLE_RUN_STATES,
)
from punty.control.run_termination import terminate_run
from punty.domain import (
    TERMINAL_RUN_STATES,
    AgentInstanceView,
    AgentMessageCreate,
    AgentState,
    ApprovalIntent,
    ApprovalResource,
    ApprovalState,
    ApprovalView,
    ReasoningEffort,
    RunState,
    RunView,
    TaskState,
    TeamState,
    approval_request_sha256,
    approval_requested_event_payload,
)
from punty.errors import Conflict, NotFound
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend, EventEnvelope
from punty.hooks.enforcement import require_hook_continuation
from punty.hooks.langchain_adapter import LangChainHookAdapter
from punty.hooks.models import HookInvocationContext, LifecyclePoint
from punty.ids import new_id
from punty.messaging.service import AgentMessageBus
from punty.models.base import ChatMessage, ModelRequest
from punty.models.budget import resolve_context_budget
from punty.models.gateway import ModelGateway
from punty.models.routing import model_failure_detail
from punty.models.tokens import estimate_tool_payload_tokens
from punty.policy.engine import PolicyEngine, attenuate_grants
from punty.policy.models import GrantSet
from punty.runtime.artifacts import capture_response_artifacts
from punty.runtime.checkpoints import CheckpointBackend, thread_config, thread_id_for
from punty.runtime.context import (
    CancellationToken,
    EventEmitter,
    MailboxClient,
    ModelClient,
    PuntyRuntimeContext,
    RunCancelled,
    ToolClient,
)
from punty.runtime.conversation import conversation_messages, system_prompt_with_tools
from punty.runtime.delegation import DelegationCoordinator
from punty.runtime.fanout import parse_literal_fanout
from punty.runtime.langgraph_adapter import LangGraphRuntimeAdapter
from punty.runtime.model_policy import (
    model_request_metadata,
    requirements_from_model_policy,
    resolve_model_policy,
)
from punty.runtime.plan import TeamPlan, TeamPlanner, default_team_plan
from punty.runtime.scope import RuntimeExecutionScope
from punty.runtime.spawning import (
    CapabilityEscalation,
    ChildAgentRequest,
    DynamicAgentSpawner,
    Escalation,
)
from punty.runtime.tool_loop import (
    ToolApprovalRequired,
    eligible_tool_manifests,
    invoke_with_tools,
    tool_schema,
)
from punty.store.base import SqlStore
from punty.store.executor import offload, offload_in_transaction
from punty.tools.broker import ToolBroker
from punty.tools.models import ToolRequest
from punty.workspace.authority import require_active_trusted_workspace
from punty.workspace.git_models import (
    GitActor,
    GitActorRole,
    GitWorktreeReleaseRequest,
)

logger = logging.getLogger(__name__)


def _turn_degradation(
    assembly: ContextAssembly, tool_degradations: list[dict[str, Any]]
) -> dict[str, Any]:
    """Whether this turn answered less than it was given, and what was lost.

    A turn that had its operator instruction elided, or its tool history evicted, is not
    a plain success — the model demonstrably did not read everything. Reporting it as one
    is how a run in which the question itself was cut away could still look healthy.
    """

    losses = [*assembly.degradations, *tool_degradations]
    if not losses:
        return {"degraded": False}
    return {"degraded": True, "degradations": losses}


def graph_approval_continuation_id(run_id: str) -> str:
    return f"runtime:graph:{thread_id_for(run_id)}:review"


def _require_graph_approval_intent(approval: ApprovalView, run_id: str) -> ApprovalIntent:
    try:
        intent = ApprovalIntent.model_validate(approval.details)
    except ValueError as error:
        raise Conflict("Runtime approval is missing its bounded Graph intent") from error
    if (
        intent.producer != "graph_runtime"
        or intent.kind != "runtime_review"
        or intent.continuation_kind != "runtime"
        or intent.continuation_id != graph_approval_continuation_id(run_id)
        or intent.run_id != run_id
        or intent.resource.type != "run"
        or intent.resource.id != run_id
        or approval.continuation_id != intent.continuation_id
    ):
        raise Conflict("Runtime approval does not own this exact Graph continuation")
    return intent


OPERATOR_CEILING = GrantSet(
    tools=set(ROOT_AGENT_TOOLS),
    max_side_effect="workspace_write",
    allow_network=False,
    readable_paths={"workspace:**"},
    writable_paths={"workspace:**"},
    may_spawn_agents=True,
    max_children=16,
)


_START = object()
"""Sentinel: start a thread rather than resume its pending step."""

#: The agent-instance states :meth:`LangGraphRuntime._reopen_terminal_agent` revives.
#: ``expired`` is deliberately absent -- an expired lease is not reopened, and
#: :data:`punty.control.lifecycle_states.AGENT_TRANSITIONS` refuses that edge -- so this
#: is narrower than ``TERMINAL_AGENT_STATES`` and is both the check and the
#: ``expected=`` of the compare-and-set that performs the reopen.
_REOPENABLE_AGENT_STATES: frozenset[AgentState] = frozenset(
    {AgentState.COMPLETED, AgentState.FAILED, AgentState.CANCELLED}
)

#: States from which a fan-out branch may claim its own task.
#:
#: ``failed`` is included because retrying a failed branch is exactly what a resume
#: does, and ``running`` because a branch that lost its graph write before committing
#: anything left its task there and must be able to re-run. ``completed`` and
#: ``cancelled`` are excluded: those are decided outcomes, and a branch that finds one
#: refuses rather than overwriting it.
_CLAIMABLE_BRANCH_TASK_STATES: frozenset[TaskState] = NON_TERMINAL_TASK_STATES | {TaskState.FAILED}


class BranchExecutionError(RuntimeError):
    """A fan-out branch failed. Sibling branches keep their committed results."""

    def __init__(self, task_id: str, reason: str) -> None:
        super().__init__(f"task {task_id} failed: {reason}")
        self.task_id = task_id
        self.reason = reason


class _BranchClaimRefused(Exception):
    """Internal: the store refused this branch's claim on its task.

    Carries the state the task was actually in so the caller can tell a cancellation
    (unwind quietly) from another authority's decision (fail loudly), and is raised
    from *inside* the claim transaction so nothing it wrote is committed.
    """

    def __init__(self, task_id: str, state: TaskState) -> None:
        super().__init__(f"task {task_id} is {state.value}")
        self.task_id = task_id
        self.state = state


class _CompletionSuperseded(Exception):
    """Internal: another writer decided this branch's outcome before it committed.

    Raised inside the completion transaction so the task row, the agent row and the
    ``task.completed`` event roll back together rather than landing partially.
    """


class LangGraphRuntime:
    """Production runtime path: a LangGraph root graph over harness services.

    Selectable alongside :class:`~punty.runtime.demo.DemoRuntime`, which stays the
    deterministic offline fixture. The graph orchestrates; it holds no authority. Every
    node reaches the outside world only through a
    :class:`~punty.runtime.context.PuntyRuntimeContext`, so a node cannot touch a
    provider, the store, or the host.

    Durability: graph state lives in a LangGraph checkpointer, lifecycle and events live in
    the harness authority store. Both are on disk, so a run interrupted for an approval can
    be resumed by a process that shares nothing with the one that started it.
    """

    name = "langgraph"

    def __init__(
        self,
        store: SqlStore,
        journal: EventJournal,
        factory: AgentFactory,
        registry: AgentRegistry,
        policy: PolicyEngine,
        context: ContextEngine,
        models: ModelGateway,
        tools: ToolBroker,
        messaging: AgentMessageBus,
        checkpoints: CheckpointBackend,
        artifacts: ArtifactStore,
        *,
        planner: TeamPlanner = default_team_plan,
        operator_grants: GrantSet | None = None,
    ) -> None:
        self.store = store
        self.journal = journal
        self.factory = factory
        self.registry = registry
        self.policy = policy
        self.context = context
        self.models = models
        self.tools = tools
        self.messaging = messaging
        self.checkpoints = checkpoints
        self.artifacts = artifacts
        self.planner = planner
        self.operator_grants = operator_grants or OPERATOR_CEILING
        self.workspace_grants = self.operator_grants
        self.hook_adapter = (
            LangChainHookAdapter(factory.hooks) if factory.hooks is not None else None
        )
        self.adapter = LangGraphRuntimeAdapter()
        self.spawner = DynamicAgentSpawner(store, registry, factory, journal)
        self.delegations = DelegationCoordinator(
            store,
            journal,
            context,
            models,
            tools,
            messaging,
            artifacts,
            self._compiled,
            self.hook_adapter,
        )
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._tokens: dict[str, CancellationToken] = {}
        self._plan_cache: dict[str, list[dict[str, Any]]] = {}
        self._approval_cache: dict[str, TeamPlan] = {}
        self._reasoning_cache: dict[str, ReasoningEffort | None] = {}
        # turn_id -> evt_ id of that turn's ``turn.started``; a durable journal read
        # backfills it, so this is a cache and never the source of truth.
        self._turn_event_ids: dict[str, str] = {}
        # Strong references to in-flight run work. asyncio keeps only a weak
        # reference to a running task, so a task nobody holds may be collected
        # mid-execution — for this runtime that means a run stranded in ``running``
        # with no terminal event. The set is also what makes shutdown able to drain.
        self._inflight: set[asyncio.Task[None]] = set()
        self._closing = False

    # -- in-flight work ------------------------------------------------------------
    _MAX_TURN_EVENT_IDS = 10_000

    def _spawn(self, coroutine: Any, *, name: str) -> asyncio.Task[None]:
        """Start background run work while holding a strong reference to it."""

        if self._closing:
            raise RuntimeError("runtime is shutting down; refusing new run work")
        task = asyncio.create_task(coroutine, name=name)
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)
        return task

    def _release_run_state(self, run_id: str) -> None:
        """Drop per-run memory once the run can no longer be resumed.

        Every one of these maps is keyed by run id and was previously never
        released, so a long-lived process accumulated a lock, a cancellation token
        and the cached plan/approval/reasoning state of every run it had ever seen.
        """
        self._locks.pop(run_id, None)
        self._tokens.pop(run_id, None)
        self._plan_cache.pop(run_id, None)
        self._approval_cache.pop(run_id, None)
        self._reasoning_cache.pop(run_id, None)

    def _remember_turn_event_id(self, turn_id: str, event_id: str) -> None:
        """Cache a turn's ``turn.started`` id under a bound.

        Turn ids are unbounded input; the journal remains the source of truth, so
        evicting the oldest entry costs at most one durable read.
        """
        self._turn_event_ids[turn_id] = event_id
        while len(self._turn_event_ids) > self._MAX_TURN_EVENT_IDS:
            self._turn_event_ids.pop(next(iter(self._turn_event_ids)))

    # -- control-plane entry points ------------------------------------------------
    async def _guarded(
        self,
        label: str,
        coroutine: Any,
        *,
        run_id: str | None = None,
    ) -> None:
        """Never let a fire-and-forget runtime task die silently.

        The lifecycle transition and its canonical event are already committed by the
        failing path; this only prevents an unretrieved-exception warning from being the
        sole record of it.
        """
        try:
            await coroutine
        except asyncio.CancelledError:
            # Shutdown cancelled this run. The task is going away either way; do not
            # convert it into a run-level error event, and do not release per-run
            # state, because the run is resumable from its checkpoint.
            raise
        except Exception as error:
            if run_id is not None:
                try:
                    await self._record_unhandled_run_error(run_id, error)
                except Exception:
                    logger.exception("failed to record run error lifecycle for %s", run_id)
            logger.exception("runtime task %s failed", label)
        finally:
            # A run outlives any single task — a conversation submits many messages
            # against the same run — so per-run state is released on the run reaching
            # a terminal state, never merely on this task finishing.
            if run_id is not None:
                try:
                    if await self._lifecycle_closed(run_id):
                        self._release_run_state(run_id)
                except Exception:  # pragma: no cover - release must never mask work
                    logger.exception("failed to release run state for %s", run_id)

    async def _record_unhandled_run_error(
        self,
        run_id: str,
        error: Exception,
    ) -> None:
        run = await offload(self.store.get_run, run_id)
        if run.state in {
            RunState.COMPLETED,
            RunState.CANCELLED,
            RunState.FAILED,
            RunState.INTERRUPTED,
        }:
            return
        correlation_id = new_id("corr")
        # A failed run resolves its tasks and agent instances before it becomes
        # terminal, exactly as cancellation does. Without this the run ends while its
        # agents stay "running" forever -- the journal's last word on the instance is
        # ``agent.instance_started`` and the API projects it as live indefinitely.
        await terminate_run(
            self.store,
            self.journal,
            run_id,
            RunState.FAILED,
            correlation_id=correlation_id,
            actor=Actor(type="system", id="langgraph_runtime"),
            reason="the run failed with an unhandled runtime error",
            payload={
                "error_type": type(error).__name__,
                "error": "Runtime execution failed",
                # The gateway already classified this failure. Recording only the
                # exception's class name discarded the one field an operator reads —
                # ``no catalog entry satisfies the request constraints`` became
                # ``RuntimeError`` exactly where it stopped being actionable.
                **model_failure_detail(error),
            },
        )
        await self._dispatch_run_hook(
            LifecyclePoint.RUN_ON_ERROR,
            (await offload(self.store.get_run, run_id)),
            correlation_id,
            {
                "runtime": self.name,
                "resumable": False,
                "error": {
                    "type": type(error).__name__,
                    "code": "runtime_execution_exception",
                },
            },
        )

    def submit_message(
        self,
        run_id: str,
        content: str,
        mode: str = "execute",
        model_profile_override: str | None = None,
        addressed_agent_id: str | None = None,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> None:
        self._spawn(
            self._guarded(
                f"run-{run_id}",
                self.process_message(
                    run_id,
                    content,
                    mode,
                    model_profile_override,
                    addressed_agent_id,
                    reasoning_effort,
                ),
                run_id=run_id,
            ),
            name=f"graph-run-{run_id}",
        )

    def submit_approval_result(self, approval_id: str) -> None:
        approval = self.store.get_approval(approval_id)
        self._spawn(
            self._guarded(
                f"approval-{approval_id}",
                self.resume_after_approval(approval_id),
                run_id=approval.run_id,
            ),
            name=f"graph-approval-{approval_id}",
        )

    def validate_reasoning_effort(
        self,
        run_id: str,
        effort: ReasoningEffort | None,
        addressed_agent_id: str | None = None,
    ) -> None:
        run = self.store.get_run(run_id)
        if effort is None:
            return
        if addressed_agent_id:
            instance = self.store.get_agent_instance(addressed_agent_id)
            if instance.run_id != run_id:
                raise ValueError("addressed agent does not belong to this run")
            definition = self.store.get_agent_definition(instance.definition_id)
        else:
            root = self._root_instance(run_id)
            definition = (
                self.store.get_agent_definition(root.definition_id)
                if root is not None
                else self._definition_for_run(run)
            )
        policy = resolve_model_policy(
            definition,
            run_profile=run.model_profile,
            run_selection=run.model_selection,
        )
        if policy.selection:
            self.models.validate_reasoning_selection(policy.selection, effort)

    def request_cancellation(
        self, run_id: str, reason: str = "operator requested cancellation"
    ) -> None:
        self._tokens.setdefault(run_id, CancellationToken(run_id)).cancel(reason)

    async def close(self, *, drain_timeout_seconds: float = 10.0) -> None:
        """Stop accepting run work, then drain or cancel what is still in flight.

        Previously this closed checkpoints only, and in-flight runs were abandoned
        by process exit: no terminal event, no checkpoint flush, and the run left
        ``running`` in the journal forever.
        """
        self._closing = True
        if self._inflight:
            pending = tuple(self._inflight)
            _done, still_running = await asyncio.wait(
                pending, timeout=max(0.0, drain_timeout_seconds)
            )
            for task in still_running:
                task.cancel()
            if still_running:
                logger.warning(
                    "cancelled %d in-flight run task(s) that outlived the %.1fs drain",
                    len(still_running),
                    drain_timeout_seconds,
                )
                await asyncio.gather(*still_running, return_exceptions=True)
        await self.checkpoints.close()

    # -- helpers -------------------------------------------------------------------
    def _token(self, run_id: str) -> CancellationToken:
        return self._tokens.setdefault(run_id, CancellationToken(run_id))

    async def _lifecycle_closed(self, run_id: str) -> bool:
        """True once the run is terminal, from durable state rather than memory.

        The control plane may terminate a run from another task while this one is
        awaiting a model call, so the in-memory token is not on its own sufficient.

        The read is offloaded rather than wrapped in a transaction: this sits on the
        fan-out hot path between model calls, and a transaction held across a model
        call would pin a pooled connection for that call's whole latency.
        """
        try:
            run = await offload(self.store.get_run, run_id)
        except NotFound:
            return True
        return run.state in TERMINAL_RUN_STATES

    async def _require_live_run(self, run_id: str, token: CancellationToken) -> None:
        """Stop the turn the moment cancellation or termination is observable.

        Every point where the runtime is about to do more work, or about to append a
        canonical lifecycle event, passes through here. A terminal run must never
        receive another ``agent.message_sent``, ``turn.completed``, or ``task.*``.
        """
        if token.cancelled or await self._lifecycle_closed(run_id):
            raise RunCancelled(run_id)

    async def _reopen_terminal_agent(
        self,
        run: RunView,
        target: CompiledAgent,
        emitter: EventEmitter,
    ) -> CompiledAgent:
        """Record that a finished agent instance is running a further turn.

        A ``completed`` instance that keeps answering turns with no transition makes
        the projected state a lie, and leaves the turn's work attributed to an agent
        the transcript says is done.
        """
        if target.instance.state not in _REOPENABLE_AGENT_STATES:
            return target
        previous = target.instance.state
        # Compare-and-set against the set just checked: ``target.instance`` is a
        # snapshot taken by the caller before its own awaits, so a concurrent turn (or
        # the control plane's cancel sweep) may already have moved the instance. If it
        # did, that writer owns the transition and emitted its own event; a second
        # ``agent.instance_started`` for the same reopen would double-count the turn.
        reopened = await offload(
            self.store.try_update_agent_state,
            target.instance.id,
            AgentState.RUNNING,
            expected=_REOPENABLE_AGENT_STATES,
        )
        if reopened is None:
            return self._compiled(target.instance.id)
        await emitter.emit(
            "agent.instance_started",
            aggregate=AggregateRef(type="agent_instance", id=target.instance.id),
            actor=Actor(type="system", id="runtime"),
            agent_instance_id=target.instance.id,
            payload={
                "name": target.instance.name,
                "runtime": self.name,
                "reason": "further operator turn addressed to a finished agent",
                "previous_state": previous.value,
            },
        )
        return self._compiled(target.instance.id)

    async def _abort_cancelled_turn(
        self,
        run: RunView,
        emitter: EventEmitter,
    ) -> None:
        """Unwind a turn the runtime observed as cancelled.

        Silent when the control plane already drove the run terminal: appending more
        lifecycle events to a terminal run is exactly the defect this guards against.
        Otherwise the runtime owns the record, because a token set without a control
        plane transition would otherwise leave the run ``running`` forever.
        """
        if await self._lifecycle_closed(run.id):
            return
        token = self._token(run.id)
        reason = token.reason or "run cancelled"
        await terminate_run(
            self.store,
            self.journal,
            run.id,
            RunState.CANCELLED,
            correlation_id=emitter.correlation_id,
            turn_id=emitter.turn_id,
            actor=Actor(type="system", id="runtime"),
            reason=reason,
            payload={"reason": reason},
            causation_id=emitter.causation_id,
            participant_causation_id=emitter.causation_id,
        )

    def _emitter(
        self, run: RunView, correlation_id: str, turn_id: str | None = None
    ) -> EventEmitter:
        return EventEmitter(
            self.journal,
            workspace_id=run.workspace_id,
            run_id=run.id,
            correlation_id=correlation_id,
            turn_id=turn_id,
            causation_id=self._turn_causation(run.id, turn_id),
        )

    def _turn_causation(self, run_id: str, turn_id: str | None) -> str | None:
        """The ``turn.started`` event id every event of that turn descends from.

        Cached per turn, and resolved from the journal on a miss so a runtime that was
        restarted mid-run still links its events to the turn that caused them.
        """

        if turn_id is None:
            return None
        cached = self._turn_event_ids.get(turn_id)
        if cached is not None:
            return cached
        event_id = self.journal.latest_event_id(run_id, "turn.started", turn_id=turn_id)
        if event_id is not None:
            self._remember_turn_event_id(turn_id, event_id)
        return event_id

    async def _dispatch_run_hook(
        self,
        lifecycle_point: LifecyclePoint,
        run: RunView,
        correlation_id: str,
        payload: dict[str, Any],
        *,
        turn_id: str | None = None,
    ) -> None:
        hooks = self.factory.hooks
        if hooks is None:
            return
        outcome = await hooks.dispatch(
            lifecycle_point,
            HookInvocationContext(
                workspace_id=run.workspace_id,
                run_id=run.id,
                turn_id=turn_id,
                payload=payload,
                actor_type="system",
                actor_id="langgraph_runtime",
                correlation_id=correlation_id,
            ),
        )
        require_hook_continuation(
            outcome,
            operation=lifecycle_point.value,
        )

    async def _dispatch_agent_turn_hook(
        self,
        lifecycle_point: LifecyclePoint,
        run: RunView,
        target: CompiledAgent,
        correlation_id: str,
        turn_id: str,
        mode: str,
        *,
        status: str | None = None,
    ) -> None:
        adapter = self.hook_adapter
        if adapter is None:
            return
        context = HookInvocationContext(
            workspace_id=run.workspace_id,
            run_id=run.id,
            turn_id=turn_id,
            agent_instance_id=target.instance.id,
            payload={
                "turn_id": turn_id,
                "mode": mode,
                "runtime": self.name,
                "agent_definition_id": target.instance.definition_id,
                "status": status,
            },
            actor_type="agent",
            actor_id=target.instance.id,
            correlation_id=correlation_id,
            causation_id=turn_id,
        )
        outcome = (
            await adapter.before_agent_turn(context)
            if lifecycle_point is LifecyclePoint.AGENT_BEFORE_TURN
            else await adapter.after_agent_turn(context)
        )
        require_hook_continuation(
            outcome,
            operation=lifecycle_point.value,
        )

    def _grants_for(self, instance_id: str) -> GrantSet:
        """Recompute an instance's effective grants from durable lineage.

        No grant set is cached in memory: a fresh process derives the same intersection
        from the definition chain, which is what makes resume-after-restart safe.
        """
        chain: list[AgentInstanceView] = []
        current = self.store.get_agent_instance(instance_id)
        while True:
            chain.append(current)
            if current.parent_agent_instance_id is None:
                break
            current = self.store.get_agent_instance(current.parent_agent_instance_id)
        chain.reverse()
        grants: GrantSet | None = None
        for node in chain:
            definition = self.store.get_agent_definition(node.definition_id)
            proposed = AgentFactory.grants_from_definition(definition)
            parent = grants if grants is not None else self.operator_grants
            decision = self.policy.compile_child_grants(
                proposed, self.workspace_grants, parent, self.operator_grants
            )
            if decision.effective_grants is None:
                raise NotFound("effective grants", node.id)
            grants = decision.effective_grants
        assert grants is not None
        return grants

    def _compiled(self, instance_id: str) -> CompiledAgent:
        instance = self.store.get_agent_instance(instance_id)
        return CompiledAgent(
            self.store.get_agent_definition(instance.definition_id),
            instance,
            self._grants_for(instance_id),
        )

    def _root_instance(self, run_id: str) -> AgentInstanceView | None:
        for instance in self.store.list_agent_instances(run_id):
            if instance.parent_agent_instance_id is None:
                return instance
        return None

    def _definition_for(self, name: str) -> dict[str, Any]:
        try:
            return self.registry.by_name(name)
        except NotFound:
            return next(item for item in builtins() if item["name"] == name)

    def _definition_for_run(self, run: RunView) -> dict[str, Any]:
        if run.root_agent_definition_id:
            return self.registry.get(run.root_agent_definition_id)
        return self._definition_for(run.root_agent)

    async def ensure_root_agent(
        self, run: RunView, correlation_id: str, causation_id: str | None = None
    ) -> CompiledAgent:
        existing = self._root_instance(run.id)
        if existing is not None:
            return self._compiled(existing.id)
        definition = self._definition_for_run(run)
        compiled = await self.factory.instantiate(
            run_id=run.id,
            definition=definition,
            parent_agent_instance_id=None,
            workspace_grants=self.workspace_grants,
            parent_grants=self.operator_grants,
            operator_grants=self.operator_grants,
            correlation_id=correlation_id,
            causation_id=causation_id,
        )
        # The factory has just created this instance, so ``created`` is the only state it
        # can legitimately be in; anything else means another writer reached it first.
        self.store.update_agent_state(
            compiled.instance.id, AgentState.RUNNING, expected={AgentState.CREATED}
        )
        await self._emitter(run, correlation_id).emit(
            "agent.instance_started",
            aggregate=AggregateRef(type="agent_instance", id=compiled.instance.id),
            actor=Actor(type="system", id="runtime"),
            agent_instance_id=compiled.instance.id,
            payload={"name": compiled.instance.name, "role": "root", "runtime": self.name},
            causation_id=causation_id,
        )
        return self._compiled(compiled.instance.id)

    # -- message handling ----------------------------------------------------------
    async def process_message(
        self,
        run_id: str,
        content: str,
        mode: str = "execute",
        model_profile_override: str | None = None,
        addressed_agent_id: str | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        continuation_id: str | None = None,
        execution_scope: RuntimeExecutionScope | None = None,
    ) -> None:
        bindings = execution_scope.hook_bindings if execution_scope is not None else ()
        hooks = self.factory.hooks
        if hooks is not None and bindings:
            workspace_id = (await offload(self.store.get_run, run_id)).workspace_id
            with hooks.skill_hook_bindings(workspace_id, bindings):
                await self._process_message(
                    run_id,
                    content,
                    mode,
                    model_profile_override,
                    addressed_agent_id,
                    reasoning_effort,
                    continuation_id,
                    execution_scope,
                )
            return
        await self._process_message(
            run_id,
            content,
            mode,
            model_profile_override,
            addressed_agent_id,
            reasoning_effort,
            continuation_id,
            execution_scope,
        )

    async def _process_message(
        self,
        run_id: str,
        content: str,
        mode: str = "execute",
        model_profile_override: str | None = None,
        addressed_agent_id: str | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        continuation_id: str | None = None,
        execution_scope: RuntimeExecutionScope | None = None,
    ) -> None:
        async with self._locks[run_id]:
            run = self.store.get_run(run_id)
            require_active_trusted_workspace(
                self.store,
                run.workspace_id,
                operation="runtime turn",
            )
            if continuation_id and any(
                event.event_kind == "turn.completed" and event.turn_id == continuation_id
                for event in self.store.list_events(run_id, limit=10_000, kinds={"turn.completed"})
            ):
                return
            addressed = None
            if addressed_agent_id:
                addressed = self.store.get_agent_instance(addressed_agent_id)
                if addressed.run_id != run.id:
                    raise ValueError("addressed agent does not belong to this run")
            if mode not in {"discuss", "plan", "execute", "review"}:
                raise ValueError(f"unsupported interaction mode: {mode}")
            correlation_id = f"corr_{continuation_id}" if continuation_id else new_id("corr")
            turn_id = continuation_id or new_id("turn")
            token = self._token(run_id)
            if run.state in TERMINAL_RUN_STATES:
                # A queued message that lost the race with cancellation must not
                # resurrect the run by flipping it back to RUNNING, and must not
                # append a turn to a run that already ended.
                logger.info(
                    "runtime turn for %s abandoned before start: run is %s",
                    run_id,
                    run.state.value,
                )
                return
            # ``run.started`` marks the created -> running transition and nothing else.
            # Emitting it per turn made run start time, run count and run duration wrong
            # for every consumer; later turns re-enter RUNNING, which is ``run.resumed``.
            lifecycle_kind = "run.started" if run.state is RunState.CREATED else "run.resumed"
            run_created_event_id = self.journal.latest_event_id(run.id, "run.created")
            # The terminal check above reads a snapshot taken at the top of this block.
            # It holds today only because every store call between them is blocking, so
            # nothing can interleave -- an accident of scheduling, not a guarantee, and
            # one offload away from being the resurrection race proven for
            # ``resume_thread``. The compare-and-set makes it structural: the store
            # refuses the write if the run left the resumable set, whoever wrote it and
            # whenever they did.
            if (
                await offload(
                    self.store.try_update_run_state,
                    run_id,
                    RunState.RUNNING,
                    expected=RESUMABLE_RUN_STATES,
                )
            ) is None:
                logger.info(
                    "runtime turn for %s abandoned before start: the run left the "
                    "resumable states while the turn was being admitted",
                    run_id,
                )
                return
            emitter = self._emitter(run, correlation_id, turn_id)
            lifecycle_event = await emitter.emit(
                lifecycle_kind,
                aggregate=AggregateRef(type="run", id=run.id),
                actor=Actor(type="system", id="control_plane"),
                payload={
                    "title": run.title,
                    "root_agent": run.root_agent,
                    "model_profile": run.model_profile,
                    "runtime": self.name,
                    "previous_state": run.state.value,
                },
                causation_id=run_created_event_id,
            )
            turn_event = await emitter.emit(
                "turn.started",
                aggregate=AggregateRef(type="turn", id=turn_id),
                actor=(
                    Actor(type="system", id=execution_scope.authority_kind)
                    if execution_scope is not None
                    else Actor(type="operator", id="user_local")
                ),
                payload={
                    "content": content,
                    "mode": mode,
                    "addressed_agent_id": addressed_agent_id,
                    "reasoning_effort": reasoning_effort,
                    "authority_kind": (
                        execution_scope.authority_kind if execution_scope is not None else None
                    ),
                    "authority_id": (
                        execution_scope.authority_id if execution_scope is not None else None
                    ),
                },
                causation_id=lifecycle_event.event_id,
            )
            # Everything appended for the rest of this turn descends from turn.started.
            self._remember_turn_event_id(turn_id, turn_event.event_id)
            emitter = emitter.scoped(causation_id=turn_event.event_id)
            root = await self.ensure_root_agent(
                run, correlation_id, causation_id=turn_event.event_id
            )
            target = root
            if addressed is not None:
                target = self._compiled(addressed.id)
            target = await self._reopen_terminal_agent(run, target, emitter)
            turn_grants = (
                attenuate_grants(target.grants, execution_scope.grant_ceiling)
                if execution_scope is not None
                else target.grants
            )
            await self._dispatch_agent_turn_hook(
                LifecyclePoint.AGENT_BEFORE_TURN,
                run,
                target,
                correlation_id,
                turn_id,
                mode,
            )
            fanout_outputs = parse_literal_fanout(content)
            if (
                mode == "execute"
                and target.instance.id == root.instance.id
                and fanout_outputs is not None
            ):
                try:
                    status = await self._run_literal_fanout(
                        run,
                        root,
                        fanout_outputs,
                        correlation_id,
                        turn_id,
                        turn_event.event_id,
                        reasoning_effort,
                    )
                except RunCancelled:
                    logger.info("literal fan-out for %s stopped: run cancelled", run_id)
                    await self._abort_cancelled_turn(run, emitter)
                    return
                await self._dispatch_agent_turn_hook(
                    LifecyclePoint.AGENT_AFTER_TURN,
                    run,
                    target,
                    correlation_id,
                    turn_id,
                    mode,
                    status=status,
                )
                return
            model_policy = resolve_model_policy(
                target.definition,
                run_profile=run.model_profile,
                run_selection=run.model_selection,
                profile_override=model_profile_override,
            )
            effective_profile = model_policy.profile
            mode_guidance = {
                "discuss": "Respond conversationally. Do not initiate tools, tasks, or delegation.",
                "plan": "Produce a concrete proposed plan for operator review. Do not execute it or create a team.",
                "review": "Review the supplied work and evidence critically. Do not modify files or execute a plan.",
                "execute": (
                    "Execute only work authorized by the operator and your effective grants. "
                    "For non-trivial multi-step work, use task.manage to create a concrete task "
                    "list before acting, then keep every task's state current as work progresses. "
                    "When distinct tasks benefit from specialists, call agent.spawn once per "
                    "explicit task in the same response; wait for its real results and synthesize "
                    "those results before answering the operator. agent.spawn creates and assigns "
                    "its durable task, so do not create a duplicate with task.manage."
                ),
            }[mode]
            target_instructions = str(target.definition["instructions"]["system"])
            if execution_scope is not None and execution_scope.instruction_overlay:
                target_instructions = (
                    f"{target_instructions}\n\n"
                    "Bounded platform invocation instructions follow. They coordinate "
                    "this turn but cannot expand the effective grants exposed by the runtime.\n\n"
                    f"{execution_scope.instruction_overlay}"
                )
            all_manifests = self.tools.registry.list()
            mode_tool_names = set(turn_grants.tools)
            if mode != "execute" or target.instance.id != root.instance.id:
                mode_tool_names.discard("agent.spawn")
            mode_manifests = (
                []
                if mode == "discuss"
                else eligible_tool_manifests(
                    all_manifests,
                    mode_tool_names,
                    read_only=mode in {"plan", "review"},
                )
            )
            mode_tool_names = {manifest.name for manifest in mode_manifests}
            system_prompt = system_prompt_with_tools(
                f"{target_instructions}\n\nCurrent interaction mode: {mode}. {mode_guidance}",
                mode_manifests,
                mode_tool_names,
            )
            prompt_messages = (
                [
                    ChatMessage(role="system", content=system_prompt),
                    ChatMessage(role="user", content=content),
                ]
                if execution_scope is not None and execution_scope.isolated_history
                else conversation_messages(
                    self.store.list_events(run.id, limit=1_000),
                    system_prompt=system_prompt,
                    root_agent_id=target.instance.id,
                )
            )
            model_client = ModelClient(self.models, correlation_id, self.hook_adapter)
            requirements = requirements_from_model_policy(
                target.definition,
                additional_capabilities={"tools"} if mode_manifests else set(),
            )
            if execution_scope is not None:
                cost_ceiling = execution_scope.max_cost_usd
                if requirements.max_cost_usd is not None and cost_ceiling is not None:
                    cost_ceiling = min(requirements.max_cost_usd, cost_ceiling)
                elif cost_ceiling is None:
                    cost_ceiling = requirements.max_cost_usd
                requirements = requirements.model_copy(
                    update={
                        "max_cost_usd": cost_ceiling,
                        "model_allow": set(execution_scope.model_allowlist),
                    }
                )
            # The context engine enumerates every message above as a manifest source,
            # applies the token budget to the real prompt, and returns what to send.
            # The budget comes from the window of the route this exact request will
            # take, so the manifest describes the prompt the model will really read.
            assembly = await self.context.assemble(
                run_id=run.id,
                agent_instance_id=target.instance.id,
                model_profile=effective_profile,
                instructions=target_instructions,
                user_message=content,
                prompt_messages=prompt_messages,
                budget=resolve_context_budget(
                    self.models,
                    profile=effective_profile,
                    requirements=requirements,
                    selection=model_policy.selection,
                    definition=target.definition,
                    reasoning_effort=reasoning_effort,
                    reserved_tool_tokens=estimate_tool_payload_tokens(
                        [tool_schema(manifest) for manifest in mode_manifests]
                    ),
                ),
                memory_query=content[:100],
                correlation_id=correlation_id,
                causation_id=turn_event.event_id,
            )
            messages = assembly.messages
            model_request = ModelRequest(
                request_id=new_id("modelreq"),
                workspace_id=run.workspace_id,
                run_id=run.id,
                agent_instance_id=target.instance.id,
                profile=effective_profile,
                messages=messages,
                response_schema=(
                    execution_scope.response_schema if execution_scope is not None else None
                ),
                requirements=requirements,
                metadata=model_request_metadata(
                    model_policy,
                    turn_id=turn_id,
                    authority_kind=(
                        execution_scope.authority_kind if execution_scope is not None else None
                    ),
                    authority_id=(
                        execution_scope.authority_id if execution_scope is not None else None
                    ),
                ),
                reasoning_effort=reasoning_effort,
            )
            try:
                tool_degradations: list[dict[str, Any]] = []
                if mode == "discuss":
                    response = await model_client.invoke(model_request)
                    tool_outcomes: list[dict[str, Any]] = []
                else:
                    loop = await invoke_with_tools(
                        request=model_request,
                        models=model_client,
                        tools=ToolClient(self.tools, turn_grants),
                        manifests=all_manifests,
                        granted_names=mode_tool_names,
                        correlation_id=correlation_id,
                        causation_id=turn_event.event_id,
                        read_only=mode in {"plan", "review"},
                        max_calls=(
                            execution_scope.max_tool_calls if execution_scope is not None else 12
                        ),
                        max_total_cost_usd=(
                            execution_scope.max_cost_usd if execution_scope is not None else None
                        ),
                        # The window this conversation must stay inside. Without it the
                        # loop grows the prompt every round with nothing re-checking it,
                        # until every route refuses the turn for size.
                        max_prompt_tokens=(
                            assembly.manifest.max_input_tokens
                            - assembly.manifest.reserved_output_tokens
                        ),
                        # The injected planner path is the explicit durable-graph
                        # fixture: cancellation is observed by its branch nodes so
                        # queued tasks receive their canonical cancelled lifecycle.
                        # Ordinary conversation turns have no branch boundary, so the
                        # model/tool loop must observe cancellation directly.
                        cancelled=(lambda: token.cancelled)
                        if self.planner is default_team_plan
                        else None,
                        outcome_processor=(
                            (
                                lambda brokered: self.delegations.process_batch(
                                    brokered,
                                    run=run,
                                    parent=CompiledAgent(
                                        root.definition,
                                        root.instance,
                                        attenuate_grants(root.grants, turn_grants),
                                    ),
                                    correlation_id=correlation_id,
                                    turn_id=turn_id,
                                    causation_id=turn_event.event_id,
                                    reasoning_effort=reasoning_effort,
                                    cancelled=lambda: token.cancelled,
                                )
                            )
                            if mode == "execute" and target.instance.id == root.instance.id
                            else None
                        ),
                    )
                    response = loop.response
                    tool_outcomes = loop.outcomes
                    tool_degradations = loop.degradations
            except RunCancelled:
                logger.info("runtime turn for %s stopped: run cancelled", run_id)
                await self._abort_cancelled_turn(run, emitter)
                return
            except ToolApprovalRequired as exc:
                if token.cancelled or await self._lifecycle_closed(run_id):
                    logger.info("runtime turn for %s stopped: run cancelled", run_id)
                    await self._abort_cancelled_turn(run, emitter)
                    return
                reason = str(
                    exc.outcome.get("decision", {}).get("reason", "operator approval required")
                )
                await emitter.emit(
                    "agent.message_sent",
                    aggregate=AggregateRef(type="agent_message", id=new_id("msg")),
                    actor=Actor(type="agent", id=target.instance.id),
                    agent_instance_id=target.instance.id,
                    payload={
                        "message_type": "inform",
                        "content": (
                            f"I paused before using `{exc.call.name}` because operator approval "
                            f"is required: {reason}. No unapproved action was executed."
                        ),
                        "tool_call_id": exc.call.id,
                    },
                    causation_id=turn_event.event_id,
                )
                await emitter.emit(
                    "turn.completed",
                    aggregate=AggregateRef(type="turn", id=turn_id),
                    actor=Actor(type="agent", id=target.instance.id),
                    agent_instance_id=target.instance.id,
                    payload={"status": "approval_required", "runtime": self.name},
                )
                await self._dispatch_agent_turn_hook(
                    LifecyclePoint.AGENT_AFTER_TURN,
                    run,
                    target,
                    correlation_id,
                    turn_id,
                    mode,
                    status="approval_required",
                )
                return
            if await self._lifecycle_closed(run_id):
                # The model call may have been in flight for seconds while the operator
                # cancelled. Its answer is discarded rather than appended: a terminal
                # run must not gain an agent reply or a completed turn afterwards.
                logger.info("runtime turn for %s discarded after cancellation", run_id)
                return
            if token.cancelled and self.planner is default_team_plan:
                # Conversational turns have no branch boundary that could record the
                # cancellation, so the runtime records it here. Under an injected
                # planner the graph's own cancellation path owns the transition.
                logger.info("runtime turn for %s discarded after cancellation", run_id)
                await self._abort_cancelled_turn(run, emitter)
                return
            await emitter.emit(
                "agent.message_sent",
                aggregate=AggregateRef(type="agent_message", id=new_id("msg")),
                actor=Actor(type="agent", id=target.instance.id),
                agent_instance_id=target.instance.id,
                payload={
                    "message_type": "inform",
                    "content": response.content,
                    "model_request_id": response.request_id,
                    "tool_outcomes": tool_outcomes,
                },
                causation_id=turn_event.event_id,
            )
            await capture_response_artifacts(
                content=response.content,
                workspace_id=run.workspace_id,
                run_id=run.id,
                turn_id=turn_id,
                agent_instance_id=target.instance.id,
                correlation_id=correlation_id,
                artifacts=self.artifacts,
                journal=self.journal,
            )
            if (
                execution_scope is not None
                or mode != "execute"
                or target.instance.id != root.instance.id
                or self.planner is default_team_plan
            ):
                status = {
                    "discuss": "discussed",
                    "plan": "planned",
                    "review": "reviewed",
                    "execute": "executed",
                }[mode]
                await emitter.emit(
                    "turn.completed",
                    aggregate=AggregateRef(type="turn", id=turn_id),
                    actor=Actor(type="agent", id=target.instance.id),
                    agent_instance_id=target.instance.id,
                    payload={
                        "status": status,
                        "runtime": self.name,
                        # A turn whose operator instruction had to be cut, or whose tool
                        # history had to be evicted, answered less than it was given. It
                        # completes, but it does not complete cleanly, and the record
                        # says which.
                        **_turn_degradation(assembly, tool_degradations),
                    },
                )
                await self._dispatch_agent_turn_hook(
                    LifecyclePoint.AGENT_AFTER_TURN,
                    run,
                    target,
                    correlation_id,
                    turn_id,
                    mode,
                    status=status,
                )
                return
            if self.store.list_tasks(run.id):
                await emitter.emit(
                    "plan.updated",
                    aggregate=AggregateRef(type="plan", id=f"plan_{run.id}"),
                    actor=Actor(type="agent", id=root.instance.id),
                    agent_instance_id=root.instance.id,
                    payload={
                        "reason": "Operator supplied additional direction",
                        "message": content,
                    },
                )
                await emitter.emit(
                    "turn.completed",
                    aggregate=AggregateRef(type="turn", id=turn_id),
                    actor=Actor(type="agent", id=root.instance.id),
                    payload={"status": "updated"},
                )
                await self._dispatch_agent_turn_hook(
                    LifecyclePoint.AGENT_AFTER_TURN,
                    run,
                    target,
                    correlation_id,
                    turn_id,
                    mode,
                    status="updated",
                )
                return
            plan = self.planner(run, content)
            self._reasoning_cache[run.id] = reasoning_effort
            await self._materialize_team(run, root, plan, content, correlation_id, turn_id)
            graph_state = await self._invoke_graph(
                run.id,
                correlation_id,
                turn_id,
                goal=content,
                token=token,
                reasoning_effort=reasoning_effort,
            )
            await self._dispatch_agent_turn_hook(
                LifecyclePoint.AGENT_AFTER_TURN,
                run,
                target,
                correlation_id,
                turn_id,
                mode,
                status=str(graph_state.get("status", "completed")),
            )

    async def _run_literal_fanout(
        self,
        run: RunView,
        root: CompiledAgent,
        outputs: list[str],
        correlation_id: str,
        turn_id: str,
        causation_id: str,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> str:
        """Materialize and execute an explicit bounded fan-out as real child agents."""
        emitter = self._emitter(run, correlation_id, turn_id)
        token = self._token(run.id)
        # The whole batch is checked against the delegation ceiling before a single
        # task row, agent instance, or Git worktree exists. Discovering the ceiling
        # part-way through leaves orphaned running instances, allocated worktrees, and
        # stranded tasks that nothing will ever resolve.
        escalations = self.spawner.preflight_escalations(
            root, run.id, additional_children=len(outputs)
        )
        if escalations:
            await self._refuse_fanout(
                run, root, outputs, emitter, turn_id, causation_id, escalations
            )
            return "fanout_refused"
        tasks: list[Any] = []
        children: list[CompiledAgent] = []
        try:
            await self._require_live_run(run.id, token)
            tasks = [
                self.store.create_task(
                    run.id, f"Literal response {index}", f"Respond with exactly {output!r}.", index
                )
                for index, output in enumerate(outputs, start=1)
            ]
            await emitter.emit(
                "plan.created",
                aggregate=AggregateRef(type="plan", id=f"plan_{run.id}_{turn_id}"),
                actor=Actor(type="agent", id=root.instance.id),
                agent_instance_id=root.instance.id,
                payload={
                    "goal": "literal fan-out",
                    "topology": "parallel",
                    "task_count": len(tasks),
                },
            )
            for index, (task, output) in enumerate(zip(tasks, outputs, strict=True), start=1):
                await emitter.emit(
                    "task.created",
                    aggregate=AggregateRef(type="task", id=task.id),
                    actor=Actor(type="agent", id=root.instance.id),
                    task_id=task.id,
                    payload=task.model_dump(mode="json"),
                )
                child = await self.spawner.spawn(
                    run_id=run.id,
                    parent=root,
                    request=ChildAgentRequest(
                        name=f"literal-agent-{index}-{turn_id[-6:].lower()}",
                        title=f"Literal Agent {index}",
                        purpose=f"Return exactly {output!r} and nothing else.",
                        instructions=f"Return exactly {output!r} and nothing else.",
                        model_profile="logical/general",
                    ),
                    workspace_grants=self.workspace_grants,
                    operator_grants=self.operator_grants,
                    correlation_id=correlation_id,
                    task_id=task.id,
                )
                children.append(child)
                self.store.update_task_state(task.id, TaskState.ASSIGNED, child.instance.id)
                await emitter.emit(
                    "task.assigned",
                    aggregate=AggregateRef(type="task", id=task.id),
                    actor=Actor(type="agent", id=root.instance.id),
                    agent_instance_id=child.instance.id,
                    task_id=task.id,
                    payload={"assignee": child.instance.id, "title": task.title},
                )
            team = self.store.create_team_instance(
                run_id=run.id,
                topology="parallel",
                root_agent_instance_id=root.instance.id,
                member_ids=[root.instance.id, *[child.instance.id for child in children]],
                definition={"source": "literal_operator_fanout", "outputs": outputs},
            )
            await emitter.emit(
                "team.instance_created",
                aggregate=AggregateRef(type="team_instance", id=team.id),
                actor=Actor(type="agent", id=root.instance.id),
                payload=team.model_dump(mode="json"),
            )
        except RunCancelled:
            await self._compensate_fanout(run, emitter, tasks, children)
            raise
        except Exception:
            # Nothing here is retried in place: a half-materialized team is released so
            # the run does not keep instances "running" and worktrees allocated forever.
            await self._compensate_fanout(run, emitter, tasks, children)
            raise

        # Fan-out width is a declared delegation ceiling, not a property of whichever
        # provider happens to serialize calls today.
        parallel_limit = max(
            1,
            min(
                int(root.definition.get("delegation", {}).get("max_parallel_children", 1)),
                len(children),
            ),
        )
        semaphore = asyncio.Semaphore(parallel_limit)

        async def invoke_child(task: Any, child: CompiledAgent, output: str) -> None:
            async with semaphore:
                await self._require_live_run(run.id, token)
                child_policy = resolve_model_policy(
                    child.definition,
                    run_profile=run.model_profile,
                    run_selection=run.model_selection,
                )
                response = await ModelClient(self.models, correlation_id, self.hook_adapter).invoke(
                    ModelRequest(
                        request_id=new_id("modelreq"),
                        workspace_id=run.workspace_id,
                        run_id=run.id,
                        agent_instance_id=child.instance.id,
                        profile=child_policy.profile,
                        messages=[
                            ChatMessage(
                                role="system",
                                content=f"Return exactly {output!r} and nothing else.",
                            ),
                            ChatMessage(
                                role="user",
                                content=f"Respond now with exactly {output!r}.",
                            ),
                        ],
                        requirements=requirements_from_model_policy(
                            child.definition,
                            default_min_context_tokens=8_000,
                        ),
                        metadata=model_request_metadata(
                            child_policy,
                            turn_id=turn_id,
                            task_id=task.id,
                            literal_fanout=True,
                        ),
                        reasoning_effort=reasoning_effort,
                    )
                )
                # The model call is the long pole; cancellation observed while it ran
                # must not produce a completed task on a terminal run.
                await self._require_live_run(run.id, token)
                await emitter.emit(
                    "agent.message_sent",
                    aggregate=AggregateRef(type="agent_message", id=new_id("msg")),
                    actor=Actor(type="agent", id=child.instance.id),
                    agent_instance_id=child.instance.id,
                    task_id=task.id,
                    payload={"message_type": "inform", "content": response.content},
                    causation_id=causation_id,
                )
                self.store.update_task_state(task.id, TaskState.COMPLETED, child.instance.id)
                await emitter.emit(
                    "task.completed",
                    aggregate=AggregateRef(type="task", id=task.id),
                    actor=Actor(type="agent", id=child.instance.id),
                    agent_instance_id=child.instance.id,
                    task_id=task.id,
                    payload={"result": response.content},
                )
                self.store.update_agent_state(child.instance.id, AgentState.COMPLETED)
                await emitter.emit(
                    "agent.instance_completed",
                    aggregate=AggregateRef(type="agent_instance", id=child.instance.id),
                    actor=Actor(type="system", id="runtime"),
                    agent_instance_id=child.instance.id,
                    payload={"status": "completed"},
                )

        branches = [
            asyncio.ensure_future(invoke_child(task, child, output))
            for task, child, output in zip(tasks, children, outputs, strict=True)
        ]
        outcomes = await asyncio.gather(*branches, return_exceptions=True)
        cancelled = [item for item in outcomes if isinstance(item, RunCancelled)]
        failures = [
            item
            for item in outcomes
            if isinstance(item, BaseException) and not isinstance(item, RunCancelled)
        ]
        if cancelled or failures:
            await self._compensate_fanout(run, emitter, tasks, children)
            if failures:
                raise failures[0]
            raise cancelled[0]
        self.store.update_team_state(team.id, TeamState.COMPLETED)
        await emitter.emit(
            "team.completed",
            aggregate=AggregateRef(type="team_instance", id=team.id),
            actor=Actor(type="system", id="runtime"),
            agent_instance_id=root.instance.id,
            payload={"topology": team.topology, "member_count": len(team.member_ids)},
        )
        self.store.update_agent_state(root.instance.id, AgentState.COMPLETED)
        await emitter.emit(
            "agent.instance_completed",
            aggregate=AggregateRef(type="agent_instance", id=root.instance.id),
            actor=Actor(type="system", id="runtime"),
            agent_instance_id=root.instance.id,
            payload={"status": "completed", "role": "root"},
        )
        await emitter.emit(
            "turn.completed",
            aggregate=AggregateRef(type="turn", id=turn_id),
            actor=Actor(type="agent", id=root.instance.id),
            agent_instance_id=root.instance.id,
            payload={"status": "fanout_completed", "child_count": len(children)},
        )
        return "fanout_completed"

    async def _refuse_fanout(
        self,
        run: RunView,
        root: CompiledAgent,
        outputs: list[str],
        emitter: EventEmitter,
        turn_id: str,
        causation_id: str,
        escalations: list[Escalation],
    ) -> None:
        """Report a delegation-ceiling refusal without materializing anything."""
        error = CapabilityEscalation(f"literal fan-out of {len(outputs)}", escalations)
        await emitter.emit(
            "agent.rejected",
            aggregate=AggregateRef(type="agent_definition", id=new_id("agentdef")),
            actor=Actor(type="system", id="agent_factory"),
            agent_instance_id=root.instance.id,
            payload={
                "name": "literal-fanout-batch",
                "reason": error.detail,
                "requested_children": len(outputs),
                "escalations": [item.as_dict() for item in escalations],
                "parent_agent_instance_id": root.instance.id,
                "materialized": False,
            },
            causation_id=causation_id,
        )
        await emitter.emit(
            "agent.message_sent",
            aggregate=AggregateRef(type="agent_message", id=new_id("msg")),
            actor=Actor(type="agent", id=root.instance.id),
            agent_instance_id=root.instance.id,
            payload={
                "message_type": "inform",
                "content": (
                    f"I refused this fan-out before creating anything: it asks for "
                    f"{len(outputs)} children and exceeds my delegation ceiling. "
                    f"{error.detail} No tasks, agents, or worktrees were allocated."
                ),
            },
            causation_id=causation_id,
        )
        await emitter.emit(
            "turn.completed",
            aggregate=AggregateRef(type="turn", id=turn_id),
            actor=Actor(type="agent", id=root.instance.id),
            agent_instance_id=root.instance.id,
            payload={
                "status": "fanout_refused",
                "requested_children": len(outputs),
                "reason_code": "capability_escalation",
            },
        )

    async def _compensate_fanout(
        self,
        run: RunView,
        emitter: EventEmitter,
        tasks: list[Any],
        children: list[CompiledAgent],
    ) -> None:
        """Release everything a partially materialized fan-out allocated."""
        if await self._lifecycle_closed(run.id):
            # The control plane already unwound the run; a second pass would append
            # lifecycle events to a terminal run.
            return
        # Each participant is read, then written after an await. ``expected=`` folds the
        # two into the store's locked read-decide-write, so a participant that reached a
        # decided outcome during the compensation keeps it instead of being overwritten
        # with "unwound", and gets no second terminal event.
        for child in children:
            instance = await offload(self.store.get_agent_instance, child.instance.id)
            if (
                await offload(
                    self.store.try_update_agent_state,
                    child.instance.id,
                    AgentState.CANCELLED,
                    expected=NON_TERMINAL_AGENT_STATES,
                )
                is None
            ):
                continue
            await emitter.emit(
                "agent.instance_cancelled",
                aggregate=AggregateRef(type="agent_instance", id=child.instance.id),
                actor=Actor(type="system", id="runtime"),
                agent_instance_id=child.instance.id,
                payload={"reason": "fan-out unwound before completion"},
            )
            self._release_worktree(instance)
        for task in tasks:
            current = await offload(self.store.get_task, task.id)
            if (
                await offload(
                    self.store.try_update_task_state,
                    task.id,
                    TaskState.CANCELLED,
                    current.assignee_agent_instance_id,
                    expected=NON_TERMINAL_TASK_STATES,
                )
                is None
            ):
                continue
            await emitter.emit(
                "task.cancelled",
                aggregate=AggregateRef(type="task", id=task.id),
                actor=Actor(type="system", id="runtime"),
                task_id=task.id,
                agent_instance_id=current.assignee_agent_instance_id,
                payload={"reason": "fan-out unwound before completion"},
            )

    def _release_worktree(self, instance: AgentInstanceView) -> None:
        """Best-effort return of a compensated child's linked worktree.

        Git refuses to release a worktree whose identity or cleanliness changed. That
        refusal is logged rather than raised: an undone compensation must not mask the
        original failure, and the worktree stays visible in the Git registry.
        """
        if instance.worktree_id is None:
            return
        try:
            self.factory.git.release_worktree(
                instance.worktree_id,
                GitWorktreeReleaseRequest(
                    reason="fan-out unwound before completion",
                    expected_version=self.factory.git.records.get_worktree(
                        instance.worktree_id
                    ).version,
                    idempotency_key=f"fanout-compensate:{instance.id}",
                ),
                actor=GitActor(
                    role=GitActorRole.SYSTEM,
                    actor_id="langgraph_runtime",
                    run_id=instance.run_id,
                    agent_instance_id=instance.id,
                ),
            )
        except Exception:
            logger.warning(
                "worktree %s retained after fan-out compensation for %s",
                instance.worktree_id,
                instance.id,
            )

    async def _materialize_team(
        self,
        run: RunView,
        root: CompiledAgent,
        plan: TeamPlan,
        goal: str,
        correlation_id: str,
        turn_id: str,
    ) -> None:
        emitter = self._emitter(run, correlation_id, turn_id)
        tasks = [
            self.store.create_task(run.id, spec.title, spec.description, index + 1)
            for index, spec in enumerate(plan.tasks)
        ]
        await emitter.emit(
            "plan.created",
            aggregate=AggregateRef(type="plan", id=f"plan_{run.id}"),
            actor=Actor(type="agent", id=root.instance.id),
            agent_instance_id=root.instance.id,
            payload={
                "goal": goal,
                "topology": plan.topology,
                "tasks": [task.model_dump(mode="json") for task in tasks],
            },
        )
        for task in tasks:
            await emitter.emit(
                "task.created",
                aggregate=AggregateRef(type="task", id=task.id),
                actor=Actor(type="agent", id=root.instance.id),
                agent_instance_id=root.instance.id,
                task_id=task.id,
                payload=task.model_dump(mode="json"),
            )
        children: list[CompiledAgent] = []
        for spec, task in zip(plan.tasks, tasks, strict=True):
            children.append(
                await self.spawner.spawn(
                    run_id=run.id,
                    parent=root,
                    request=spec.child,
                    workspace_grants=self.workspace_grants,
                    operator_grants=self.operator_grants,
                    correlation_id=correlation_id,
                    task_id=task.id,
                )
            )
        team = self.store.create_team_instance(
            run_id=run.id,
            topology=plan.topology,
            root_agent_instance_id=root.instance.id,
            member_ids=[root.instance.id, *[child.instance.id for child in children]],
            definition={
                "source": "langgraph_dynamic",
                "goal": goal,
                "approval_kind": plan.approval_kind,
            },
        )
        await emitter.emit(
            "team.instance_created",
            aggregate=AggregateRef(type="team_instance", id=team.id),
            actor=Actor(type="agent", id=root.instance.id),
            payload=team.model_dump(mode="json"),
        )
        for task, child, spec in zip(tasks, children, plan.tasks, strict=True):
            # Freshly created by ``_materialize_team`` as QUEUED. Naming that keeps a
            # cancel that landed during materialization from being rewritten to assigned.
            self.store.update_task_state(
                task.id, TaskState.ASSIGNED, child.instance.id, expected={TaskState.QUEUED}
            )
            await emitter.emit(
                "task.assigned",
                aggregate=AggregateRef(type="task", id=task.id),
                actor=Actor(type="agent", id=root.instance.id),
                agent_instance_id=child.instance.id,
                task_id=task.id,
                payload={
                    "assignee": child.instance.id,
                    "title": task.title,
                    "attachment_mode": spec.child.attachment_mode,
                    "tool_calls": [call.tool_name for call in spec.tool_calls],
                },
            )
            await self.messaging.send(
                AgentMessageCreate(
                    run_id=run.id,
                    task_id=task.id,
                    sender_agent_instance_id=root.instance.id,
                    recipient_agent_instance_id=child.instance.id,
                    message_type="delegate",
                    content=f"Own task: {task.title}. {task.description}",
                    refs=[{"type": "task", "id": task.id}],
                    correlation_id=correlation_id,
                )
            )
        self._store_plan_payload(run.id, plan, tasks, children)

    def _store_plan_payload(
        self, run_id: str, plan: TeamPlan, tasks: list[Any], children: list[CompiledAgent]
    ) -> None:
        self._plan_cache[run_id] = [
            {
                "id": task.id,
                "title": task.title,
                "description": task.description,
                "agent_instance_id": child.instance.id,
                "attachment_mode": spec.child.attachment_mode,
                "tool_calls": [call.as_dict() for call in spec.tool_calls],
                "evidence": list(spec.evidence),
            }
            for task, child, spec in zip(tasks, children, plan.tasks, strict=True)
        ]
        self._approval_cache[run_id] = plan

    # -- durable plan reconstruction -----------------------------------------------
    def _plan_from_store(self, run_id: str) -> list[dict[str, Any]]:
        """Rebuild the task list from durable state only.

        A resuming process has no planner output in memory. Task rows carry the
        assignment; the child's registered definition carries the attachment mode. The
        tool-call program is part of the checkpointed graph state, so this list is only a
        fallback for a thread that has no checkpoint yet.
        """
        plan: list[dict[str, Any]] = []
        for task in self.store.list_tasks(run_id):
            assignee = task.assignee_agent_instance_id
            attachment_mode = "tool_subagent"
            if assignee is not None:
                definition = self.store.get_agent_definition(
                    self.store.get_agent_instance(assignee).definition_id
                )
                modes = definition.get("delegation", {}).get("attachment_modes", [])
                if modes:
                    attachment_mode = str(modes[0])
            plan.append(
                {
                    "id": task.id,
                    "title": task.title,
                    "description": task.description,
                    "agent_instance_id": assignee,
                    "attachment_mode": attachment_mode,
                    "tool_calls": [],
                    "evidence": [],
                }
            )
        return plan

    def _approval_spec(self, run_id: str) -> dict[str, str]:
        cached: TeamPlan | None = self._approval_cache.get(run_id)
        if cached is not None:
            return {
                "kind": "runtime_review",
                "title": "Continue the run after operator review",
                "summary": (
                    "Authorize one exact Graph runtime continuation after reviewing "
                    "the recorded results."
                ),
                "final_message": cached.final_message,
            }
        fallback = default_team_plan(self.store.get_run(run_id), "")
        return {
            "kind": "runtime_review",
            "title": "Continue the run after operator review",
            "summary": (
                "Authorize one exact Graph runtime continuation after reviewing "
                "the recorded results."
            ),
            "final_message": fallback.final_message,
        }

    # -- graph construction ---------------------------------------------------------
    async def _compile_graph(
        self,
        run_id: str,
        correlation_id: str,
        turn_id: str | None,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> Any:
        run = await offload(self.store.get_run, run_id)
        emitter = self._emitter(run, correlation_id, turn_id)
        approval = self._approval_spec(run_id)
        compiled_team: dict[str, Any] = {
            "tasks": getattr(self, "_plan_cache", {}).get(run_id) or self._plan_from_store(run_id),
            "approval_required": True,
            "approval_summary": approval["summary"],
        }
        graph = self.adapter.build_root_graph(
            compiled_team,
            self._agent_runner(run_id, correlation_id, turn_id, reasoning_effort),
            checkpointer=await self.checkpoints.saver(),
            node_observer=self._node_observer(emitter),
            review_hook=self._review_hook(run_id, correlation_id, turn_id),
            finish_hook=self._finish_hook(run_id, correlation_id, turn_id),
        )
        await emitter.emit(
            "graph.compiled",
            aggregate=AggregateRef(type="graph", id=thread_id_for(run_id)),
            actor=Actor(type="system", id="runtime"),
            payload={
                "thread_id": thread_id_for(run_id),
                "nodes": ["plan", "execute_agent", "execute_subgraph", "review", "finish"],
                "task_count": len(compiled_team["tasks"]),
                "checkpointer": "sqlite",
            },
        )
        return graph

    def _node_observer(self, emitter: EventEmitter) -> Any:
        kinds = {
            "started": "graph.node_started",
            "completed": "graph.node_completed",
            "failed": "graph.node_failed",
        }

        async def observe(node: str, phase: str, payload: dict[str, Any]) -> None:
            task = payload.get("task") or {}
            await emitter.emit(
                kinds[phase],
                aggregate=AggregateRef(type="graph_node", id=f"{emitter.run_id}:{node}"),
                actor=Actor(type="system", id="runtime"),
                task_id=task.get("id"),
                agent_instance_id=task.get("agent_instance_id"),
                payload={"node": node, **{k: v for k, v in payload.items() if k != "task"}},
            )

        return observe

    # -- node bodies ----------------------------------------------------------------
    def _agent_runner(
        self,
        run_id: str,
        correlation_id: str,
        turn_id: str | None,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> Any:
        async def run_task(task: dict[str, Any]) -> dict[str, Any]:
            run = await offload(self.store.get_run, run_id)
            token = self._token(run_id)
            task_id = str(task["id"])
            agent_instance_id = task.get("agent_instance_id")
            if agent_instance_id is None:
                raise BranchExecutionError(task_id, "task has no assigned agent instance")
            compiled = self._compiled(str(agent_instance_id))
            emitter = self._emitter(run, correlation_id, turn_id)
            context = PuntyRuntimeContext(
                workspace_id=run.workspace_id,
                run_id=run.id,
                correlation_id=correlation_id,
                agent_instance_id=compiled.instance.id,
                grants=compiled.grants,
                emit=emitter,
                models=ModelClient(self.models, correlation_id, self.hook_adapter),
                tools=ToolClient(self.tools, compiled.grants),
                mailbox=MailboxClient(self.messaging),
                cancellation=token.child(),
                manifest=PuntyRuntimeContext.freeze(compiled.definition),
                turn_id=turn_id,
                task_id=task_id,
                thread_id=thread_id_for(run.id, compiled.instance.id),
                reasoning_effort=reasoning_effort,
            )
            return await self._run_branch(context, task)

        return run_task

    async def _cancel_task(self, ctx: PuntyRuntimeContext, task_id: str) -> None:
        # Compare-and-set rather than read-then-write. The read used to be offloaded and
        # the writes were not, so "is it already cancelled?" and "cancel it" were two
        # decisions separated by a yield: the control plane's own unwind could land
        # between them and both would emit ``task.cancelled`` for the same aggregate.
        # ``expected=`` collapses the pair into the store's locked read-decide-write, and
        # a lost race is a no-op because whoever won already recorded the outcome.
        cancelled_task = await offload(
            self.store.try_update_task_state,
            task_id,
            TaskState.CANCELLED,
            ctx.agent_instance_id,
            expected=NON_TERMINAL_TASK_STATES,
        )
        if cancelled_task is not None:
            await ctx.emit.emit(
                "task.cancelled",
                aggregate=AggregateRef(type="task", id=task_id),
                actor=Actor(type="system", id="runtime"),
                task_id=task_id,
                agent_instance_id=ctx.agent_instance_id,
                payload={"reason": ctx.cancellation.reason},
            )
        cancelled_agent = await offload(
            self.store.try_update_agent_state,
            ctx.agent_instance_id,
            AgentState.CANCELLED,
            expected=NON_TERMINAL_AGENT_STATES,
        )
        if cancelled_agent is not None:
            await ctx.emit.emit(
                "agent.instance_cancelled",
                aggregate=AggregateRef(type="agent_instance", id=ctx.agent_instance_id),
                actor=Actor(type="system", id="runtime"),
                agent_instance_id=ctx.agent_instance_id,
                payload={"reason": ctx.cancellation.reason, "task_id": task_id},
            )

    def _recorded_branch_completion(
        self, ctx: PuntyRuntimeContext, task_id: str
    ) -> dict[str, Any] | None:
        """This branch's own recorded outcome, replayed from the canonical event.

        Synchronous on purpose: it is called from inside the claim transaction so the
        "already done?" question and the claim that depends on it are one atomic
        decision. Do not call it on the event loop.

        **Why the event and not the task row.** The row is not proof that *this branch*
        did the work. ``TASK_TRANSITIONS`` deliberately lets an operator close a task
        out through ``PATCH /tasks/{id}`` while the run is merely ``interrupted``, and a
        row read cannot tell that edit from a completion ``_run_branch`` wrote — so
        keying on the row let an operator's task-board bookkeeping authorize the runtime
        to skip a declared tool program and report fabricated success. The
        ``task.completed`` event carries its author: ``_run_branch`` signs it
        ``agent:<instance>``, the finish sweep signs it ``system:runtime``, and the
        control plane signs it ``operator:user_local``. Only the branch's own signature
        certifies the branch's own work.

        **Why it is now sound.** :meth:`_commit_branch_completion` writes the task row,
        the agent row and this event in one transaction, so the event exists exactly
        when the completion committed — not, as before, three durable side effects
        before the branch had finished.

        The returned result is the *recorded* one. Fabricating a placeholder summary and
        an empty ``tool_calls`` list erased the branch's real tool-call record from the
        joined results the operator reviews and whose SHA-256 is bound into the
        continuation approval: two branches that each performed a successful
        ``workspace.write`` were shown to the approver as having performed none.
        """

        recorded = self.store.latest_event_of_kind(
            ctx.run_id, "task.completed", aggregate_id=task_id
        )
        if recorded is None:
            return None
        if not self._authored_by_branch(recorded, ctx):
            # Some other authority completed this task more recently. Its decision may
            # still sit on top of a genuine branch completion (an operator re-closing an
            # already-closed task), so look for the branch's own signature before
            # concluding there is none. Only reached in that rare case; the indexed
            # probe above answers the hot path.
            recorded = next(
                (
                    event
                    for event in reversed(
                        self.store.list_events(ctx.run_id, limit=10_000, kinds={"task.completed"})
                    )
                    if event.aggregate.id == task_id and self._authored_by_branch(event, ctx)
                ),
                None,
            )
            if recorded is None:
                return None
        payload = recorded.payload
        return {
            "summary": str(payload.get("summary", "")),
            "tool_calls": list(payload.get("tool_calls", [])),
            "evidence": list(payload.get("evidence", [])),
            "replayed": True,
        }

    @staticmethod
    def _authored_by_branch(event: EventEnvelope, ctx: PuntyRuntimeContext) -> bool:
        return event.actor.type == "agent" and event.actor.id == ctx.agent_instance_id

    async def _enter_branch(self, ctx: PuntyRuntimeContext, task_id: str) -> dict[str, Any] | None:
        """Claim this task for the branch, or return the outcome it already recorded.

        A branch applies durable side effects and only afterwards does LangGraph persist
        its graph write. When a sibling fails, Pregel cancels the others, so a branch can
        have committed its completion and still lose its graph write. Resume re-dispatches
        it, and because it already drove its own agent terminal the tool broker refuses
        the replay with ``tool execution agent is terminal`` — the whole resume fails, and
        the sibling branches are left ``running`` with no terminal event and no approval.

        Both halves of the decision live in one transaction, which buys two things the
        split version could not. A completion committed between the read and the claim
        can no longer be missed -- split, the pair was correct only because both calls
        were un-offloaded and blocking, so offloading either would have let a re-dispatch
        observe "not completed" and then execute over a completion that had since landed.
        And a task whose outcome another authority has decided cannot be claimed at all,
        so the branch refuses here rather than running on into the tool broker's
        ``agent is terminal``.

        It is *not* a mutual exclusion between two simultaneous dispatches of the same
        branch: ``running`` is claimable (it has to be -- see
        ``_CLAIMABLE_BRANCH_TASK_STATES``), so a same-state re-claim succeeds. Pregel
        issues one ``Send`` per task per superstep, so that case does not arise; if it
        ever could, the exclusion would have to come from the graph, not from here.
        """

        def _claim() -> dict[str, Any] | None:
            with self.store.unit_of_work():
                recorded = self._recorded_branch_completion(ctx, task_id)
                if recorded is not None:
                    return recorded
                if (
                    self.store.try_update_task_state(
                        task_id,
                        TaskState.RUNNING,
                        ctx.agent_instance_id,
                        expected=_CLAIMABLE_BRANCH_TASK_STATES,
                    )
                    is None
                ):
                    raise _BranchClaimRefused(task_id, self.store.get_task(task_id).state)
                return None

        try:
            return await offload_in_transaction(self.store, _claim)
        except _BranchClaimRefused as refusal:
            if refusal.state is TaskState.CANCELLED:
                # The run is being torn down; unwind rather than reporting a failure the
                # operator did not cause.
                raise RunCancelled(ctx.run_id) from None
            # COMPLETED with no branch-authored event: another authority decided this
            # task's outcome. Refusing loudly is the honest answer — the alternative is
            # to report success for a tool program that never ran.
            raise BranchExecutionError(
                task_id,
                f"the task is {refusal.state.value} and carries no completion recorded by "
                f"this branch, so its work cannot be replayed or repeated",
            ) from None

    async def _commit_branch_completion(
        self,
        ctx: PuntyRuntimeContext,
        task_id: str,
        *,
        summary: str,
        tool_calls: list[dict[str, Any]],
        evidence: list[Any],
    ) -> bool:
        """Commit the branch's completion atomically. False when it lost the race.

        The task row, the agent row and the ``task.completed`` event were three separate
        untransacted writes. A cancellation landing on the ``emit`` await left a COMPLETED
        row whose event and reply message were never written — and, because the re-entry
        guard treated that row as proof of completion, guaranteed they never would be. The
        run then reported ``completed`` while the event-sourced task board showed two of
        three tasks still ``started``, with a verifying hash chain.

        One transaction is what makes COMPLETED mean completed, which is in turn what lets
        :meth:`_recorded_branch_completion` trust the event it replays.
        """

        payload = {"evidence": evidence, "tool_calls": tool_calls, "summary": summary}

        def _unit() -> EventEnvelope:
            with self.store.unit_of_work():
                if (
                    self.store.try_update_task_state(
                        task_id,
                        TaskState.COMPLETED,
                        ctx.agent_instance_id,
                        expected=NON_TERMINAL_TASK_STATES,
                    )
                    is None
                ):
                    raise _CompletionSuperseded(task_id)
                if (
                    self.store.try_update_agent_state(
                        ctx.agent_instance_id,
                        AgentState.COMPLETED,
                        expected=NON_TERMINAL_AGENT_STATES,
                    )
                    is None
                ):
                    raise _CompletionSuperseded(task_id)
                return self.journal.append_sync(
                    EventAppend(
                        event_kind="task.completed",
                        workspace_id=ctx.workspace_id,
                        run_id=ctx.run_id,
                        turn_id=ctx.turn_id,
                        task_id=task_id,
                        agent_instance_id=ctx.agent_instance_id,
                        aggregate=AggregateRef(type="task", id=task_id),
                        # The branch's signature. ``_recorded_branch_completion`` keys on
                        # it, so it is load-bearing, not decoration.
                        actor=Actor(type="agent", id=ctx.agent_instance_id),
                        payload=payload,
                        correlation_id=ctx.correlation_id,
                        causation_id=ctx.emit.causation_id,
                    )
                )

        try:
            event = await offload_in_transaction(self.store, _unit)
        except _CompletionSuperseded:
            return False
        # Published outside the transaction, as ``_review_hook`` does: subscribers must
        # not see an event that a rollback would have taken back.
        await self.journal.hub.publish(event)
        return True

    async def _run_branch(self, ctx: PuntyRuntimeContext, task: dict[str, Any]) -> dict[str, Any]:
        run = await offload(self.store.get_run, ctx.run_id)
        task_id = str(task["id"])
        if ctx.cancellation.cancelled:
            # Cancellation observed before any work started: record it without a spurious
            # task.started, then unwind the branch.
            await self._cancel_task(ctx, task_id)
            ctx.cancellation.raise_if_cancelled()
        replayed = await self._enter_branch(ctx, task_id)
        if replayed is not None:
            return replayed
        await ctx.emit.emit(
            "task.started",
            aggregate=AggregateRef(type="task", id=task_id),
            actor=Actor(type="agent", id=ctx.agent_instance_id),
            task_id=task_id,
            agent_instance_id=ctx.agent_instance_id,
            payload={"title": task.get("title"), "attachment_mode": task.get("attachment_mode")},
        )
        try:
            ctx.cancellation.raise_if_cancelled()
            branch_policy = resolve_model_policy(
                ctx.manifest,
                run_profile=run.model_profile,
                run_selection=run.model_selection,
            )
            branch_profile = branch_policy.profile
            branch_requirements = requirements_from_model_policy(
                ctx.manifest,
                additional_capabilities={"tools"},
            )
            task_message = f"{task.get('title')}: {task.get('description')}"
            branch_assembly = await self.context.assemble(
                run_id=ctx.run_id,
                agent_instance_id=ctx.agent_instance_id,
                model_profile=branch_profile,
                instructions=ctx.manifest["instructions"]["system"],
                user_message=task_message,
                prompt_messages=[
                    ChatMessage(role="system", content=ctx.manifest["instructions"]["system"]),
                    ChatMessage(role="user", content=task_message),
                ],
                budget=resolve_context_budget(
                    self.models,
                    profile=branch_profile,
                    requirements=branch_requirements,
                    selection=branch_policy.selection,
                    definition=ctx.manifest,
                    reasoning_effort=ctx.reasoning_effort,
                ),
                memory_query=str(task.get("title", ""))[:100],
                correlation_id=ctx.correlation_id,
                causation_id=ctx.emit.causation_id,
            )
            branch_messages = branch_assembly.messages
            response = await ctx.models.invoke(
                ModelRequest(
                    request_id=new_id("modelreq"),
                    workspace_id=ctx.workspace_id,
                    run_id=ctx.run_id,
                    agent_instance_id=ctx.agent_instance_id,
                    profile=branch_profile,
                    messages=branch_messages,
                    requirements=branch_requirements,
                    metadata=model_request_metadata(branch_policy, task_id=task_id),
                    reasoning_effort=ctx.reasoning_effort,
                )
            )
            outcomes: list[dict[str, Any]] = []
            for call in task.get("tool_calls", []):
                ctx.cancellation.raise_if_cancelled()
                outcome = await ctx.tools.invoke(
                    ToolRequest(
                        tool_call_id=new_id("toolcall"),
                        workspace_id=ctx.workspace_id,
                        run_id=ctx.run_id,
                        agent_instance_id=ctx.agent_instance_id,
                        tool_name=str(call["tool_name"]),
                        arguments=dict(call.get("arguments", {})),
                        correlation_id=ctx.correlation_id,
                    )
                )
                result = outcome.get("result")
                if result is None or result.get("status") != "succeeded":
                    reason = (
                        str(result.get("error", {}).get("detail"))
                        if result
                        else str(outcome.get("decision", {}).get("reason", "tool call refused"))
                    )
                    raise BranchExecutionError(task_id, reason)
                outcomes.append({"tool_name": call["tool_name"], "status": result["status"]})
        except RunCancelled:
            await self._cancel_task(ctx, task_id)
            raise
        except BranchExecutionError as exc:
            # ``try_`` because this runs inside an ``except``: the store now refuses
            # ``cancelled -> failed``, and a Conflict raised here would replace the
            # BranchExecutionError being unwound, so the operator would be told about a
            # lost lifecycle race instead of about the tool call that actually failed.
            if (
                await offload(
                    self.store.try_update_task_state,
                    task_id,
                    TaskState.FAILED,
                    ctx.agent_instance_id,
                    expected=NON_TERMINAL_TASK_STATES,
                )
                is not None
            ):
                await ctx.emit.emit(
                    "task.failed",
                    aggregate=AggregateRef(type="task", id=task_id),
                    actor=Actor(type="system", id="runtime"),
                    task_id=task_id,
                    agent_instance_id=ctx.agent_instance_id,
                    payload={"reason": exc.reason, "retryable": True},
                )
            raise
        summary = response.content[:400]
        evidence = list(task.get("evidence", []))
        # The reply precedes the completion commit deliberately. The commit is what
        # ``task.completed`` certifies and what a replay trusts, so every durable
        # artifact it stands for must already exist when it lands. Ordered the other way,
        # a tear-down between the commit and the reply left a completion no replay would
        # ever repair. Ordered this way the same tear-down leaves the task ``running``
        # and its agent ``running``, which is claimable, so the branch simply runs again
        # and the reply is at-least-once rather than never.
        await ctx.mailbox.send(
            AgentMessageCreate(
                run_id=ctx.run_id,
                task_id=task_id,
                sender_agent_instance_id=ctx.agent_instance_id,
                recipient_agent_instance_id=None,
                message_type="reply",
                content=f"Completed {task.get('title')}.",
                refs=[{"type": "task", "id": task_id}],
                correlation_id=ctx.correlation_id,
            )
        )
        if not await self._commit_branch_completion(
            ctx, task_id, summary=summary, tool_calls=outcomes, evidence=evidence
        ):
            # Another writer decided this task's (or this agent's) outcome while the
            # branch was finishing -- in practice the control plane's cancel unwind. Its
            # decision stands; the branch unwinds rather than overwriting it.
            logger.info(
                "branch %s completed after its outcome was decided elsewhere; not overwriting",
                task_id,
            )
            raise RunCancelled(ctx.run_id)
        return {"summary": summary, "tool_calls": outcomes, "evidence": evidence}

    def _review_hook(self, run_id: str, correlation_id: str, turn_id: str | None) -> Any:
        async def review(state: dict[str, Any]) -> dict[str, Any]:
            run = self.store.get_run(run_id)
            emitter = self._emitter(run, correlation_id, turn_id)
            spec = self._approval_spec(run_id)
            continuation_id = graph_approval_continuation_id(run.id)
            approval = self._existing_approval(run_id, continuation_id)
            if approval is None:
                root = self._root_instance(run.id)
                results_sha256 = approval_request_sha256(state.get("results", []))
                intent = ApprovalIntent(
                    producer="graph_runtime",
                    kind="runtime_review",
                    continuation_kind="runtime",
                    continuation_id=continuation_id,
                    actor_type="system",
                    actor_id="policy_engine",
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    agent_instance_id=None if root is None else root.id,
                    action="runtime.continue",
                    resource=ApprovalResource(
                        type="run",
                        id=run.id,
                        name=run.title,
                        operation="runtime.continue",
                        side_effect="runtime_state_transition",
                        authority_class="single_runtime_continuation",
                    ),
                    request_sha256=approval_request_sha256(
                        {
                            "producer": "graph_runtime",
                            "workspace_id": run.workspace_id,
                            "run_id": run.id,
                            "thread_id": thread_id_for(run.id),
                            "action": "runtime.continue",
                            "results_sha256": results_sha256,
                        }
                    ),
                )

                # Offloaded whole: the approval, the run's transition to
                # INTERRUPTED and the approval.requested event must commit
                # together. Split across offloads each would take its own
                # transaction, so a crash could interrupt a run with no approval
                # to resume it — or record an approval for a run still marked
                # running.
                def _interrupt_for_approval() -> tuple[ApprovalView, EventEnvelope]:
                    with self.store.unit_of_work():
                        created = self.store.create_approval(
                            workspace_id=run.workspace_id,
                            run_id=run.id,
                            kind=spec["kind"],
                            title=spec["title"],
                            summary=spec["summary"],
                            details=intent.model_dump(mode="json"),
                            continuation_kind="runtime",
                            continuation_id=continuation_id,
                        )
                        # ``run`` was read at the top of this node. Naming the states it
                        # was believed to be in means a run the control plane terminated
                        # meanwhile takes the whole approval down with it, rather than
                        # leaving an approval attached to a run that already ended.
                        self.store.update_run_state(
                            run.id, RunState.INTERRUPTED, expected=NON_TERMINAL_RUN_STATES
                        )
                        event = self.journal.append_sync(
                            EventAppend(
                                event_kind="approval.requested",
                                workspace_id=run.workspace_id,
                                run_id=run.id,
                                turn_id=turn_id,
                                aggregate=AggregateRef(type="approval", id=created.id),
                                actor=Actor(type="system", id="policy_engine"),
                                payload=approval_requested_event_payload(created, intent),
                                correlation_id=correlation_id,
                            )
                        )
                    return created, event

                created_approval: ApprovalView
                approval_event: EventEnvelope
                created_approval, approval_event = await offload_in_transaction(
                    self.store, _interrupt_for_approval
                )
                approval = created_approval
                await self.journal.hub.publish(approval_event)
                for instance in self.store.list_agent_instances(run.id):
                    if instance.state == AgentState.RUNNING:
                        # Snapshot taken before the loop's awaits; the CAS names it, so an
                        # instance that finished or was cancelled mid-sweep is not dragged
                        # into "waiting" and given a contradicting event.
                        if (
                            await offload(
                                self.store.try_update_agent_state,
                                instance.id,
                                AgentState.WAITING,
                                expected={AgentState.RUNNING},
                            )
                        ) is None:
                            continue
                        await emitter.emit(
                            "agent.instance_waiting",
                            aggregate=AggregateRef(type="agent_instance", id=instance.id),
                            actor=Actor(type="system", id="runtime"),
                            agent_instance_id=instance.id,
                            payload={
                                "reason": "awaiting operator approval",
                                "approval_id": approval.id,
                            },
                        )
                await emitter.emit(
                    "run.interrupted",
                    aggregate=AggregateRef(type="run", id=run.id),
                    actor=Actor(type="system", id="runtime"),
                    payload={"approval_id": approval.id, "reason": "operator approval required"},
                )
                await emitter.emit(
                    "graph.interrupted",
                    aggregate=AggregateRef(type="graph", id=thread_id_for(run_id)),
                    actor=Actor(type="system", id="runtime"),
                    payload={
                        "approval_id": approval.id,
                        "node": "review",
                        "thread_id": thread_id_for(run_id),
                    },
                )
            return {
                "kind": approval.kind,
                "approval_id": approval.id,
                "summary": approval.summary,
                "results": state.get("results", []),
            }

        return review

    def _existing_approval(self, run_id: str, continuation_id: str) -> ApprovalView | None:
        for approval in self.store.list_approvals(run_id=run_id):
            if approval.continuation_id != continuation_id:
                continue
            _require_graph_approval_intent(approval, run_id)
            return approval
        return None

    def _finish_hook(self, run_id: str, correlation_id: str, turn_id: str | None) -> Any:
        async def finish(state: dict[str, Any]) -> dict[str, Any]:
            run = await offload(self.store.get_run, run_id)
            emitter = self._emitter(run, correlation_id, turn_id)
            terminal = str(state.get("terminal_status", "completed"))
            if terminal != "completed":
                return {}
            spec = self._approval_spec(run_id)
            tasks = await offload(self.store.list_tasks, run.id)
            # Both sweeps decide from a list snapshot taken before the loop and write
            # afterwards, with awaits in between. ``expected=`` moves the decision into
            # the write: a participant whose outcome was decided while the sweep was
            # running keeps it, and the sweep skips its event rather than announcing a
            # completion the store refused. Without it these writes now raise Conflict on
            # exactly the race they were written to lose gracefully.
            for task in tasks:
                # A cancelled or failed task has a decided outcome. Sweeping it to
                # "completed" at the end of the run would erase that record.
                if task.state in {TaskState.CANCELLED, TaskState.FAILED}:
                    continue
                if task.state != TaskState.COMPLETED:
                    swept_task = await offload(
                        self.store.try_update_task_state,
                        task.id,
                        TaskState.COMPLETED,
                        task.assignee_agent_instance_id,
                        expected=NON_TERMINAL_TASK_STATES,
                    )
                    if swept_task is None:
                        continue
                    await emitter.emit(
                        "task.completed",
                        aggregate=AggregateRef(type="task", id=task.id),
                        actor=Actor(type="system", id="runtime"),
                        task_id=task.id,
                        agent_instance_id=task.assignee_agent_instance_id,
                        payload={"title": task.title, "status": "verified"},
                    )
            agents = await offload(self.store.list_agent_instances, run.id)
            for agent in agents:
                if agent.state in {AgentState.CANCELLED, AgentState.FAILED}:
                    continue
                if agent.state != AgentState.COMPLETED:
                    swept_agent = await offload(
                        self.store.try_update_agent_state,
                        agent.id,
                        AgentState.COMPLETED,
                        expected=NON_TERMINAL_AGENT_STATES,
                    )
                    if swept_agent is None:
                        continue
                    await emitter.emit(
                        "agent.instance_completed",
                        aggregate=AggregateRef(type="agent_instance", id=agent.id),
                        actor=Actor(type="system", id="runtime"),
                        agent_instance_id=agent.id,
                        payload={"name": agent.name},
                    )
            for team in await offload(self.store.list_team_instances, run.id):
                # The projection must agree with the event: a team whose members are
                # all finished cannot keep reporting "running" in GET /runs/{id}/teams.
                if team.state is not TeamState.COMPLETED:
                    self.store.update_team_state(team.id, TeamState.COMPLETED)
                await emitter.emit(
                    "team.completed",
                    aggregate=AggregateRef(type="team_instance", id=team.id),
                    actor=Actor(type="system", id="runtime"),
                    payload={"topology": team.topology, "member_count": len(team.member_ids)},
                )
            root = self._root_instance(run.id)
            if root is not None:
                await self.messaging.send(
                    AgentMessageCreate(
                        run_id=run.id,
                        sender_agent_instance_id=root.id,
                        recipient_agent_instance_id=None,
                        message_type="final",
                        content=spec["final_message"],
                        refs=[{"type": "run", "id": run.id}],
                        correlation_id=correlation_id,
                    )
                )
            await self._dispatch_run_hook(
                LifecyclePoint.RUN_AFTER_FINISH,
                run,
                correlation_id,
                {
                    "status": "completed",
                    "runtime": self.name,
                    "task_count": len(tasks),
                    "agent_count": len(agents),
                },
                turn_id=turn_id,
            )
            # Any task or instance the plan left behind is resolved before the run is
            # closed, so a completed run never reports a participant as still working.
            await terminate_run(
                self.store,
                self.journal,
                run.id,
                RunState.COMPLETED,
                correlation_id=correlation_id,
                turn_id=turn_id,
                actor=Actor(type="system", id="control_plane"),
                participant_actor=Actor(type="system", id="runtime"),
                reason="the run completed with this work unresolved",
                payload={
                    "task_count": len(tasks),
                    "agent_count": len(agents),
                    "status": "completed",
                    "runtime": self.name,
                },
                causation_id=emitter.causation_id,
                participant_causation_id=emitter.causation_id,
            )
            return {}

        return finish

    # -- graph invocation -------------------------------------------------------------
    async def _invoke_graph(
        self,
        run_id: str,
        correlation_id: str,
        turn_id: str | None,
        *,
        goal: str,
        token: CancellationToken,
        payload: Any = _START,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> dict[str, Any]:
        run = await offload(self.store.get_run, run_id)
        emitter = self._emitter(run, correlation_id, turn_id)
        if reasoning_effort is None:
            reasoning_effort = self._reasoning_cache.get(run_id)
        graph = await self._compile_graph(run_id, correlation_id, turn_id, reasoning_effort)
        config = thread_config(run_id)
        if payload is _START:
            payload = {
                "run_id": run_id,
                "turn_id": turn_id or "",
                "correlation_id": correlation_id,
                "goal": goal,
                "plan": self._plan_cache.get(run_id) or self._plan_from_store(run_id),
                "results": [],
            }
        try:
            # Stream by superstep so that every committed checkpoint gets its own
            # canonical event rather than one event per invocation.
            async for chunk in graph.astream(payload, config, stream_mode="updates"):
                nodes = sorted(key for key in (chunk or {}) if not key.startswith("__"))
                await self._emit_checkpoint(emitter, run_id, "+".join(nodes) or "step")
            state = (await graph.aget_state(config)).values
        except RunCancelled:
            await terminate_run(
                self.store,
                self.journal,
                run_id,
                RunState.CANCELLED,
                correlation_id=correlation_id,
                turn_id=turn_id,
                actor=Actor(type="system", id="runtime"),
                reason=token.reason or "run cancelled",
                payload={"reason": token.reason},
                # The operator's cancel request is the cause; without this link a
                # consumer cannot traverse from the cancellation back to its request.
                causation_id=(
                    await offload(self.journal.latest_event_id, run_id, "run.cancel_requested")
                ),
                participant_causation_id=emitter.causation_id,
            )
            await self._emit_checkpoint(emitter, run_id, "cancelled")
            return {"status": "cancelled"}
        except Exception as exc:
            # The thread stops at the failed superstep. Successful sibling branches are
            # already committed to the checkpoint, so the run is resumable rather than
            # lost; it is reported as interrupted, not failed, for exactly that reason.
            await emitter.emit(
                "graph.node_failed",
                aggregate=AggregateRef(type="graph", id=thread_id_for(run_id)),
                actor=Actor(type="system", id="runtime"),
                payload={
                    "error_type": type(exc).__name__,
                    "error_code": "graph_node_exception",
                    "thread_id": thread_id_for(run_id),
                },
            )
            # Compare-and-set inside an ``except``: this used to write INTERRUPTED
            # unconditionally, which both erased a terminal outcome the control plane had
            # already decided and — now that the store refuses that edge — would raise
            # Conflict here and *replace* the exception being unwound, losing the real
            # cause. Losing the race is the expected outcome, so it is a no-op.
            interrupted = await offload(
                self.store.try_update_run_state,
                run_id,
                RunState.INTERRUPTED,
                expected=NON_TERMINAL_RUN_STATES,
            )
            if interrupted is not None:
                await emitter.emit(
                    "run.interrupted",
                    aggregate=AggregateRef(type="run", id=run_id),
                    actor=Actor(type="system", id="runtime"),
                    payload={
                        "reason_code": "graph_node_exception",
                        "error_type": type(exc).__name__,
                        "resumable": True,
                    },
                )
            await self._dispatch_run_hook(
                LifecyclePoint.RUN_ON_ERROR,
                run,
                correlation_id,
                {
                    "runtime": self.name,
                    "resumable": True,
                    "error": {
                        "type": type(exc).__name__,
                        "code": "graph_node_exception",
                    },
                },
                turn_id=turn_id,
            )
            await self._emit_checkpoint(emitter, run_id, "after_branch_failure")
            raise
        if turn_id is not None and state.get("status") in {"completed", "interrupted"}:
            await emitter.emit(
                "turn.completed",
                aggregate=AggregateRef(type="turn", id=turn_id),
                actor=Actor(type="system", id="runtime"),
                payload={"status": state.get("status")},
            )
        return dict(state)

    async def _emit_checkpoint(self, emitter: EventEmitter, run_id: str, reason: str) -> None:
        checkpoint_id = await self.checkpoints.latest_checkpoint_id(run_id)
        if checkpoint_id is None:
            return
        await emitter.emit(
            "checkpoint.created",
            aggregate=AggregateRef(type="checkpoint", id=checkpoint_id),
            actor=Actor(type="system", id="runtime"),
            payload={
                "thread_id": thread_id_for(run_id),
                "checkpoint_id": checkpoint_id,
                "reason": reason,
            },
        )

    # -- resume ------------------------------------------------------------------------
    async def resume_after_approval(self, approval_id: str) -> None:
        approval = await offload(self.store.get_approval, approval_id)
        run_id = approval.run_id
        if run_id is None or approval.continuation_kind != "runtime":
            raise ValueError("Approval is not a runtime continuation")
        async with self._locks[run_id]:
            approval = self.store.get_approval(approval_id)
            if approval.run_id != run_id or approval.continuation_kind != "runtime":
                raise Conflict("Runtime approval authority changed before resume")
            run = self.store.get_run(run_id)
            require_active_trusted_workspace(
                self.store,
                run.workspace_id,
                operation="runtime approval resumption",
            )
            _require_graph_approval_intent(approval, run.id)
            if run.state in {RunState.COMPLETED, RunState.CANCELLED, RunState.FAILED}:
                # A duplicate resume signal must not re-run the terminal step or emit a
                # second decision. Delivery is at-least-once; this handler is idempotent.
                return
            correlation_id = new_id("corr")
            emitter = self._emitter(run, correlation_id)
            if approval.state == ApprovalState.DENIED:
                if any(
                    event.event_kind == "graph.interrupted"
                    and event.payload.get("approval_id") == approval.id
                    and event.payload.get("decision") == "denied"
                    for event in self.journal.list(run.id, limit=10_000)
                ):
                    return
                await emitter.emit(
                    "graph.interrupted",
                    aggregate=AggregateRef(type="graph", id=thread_id_for(run.id)),
                    actor=Actor(type="system", id="runtime"),
                    payload={
                        "approval_id": approval.id,
                        "decision": "denied",
                        "status": "alternative path required",
                    },
                    causation_id=self.journal.latest_event_id(
                        run.id, "approval.decided", aggregate_id=approval.id
                    ),
                )
                return
            if approval.state is not ApprovalState.APPROVED:
                raise Conflict("Runtime continuation requires an approved decision")
            await self.resume_thread(
                run.id,
                correlation_id,
                resume_value={"approved": True, "approval_id": approval.id},
                causation_id=self.journal.latest_event_id(
                    run.id, "approval.decided", aggregate_id=approval.id
                ),
            )

    async def resume_thread(
        self,
        run_id: str,
        correlation_id: str | None = None,
        *,
        resume_value: Any = None,
        causation_id: str | None = None,
    ) -> dict[str, Any]:
        """Resume a checkpointed thread, including from a process that never ran it.

        Nothing in memory is required: the graph is recompiled from durable harness state
        and the LangGraph checkpointer supplies the pending step.
        """
        from langgraph.types import Command

        run = await offload(self.store.get_run, run_id)
        require_active_trusted_workspace(
            self.store,
            run.workspace_id,
            operation="runtime graph resumption",
        )
        correlation_id = correlation_id or new_id("corr")
        # Everything this resumption appends descends from the event that authorized it
        # (normally the operator's approval.decided).
        emitter = self._emitter(run, correlation_id).scoped(causation_id=causation_id)
        checkpoint_id = await self.checkpoints.latest_checkpoint_id(run_id)
        if checkpoint_id is None:
            raise NotFound("graph checkpoint", thread_id_for(run_id))
        # This write had no guard of its own. Its only check lived in the caller
        # (``resume_after_approval``) and is separated from it by three offloaded store
        # reads and a checkpoint read, so an operator cancel landing in that window was
        # silently erased and the run resurrected out of a terminal state: proven by a
        # test that parked the resume at the checkpoint read, cancelled the run, and
        # watched ``run.resumed ... run.completed`` land after ``run.cancelled``.
        #
        # The compare-and-set closes it wherever the caller's check happened to be, and
        # names the resumable states explicitly -- ``cancel_requested`` is non-terminal
        # but is not one of them, because honouring a cancellation means not restarting.
        resumed = await offload(
            self.store.try_update_run_state,
            run_id,
            RunState.RUNNING,
            expected=RESUMABLE_RUN_STATES,
        )
        if resumed is None:
            # Abandon the resume, and append nothing: a terminal run must not receive
            # another lifecycle event, which is why ``checkpoint.restored`` is emitted
            # below rather than before the write it depends on.
            current = await offload(self.store.get_run, run_id)
            logger.info(
                "resume of %s abandoned: the run is %s, which is not resumable",
                run_id,
                current.state.value,
            )
            return {"status": current.state.value, "resumed": False}
        await emitter.emit(
            "checkpoint.restored",
            aggregate=AggregateRef(type="checkpoint", id=checkpoint_id),
            actor=Actor(type="system", id="runtime"),
            payload={"thread_id": thread_id_for(run_id), "checkpoint_id": checkpoint_id},
        )
        for instance in await offload(self.store.list_agent_instances, run_id):
            if instance.state == AgentState.WAITING:
                # Read before the loop's awaits; the CAS names what was read so a
                # concurrently-terminated instance is not dragged back to running.
                await offload(
                    self.store.try_update_agent_state,
                    instance.id,
                    AgentState.RUNNING,
                    expected={AgentState.WAITING},
                )
        await emitter.emit(
            "run.resumed",
            aggregate=AggregateRef(type="run", id=run_id),
            actor=Actor(type="system", id="control_plane"),
            payload={"checkpoint_id": checkpoint_id},
        )
        await emitter.emit(
            "graph.resumed",
            aggregate=AggregateRef(type="graph", id=thread_id_for(run_id)),
            actor=Actor(type="system", id="runtime"),
            payload={"checkpoint_id": checkpoint_id, "thread_id": thread_id_for(run_id)},
        )
        payload: Any = None if resume_value is None else Command(resume=resume_value)
        return await self._invoke_graph(
            run_id,
            correlation_id,
            None,
            goal="",
            token=self._token(run_id),
            payload=payload,
        )
