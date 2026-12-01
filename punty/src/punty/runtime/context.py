from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from punty.domain import AgentMessageCreate, AgentMessageView, ReasoningEffort
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend, EventEnvelope
from punty.hooks.enforcement import require_hook_continuation
from punty.hooks.langchain_adapter import LangChainHookAdapter
from punty.hooks.models import HookInvocationContext
from punty.messaging.service import AgentMessageBus
from punty.models.base import ModelRequest, ModelResponse
from punty.models.gateway import ModelGateway
from punty.policy.models import GrantSet
from punty.tools.broker import ToolBroker
from punty.tools.models import ToolRequest


class RunCancelled(Exception):
    """Raised inside a node when the operator has requested cancellation."""

    def __init__(self, run_id: str) -> None:
        super().__init__(f"run {run_id} was cancelled")
        self.run_id = run_id


class CancellationToken:
    """Cooperative, hierarchical cancellation.

    The control plane sets the token; nodes poll it at their own boundaries. Nothing is
    force-killed from inside the graph — termination of execution jobs stays with the
    execution manager.
    """

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self._cancelled = False
        self._reason: str | None = None

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @property
    def reason(self) -> str | None:
        return self._reason

    def cancel(self, reason: str = "operator requested cancellation") -> None:
        self._cancelled = True
        self._reason = reason

    def child(self) -> CancellationToken:
        """A child token can never outlive the parent's cancelled state."""
        token = CancellationToken(self.run_id)
        if self._cancelled:
            token.cancel(self._reason or "parent cancelled")
        return token

    def raise_if_cancelled(self) -> None:
        if self._cancelled:
            raise RunCancelled(self.run_id)


class EventEmitter:
    """Narrow event-append facade handed to nodes.

    A node cannot reach the journal, the store, or the hub directly; it can only append
    a canonical event already stamped with this context's correlation identifiers.
    """

    def __init__(
        self,
        journal: EventJournal,
        *,
        workspace_id: str,
        run_id: str,
        correlation_id: str,
        turn_id: str | None = None,
        causation_id: str | None = None,
    ) -> None:
        self._journal = journal
        self.workspace_id = workspace_id
        self.run_id = run_id
        self.correlation_id = correlation_id
        self.turn_id = turn_id
        # The default cause for everything this emitter appends — normally the
        # ``turn.started`` event of the turn the node is running inside. Without it a
        # whole turn's worth of events is grouped by correlation but has no traversable
        # parent, so causal traversal dead-ends at the first hop.
        self.causation_id = causation_id

    async def emit(
        self,
        event_kind: str,
        *,
        aggregate: AggregateRef,
        actor: Actor,
        payload: dict[str, Any] | None = None,
        task_id: str | None = None,
        agent_instance_id: str | None = None,
        causation_id: str | None = None,
    ) -> EventEnvelope:
        return await self._journal.append(
            EventAppend(
                event_kind=event_kind,
                workspace_id=self.workspace_id,
                run_id=self.run_id,
                turn_id=self.turn_id,
                task_id=task_id,
                agent_instance_id=agent_instance_id,
                aggregate=aggregate,
                actor=actor,
                payload=payload or {},
                correlation_id=self.correlation_id,
                causation_id=causation_id or self.causation_id,
            )
        )

    def scoped(
        self,
        *,
        turn_id: str | None = None,
        correlation_id: str | None = None,
        causation_id: str | None = None,
    ) -> EventEmitter:
        return EventEmitter(
            self._journal,
            workspace_id=self.workspace_id,
            run_id=self.run_id,
            correlation_id=correlation_id or self.correlation_id,
            turn_id=turn_id if turn_id is not None else self.turn_id,
            causation_id=causation_id if causation_id is not None else self.causation_id,
        )


class ModelClient:
    """Gateway-only model access. No provider object is ever exposed to a node."""

    def __init__(
        self,
        gateway: ModelGateway,
        correlation_id: str,
        hooks: LangChainHookAdapter | None = None,
    ) -> None:
        self._gateway = gateway
        self._correlation_id = correlation_id
        self._hooks = hooks

    async def invoke(self, request: ModelRequest) -> ModelResponse:
        hooks = self._hooks
        context = self._hook_context(
            request,
            {
                "request_id": request.request_id,
                "profile": request.profile,
                "message_count": len(request.messages),
                "message_roles": [message.role for message in request.messages],
                "tool_count": len(request.tools),
                "tool_names": [
                    str(tool.get("function", {}).get("name", ""))
                    for tool in request.tools
                    if isinstance(tool, dict)
                ],
                "requirements": request.requirements.model_dump(mode="json"),
                "reasoning_effort": request.reasoning_effort,
            },
        )
        if hooks is not None:
            require_hook_continuation(
                await hooks.before_model(context),
                operation="model invocation",
            )
        try:
            response = await self._gateway.invoke(request, self._correlation_id)
        except Exception as error:
            if hooks is not None:
                require_hook_continuation(
                    await hooks.on_model_error(context, error),
                    operation="model invocation error handling",
                )
            raise
        if hooks is not None:
            require_hook_continuation(
                await hooks.after_model(
                    context.model_copy(
                        update={
                            "payload": {
                                "request_id": response.request_id,
                                "provider": response.provider,
                                "model": response.model,
                                "finish_reason": response.finish_reason,
                                "latency_ms": response.latency_ms,
                                "tool_call_count": len(response.tool_calls),
                                "usage": response.usage.model_dump(mode="json"),
                            }
                        }
                    )
                ),
                operation="model invocation completion",
            )
        return response

    def _hook_context(
        self,
        request: ModelRequest,
        payload: dict[str, Any],
    ) -> HookInvocationContext:
        return HookInvocationContext(
            workspace_id=request.workspace_id,
            run_id=request.run_id,
            agent_instance_id=request.agent_instance_id,
            payload=payload,
            actor_type="agent",
            actor_id=request.agent_instance_id,
            correlation_id=self._correlation_id,
            causation_id=request.request_id,
        )


class ToolClient:
    """Capability-broker-only tool access, bound to one agent's effective grants."""

    def __init__(self, broker: ToolBroker, grants: GrantSet) -> None:
        self._broker = broker
        self._grants = grants

    async def invoke(self, request: ToolRequest) -> dict[str, Any]:
        outcome: dict[str, Any] = await self._broker.invoke(request, self._grants)
        return outcome


class MailboxClient:
    def __init__(self, bus: AgentMessageBus) -> None:
        self._bus = bus

    async def send(self, message: AgentMessageCreate) -> AgentMessageView:
        return await self._bus.send(message)

    def inbox(self, run_id: str, agent_instance_id: str) -> list[AgentMessageView]:
        return self._bus.mailbox(run_id, agent_instance_id)


@dataclass(frozen=True, slots=True)
class PuntyRuntimeContext:
    """The typed context a node receives (specification 04 section 5).

    Every field is either an identifier or a narrow client. There is no store handle,
    no provider handle, no host handle, and the manifest is immutable.
    """

    workspace_id: str
    run_id: str
    correlation_id: str
    agent_instance_id: str
    grants: GrantSet
    emit: EventEmitter
    models: ModelClient
    tools: ToolClient
    mailbox: MailboxClient
    cancellation: CancellationToken
    manifest: Mapping[str, Any]
    turn_id: str | None = None
    task_id: str | None = None
    team_instance_id: str | None = None
    thread_id: str | None = None
    reasoning_effort: ReasoningEffort | None = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    @staticmethod
    def freeze(manifest: dict[str, Any]) -> Mapping[str, Any]:
        return MappingProxyType(dict(manifest))
