from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any, Protocol

from punty.events.models import Actor, AggregateRef, EventAppend, EventEnvelope
from punty.ids import event_causation_id
from punty.store.executor import TransactionalStore, offload_in_transaction


class _Hub(Protocol):
    async def publish(self, event: EventEnvelope) -> None: ...


class SkillJournal(Protocol):
    @property
    def hub(self) -> _Hub: ...

    def append_sync(self, request: EventAppend) -> EventEnvelope: ...


class SkillEventEmitter:
    """Creates canonical event envelopes; callers own the surrounding transaction."""

    def __init__(self, journal: SkillJournal) -> None:
        self.journal = journal

    def append(
        self,
        event_kind: str,
        *,
        workspace_id: str,
        aggregate_type: str,
        aggregate_id: str,
        actor: Actor,
        payload: dict[str, Any],
        run_id: str | None = None,
        agent_instance_id: str | None = None,
        correlation_id: str | None = None,
        causation_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> EventEnvelope:
        return self.journal.append_sync(
            EventAppend(
                event_kind=event_kind,
                workspace_id=workspace_id,
                run_id=run_id,
                agent_instance_id=agent_instance_id,
                aggregate=AggregateRef(type=aggregate_type, id=aggregate_id),
                actor=actor,
                correlation_id=correlation_id,
                # Skill callers hold a general cause reference (a command id, a skill
                # invocation id). Only a canonical event id belongs on the envelope.
                causation_id=event_causation_id(causation_id),
                payload=payload,
                metadata=metadata or {},
            )
        )

    async def publish(self, events: EventEnvelope | Iterable[EventEnvelope]) -> None:
        values = [events] if isinstance(events, EventEnvelope) else events
        for event in values:
            await self.journal.hub.publish(event)

    async def commit_and_publish[T](
        self,
        store: TransactionalStore,
        work: Callable[[], tuple[T, EventEnvelope | list[EventEnvelope]]],
    ) -> T:
        """Run one transactional unit off the loop, then publish what it appended.

        Every Skill mutation shares a shape: open ``unit_of_work``, mutate, append
        the canonical event inside the same transaction, publish after it commits.
        Nine call sites repeated it, and converting each to its own offloaded
        closure would have repeated it nine more times.

        The unit is offloaded whole rather than per statement because
        ``SqlStore``'s transaction is thread-local: splitting it would give the
        mutation and its event separate transactions, so a Skill could change state
        with no event recording it — the one thing an event-sourced catalogue must
        never do. Publication stays out here, after the commit, because an observer
        must never see an event whose transaction has not landed.

        ``store`` is :class:`~punty.store.executor.TransactionalStore` rather than
        ``object`` so that passing the *repository* instead of its store -- every
        call site here reads ``self.repository.store`` -- is a type error rather
        than a boundary check that silently answers ``False``.
        """

        result, emitted = await offload_in_transaction(store, work)
        await self.publish(emitted)
        return result


__all__ = ["SkillEventEmitter", "SkillJournal"]
