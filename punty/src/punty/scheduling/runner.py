from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

from punty.scheduling.service import ScheduleService
from punty.store.base import SqlStore
from punty.time import utc_now

logger = logging.getLogger(__name__)


class ScheduleRunner:
    """Small server-side poller over durable schedule occurrence leases."""

    def __init__(
        self,
        store: SqlStore,
        service: ScheduleService,
        *,
        enabled: bool = True,
        poll_seconds: float = 1.0,
        batch_size: int = 25,
        claim_lease_seconds: float = 300.0,
    ) -> None:
        self.store = store
        self.service = service
        self.enabled = enabled
        self.poll_seconds = max(0.1, poll_seconds)
        self.batch_size = max(1, batch_size)
        self.claim_lease_seconds = max(1.0, claim_lease_seconds)
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if not self.enabled or self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="schedule-runner")

    async def close(self) -> None:
        task = self._task
        if task is None:
            return
        self._stop.set()
        try:
            await asyncio.wait_for(task, timeout=10.0)
        except TimeoutError:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        finally:
            self._task = None

    async def run_due_once(self) -> int:
        dispatched = 0
        # A process may have committed the run handoff and stopped before dispatch.
        # Those records are safe to resume because the at-most-once boundary is the
        # subsequent run_created -> dispatching compare-and-set.
        for pending in self.store.list_pending_schedule_dispatches(self.batch_size):
            try:
                if await self.service.dispatch(pending) is not None:
                    dispatched += 1
            except Exception:  # noqa: BLE001 - durable row records the actual failure
                logger.exception("Scheduled run dispatch failed", extra={"run_id": pending.run_id})

        remaining = max(0, self.batch_size - dispatched)
        if remaining == 0:
            return dispatched
        claims = self.store.claim_due_schedules(
            utc_now(),
            limit=remaining,
            stale_after_seconds=self.claim_lease_seconds,
        )
        for claim in claims:
            try:
                pending = await self.service.materialize_claim(claim)
                if await self.service.dispatch(pending) is not None:
                    dispatched += 1
            except Exception as exc:  # noqa: BLE001 - keep poller alive; state is durable
                self.store.fail_schedule_claim(
                    claim,
                    f"{type(exc).__name__}: {exc}",
                )
                logger.exception(
                    "Scheduled occurrence handoff failed",
                    extra={"schedule_id": claim.schedule.id},
                )
        return dispatched

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.run_due_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a single bad definition cannot kill scheduling
                logger.exception("Schedule polling cycle failed")
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self.poll_seconds)


__all__ = ["ScheduleRunner"]
