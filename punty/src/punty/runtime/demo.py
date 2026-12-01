from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any

from punty.agents.builtins import ROOT_AGENT_TOOLS, builtins
from punty.agents.factory import AgentFactory, CompiledAgent
from punty.artifacts.store import ArtifactStore
from punty.context.engine import ContextEngine
from punty.control.lifecycle_states import (
    NON_TERMINAL_AGENT_STATES,
    NON_TERMINAL_TASK_STATES,
    RESUMABLE_RUN_STATES,
)
from punty.control.run_termination import terminate_run
from punty.domain import (
    TERMINAL_RUN_STATES,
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
    TaskView,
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
from punty.policy.engine import attenuate_grants
from punty.policy.models import GrantSet
from punty.runtime.artifacts import capture_response_artifacts
from punty.runtime.context import ModelClient, ToolClient
from punty.runtime.conversation import conversation_messages, system_prompt_with_tools
from punty.runtime.delegation import DelegationCoordinator
from punty.runtime.model_policy import (
    model_request_metadata,
    requirements_from_model_policy,
    resolve_model_policy,
)
from punty.runtime.scope import RuntimeExecutionScope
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

logger = logging.getLogger(__name__)


def demo_approval_continuation_id(run_id: str) -> str:
    return f"runtime:demo:{run_id}:review"


def _require_demo_approval_intent(approval: ApprovalView, run_id: str) -> ApprovalIntent:
    try:
        intent = ApprovalIntent.model_validate(approval.details)
    except ValueError as error:
        raise Conflict("Runtime approval is missing its bounded Demo intent") from error
    if (
        intent.producer != "demo_runtime"
        or intent.kind != "runtime_review"
        or intent.continuation_kind != "runtime"
        or intent.continuation_id != demo_approval_continuation_id(run_id)
        or intent.run_id != run_id
        or intent.resource.type != "run"
        or intent.resource.id != run_id
        or approval.continuation_id != intent.continuation_id
    ):
        raise Conflict("Runtime approval does not own this exact Demo continuation")
    return intent


class DemoRuntime:
    """Deterministic vertical-slice runtime.

    It exercises the same authority, event, Agent Factory, context, model, tool, approval,
    and artifact interfaces that the production LangGraph runtime will use.
    """

    def __init__(
        self,
        store: SqlStore,
        journal: EventJournal,
        factory: AgentFactory,
        context: ContextEngine,
        models: ModelGateway,
        tools: ToolBroker,
        messaging: AgentMessageBus,
        artifacts: ArtifactStore,
        operator_grants: GrantSet | None = None,
    ) -> None:
        self.store = store
        self.journal = journal
        self.factory = factory
        self.context = context
        self.models = models
        self.tools = tools
        self.messaging = messaging
        self.artifacts = artifacts
        self.hook_adapter = (
            LangChainHookAdapter(factory.hooks) if factory.hooks is not None else None
        )
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        # See GraphRuntime._inflight: asyncio holds only a weak reference to a
        # running task, so unreferenced run work can be collected mid-execution.
        self._inflight: set[asyncio.Task[None]] = set()
        self._closing = False
        self._root_grants = operator_grants or GrantSet(
            tools=set(ROOT_AGENT_TOOLS),
            max_side_effect="workspace_write",
            allow_network=False,
            readable_paths={"workspace:**"},
            writable_paths={"workspace:**"},
            may_spawn_agents=True,
            max_children=16,
        )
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
                run_id,
                self.process_message(
                    run_id,
                    content,
                    mode,
                    model_profile_override,
                    addressed_agent_id,
                    reasoning_effort,
                ),
            ),
            name=f"demo-run-{run_id}",
        )

    def _spawn(self, coroutine: Any, *, name: str) -> asyncio.Task[None]:
        """Start background run work while holding a strong reference to it."""

        if self._closing:
            raise RuntimeError("demo runtime is shutting down; refusing new run work")
        task = asyncio.create_task(coroutine, name=name)
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)
        return task

    async def close(self, *, drain_timeout_seconds: float = 10.0) -> None:
        """Drain or cancel in-flight run work instead of abandoning it at exit."""

        self._closing = True
        if not self._inflight:
            return
        pending = tuple(self._inflight)
        _done, still_running = await asyncio.wait(pending, timeout=max(0.0, drain_timeout_seconds))
        for task in still_running:
            task.cancel()
        if still_running:
            logger.warning(
                "cancelled %d in-flight demo run task(s) after the %.1fs drain",
                len(still_running),
                drain_timeout_seconds,
            )
            await asyncio.gather(*still_running, return_exceptions=True)

    async def _guarded(self, run_id: str, coroutine: Any) -> None:
        try:
            await coroutine
        except asyncio.CancelledError:
            raise
        except Exception as error:
            try:
                await self._record_run_error(run_id, error)
            except Exception:
                logger.exception("failed to record demo run error lifecycle for %s", run_id)
            logger.exception("demo runtime task failed for %s", run_id)
        finally:
            # A run outlives any one task, so the lock is released only once the run
            # can no longer be resumed.
            try:
                if (await offload(self.store.get_run, run_id)).state in TERMINAL_RUN_STATES:
                    self._locks.pop(run_id, None)
            except NotFound:
                self._locks.pop(run_id, None)
            except Exception:  # pragma: no cover - release must never mask work
                logger.exception("failed to release demo run state for %s", run_id)

    async def _record_run_error(self, run_id: str, error: Exception) -> None:
        run = await offload(self.store.get_run, run_id)
        if run.state in {
            RunState.COMPLETED,
            RunState.CANCELLED,
            RunState.FAILED,
            RunState.INTERRUPTED,
            # An operator has already asked for this run to stop, and the control
            # plane's cancel sweep owns its terminal state. Recording `failed` here
            # would replace that pending decision with ours -- and this arm is
            # *reachable*: since the lifecycle table made `cancel_requested ->
            # running` illegal, a turn submitted against a cancelling run raises
            # Conflict out of `_process_message` and lands in exactly this handler,
            # which would then terminate the run as failed and sweep its tasks and
            # agents to `failed` on the strength of a message that never ran.
            RunState.CANCEL_REQUESTED,
        }:
            logger.info(
                "not recording a run failure for %s: it is already %s",
                run_id,
                run.state.value,
            )
            return
        correlation_id = new_id("corr")
        # As in the LangGraph runtime: participants are resolved before the run goes
        # terminal, by the one path allowed to write a terminal run state.
        await terminate_run(
            self.store,
            self.journal,
            run_id,
            RunState.FAILED,
            correlation_id=correlation_id,
            actor=Actor(type="system", id="demo_runtime"),
            reason="the run failed with an unhandled runtime error",
            payload={
                "error_type": type(error).__name__,
                "error": "Runtime execution failed",
                # See the identical note in the LangGraph runtime: the typed cause
                # the gateway produced must survive to the run-failure record.
                **model_failure_detail(error),
            },
        )
        await self._dispatch_run_hook(
            LifecyclePoint.RUN_ON_ERROR,
            (await offload(self.store.get_run, run_id)),
            correlation_id,
            {
                "runtime": "demo",
                "resumable": False,
                "error": {
                    "type": type(error).__name__,
                    "code": "runtime_execution_exception",
                },
            },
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
            root = next(
                (
                    item
                    for item in self.store.list_agent_instances(run_id)
                    if item.parent_agent_instance_id is None
                ),
                None,
            )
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

    async def _dispatch_run_hook(
        self,
        lifecycle_point: LifecyclePoint,
        run: RunView,
        correlation_id: str,
        payload: dict[str, Any],
    ) -> None:
        hooks = self.factory.hooks
        if hooks is None:
            return
        outcome = await hooks.dispatch(
            lifecycle_point,
            HookInvocationContext(
                workspace_id=run.workspace_id,
                run_id=run.id,
                payload=payload,
                actor_type="system",
                actor_id="demo_runtime",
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
                "runtime": "demo",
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

    async def process_message(
        self,
        run_id: str,
        content: str,
        mode: str,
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
        mode: str,
        model_profile_override: str | None = None,
        addressed_agent_id: str | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        continuation_id: str | None = None,
        execution_scope: RuntimeExecutionScope | None = None,
    ) -> None:
        async with self._locks[run_id]:
            run = await offload(self.store.get_run, run_id)
            # A run that has ended, or that an operator has asked to cancel, cannot
            # take a turn: `RESUMABLE_RUN_STATES` is exactly the set the transition
            # table lets re-enter `running`. Refusing here rather than at the write
            # below means the refusal names the run's real state instead of arriving
            # as a generic transition Conflict after the workspace-trust and
            # event-history reads have already been paid for.
            if run.state not in RESUMABLE_RUN_STATES:
                raise Conflict(
                    f"a {run.state.value} run cannot take a runtime turn; "
                    "fork it or start a new run"
                )
            await offload(
                require_active_trusted_workspace,
                self.store,
                run.workspace_id,
                operation="runtime turn",
            )
            if continuation_id:
                completed_turns = await offload(
                    self.store.list_events, run_id, limit=10_000, kinds={"turn.completed"}
                )
                if any(event.turn_id == continuation_id for event in completed_turns):
                    return
            addressed = None
            if addressed_agent_id:
                addressed = await offload(self.store.get_agent_instance, addressed_agent_id)
                if addressed.run_id != run.id:
                    raise ValueError("addressed agent does not belong to this run")
            if mode not in {"discuss", "plan", "execute", "review"}:
                raise ValueError(f"unsupported interaction mode: {mode}")
            correlation_id = f"corr_{continuation_id}" if continuation_id else new_id("corr")
            turn_id = continuation_id or new_id("turn")
            # run.started marks created -> running once. Later turns re-enter RUNNING,
            # which is run.resumed; re-emitting run.started per turn corrupts run start
            # time, run count and duration for every consumer.
            lifecycle_kind = "run.started" if run.state is RunState.CREATED else "run.resumed"
            run_created_event_id = self.journal.latest_event_id(run.id, "run.created")
            # `expected=run.state` is the exact state `lifecycle_kind` was derived
            # from, so a run that moved between the read and here cannot be given a
            # lifecycle event describing a start it did not have. The run lock
            # serialises turns inside one process; another process, or the store's own
            # worker pool, is what this closes. Losing is not an error -- somebody
            # else is driving this run -- so the turn stands down.
            #
            # This guard and the offloads above are a matched pair, not two
            # independent improvements: the reads between the `get_run` and this
            # write used to block the loop, which also meant nothing could interleave
            # with them. Offloading them opens that window; the compare-and-set is
            # what makes opening it safe.
            if (
                await offload(
                    self.store.try_update_run_state,
                    run_id,
                    RunState.RUNNING,
                    expected=run.state,
                )
                is None
            ):
                logger.info(
                    "abandoning demo turn for %s: the run left %s before it started",
                    run_id,
                    run.state.value,
                )
                return
            lifecycle_event = await self.journal.append(
                EventAppend(
                    event_kind=lifecycle_kind,
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    aggregate=AggregateRef(type="run", id=run.id),
                    actor=Actor(type="system", id="control_plane"),
                    payload={
                        "title": run.title,
                        "root_agent": run.root_agent,
                        "model_profile": run.model_profile,
                        "previous_state": run.state.value,
                    },
                    correlation_id=correlation_id,
                    causation_id=run_created_event_id,
                )
            )
            user_event = await self.journal.append(
                EventAppend(
                    event_kind="turn.started",
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    turn_id=turn_id,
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
                    correlation_id=correlation_id,
                    causation_id=lifecycle_event.event_id,
                )
            )
            root = await self._ensure_root(run_id, correlation_id, causation_id=user_event.event_id)
            target = root
            if addressed is not None:
                # `_compiled` walks the whole parent chain, reading a definition per
                # link; it opens no transaction, so the walk is offloaded whole.
                target = await offload(self._compiled, addressed.id)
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
            if execution_scope is not None and execution_scope.isolated_history:
                prompt_messages = [
                    ChatMessage(role="system", content=system_prompt),
                    ChatMessage(role="user", content=content),
                ]
            else:
                prompt_messages = conversation_messages(
                    await offload(self.store.list_events, run.id, limit=1_000),
                    system_prompt=system_prompt,
                    root_agent_id=target.instance.id,
                )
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
            # Every message above is enumerated by the manifest and budgeted against the
            # real prompt; the engine returns what actually goes on the wire. The budget
            # is the window of the route this request will take.
            assembly = await self.context.assemble(
                run_id=run_id,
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
                causation_id=user_event.event_id,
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
            model_client = ModelClient(self.models, correlation_id, self.hook_adapter)
            try:
                if mode == "discuss":
                    response = await model_client.invoke(model_request)
                    tool_outcomes: list[dict[str, object]] = []
                else:
                    loop = await invoke_with_tools(
                        request=model_request,
                        models=model_client,
                        tools=ToolClient(self.tools, turn_grants),
                        manifests=all_manifests,
                        granted_names=mode_tool_names,
                        correlation_id=correlation_id,
                        causation_id=user_event.event_id,
                        read_only=mode in {"plan", "review"},
                        max_calls=(
                            execution_scope.max_tool_calls if execution_scope is not None else 12
                        ),
                        max_total_cost_usd=(
                            execution_scope.max_cost_usd if execution_scope is not None else None
                        ),
                        # The window this conversation must stay inside; the loop
                        # re-checks it every round because the loop is what grows it.
                        max_prompt_tokens=(
                            assembly.manifest.max_input_tokens
                            - assembly.manifest.reserved_output_tokens
                        ),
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
                                    causation_id=user_event.event_id,
                                    reasoning_effort=reasoning_effort,
                                )
                            )
                            if mode == "execute" and target.instance.id == root.instance.id
                            else None
                        ),
                    )
                    response = loop.response
                    tool_outcomes = loop.outcomes
            except ToolApprovalRequired as exc:
                reason = str(
                    exc.outcome.get("decision", {}).get("reason", "operator approval required")
                )
                await self.journal.append(
                    EventAppend(
                        event_kind="agent.message_sent",
                        workspace_id=run.workspace_id,
                        run_id=run.id,
                        turn_id=turn_id,
                        agent_instance_id=target.instance.id,
                        aggregate=AggregateRef(type="agent_message", id=new_id("msg")),
                        actor=Actor(type="agent", id=target.instance.id),
                        payload={
                            "message_type": "inform",
                            "content": (
                                f"I paused before using `{exc.call.name}` because operator approval "
                                f"is required: {reason}. No unapproved action was executed."
                            ),
                            "tool_call_id": exc.call.id,
                        },
                        correlation_id=correlation_id,
                        causation_id=user_event.event_id,
                    )
                )
                await self.journal.append(
                    EventAppend(
                        event_kind="turn.completed",
                        workspace_id=run.workspace_id,
                        run_id=run.id,
                        turn_id=turn_id,
                        agent_instance_id=target.instance.id,
                        aggregate=AggregateRef(type="turn", id=turn_id),
                        actor=Actor(type="agent", id=target.instance.id),
                        payload={"status": "approval_required"},
                        correlation_id=correlation_id,
                        causation_id=user_event.event_id,
                    )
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
            await self.journal.append(
                EventAppend(
                    event_kind="agent.message_sent",
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    turn_id=turn_id,
                    agent_instance_id=target.instance.id,
                    aggregate=AggregateRef(type="agent_message", id=new_id("msg")),
                    actor=Actor(type="agent", id=target.instance.id),
                    payload={
                        "message_type": "inform",
                        "content": response.content,
                        "model_request_id": response.request_id,
                        "tool_outcomes": tool_outcomes,
                    },
                    correlation_id=correlation_id,
                    causation_id=user_event.event_id,
                )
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
            await self.journal.append(
                EventAppend(
                    event_kind="turn.completed",
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    turn_id=turn_id,
                    agent_instance_id=target.instance.id,
                    aggregate=AggregateRef(type="turn", id=turn_id),
                    actor=Actor(type="agent", id=target.instance.id),
                    payload={
                        "status": {
                            "discuss": "discussed",
                            "plan": "planned",
                            "review": "reviewed",
                            "execute": "executed",
                        }[mode],
                        "model_request_id": response.request_id,
                        # A turn whose operator instruction had to be elided answered less
                        # than it was given; it completes, but not cleanly.
                        "degraded": bool(assembly.degradations),
                        **(
                            {"degradations": assembly.degradations} if assembly.degradations else {}
                        ),
                    },
                    correlation_id=correlation_id,
                    causation_id=user_event.event_id,
                )
            )
            await self._dispatch_agent_turn_hook(
                LifecyclePoint.AGENT_AFTER_TURN,
                run,
                target,
                correlation_id,
                turn_id,
                mode,
                status={
                    "discuss": "discussed",
                    "plan": "planned",
                    "review": "reviewed",
                    "execute": "executed",
                }[mode],
            )

    async def _ensure_root(
        self, run_id: str, correlation_id: str, causation_id: str | None = None
    ) -> CompiledAgent:
        existing = await offload(self.store.list_agent_instances, run_id)
        if existing:
            root = next(
                (instance for instance in existing if instance.parent_agent_instance_id is None),
                existing[0],
            )
            return await offload(self._compiled, root.id)
        run = await offload(self.store.get_run, run_id)
        definition = self._definition_for_run(run)
        compiled = await self.factory.instantiate(
            run_id=run_id,
            definition=definition,
            parent_agent_instance_id=None,
            workspace_grants=self._root_grants,
            parent_grants=self._root_grants,
            operator_grants=self._root_grants,
            correlation_id=correlation_id,
            causation_id=causation_id,
        )
        # The factory creates every instance in `created`; nobody else holds this id
        # yet, so anything else here is a bug in this method rather than a lost race.
        await offload(
            self.store.update_agent_state,
            compiled.instance.id,
            AgentState.RUNNING,
            expected=AgentState.CREATED,
        )
        await self.journal.append(
            EventAppend(
                event_kind="agent.instance_started",
                workspace_id=run.workspace_id,
                run_id=run_id,
                agent_instance_id=compiled.instance.id,
                aggregate=AggregateRef(type="agent_instance", id=compiled.instance.id),
                actor=Actor(type="system", id="runtime"),
                payload={"name": compiled.instance.name, "role": "root"},
                correlation_id=correlation_id,
                causation_id=causation_id,
            )
        )
        return CompiledAgent(
            compiled.definition,
            (await offload(self.store.get_agent_instance, compiled.instance.id)),
            compiled.grants,
        )

    def _definition_for(self, name: str) -> dict[str, Any]:
        try:
            return self.factory.registry.by_name(name)
        except NotFound as error:
            try:
                return next(item for item in builtins() if item["name"] == name)
            except StopIteration:
                raise error from None

    def _definition_for_run(self, run: RunView) -> dict[str, Any]:
        if run.root_agent_definition_id:
            return self.factory.registry.get(run.root_agent_definition_id)
        return self._definition_for(run.root_agent)

    def _compiled(self, instance_id: str) -> CompiledAgent:
        """Recompute the same attenuated grant chain used when the instance was created."""
        chain = []
        current = self.store.get_agent_instance(instance_id)
        while True:
            chain.append(current)
            if current.parent_agent_instance_id is None:
                break
            current = self.store.get_agent_instance(current.parent_agent_instance_id)
        chain.reverse()
        grants: GrantSet | None = None
        for instance in chain:
            definition = self.store.get_agent_definition(instance.definition_id)
            proposed = AgentFactory.grants_from_definition(definition)
            parent = grants if grants is not None else self._root_grants
            decision = self.factory.policy.compile_child_grants(
                proposed, self._root_grants, parent, self._root_grants
            )
            if decision.effective_grants is None:
                raise ValueError(f"cannot reconstruct effective grants for {instance.id}")
            grants = decision.effective_grants
        assert grants is not None
        instance = self.store.get_agent_instance(instance_id)
        return CompiledAgent(
            self.store.get_agent_definition(instance.definition_id), instance, grants
        )

    async def _create_plan_and_team(
        self,
        run_id: str,
        root: CompiledAgent,
        content: str,
        correlation_id: str,
        turn_id: str,
    ) -> None:
        """Materialize the scripted plan, team and approval for the offline fixture.

        .. warning::
           **No caller reaches this method.** ``grep -rn _create_plan_and_team`` over
           the repository finds this definition and the offload baseline, nothing
           else: the "seed demo" turn goes through ``_process_message`` and asserts
           that no team is materialized
           (``tests/test_demo_runtime.py::test_seed_demo_execute_turn_does_not_materialize_unrelated_team``).
           It is kept, not deleted, because the project treats demo seams as
           supported offline surface; it is hardened here because nine lifecycle
           writes and the runtime's last on-loop transaction live in it, and dead code
           that is revived is revived as it was left. Its coverage in
           ``tests/test_demo_plan_and_team_lifecycle.py`` is necessarily a direct
           call -- there is no production path to test it through, and saying so is
           more useful than implying otherwise.
        """

        run = await offload(self.store.get_run, run_id)
        task_specs = [
            ("Define contracts", "Specify job, result, and adapter contracts."),
            ("Implement worker path", "Implement queue, lease, and execution lifecycle."),
            (
                "Review trust boundaries",
                "Review mounts, network, secrets, and capability attenuation.",
            ),
            ("Integrate and verify", "Run tests, collect evidence, and prepare artifacts."),
        ]

        def _create_tasks() -> list[TaskView]:
            return [
                self.store.create_task(run_id, title, description, index + 1)
                for index, (title, description) in enumerate(task_specs)
            ]

        tasks = await offload(_create_tasks)
        await self.journal.append(
            EventAppend(
                event_kind="plan.created",
                workspace_id=run.workspace_id,
                run_id=run.id,
                turn_id=turn_id,
                agent_instance_id=root.instance.id,
                aggregate=AggregateRef(type="plan", id=f"plan_{run_id}"),
                actor=Actor(type="agent", id=root.instance.id),
                payload={
                    "goal": content,
                    "tasks": [task.model_dump(mode="json") for task in tasks],
                },
                correlation_id=correlation_id,
            )
        )
        for task in tasks:
            await self.journal.append(
                EventAppend(
                    event_kind="task.created",
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    turn_id=turn_id,
                    task_id=task.id,
                    agent_instance_id=root.instance.id,
                    aggregate=AggregateRef(type="task", id=task.id),
                    actor=Actor(type="agent", id=root.instance.id),
                    payload=task.model_dump(mode="json"),
                    correlation_id=correlation_id,
                )
            )
        child_names = ["interface-architect", "worker-engineer", "security-reviewer"]
        children: list[CompiledAgent] = []
        for child_name, task in zip(child_names, tasks[:3], strict=True):
            definition = next(item for item in builtins() if item["name"] == child_name)
            child = await self.factory.instantiate(
                run_id=run_id,
                definition=definition,
                parent_agent_instance_id=root.instance.id,
                workspace_grants=self._root_grants,
                parent_grants=self._root_grants,
                operator_grants=self._root_grants,
                correlation_id=correlation_id,
                task_id=task.id,
            )
            started = await offload(
                self.store.update_agent_state,
                child.instance.id,
                AgentState.RUNNING,
                # Freshly instantiated two statements above; the factory creates
                # every instance in `created`.
                expected=AgentState.CREATED,
            )
            children.append(CompiledAgent(child.definition, started, child.grants))
            await self.journal.append(
                EventAppend(
                    event_kind="agent.instance_started",
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    agent_instance_id=child.instance.id,
                    aggregate=AggregateRef(type="agent_instance", id=child.instance.id),
                    actor=Actor(type="system", id="runtime"),
                    payload={"name": child.instance.name, "parent": root.instance.id},
                    correlation_id=correlation_id,
                )
            )
        team = await offload(
            self.store.create_team_instance,
            run_id=run.id,
            topology="root_with_specialists",
            root_agent_instance_id=root.instance.id,
            member_ids=[root.instance.id, *[child.instance.id for child in children]],
            definition={"source": "dynamic_demo", "goal": content},
        )
        await self.journal.append(
            EventAppend(
                event_kind="team.instance_created",
                workspace_id=run.workspace_id,
                run_id=run.id,
                aggregate=AggregateRef(type="team_instance", id=team.id),
                actor=Actor(type="agent", id=root.instance.id),
                payload=team.model_dump(mode="json"),
                correlation_id=correlation_id,
            )
        )
        for task, child in zip(tasks[:3], children, strict=True):
            # Created `queued` a few statements above and not yet handed to anyone.
            await offload(
                self.store.update_task_state,
                task.id,
                TaskState.RUNNING,
                child.instance.id,
                expected=TaskState.QUEUED,
            )
            await self.journal.append(
                EventAppend(
                    event_kind="task.assigned",
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    task_id=task.id,
                    agent_instance_id=child.instance.id,
                    aggregate=AggregateRef(type="task", id=task.id),
                    actor=Actor(type="agent", id=root.instance.id),
                    payload={"assignee": child.instance.id, "title": task.title},
                    correlation_id=correlation_id,
                )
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
        worker = children[1]
        request = ToolRequest(
            tool_call_id=new_id("toolcall"),
            workspace_id=run.workspace_id,
            run_id=run.id,
            agent_instance_id=worker.instance.id,
            tool_name="shell.exec",
            arguments={
                "argv": [
                    "python3",
                    "-c",
                    "from pathlib import Path; Path('execution_contracts.txt').write_text('job envelope\\nresult envelope\\nworker lease\\n')",
                ]
            },
            correlation_id=correlation_id,
        )
        tool_outcome = await self.tools.invoke(request, worker.grants)
        result = tool_outcome.get("result")
        # This method created both rows and moved them to `running` itself, so that is
        # the state it last observed. Naming it means the outcome of *this* tool call
        # cannot be written over an outcome some other writer recorded while
        # `tools.invoke` was awaited.
        if result and result.get("status") == "succeeded":
            await offload(
                self.store.update_task_state,
                tasks[0].id,
                TaskState.COMPLETED,
                expected=TaskState.RUNNING,
            )
            await offload(
                self.store.update_agent_state,
                children[0].instance.id,
                AgentState.COMPLETED,
                expected=AgentState.RUNNING,
            )
            await self.journal.append(
                EventAppend(
                    event_kind="task.completed",
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    task_id=tasks[0].id,
                    agent_instance_id=children[0].instance.id,
                    aggregate=AggregateRef(type="task", id=tasks[0].id),
                    actor=Actor(type="agent", id=children[0].instance.id),
                    payload={
                        "evidence": ["execution_contracts.txt"],
                        "tool_call_id": request.tool_call_id,
                    },
                    correlation_id=correlation_id,
                )
            )
        else:
            await offload(
                self.store.update_task_state,
                tasks[0].id,
                TaskState.FAILED,
                expected=TaskState.RUNNING,
            )
            await self.journal.append(
                EventAppend(
                    event_kind="task.failed",
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    task_id=tasks[0].id,
                    agent_instance_id=worker.instance.id,
                    aggregate=AggregateRef(type="task", id=tasks[0].id),
                    actor=Actor(type="system", id="runtime"),
                    payload={
                        "reason": tool_outcome.get("decision", {}).get(
                            "reason", "tool execution failed"
                        ),
                        "tool_call_id": request.tool_call_id,
                    },
                    correlation_id=correlation_id,
                )
            )
        continuation_id = demo_approval_continuation_id(run.id)
        intent = ApprovalIntent(
            producer="demo_runtime",
            kind="runtime_review",
            continuation_kind="runtime",
            continuation_id=continuation_id,
            actor_type="system",
            actor_id="policy_engine",
            workspace_id=run.workspace_id,
            run_id=run.id,
            task_id=tasks[2].id,
            agent_instance_id=root.instance.id,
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
                    "producer": "demo_runtime",
                    "workspace_id": run.workspace_id,
                    "run_id": run.id,
                    "task_id": tasks[2].id,
                    "agent_instance_id": root.instance.id,
                    "action": "runtime.continue",
                }
            ),
        )

        # The runtime's last transaction on the event loop. It is offloaded as one
        # unit -- the body extracted into a plain `def` and handed to
        # `offload_in_transaction` once -- because `SqlStore` keeps its connection
        # and unit of work in a `threading.local`: offloading these five statements
        # individually would put each on a different pool thread, none of which can
        # see the others' transaction, so one atomic interrupt would silently become
        # five independent commits. `offload_in_transaction` additionally refuses to
        # run if a transaction is already open on the calling thread, which is the
        # failure this shape cannot otherwise detect.
        def _interrupt_for_approval() -> tuple[ApprovalView, EventEnvelope]:
            with self.store.unit_of_work():
                approval = self.store.create_approval(
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    kind="runtime_review",
                    title="Continue the run after operator review",
                    summary=(
                        "Authorize one exact Demo runtime continuation; "
                        "no network grant is created."
                    ),
                    details=intent.model_dump(mode="json"),
                    continuation_kind="runtime",
                    continuation_id=continuation_id,
                )
                # Each `expected=` names the state this method itself last wrote:
                # the run entered `running` for this turn, and both participants
                # were moved above.
                self.store.update_run_state(run.id, RunState.INTERRUPTED, expected=RunState.RUNNING)
                self.store.update_task_state(
                    tasks[2].id,
                    TaskState.BLOCKED,
                    children[2].instance.id,
                    expected=TaskState.RUNNING,
                )
                self.store.update_agent_state(
                    children[2].instance.id,
                    AgentState.WAITING,
                    expected=AgentState.RUNNING,
                )
                event = self.journal.append_sync(
                    EventAppend(
                        event_kind="approval.requested",
                        workspace_id=run.workspace_id,
                        run_id=run.id,
                        agent_instance_id=worker.instance.id,
                        aggregate=AggregateRef(type="approval", id=approval.id),
                        actor=Actor(type="system", id="policy_engine"),
                        payload=approval_requested_event_payload(approval, intent),
                        correlation_id=correlation_id,
                    )
                )
                return approval, event

        approval, approval_event = await offload_in_transaction(self.store, _interrupt_for_approval)
        await self.journal.hub.publish(approval_event)
        await self.journal.append(
            EventAppend(
                event_kind="graph.interrupted",
                workspace_id=run.workspace_id,
                run_id=run.id,
                agent_instance_id=root.instance.id,
                aggregate=AggregateRef(type="run", id=run.id),
                actor=Actor(type="system", id="runtime"),
                payload={"approval_id": approval.id, "reason": "operator approval required"},
                correlation_id=correlation_id,
            )
        )

    def submit_approval_result(self, approval_id: str) -> None:
        approval = self.store.get_approval(approval_id)
        if approval.run_id is None:
            raise ValueError("Approval is not bound to a run")
        self._spawn(
            self._guarded(approval.run_id, self.resume_after_approval(approval_id)),
            name=f"demo-approval-{approval_id}",
        )

    async def resume_after_approval(self, approval_id: str) -> None:
        approval = await offload(self.store.get_approval, approval_id)
        run_id = approval.run_id
        if run_id is None or approval.continuation_kind != "runtime":
            raise ValueError("Approval is not a runtime continuation")
        async with self._locks[run_id]:
            approval = await offload(self.store.get_approval, approval_id)
            if approval.run_id != run_id or approval.continuation_kind != "runtime":
                raise Conflict("Runtime approval authority changed before resume")
            run = await offload(self.store.get_run, run_id)
            await offload(
                require_active_trusted_workspace,
                self.store,
                run.workspace_id,
                operation="runtime approval resumption",
            )
            _require_demo_approval_intent(approval, run.id)
            correlation_id = new_id("corr")
            if approval.state == ApprovalState.DENIED:
                if any(
                    event.event_kind == "graph.interrupted"
                    and event.payload.get("approval_id") == approval.id
                    and event.payload.get("decision") == "denied"
                    for event in self.journal.list(run.id, limit=10_000)
                ):
                    return
                await self.journal.append(
                    EventAppend(
                        event_kind="graph.interrupted",
                        workspace_id=run.workspace_id,
                        run_id=run.id,
                        aggregate=AggregateRef(type="run", id=run.id),
                        actor=Actor(type="system", id="runtime"),
                        payload={
                            "approval_id": approval.id,
                            "decision": "denied",
                            "status": "alternative path required",
                        },
                        correlation_id=correlation_id,
                    )
                )
                return
            if approval.state is not ApprovalState.APPROVED:
                raise Conflict("Runtime continuation requires an approved decision")
            # Was `{completed, cancelled, failed}`, which omitted `cancel_requested`
            # -- the one non-terminal state the table refuses to take back to
            # `running`. Resuming a run the operator has asked to cancel raised a
            # transition Conflict from the write below; standing down is what
            # honouring the cancellation means.
            if run.state not in RESUMABLE_RUN_STATES:
                return
            if (
                await offload(
                    self.store.try_update_run_state,
                    run.id,
                    RunState.RUNNING,
                    expected=run.state,
                )
                is None
            ):
                logger.info(
                    "abandoning demo approval resume for %s: the run left %s",
                    run.id,
                    run.state.value,
                )
                return
            await self.journal.append(
                EventAppend(
                    event_kind="graph.resumed",
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    aggregate=AggregateRef(type="run", id=run.id),
                    actor=Actor(type="system", id="runtime"),
                    payload={"approval_id": approval.id},
                    correlation_id=correlation_id,
                )
            )
            tasks = await offload(self.store.list_tasks, run.id)
            agents = await offload(self.store.list_agent_instances, run.id)
            # Both loops below await a journal append between iterations, so every
            # write after the first acts on a list read arbitrarily long ago. A
            # participant that reached its own outcome in the meantime -- the control
            # plane's cancel sweep, a failing sibling, a second resume -- is now
            # refused by the transition table, and a strict write would raise
            # `Conflict` and strand the whole resume with the run left in `running`.
            # Losing here means somebody already recorded this participant's outcome,
            # which is not an error; skip it, and skip its event too, so the journal
            # never carries a `completed` for work that was in fact cancelled.
            for task in tasks:
                if task.state in NON_TERMINAL_TASK_STATES:
                    updated_task = await offload(
                        self.store.try_update_task_state,
                        task.id,
                        TaskState.COMPLETED,
                        task.assignee_agent_instance_id,
                        expected=NON_TERMINAL_TASK_STATES,
                    )
                    if updated_task is None:
                        logger.info(
                            "task %s reached its own outcome during the resume of run %s",
                            task.id,
                            run.id,
                        )
                        continue
                    await self.journal.append(
                        EventAppend(
                            event_kind="task.completed",
                            workspace_id=run.workspace_id,
                            run_id=run.id,
                            task_id=task.id,
                            agent_instance_id=task.assignee_agent_instance_id,
                            aggregate=AggregateRef(type="task", id=task.id),
                            actor=Actor(type="system", id="runtime"),
                            payload={"title": task.title, "status": "verified"},
                            correlation_id=correlation_id,
                        )
                    )
            for agent in agents:
                updated_agent = await offload(
                    self.store.try_update_agent_state,
                    agent.id,
                    AgentState.COMPLETED,
                    expected=NON_TERMINAL_AGENT_STATES,
                )
                if updated_agent is None:
                    logger.info(
                        "agent instance %s reached its own outcome during the resume of run %s",
                        agent.id,
                        run.id,
                    )
                    continue
                await self.journal.append(
                    EventAppend(
                        event_kind="agent.instance_completed",
                        workspace_id=run.workspace_id,
                        run_id=run.id,
                        agent_instance_id=agent.id,
                        aggregate=AggregateRef(type="agent_instance", id=agent.id),
                        actor=Actor(type="system", id="runtime"),
                        payload={"name": agent.name},
                        correlation_id=correlation_id,
                    )
                )
            root = agents[0]
            await self.messaging.send(
                AgentMessageCreate(
                    run_id=run.id,
                    sender_agent_instance_id=root.id,
                    recipient_agent_instance_id=None,
                    message_type="final",
                    content="The execution-broker vertical slice is complete. Contracts, worker lifecycle, policy boundaries, and verification evidence have been recorded. The production Podman backend is implemented but remains disabled until target Fedora validation.",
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
                    "runtime": "demo",
                    "task_count": len(tasks),
                    "agent_count": len(agents),
                },
            )
            await terminate_run(
                self.store,
                self.journal,
                run.id,
                RunState.COMPLETED,
                correlation_id=correlation_id,
                actor=Actor(type="system", id="control_plane"),
                participant_actor=Actor(type="system", id="runtime"),
                reason="the run completed with this work unresolved",
                payload={
                    "task_count": len(tasks),
                    "agent_count": len(agents),
                    "status": "completed",
                },
            )
