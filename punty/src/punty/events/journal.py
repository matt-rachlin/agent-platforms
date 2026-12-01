from __future__ import annotations

import builtins

from punty.events import chain
from punty.events.hub import EventHub, EventObserver
from punty.events.models import EventAppend, EventEnvelope
from punty.events.vocabulary import EventVocabulary
from punty.store.base import SqlStore


class EventJournal:
    """Canonical, append-only, hash-chained event log.

    The journal validates the closed vocabulary and then delegates persistence
    to the store adapter, which appends the event and its outbox row inside one
    transaction. When the caller has already opened a
    ``store.unit_of_work()``, the append joins that transaction, so a state
    mutation and its event either both land or neither does.
    """

    def __init__(self, store: SqlStore, vocabulary: EventVocabulary, hub: EventHub) -> None:
        self.store = store
        self.vocabulary = vocabulary
        self.hub = hub

    def append_sync(self, request: EventAppend) -> EventEnvelope:
        self.vocabulary.validate(request.event_kind)
        return self.store.append_event(request)

    def bind_after_append_observer(self, observer: EventObserver) -> None:
        """Observe only envelopes published after their owning transaction commits."""

        self.hub.bind_after_append_observer(observer)

    async def append(self, request: EventAppend) -> EventEnvelope:
        """Append an event.

        .. warning::
           This is an ``async`` wrapper around a fully synchronous write: 73 call
           sites await it believing they yield, while every append blocks the loop
           for a database round trip. It is **deliberately still blocking**, and
           must stay that way until the fan-out checkpoint ordering below is made
           explicit.

           Offloading it (conditionally, so an append inside ``unit_of_work``
           still joins that transaction) is implemented and correct in isolation,
           but it breaks
           ``test_failed_branch_resumes_without_rerunning_successful_branches``:
           with appends actually yielding, resume replays a branch that had already
           completed, and the broker refuses because that branch's agent is
           terminal. The checkpoint's record of which branches finished is ordered
           only by the fact that appends never yield. See C5 in
           docs/implementation/PRODUCTION_HARDENING_AUDIT.md.

        This was an ``async`` wrapper around a fully synchronous write, which is
        worse than a plainly synchronous call: 73 call sites awaited it believing
        they were yielding, while every append blocked the loop for the duration of
        a database round trip.

        """

        event = self.append_sync(request)
        await self.hub.publish(event)
        return event

    def list(
        self,
        run_id: str,
        after_sequence: int = 0,
        limit: int = 500,
        kinds: set[str] | None = None,
    ) -> builtins.list[EventEnvelope]:
        return self.store.list_events(
            run_id, after_sequence=after_sequence, limit=limit, kinds=kinds
        )

    def latest_sequence(self, run_id: str) -> int:
        return self.store.latest_event_sequence(run_id)

    def latest_event_id(
        self,
        run_id: str,
        event_kind: str,
        turn_id: str | None = None,
        aggregate_id: str | None = None,
    ) -> str | None:
        """The ``evt_`` id of the most recent event of ``event_kind``, if any.

        This is the durable way to resolve a causation link: a process that restarted
        mid-run still finds the causing event instead of emitting a null cause.
        """

        event = self.store.latest_event_of_kind(
            run_id, event_kind, turn_id=turn_id, aggregate_id=aggregate_id
        )
        return None if event is None else event.event_id

    def list_workspace(
        self,
        workspace_id: str,
        after_global_sequence: int = 0,
        limit: int = 500,
        kinds: set[str] | None = None,
    ) -> builtins.list[EventEnvelope]:
        return self.store.list_workspace_events(
            workspace_id,
            after_global_sequence=after_global_sequence,
            limit=limit,
            kinds=kinds,
        )

    def latest_workspace_sequence(self, workspace_id: str) -> int:
        return self.store.latest_workspace_event_sequence(workspace_id)

    def list_workspace_scoped(
        self,
        workspace_id: str,
        after_sequence: int = 0,
        limit: int = 500,
        kinds: set[str] | None = None,
    ) -> builtins.list[EventEnvelope]:
        """The runless workspace chain only — see ``store.list_workspace_scoped_events``."""

        return self.store.list_workspace_scoped_events(
            workspace_id,
            after_sequence=after_sequence,
            limit=limit,
            kinds=kinds,
        )

    def latest_workspace_scoped_sequence(self, workspace_id: str) -> int:
        return self.store.latest_workspace_scoped_event_sequence(workspace_id)

    def verify_chain(self, run_id: str) -> tuple[bool, str | None]:
        return chain.verify_chain(self.list(run_id, limit=1_000_000))

    def verify_workspace_chain(self, workspace_id: str) -> tuple[bool, str | None]:
        """Verify the runless workspace-scoped hash chain.

        Workspace-scoped events (registry, policy, repository, trust) are chained
        independently of any run, so they need their own verifier; the run verifier
        never sees them.
        """

        return chain.verify_chain(self.list_workspace_scoped(workspace_id, limit=1_000_000))
