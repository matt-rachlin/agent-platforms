"""One-off repair for runs that went terminal before the unwind existed.

This is deliberately *not* wired into startup. Rewriting recorded history as a silent
side effect of booting a service is how an operator loses the ability to tell a repair
from a real transition, so the repair is an explicit command, reports every row it
touches, and defaults to reporting without writing.

It is idempotent: it only ever moves a participant that is currently non-terminal, and
a second run over a repaired store finds nothing to do.

Every change is journalled. These ``task.*``/``agent.instance_*`` events land *after*
their run's terminal event, which normal operation forbids -- that is precisely why
they carry ``"reconciliation": true`` in the payload and a ``system:reconciliation``
actor. A consumer can tell them apart from lifecycle events at a glance, and the
alternative (mutating state rows with no journal record at all) would leave the repair
invisible.

Usage::

    python -m punty.control.reconcile            # report only
    python -m punty.control.reconcile --apply    # write the repair
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field

from punty.control.run_termination import (
    leaked_runs,
    non_terminal_participants,
    resolve_run_participants,
)
from punty.events.journal import EventJournal
from punty.events.models import Actor
from punty.ids import new_id
from punty.store.base import SqlStore

RECONCILIATION_ACTOR = Actor(type="system", id="reconciliation")

REASON = "reconciliation: the run reached a terminal state before its participants were resolved"


@dataclass
class RunRepair:
    run_id: str
    run_state: str
    run_updated_at: str
    task_ids: list[str] = field(default_factory=list)
    agent_instance_ids: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "run_state": self.run_state,
            "run_updated_at": self.run_updated_at,
            "tasks": self.task_ids,
            "agent_instances": self.agent_instance_ids,
        }


@dataclass
class ReconciliationReport:
    applied: bool
    repairs: list[RunRepair] = field(default_factory=list)

    @property
    def run_count(self) -> int:
        return len(self.repairs)

    @property
    def task_count(self) -> int:
        return sum(len(repair.task_ids) for repair in self.repairs)

    @property
    def agent_count(self) -> int:
        return sum(len(repair.agent_instance_ids) for repair in self.repairs)

    def as_dict(self) -> dict[str, object]:
        return {
            "applied": self.applied,
            "runs": self.run_count,
            "tasks": self.task_count,
            "agent_instances": self.agent_count,
            "repairs": [repair.as_dict() for repair in self.repairs],
        }


async def reconcile_terminal_runs(
    store: SqlStore,
    journal: EventJournal,
    *,
    apply: bool = False,
    workspace_ids: Sequence[str] | None = None,
) -> ReconciliationReport:
    """Resolve participants left behind by terminal runs.

    With ``apply=False`` nothing is written; the report describes exactly what would
    change. Each participant inherits the outcome its run's terminal state implies, the
    same mapping normal termination uses, so a repaired row is indistinguishable from
    one that had been resolved at the time.
    """

    report = ReconciliationReport(applied=apply)
    for run in leaked_runs(store, workspace_ids):
        tasks, agents = non_terminal_participants(store, run.id)
        repair = RunRepair(
            run_id=run.id,
            run_state=run.state.value,
            run_updated_at=run.updated_at,
        )
        if not apply:
            repair.task_ids = [task.id for task in tasks]
            repair.agent_instance_ids = [agent.id for agent in agents]
            report.repairs.append(repair)
            continue
        changed_tasks, changed_agents = await resolve_run_participants(
            store,
            journal,
            run,
            run.state,
            correlation_id=new_id("corr"),
            actor=RECONCILIATION_ACTOR,
            reason=REASON,
        )
        repair.task_ids = changed_tasks
        repair.agent_instance_ids = changed_agents
        report.repairs.append(repair)
    return report


def _build_report(apply: bool, workspace_ids: Sequence[str] | None) -> ReconciliationReport:
    """Open only the store and journal.

    Deliberately not ``build_state``: that constructs hooks, registries and a runtime,
    and seeds rows on first use. A repair command must not have side effects beyond the
    repair it reports.
    """

    from punty.config import get_settings
    from punty.events.hub import EventHub
    from punty.events.vocabulary import EventVocabulary
    from punty.store.factory import create_store

    settings = get_settings()
    store = create_store(settings)
    journal = EventJournal(
        store,
        EventVocabulary(settings.schema_dir / "event-vocabulary.json"),
        EventHub(),
    )
    return asyncio.run(
        reconcile_terminal_runs(store, journal, apply=apply, workspace_ids=workspace_ids)
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m punty.control.reconcile",
        description=(
            "Resolve tasks and agent instances left non-terminal by a terminal run. "
            "Reports without writing unless --apply is given."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write the repair; without this the command only reports",
    )
    parser.add_argument(
        "--workspace",
        action="append",
        dest="workspaces",
        help="limit to this workspace id (repeatable); default is every workspace",
    )
    args = parser.parse_args(argv)

    report = _build_report(args.apply, args.workspaces)
    print(json.dumps(report.as_dict(), indent=2))
    if not args.apply and report.run_count:
        print(
            f"\n{report.run_count} run(s) would be repaired "
            f"({report.task_count} task(s), {report.agent_count} agent instance(s)). "
            "Re-run with --apply to write it.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":  # pragma: no cover - operator entry point
    raise SystemExit(main())
