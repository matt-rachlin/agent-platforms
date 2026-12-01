from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar

from punty.events.models import EventEnvelope

EventObserver = Callable[[EventEnvelope], Awaitable[None]]

_logger = logging.getLogger(__name__)


class EventHub:
    """In-process wake-up/fan-out adapter used by demo mode.

    Canonical truth remains in the event journal. The hub only wakes SSE readers.
    Production replaces this adapter with NATS JetStream.
    """

    def __init__(self) -> None:
        # Keyed by run id and workspace key — unbounded input. These previously had no
        # eviction at all, so every run that ever emitted an event left a Condition and
        # an int behind for the lifetime of the process. Eviction is least-recently-used
        # and skips any key with a live waiter, because dropping a Condition someone is
        # waiting on would strand that waiter until its timeout.
        self._conditions: dict[str, asyncio.Condition] = {}
        self._latest: dict[str, int] = {}
        self._waiters: dict[str, int] = {}
        self._after_append_observer: EventObserver | None = None
        self._observer_depth: ContextVar[int] = ContextVar(
            f"event_observer_depth_{id(self)}", default=0
        )
        self._observer_tasks: set[asyncio.Task[None]] = set()
        self._observed_event_ids: dict[str, None] = {}
        self._observer_failures = 0
        self._last_observer_error_type: str | None = None
        self._observer_closing = False

    def bind_after_append_observer(self, observer: EventObserver) -> None:
        """Bind the single post-commit observer fan-out for this process."""

        if self._observer_closing:
            raise RuntimeError("EventHub observers are closing")
        self._after_append_observer = observer

    async def publish(self, event: EventEnvelope) -> None:
        if event.run_id is not None:
            await self._notify(event.run_id, event.sequence)
        await self._notify(self.workspace_key(event.workspace_id), event.global_sequence)
        self._schedule_after_append(event)

    def _schedule_after_append(self, event: EventEnvelope) -> None:
        observer = self._after_append_observer
        if observer is None or self._observer_closing or event.event_id in self._observed_event_ids:
            return
        # Publishing the same envelope twice must not execute Hook actions twice. The
        # bounded cache is process-local wake-up state, not canonical authority.
        self._observed_event_ids[event.event_id] = None
        if len(self._observed_event_ids) > 10_000:
            self._observed_event_ids.pop(next(iter(self._observed_event_ids)))
        if self._observer_depth.get() > 0:
            return
        task = asyncio.create_task(
            self._observe_after_append(observer, event),
            name=f"event-after-append-{event.event_id}",
        )
        self._observer_tasks.add(task)
        task.add_done_callback(self._observer_tasks.discard)

    async def _observe_after_append(
        self,
        observer: EventObserver,
        event: EventEnvelope,
    ) -> None:
        token = self._observer_depth.set(self._observer_depth.get() + 1)
        try:
            await observer(event)
        except Exception as exc:  # noqa: BLE001 - observers cannot fail the append
            self._observer_failures += 1
            self._last_observer_error_type = type(exc).__name__
            # A counter and an exception class name cannot be acted on. The event id
            # and traceback are what let an operator find which append tripped a Hook
            # observer; without them a failing observer is invisible in production.
            _logger.exception(
                "event observer failed",
                extra={
                    "event_id": event.event_id,
                    "event_kind": event.event_kind,
                    "workspace_id": event.workspace_id,
                    "run_id": event.run_id,
                    "observer_failures": self._observer_failures,
                },
            )
        finally:
            self._observer_depth.reset(token)

    async def drain_observers(self) -> None:
        """Testing/shutdown barrier for the currently scheduled observer batch."""

        while self._observer_tasks:
            batch = tuple(self._observer_tasks)
            await asyncio.gather(*batch, return_exceptions=True)
            # Explicitly retire the awaited snapshot. Already-completed tasks can
            # make gather return without yielding to their done callbacks, and a
            # callback-only removal loop would then starve forever.
            self._observer_tasks.difference_update(batch)

    async def close_observers(self, *, timeout_seconds: float = 5.0) -> None:
        """Stop accepting observer work, then drain or cancel the current batch."""

        self._observer_closing = True
        if not self._observer_tasks:
            return
        drain = asyncio.create_task(self.drain_observers(), name="event-observer-drain")
        _done, pending = await asyncio.wait(
            (drain,),
            timeout=max(0.0, timeout_seconds),
        )
        if not pending:
            return
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
        pending_observers = tuple(self._observer_tasks)
        for task in pending_observers:
            task.cancel()
        if pending_observers:
            await asyncio.gather(*pending_observers, return_exceptions=True)

    def observer_health(self) -> dict[str, object]:
        return {
            "configured": self._after_append_observer is not None,
            "pending": len(self._observer_tasks),
            "failures": self._observer_failures,
            "last_error_type": self._last_observer_error_type,
            "closing": self._observer_closing,
        }

    #: Distinct wake-up keys retained. A key is one run or one workspace; anything
    #: beyond this is cold by definition, and its sequence is recoverable from the
    #: journal, which is the only authority here.
    MAX_TRACKED_KEYS = 4_096

    def _touch(self, key: str) -> asyncio.Condition:
        """Fetch or create a key's condition, refreshing its recency."""

        condition = self._conditions.pop(key, None)
        if condition is None:
            condition = asyncio.Condition()
        # Reinsertion moves the key to the newest position of the insertion order.
        self._conditions[key] = condition
        self._latest[key] = self._latest.pop(key, 0)
        self._evict_cold_keys()
        return condition

    def _evict_cold_keys(self) -> None:
        for key in list(self._conditions):
            if len(self._conditions) <= self.MAX_TRACKED_KEYS:
                return
            if self._waiters.get(key):
                # Someone is parked on this condition; evicting it would strand them.
                continue
            del self._conditions[key]
            self._latest.pop(key, None)

    async def _notify(self, key: str, sequence: int) -> None:
        condition = self._touch(key)
        async with condition:
            self._latest[key] = max(self._latest.get(key, 0), sequence)
            condition.notify_all()

    @staticmethod
    def workspace_key(workspace_id: str) -> str:
        return f"workspace:{workspace_id}"

    async def wait_workspace(
        self,
        workspace_id: str,
        after_global_sequence: int,
        timeout: float = 15.0,
    ) -> bool:
        return await self.wait(
            self.workspace_key(workspace_id),
            after_global_sequence,
            timeout,
        )

    async def wait(self, key: str, after_sequence: int, timeout: float = 15.0) -> bool:
        if self._latest.get(key, 0) > after_sequence:
            return True
        # Registered *before* the condition is fetched. Touching first would let the
        # eviction inside _touch drop this very key, after which _notify would create a
        # fresh Condition and wake nobody: this waiter would sleep until its timeout
        # despite the event it asked for having arrived.
        self._waiters[key] = self._waiters.get(key, 0) + 1
        try:
            condition = self._touch(key)
            async with condition:
                await asyncio.wait_for(
                    condition.wait_for(lambda: self._latest.get(key, 0) > after_sequence),
                    timeout=timeout,
                )
            return True
        except TimeoutError:
            return False
        finally:
            remaining = self._waiters.get(key, 1) - 1
            if remaining > 0:
                self._waiters[key] = remaining
            else:
                self._waiters.pop(key, None)
