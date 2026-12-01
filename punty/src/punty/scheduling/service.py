from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from punty.agents.registry import AgentRegistry
from punty.control.service import ControlService
from punty.domain import MessageCreate, RunCreate, RunView
from punty.errors import Conflict
from punty.events.journal import EventJournal
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.ids import new_id
from punty.models.base import ModelCatalogEntry
from punty.models.gateway import ModelGateway
from punty.runtime.model_policy import resolve_model_policy
from punty.scheduling.models import (
    DailySchedule,
    IntervalSchedule,
    OnceSchedule,
    PendingScheduleDispatch,
    ScheduleClaim,
    ScheduleCreate,
    ScheduleStatus,
    ScheduleTiming,
    ScheduleUpdate,
    ScheduleView,
)
from punty.scheduling.recurrence import (
    format_instant,
    initial_next_run,
    parse_instant,
)
from punty.store.base import SqlStore
from punty.store.executor import offload, offload_in_transaction
from punty.time import utc_now
from punty.workspace.authority import require_active_trusted_workspace


class ScheduleService:
    """Validates schedule configuration and performs durable run handoff."""

    def __init__(
        self,
        store: SqlStore,
        journal: EventJournal,
        control: ControlService,
        agents: AgentRegistry,
        models: ModelGateway,
    ) -> None:
        self.store = store
        self.journal = journal
        self.control = control
        self.agents = agents
        self.models = models

    def list(self, workspace_id: str, *, include_archived: bool = False) -> list[ScheduleView]:
        return self.store.list_schedules(workspace_id, include_archived=include_archived)

    def get(self, schedule_id: str) -> ScheduleView:
        return self.store.get_schedule(schedule_id)

    async def _emit(
        self,
        kind: str,
        schedule: ScheduleView,
        payload: dict[str, Any],
    ) -> None:
        """Append a schedule authority event.

        A schedule decides when unattended work runs and under whose definition and
        model route, so pausing, repointing, or archiving one is an authority change.
        Without these events there is no answer to "who paused this schedule".
        """
        await self.journal.append(
            EventAppend(
                event_kind=kind,
                workspace_id=schedule.workspace_id,
                aggregate=AggregateRef(type="schedule", id=schedule.id),
                actor=Actor(type="operator", id="user_local"),
                payload=payload,
                correlation_id=new_id("corr"),
            )
        )

    @staticmethod
    def _schedule_payload(schedule: ScheduleView) -> dict[str, Any]:
        return {
            "schedule_id": schedule.id,
            "title": schedule.title,
            "mode": schedule.mode,
            "agent_definition_id": schedule.agent_definition_id,
            "model_profile": schedule.model_profile,
            "model_selection": schedule.model_selection,
            "budget_usd": schedule.budget_usd,
            "enabled": schedule.enabled,
            "status": schedule.status.value,
            "next_run_at": schedule.next_run_at,
            "version": schedule.version,
        }

    async def create(
        self,
        workspace_id: str,
        request: ScheduleCreate,
        *,
        now: datetime | None = None,
    ) -> ScheduleView:
        clock = now or utc_now()
        self._validate_workspace(workspace_id)
        self._validate_configuration(
            request.agent_definition_id,
            request.model_profile,
            request.model_selection,
        )
        timing = _canonical_timing(request.schedule)
        # Timing is validated whether or not the schedule starts enabled: persisting
        # a schedule that can never produce a next run just defers the failure to
        # whoever later flips the switch.
        first_run = initial_next_run(timing, clock)
        next_run_at = format_instant(first_run) if request.enabled else None
        schedule = self.store.create_schedule(
            workspace_id=workspace_id,
            title=request.title,
            prompt=request.prompt,
            mode=request.mode,
            agent_definition_id=request.agent_definition_id,
            model_profile=request.model_profile,
            model_selection=request.model_selection,
            budget_usd=request.budget_usd,
            enabled=request.enabled,
            schedule=timing,
            next_run_at=next_run_at,
        )
        await self._emit(
            "schedule.created",
            schedule,
            {**self._schedule_payload(schedule), "schedule": timing.model_dump(mode="json")},
        )
        return schedule

    async def update(
        self,
        schedule_id: str,
        request: ScheduleUpdate,
        *,
        now: datetime | None = None,
        emit_kind: str | None = "schedule.updated",
    ) -> ScheduleView:
        current = await offload(self.store.get_schedule, schedule_id)
        if current.status is ScheduleStatus.ARCHIVED:
            raise Conflict("Archived schedules cannot be edited; create a new schedule.")
        if not request.model_fields_set:
            return current
        fields = request.model_fields_set
        title = request.title if "title" in fields else current.title
        prompt = request.prompt if "prompt" in fields else current.prompt
        mode = request.mode if "mode" in fields else current.mode
        agent_definition_id = (
            request.agent_definition_id
            if "agent_definition_id" in fields
            else current.agent_definition_id
        )
        model_profile = (
            request.model_profile if "model_profile" in fields else current.model_profile
        )
        model_selection = (
            request.model_selection if "model_selection" in fields else current.model_selection
        )
        budget_usd = request.budget_usd if "budget_usd" in fields else current.budget_usd
        enabled = request.enabled if "enabled" in fields else current.enabled
        timing = (
            _canonical_timing(request.schedule)
            if "schedule" in fields and request.schedule is not None
            else current.schedule
        )
        # Pydantic rejects explicit null for all of these fields; the assertions
        # narrow their optional update types for mypy.
        assert title is not None
        assert prompt is not None
        assert mode is not None
        assert agent_definition_id is not None
        assert model_profile is not None
        assert budget_usd is not None
        assert enabled is not None
        self._validate_workspace(current.workspace_id)
        self._validate_configuration(
            agent_definition_id,
            model_profile,
            model_selection,
        )
        clock = now or utc_now()
        should_recalculate = (
            "schedule" in fields
            or ("enabled" in fields and enabled and not current.enabled)
            or (enabled and current.next_run_at is None)
        )
        if enabled:
            next_run_at = (
                format_instant(initial_next_run(timing, clock))
                if should_recalculate
                else current.next_run_at
            )
            status = ScheduleStatus.SCHEDULED
        else:
            next_run_at = None
            status = (
                current.status
                if current.status is ScheduleStatus.COMPLETED and timing == current.schedule
                else ScheduleStatus.PAUSED
            )
        updated = self.store.update_schedule(
            schedule_id=schedule_id,
            title=title,
            prompt=prompt,
            mode=mode,
            agent_definition_id=agent_definition_id,
            model_profile=model_profile,
            model_selection=model_selection,
            budget_usd=budget_usd,
            enabled=enabled,
            status=status,
            schedule=timing,
            next_run_at=next_run_at,
            expected_version=current.version,
        )
        if emit_kind is not None:
            await self._emit(
                emit_kind,
                updated,
                {
                    **self._schedule_payload(updated),
                    "schedule": timing.model_dump(mode="json"),
                    "previous_status": current.status.value,
                    "previous_enabled": current.enabled,
                    "changed_fields": sorted(fields),
                },
            )
        return updated

    async def set_enabled(
        self, schedule_id: str, enabled: bool, *, now: datetime | None = None
    ) -> ScheduleView:
        current = await offload(self.store.get_schedule, schedule_id)
        if current.status is ScheduleStatus.ARCHIVED:
            raise Conflict("Archived schedules cannot be enabled or disabled.")
        if current.enabled is enabled:
            return current
        return await self.update(
            schedule_id,
            ScheduleUpdate(enabled=enabled),
            now=now,
            emit_kind="schedule.enabled" if enabled else "schedule.disabled",
        )

    async def archive(self, schedule_id: str) -> ScheduleView:
        archived = self.store.archive_schedule(schedule_id)
        await self._emit("schedule.archived", archived, self._schedule_payload(archived))
        return archived

    async def materialize_claim(
        self,
        claim: ScheduleClaim,
        *,
        now: datetime | None = None,
    ) -> PendingScheduleDispatch:
        schedule = self.store.get_schedule(claim.schedule.id)
        self._validate_workspace(schedule.workspace_id)
        definition = self._validate_configuration(
            schedule.agent_definition_id,
            schedule.model_profile,
            schedule.model_selection,
        )
        correlation_id = new_id("corr")
        # Whole-body offload: the run row and its run.created event must commit
        # together, and the transaction carrying them is thread-local.
        run, event = await offload_in_transaction(
            self.store,
            self._materialize_claim_atomically,
            claim,
            schedule,
            definition,
            correlation_id,
            now or utc_now(),
        )
        await self.journal.hub.publish(event)
        return PendingScheduleDispatch(
            occurrence_id=claim.occurrence_id,
            schedule=await offload(self.store.get_schedule, schedule.id),
            run_id=run.id,
        )

    def _materialize_claim_atomically(
        self,
        claim: ScheduleClaim,
        schedule: ScheduleView,
        definition: dict[str, Any],
        correlation_id: str,
        handed_off_at: datetime,
    ) -> tuple[RunView, Any]:
        """Synchronous body of :meth:`materialize_claim`; one thread, one transaction."""

        event: Any
        with self.store.unit_of_work():
            run = self.store.materialize_schedule_claim(
                claim,
                root_agent=str(definition["name"]),
                handed_off_at=handed_off_at,
            )
            event = self.journal.append_sync(
                EventAppend(
                    event_kind="run.created",
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    aggregate=AggregateRef(type="run", id=run.id),
                    actor=Actor(type="system", id="scheduler"),
                    payload={
                        **run.model_dump(mode="json"),
                        "schedule_id": schedule.id,
                        "schedule_occurrence_id": claim.occurrence_id,
                        "scheduled_for": claim.scheduled_for,
                    },
                    correlation_id=correlation_id,
                )
            )
        return run, event

    async def dispatch(self, pending: PendingScheduleDispatch) -> RunView | None:
        if not self.store.begin_schedule_dispatch(pending.occurrence_id, pending.run_id):
            return None
        error: str | None = None
        try:
            await self.control.send_message(
                pending.run_id,
                MessageCreate(
                    content=pending.schedule.prompt,
                    mode=pending.schedule.mode,
                ),
            )
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            self.store.finish_schedule_dispatch(pending.occurrence_id, error=error)
        return await offload(self.store.get_run, pending.run_id)

    async def run_now(self, schedule_id: str) -> RunView:
        schedule = await offload(self.store.get_schedule, schedule_id)
        if schedule.status is ScheduleStatus.ARCHIVED:
            raise Conflict("Archived schedules cannot be run.")
        self._validate_workspace(schedule.workspace_id)
        definition = self._validate_configuration(
            schedule.agent_definition_id,
            schedule.model_profile,
            schedule.model_selection,
        )
        ran_at = format_instant(utc_now())
        run: RunView | None = None
        await self._emit(
            "schedule.run_requested",
            schedule,
            {**self._schedule_payload(schedule), "trigger": "manual", "requested_at": ran_at},
        )
        try:
            run = await self.control.create_run(
                schedule.workspace_id,
                RunCreate(
                    title=schedule.title,
                    root_agent=str(definition["name"]),
                    root_agent_definition_id=schedule.agent_definition_id,
                    model_profile=schedule.model_profile,
                    budget_usd=schedule.budget_usd,
                ),
            )
            if schedule.model_selection:
                run = await self.control.update_run_model_profile(
                    run.id,
                    schedule.model_profile,
                    schedule.model_selection,
                )
            await self.control.send_message(
                run.id,
                MessageCreate(content=schedule.prompt, mode=schedule.mode),
            )
        except Exception as exc:
            self.store.record_manual_schedule_run(
                schedule.id,
                run_id=run.id if run else None,
                error=f"{type(exc).__name__}: {exc}",
                ran_at=ran_at,
            )
            raise
        self.store.record_manual_schedule_run(
            schedule.id,
            run_id=run.id,
            error=None,
            ran_at=ran_at,
        )
        return run

    def _validate_workspace(self, workspace_id: str) -> None:
        require_active_trusted_workspace(
            self.store,
            workspace_id,
            operation="scheduled execution",
        )

    def _validate_configuration(
        self,
        agent_definition_id: str,
        model_profile: str,
        model_selection: str | None,
    ) -> dict[str, Any]:
        definition = self.agents.get(agent_definition_id)
        if definition.get("status", "active") != "active":
            raise ValueError("The scheduled root agent definition must be active")
        available = [
            entry for entry in self.models.list_catalog() if entry.enabled and entry.healthy
        ]
        self._validate_model_route(
            available,
            model_profile,
            model_selection,
            label="Scheduled run",
        )
        effective = resolve_model_policy(
            definition,
            run_profile=model_profile,
            run_selection=model_selection,
        )
        if (effective.profile, effective.selection) != (model_profile, model_selection):
            self._validate_model_route(
                available,
                effective.profile,
                effective.selection,
                label="Root agent override",
            )
        return definition

    @staticmethod
    def _validate_model_route(
        available: Sequence[ModelCatalogEntry],
        model_profile: str,
        model_selection: str | None,
        *,
        label: str,
    ) -> None:
        if model_selection:
            selected = next(
                (
                    entry
                    for entry in available
                    if f"{entry.provider}:{entry.model}" == model_selection
                ),
                None,
            )
            if selected is None:
                raise ValueError(f"{label} model is unknown or unavailable: {model_selection}")
            if model_profile not in selected.profiles:
                raise ValueError(
                    f"{label} model {model_selection} does not support profile {model_profile}"
                )
        elif not any(model_profile in entry.profiles for entry in available):
            raise ValueError(f"{label} profile is unknown or unavailable: {model_profile}")


def _canonical_timing(schedule: ScheduleTiming) -> ScheduleTiming:
    if isinstance(schedule, OnceSchedule):
        return schedule.model_copy(
            update={"run_at": format_instant(parse_instant(schedule.run_at))}
        )
    if isinstance(schedule, IntervalSchedule) and schedule.start_at is not None:
        return schedule.model_copy(
            update={"start_at": format_instant(parse_instant(schedule.start_at))}
        )
    if isinstance(schedule, DailySchedule):
        return schedule
    return schedule


__all__ = ["ScheduleService"]
