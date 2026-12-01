from __future__ import annotations

from punty.domain import AgentMessageCreate, AgentMessageView
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.ids import event_causation_id, new_id
from punty.store.base import SqlStore

# NOTE: the store reads in ``send`` are deliberately NOT offloaded to the store
# executor. ``LangGraphRuntime._run_branch`` calls this as a branch's final step,
# and a yield point here lets a failing sibling's exception propagate before this
# branch's graph write is checkpointed — so a completed branch is re-dispatched on
# resume. Measured: offloading three reads here alone reopens
# ``test_failed_branch_resumes_without_rerunning_successful_branches``, and
# reverting them alone closes it. The idempotency guard in
# ``_completed_branch_result`` keeps the replay harmless, but re-dispatching work
# that already finished is not free. See C5 and C7 in
# docs/implementation/PRODUCTION_HARDENING_AUDIT.md.


class AgentMessageBus:
    """Durable local adapter for semantic agent messages.

    Delivery is stored separately from graph state and the canonical event journal. The
    production NATS adapter may wake consumers, but PostgreSQL remains the authoritative
    mailbox record.
    """

    def __init__(self, store: SqlStore, journal: EventJournal) -> None:
        self.store = store
        self.journal = journal

    async def send(self, request: AgentMessageCreate) -> AgentMessageView:
        run = self.store.get_run(request.run_id)
        sender = self.store.get_agent_instance(request.sender_agent_instance_id)
        if sender.run_id != run.id:
            raise ValueError("sender agent does not belong to the run")
        if request.recipient_agent_instance_id:
            recipient = self.store.get_agent_instance(request.recipient_agent_instance_id)
            if recipient.run_id != run.id:
                raise ValueError("recipient agent does not belong to the run")
        correlation_id = request.correlation_id or new_id("corr")
        message = self.store.create_agent_message(
            workspace_id=run.workspace_id,
            run_id=run.id,
            task_id=request.task_id,
            sender_agent_instance_id=request.sender_agent_instance_id,
            recipient_agent_instance_id=request.recipient_agent_instance_id,
            message_type=request.message_type,
            content=request.content,
            refs=request.refs,
            correlation_id=correlation_id,
            causation_id=request.causation_id,
        )
        sent_event = await self.journal.append(
            EventAppend(
                event_kind="agent.message_sent",
                workspace_id=run.workspace_id,
                run_id=run.id,
                task_id=request.task_id,
                agent_instance_id=request.sender_agent_instance_id,
                aggregate=AggregateRef(type="agent_message", id=message.id),
                actor=Actor(type="agent", id=request.sender_agent_instance_id),
                payload=message.model_dump(mode="json"),
                correlation_id=correlation_id,
                causation_id=event_causation_id(request.causation_id),
            )
        )
        delivered = self.store.deliver_agent_message(message.id)
        await self.journal.append(
            EventAppend(
                event_kind="agent.message_delivered",
                workspace_id=run.workspace_id,
                run_id=run.id,
                task_id=request.task_id,
                agent_instance_id=request.recipient_agent_instance_id,
                aggregate=AggregateRef(type="agent_message", id=message.id),
                actor=Actor(type="system", id="agent_message_bus"),
                payload={
                    "recipient_agent_instance_id": request.recipient_agent_instance_id,
                    "message_type": request.message_type,
                    "agent_message_id": message.id,
                },
                # Delivery is caused by the send *event*, not by the msg_ aggregate: the
                # message id is already the aggregate id and is now also in the payload.
                correlation_id=correlation_id,
                causation_id=sent_event.event_id,
            )
        )
        return delivered

    def list_run(self, run_id: str) -> list[AgentMessageView]:
        return self.store.list_agent_messages(run_id)

    def mailbox(self, run_id: str, agent_instance_id: str) -> list[AgentMessageView]:
        return self.store.list_agent_messages(run_id, agent_instance_id)
