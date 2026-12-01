"""Causal, policy-preserving execution of model-requested child agents."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from punty.agents.factory import CompiledAgent
from punty.artifacts.store import ArtifactStore
from punty.context.engine import ContextEngine
from punty.control.lifecycle_states import (
    NON_TERMINAL_AGENT_STATES,
    NON_TERMINAL_TASK_STATES,
)
from punty.domain import (
    AgentMessageCreate,
    AgentState,
    ReasoningEffort,
    RunView,
    TaskState,
    TaskView,
    TeamState,
)
from punty.errors import PolicyDenied
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef
from punty.hooks.langchain_adapter import LangChainHookAdapter
from punty.ids import new_id
from punty.messaging.service import AgentMessageBus
from punty.models.base import ChatMessage, ModelRequest, ModelToolCall
from punty.models.budget import resolve_context_budget
from punty.models.gateway import ModelGateway
from punty.models.reasoning import ReasoningConfigurationError
from punty.models.tokens import estimate_tool_payload_tokens
from punty.runtime.artifacts import capture_response_artifacts
from punty.runtime.context import EventEmitter, ModelClient, ToolClient
from punty.runtime.conversation import system_prompt_with_tools
from punty.runtime.model_policy import (
    EffectiveModelPolicy,
    model_request_metadata,
    requirements_from_model_policy,
    resolve_model_policy,
)
from punty.runtime.tool_loop import (
    ToolApprovalRequired,
    eligible_tool_manifests,
    invoke_with_tools,
    tool_schema,
)
from punty.store.base import SqlStore
from punty.store.executor import offload
from punty.tools.broker import ToolBroker

MAX_DELEGATION_RESULT_CHARS = 24_000
MAX_PARALLEL_DELEGATIONS = 8


@dataclass(frozen=True, slots=True)
class PreparedDelegation:
    output_index: int
    call: ModelToolCall
    outcome: dict[str, Any]
    child: CompiledAgent
    task: TaskView
    # evt_ id of the tool.requested event for ``call`` — the causing *event*, not the
    # toolcall_ aggregate id, which is not traversable from the journal.
    causation_event_id: str | None


class DelegationCoordinator:
    """Turn successful ``agent.spawn`` calls into completed child results.

    The tool broker and :class:`DynamicAgentSpawner` have already authorized and
    materialized each child before this coordinator sees it.  This layer owns only the
    causal runtime work: durable task/message records, the child's isolated model/tool
    loop, lifecycle transitions, and returning the result to the parent tool round.
    """

    def __init__(
        self,
        store: SqlStore,
        journal: EventJournal,
        context: ContextEngine,
        models: ModelGateway,
        tools: ToolBroker,
        messaging: AgentMessageBus,
        artifacts: ArtifactStore,
        compile_agent: Callable[[str], CompiledAgent],
        hook_adapter: LangChainHookAdapter | None = None,
    ) -> None:
        self.store = store
        self.journal = journal
        self.context = context
        self.models = models
        self.tools = tools
        self.messaging = messaging
        self.artifacts = artifacts
        self.compile_agent = compile_agent
        self.hook_adapter = hook_adapter

    async def process_batch(
        self,
        brokered: list[tuple[ModelToolCall, dict[str, Any]]],
        *,
        run: RunView,
        parent: CompiledAgent,
        correlation_id: str,
        turn_id: str,
        causation_id: str | None,
        reasoning_effort: ReasoningEffort | None,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]:
        """Execute same-round children concurrently and retain tool-call order."""

        processed = [dict(outcome) for _, outcome in brokered]
        emitter = EventEmitter(
            self.journal,
            workspace_id=run.workspace_id,
            run_id=run.id,
            correlation_id=correlation_id,
            turn_id=turn_id,
            causation_id=causation_id,
        )
        prepared: list[PreparedDelegation] = []
        tasks_before = len(await offload(self.store.list_tasks, run.id))
        for output_index, (call, outcome) in enumerate(brokered):
            if call.name != "agent.spawn":
                continue
            if not self._spawn_succeeded(outcome):
                processed[output_index] = self._sanitize_spawn_failure(outcome)
                continue
            prepared.append(
                await self._prepare(
                    output_index,
                    call,
                    outcome,
                    run=run,
                    parent=parent,
                    emitter=emitter,
                    causation_id=causation_id,
                )
            )

        if not prepared:
            return processed

        await emitter.emit(
            "plan.updated" if tasks_before else "plan.created",
            aggregate=AggregateRef(type="plan", id=f"plan_{run.id}"),
            actor=Actor(type="agent", id=parent.instance.id),
            agent_instance_id=parent.instance.id,
            payload={
                "source": "model_delegation",
                "topology": "parallel" if len(prepared) > 1 else "single_child",
                "tasks": [item.task.model_dump(mode="json") for item in prepared],
            },
            causation_id=causation_id,
        )
        team = self.store.create_team_instance(
            run_id=run.id,
            topology="model_delegation",
            root_agent_instance_id=parent.instance.id,
            member_ids=[parent.instance.id, *[item.child.instance.id for item in prepared]],
            definition={
                "source": "model_tool_calls",
                "turn_id": turn_id,
                "task_ids": [item.task.id for item in prepared],
            },
        )
        await emitter.emit(
            "team.instance_created",
            aggregate=AggregateRef(type="team_instance", id=team.id),
            actor=Actor(type="agent", id=parent.instance.id),
            agent_instance_id=parent.instance.id,
            payload=team.model_dump(mode="json"),
            causation_id=causation_id,
        )

        configured_parallel = int(
            parent.definition.get("delegation", {}).get("max_parallel_children", 1)
        )
        parallel_limit = max(
            1,
            min(
                configured_parallel,
                parent.grants.max_children,
                len(prepared),
                MAX_PARALLEL_DELEGATIONS,
            ),
        )
        semaphore = asyncio.Semaphore(parallel_limit)

        async def run_one(item: PreparedDelegation) -> dict[str, Any]:
            async with semaphore:
                return await self._execute(
                    item,
                    run=run,
                    parent=parent,
                    emitter=emitter,
                    correlation_id=correlation_id,
                    turn_id=turn_id,
                    reasoning_effort=reasoning_effort,
                    cancelled=cancelled,
                )

        # asyncio.gather returns results in input order even though jobs overlap.
        delegation_results = await asyncio.gather(*(run_one(item) for item in prepared))
        for item, delegation_result in zip(prepared, delegation_results, strict=True):
            processed[item.output_index] = self._with_delegation_result(item, delegation_result)

        terminal_states = {result["status"] for result in delegation_results}
        if terminal_states == {"completed"}:
            self.store.update_team_state(team.id, TeamState.COMPLETED)
            await emitter.emit(
                "team.completed",
                aggregate=AggregateRef(type="team_instance", id=team.id),
                actor=Actor(type="system", id="runtime"),
                agent_instance_id=parent.instance.id,
                payload={
                    "status": "completed",
                    "task_ids": [item.task.id for item in prepared],
                    "result_count": len(delegation_results),
                },
            )
        elif terminal_states == {"cancelled"}:
            self.store.update_team_state(team.id, TeamState.CANCELLED)
        else:
            self.store.update_team_state(team.id, TeamState.FAILED)
        return processed

    async def _prepare(
        self,
        output_index: int,
        call: ModelToolCall,
        outcome: dict[str, Any],
        *,
        run: RunView,
        parent: CompiledAgent,
        emitter: EventEmitter,
        causation_id: str | None,
    ) -> PreparedDelegation:
        result = outcome.get("result")
        structured = result.get("structured_value") if isinstance(result, dict) else None
        if not isinstance(structured, dict):
            raise RuntimeError("agent.spawn returned no structured child proposal")
        instance_data = structured.get("instance")
        delegation = structured.get("delegation")
        if not isinstance(instance_data, dict) or not isinstance(delegation, dict):
            raise RuntimeError("agent.spawn returned an invalid child proposal")
        child = self.compile_agent(str(instance_data.get("id", "")))
        if child.instance.run_id != run.id:
            raise PolicyDenied("Spawned child is outside the current run")
        if child.instance.parent_agent_instance_id != parent.instance.id:
            raise PolicyDenied("Spawned child does not belong to the delegating parent")
        if "agent.spawn" in child.grants.tools or child.grants.may_spawn_agents:
            raise PolicyDenied("Model-delegated children must be least-authority leaf agents")
        # The broker has already validated the call against the closed tool schema.
        # Keep the task instructions out of the execution result/event payload and use
        # the validated call data here instead.
        task_data = call.arguments.get("task")
        if not isinstance(task_data, dict):
            raise RuntimeError("agent.spawn returned no task")
        # The delegation is caused by the agent.spawn tool call, so its canonical cause
        # is that call's tool.requested event. ``call.id`` is a toolcall_ aggregate id
        # and is not a journal reference; it stays in the payload where it belongs.
        spawn_event_id = (
            (
                await offload(
                    self.journal.latest_event_id, run.id, "tool.requested", aggregate_id=call.id
                )
            )
            if call.id
            else None
        ) or causation_id
        task = self.store.create_task(
            run.id,
            str(task_data.get("title", "Delegated task")),
            str(task_data.get("instructions", "")),
            len(await offload(self.store.list_tasks, run.id)) + 1,
            state=TaskState.ASSIGNED,
            assignee_agent_instance_id=child.instance.id,
        )
        self.store.bind_agent_worktree_task(child.instance.id, task.id)
        await emitter.emit(
            "task.created",
            aggregate=AggregateRef(type="task", id=task.id),
            actor=Actor(type="agent", id=parent.instance.id),
            agent_instance_id=parent.instance.id,
            task_id=task.id,
            payload=task.model_dump(mode="json"),
            causation_id=spawn_event_id,
        )
        await emitter.emit(
            "task.assigned",
            aggregate=AggregateRef(type="task", id=task.id),
            actor=Actor(type="agent", id=parent.instance.id),
            agent_instance_id=child.instance.id,
            task_id=task.id,
            payload={
                "assignee": child.instance.id,
                "title": task.title,
                "attachment_mode": "tool_subagent",
            },
            causation_id=spawn_event_id,
        )
        await self.messaging.send(
            AgentMessageCreate(
                run_id=run.id,
                task_id=task.id,
                sender_agent_instance_id=parent.instance.id,
                recipient_agent_instance_id=child.instance.id,
                message_type="delegate",
                content=f"Own task: {task.title}. {task.description}",
                refs=[{"type": "task", "id": task.id}],
                correlation_id=emitter.correlation_id,
                causation_id=spawn_event_id,
            )
        )
        return PreparedDelegation(output_index, call, outcome, child, task, spawn_event_id)

    async def _execute(
        self,
        item: PreparedDelegation,
        *,
        run: RunView,
        parent: CompiledAgent,
        emitter: EventEmitter,
        correlation_id: str,
        turn_id: str,
        reasoning_effort: ReasoningEffort | None,
        cancelled: Callable[[], bool] | None,
    ) -> dict[str, Any]:
        child = item.child
        task = item.task
        if cancelled is not None and cancelled():
            return await self._cancel(item, emitter)

        child_policy = resolve_model_policy(
            child.definition,
            run_profile=run.model_profile,
            run_selection=run.model_selection,
        )
        child_effort, effort_source = self._child_reasoning_effort(child_policy, reasoning_effort)
        # ``task`` is the snapshot ``_prepare`` created, and every sibling delegation in
        # this batch has been awaited since. Naming the states it may still be in means a
        # child whose task the control plane cancelled meanwhile is reported cancelled
        # rather than silently restarted out of its decided outcome.
        if (
            await offload(
                self.store.try_update_task_state,
                task.id,
                TaskState.RUNNING,
                child.instance.id,
                expected=NON_TERMINAL_TASK_STATES,
            )
        ) is None:
            return await self._cancel(item, emitter)
        await emitter.emit(
            "task.started",
            aggregate=AggregateRef(type="task", id=task.id),
            actor=Actor(type="agent", id=child.instance.id),
            agent_instance_id=child.instance.id,
            task_id=task.id,
            payload={
                "title": task.title,
                "attachment_mode": "tool_subagent",
                "reasoning_effort": child_effort,
                "reasoning_effort_source": effort_source,
            },
            causation_id=item.causation_event_id,
        )
        try:
            all_manifests = self.tools.registry.list()
            child_tool_names = set(child.grants.tools) - {"agent.spawn"}
            child_manifests = eligible_tool_manifests(all_manifests, child_tool_names)
            system_prompt = system_prompt_with_tools(
                (
                    f"{child.definition['instructions']['system']}\n\n"
                    "You are a delegated leaf agent. Complete only the assigned task, use "
                    "only your effective tools, and return a concrete result to your parent."
                ),
                child_manifests,
                child_tool_names,
            )
            child_requirements = requirements_from_model_policy(
                child.definition,
                additional_capabilities={"tools"} if child_manifests else set(),
            )
            assembly = await self.context.assemble(
                run_id=run.id,
                agent_instance_id=child.instance.id,
                model_profile=child_policy.profile,
                instructions=child.definition["instructions"]["system"],
                user_message=task.description,
                prompt_messages=[
                    ChatMessage(role="system", content=system_prompt),
                    ChatMessage(role="user", content=task.description),
                ],
                budget=resolve_context_budget(
                    self.models,
                    profile=child_policy.profile,
                    requirements=child_requirements,
                    selection=child_policy.selection,
                    definition=child.definition,
                    reasoning_effort=child_effort,
                    reserved_tool_tokens=estimate_tool_payload_tokens(
                        [tool_schema(manifest) for manifest in child_manifests]
                    ),
                ),
                memory_query=task.title[:100],
                correlation_id=correlation_id,
                causation_id=item.causation_event_id,
            )
            messages = assembly.messages
            loop = await invoke_with_tools(
                request=ModelRequest(
                    request_id=new_id("modelreq"),
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    agent_instance_id=child.instance.id,
                    profile=child_policy.profile,
                    messages=messages,
                    requirements=child_requirements,
                    metadata=model_request_metadata(
                        child_policy,
                        turn_id=turn_id,
                        task_id=task.id,
                        delegated_by=parent.instance.id,
                        delegation_tool_call_id=item.call.id,
                        reasoning_effort_source=effort_source,
                    ),
                    reasoning_effort=child_effort,
                ),
                models=ModelClient(self.models, correlation_id, self.hook_adapter),
                tools=ToolClient(self.tools, child.grants),
                manifests=all_manifests,
                granted_names=child_tool_names,
                correlation_id=correlation_id,
                causation_id=item.causation_event_id,
                cancelled=cancelled,
                # The child's own window. Its tool rounds grow the same prompt the
                # context engine budgeted, so they are re-checked against it.
                max_prompt_tokens=(
                    assembly.manifest.max_input_tokens - assembly.manifest.reserved_output_tokens
                ),
            )
            if cancelled is not None and cancelled():
                return await self._cancel(item, emitter)
            content = (loop.response.content or "(Child returned no text.)")[
                :MAX_DELEGATION_RESULT_CHARS
            ]
            await capture_response_artifacts(
                content=content,
                workspace_id=run.workspace_id,
                run_id=run.id,
                turn_id=turn_id,
                agent_instance_id=child.instance.id,
                correlation_id=correlation_id,
                artifacts=self.artifacts,
                journal=self.journal,
            )
            await self.messaging.send(
                AgentMessageCreate(
                    run_id=run.id,
                    task_id=task.id,
                    sender_agent_instance_id=child.instance.id,
                    recipient_agent_instance_id=parent.instance.id,
                    message_type="reply",
                    content=content,
                    refs=[{"type": "task", "id": task.id}],
                    correlation_id=correlation_id,
                    causation_id=item.causation_event_id,
                )
            )
        except ToolApprovalRequired as exc:
            reason = str(
                exc.outcome.get("decision", {}).get("reason", "operator approval required")
            )
            # This vertical slice deliberately gives children no network grant and no
            # side-effect class above workspace_write, so it has no resumable approval
            # checkpoint.  If a newly registered manifest still reaches an approval
            # boundary, fail closed and tell the supervisor explicitly that retrying
            # requires a new operator turn; never leave a pretend-resumable child.
            # ``try_`` inside an ``except``: the store refuses ``cancelled -> failed``, so
            # a strict write here would raise Conflict and *replace* the
            # ToolApprovalRequired being handled -- the supervisor would be told the child
            # lost a lifecycle race instead of that it hit an approval boundary.
            if (
                await offload(
                    self.store.try_update_task_state,
                    task.id,
                    TaskState.FAILED,
                    child.instance.id,
                    expected=NON_TERMINAL_TASK_STATES,
                )
            ) is not None:
                await emitter.emit(
                    "task.failed",
                    aggregate=AggregateRef(type="task", id=task.id),
                    actor=Actor(type="system", id="runtime"),
                    agent_instance_id=child.instance.id,
                    task_id=task.id,
                    payload={
                        "reason": reason,
                        "tool_call_id": exc.call.id,
                        "approval_required": True,
                        "resumable": False,
                    },
                )
            if (
                await offload(
                    self.store.try_update_agent_state,
                    child.instance.id,
                    AgentState.FAILED,
                    expected=NON_TERMINAL_AGENT_STATES,
                )
            ) is not None:
                await emitter.emit(
                    "agent.instance_failed",
                    aggregate=AggregateRef(type="agent_instance", id=child.instance.id),
                    actor=Actor(type="system", id="runtime"),
                    agent_instance_id=child.instance.id,
                    task_id=task.id,
                    payload={"reason": reason, "approval_required": True, "resumable": False},
                )
            return {
                "status": "failed",
                "child_instance_id": child.instance.id,
                "task_id": task.id,
                "error": reason,
                "approval_required": True,
                "resumable": False,
                "reasoning_effort": child_effort,
                "reasoning_effort_source": effort_source,
            }
        except Exception as exc:  # noqa: BLE001 - child failure is a typed parent result
            if cancelled is not None and cancelled():
                return await self._cancel(item, emitter)
            reason = f"{type(exc).__name__}: {exc}"[:2_000]
            # Same reasoning as the approval handler above: a Conflict raised while
            # recording this failure would discard the failure itself.
            if (
                await offload(
                    self.store.try_update_task_state,
                    task.id,
                    TaskState.FAILED,
                    child.instance.id,
                    expected=NON_TERMINAL_TASK_STATES,
                )
            ) is not None:
                await emitter.emit(
                    "task.failed",
                    aggregate=AggregateRef(type="task", id=task.id),
                    actor=Actor(type="system", id="runtime"),
                    agent_instance_id=child.instance.id,
                    task_id=task.id,
                    payload={"reason": reason, "retryable": False},
                )
            if (
                await offload(
                    self.store.try_update_agent_state,
                    child.instance.id,
                    AgentState.FAILED,
                    expected=NON_TERMINAL_AGENT_STATES,
                )
            ) is not None:
                await emitter.emit(
                    "agent.instance_failed",
                    aggregate=AggregateRef(type="agent_instance", id=child.instance.id),
                    actor=Actor(type="system", id="runtime"),
                    agent_instance_id=child.instance.id,
                    task_id=task.id,
                    payload={"reason": reason, "task_id": task.id},
                )
            return {
                "status": "failed",
                "child_instance_id": child.instance.id,
                "task_id": task.id,
                "error": reason,
                "reasoning_effort": child_effort,
                "reasoning_effort_source": effort_source,
            }

        # The child's whole model/tool loop has been awaited since ``task`` was read, so
        # the completion is written against a stale snapshot. If the control plane decided
        # this task's outcome meanwhile, that decision stands and the child reports itself
        # cancelled rather than overwriting it.
        if (
            await offload(
                self.store.try_update_task_state,
                task.id,
                TaskState.COMPLETED,
                child.instance.id,
                expected=NON_TERMINAL_TASK_STATES,
            )
        ) is None:
            return await self._cancel(item, emitter)
        await offload(
            self.store.try_update_agent_state,
            child.instance.id,
            AgentState.COMPLETED,
            expected=NON_TERMINAL_AGENT_STATES,
        )
        await emitter.emit(
            "task.completed",
            aggregate=AggregateRef(type="task", id=task.id),
            actor=Actor(type="agent", id=child.instance.id),
            agent_instance_id=child.instance.id,
            task_id=task.id,
            payload={"result": content, "tool_outcomes": loop.outcomes},
        )
        await emitter.emit(
            "agent.instance_completed",
            aggregate=AggregateRef(type="agent_instance", id=child.instance.id),
            actor=Actor(type="system", id="runtime"),
            agent_instance_id=child.instance.id,
            task_id=task.id,
            payload={"status": "completed", "task_id": task.id},
        )
        return {
            "status": "completed",
            "child_instance_id": child.instance.id,
            "task_id": task.id,
            "content": content,
            "tool_outcomes": loop.outcomes,
            "reasoning_effort": child_effort,
            "reasoning_effort_source": effort_source,
        }

    async def _cancel(self, item: PreparedDelegation, emitter: EventEmitter) -> dict[str, Any]:
        # Compare-and-set, not read-then-write: the read was offloaded and the writes were
        # not, so the control plane's own unwind could land between them and both would
        # emit ``task.cancelled`` for the same aggregate. It also has to tolerate a task
        # the winner decided some *other* way (completed, failed) -- reachable now that
        # ``_execute`` routes a lost completion race here -- which a strict write would
        # turn into a Conflict escaping the delegation batch.
        if (
            await offload(
                self.store.try_update_task_state,
                item.task.id,
                TaskState.CANCELLED,
                item.child.instance.id,
                expected=NON_TERMINAL_TASK_STATES,
            )
        ) is not None:
            await emitter.emit(
                "task.cancelled",
                aggregate=AggregateRef(type="task", id=item.task.id),
                actor=Actor(type="system", id="runtime"),
                agent_instance_id=item.child.instance.id,
                task_id=item.task.id,
                payload={"reason": "run cancelled before delegated work started"},
            )
        if (
            await offload(
                self.store.try_update_agent_state,
                item.child.instance.id,
                AgentState.CANCELLED,
                expected=NON_TERMINAL_AGENT_STATES,
            )
        ) is not None:
            await emitter.emit(
                "agent.instance_cancelled",
                aggregate=AggregateRef(type="agent_instance", id=item.child.instance.id),
                actor=Actor(type="system", id="runtime"),
                agent_instance_id=item.child.instance.id,
                task_id=item.task.id,
                payload={"reason": "run cancelled before delegated work started"},
            )
        return {
            "status": "cancelled",
            "child_instance_id": item.child.instance.id,
            "task_id": item.task.id,
        }

    def _child_reasoning_effort(
        self,
        policy: EffectiveModelPolicy,
        requested: ReasoningEffort | None,
    ) -> tuple[ReasoningEffort | None, str]:
        if requested is None:
            return None, "provider_auto"
        if policy.selection is None:
            return requested, "capability_routed"
        try:
            self.models.validate_reasoning_selection(policy.selection, requested)
        except ReasoningConfigurationError:
            return None, "provider_auto_incompatible_child_route"
        return requested, "validated_for_child_route"

    @staticmethod
    def _spawn_succeeded(outcome: dict[str, Any]) -> bool:
        result = outcome.get("result")
        return isinstance(result, dict) and result.get("status") == "succeeded"

    @staticmethod
    def _with_delegation_result(
        item: PreparedDelegation, delegation_result: dict[str, Any]
    ) -> dict[str, Any]:
        result = dict(item.outcome.get("result") or {})
        # The parent already has its own call arguments. Return only the stable child
        # identity, task identity/title, and completed result so a large task prompt
        # cannot crowd the synthesis out of the bounded tool message.
        result["structured_value"] = {
            "instance": {
                "id": item.child.instance.id,
                "name": item.child.instance.name,
                "title": item.child.instance.title,
            },
            "delegation": {
                "task": {"id": item.task.id, "title": item.task.title},
                "attachment_mode": "tool_subagent",
            },
            "delegation_result": delegation_result,
        }
        # Do not echo the broker envelope: it contains the original (potentially large)
        # task instructions already present in the assistant tool call.
        return {
            "decision": dict(item.outcome.get("decision") or {}),
            "result": result,
        }

    @staticmethod
    def _sanitize_spawn_failure(outcome: dict[str, Any]) -> dict[str, Any]:
        raw_result = outcome.get("result")
        if not isinstance(raw_result, dict):
            return {
                "decision": dict(outcome.get("decision") or {}),
                "result": None,
            }
        kept_fields = {
            "execution_id",
            "tool_call_id",
            "status",
            "error",
            "trust",
            "started_at",
            "completed_at",
            "duration_ms",
            "resource_usage",
        }
        return {
            "decision": dict(outcome.get("decision") or {}),
            "result": {key: value for key, value in raw_result.items() if key in kept_fields},
        }


__all__ = ["DelegationCoordinator"]
