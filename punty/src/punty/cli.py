from __future__ import annotations

import argparse
import json
import sys

from punty.api.app import build_state
from punty.config import get_settings
from punty.observability import configure_logging
from punty.system.doctor import collect_doctor_report, format_doctor_report


def main(argv: list[str] | None = None) -> int:
    # The CLI is a second process entry point; without this its diagnostics would go
    # to an unconfigured root logger while the API's went through the real handler.
    # Command output itself stays on stdout, so logs and results remain separable.
    configure_logging(get_settings().log_level)
    parser = argparse.ArgumentParser(prog="punty")
    sub = parser.add_subparsers(dest="command", required=True)
    doctor = sub.add_parser("doctor", help="Inspect local system and harness adapters")
    doctor.add_argument("--json", action="store_true", dest="as_json")
    sub.add_parser("seed", help="Seed definitions and demo data")
    database = sub.add_parser("db", help="Authority-store schema management")
    database_sub = database.add_subparsers(dest="db_command", required=True)
    upgrade = database_sub.add_parser("upgrade", help="Apply Alembic migrations (PostgreSQL only)")
    upgrade.add_argument("--revision", default="head")
    downgrade = database_sub.add_parser("downgrade", help="Revert to an earlier revision")
    downgrade.add_argument("revision")
    database_sub.add_parser("current", help="Print the applied Alembic revision")
    projector = sub.add_parser("project", help="Drain the event outbox into the read models")
    projector.add_argument(
        "--rebuild", action="store_true", help="Reproject everything from the journal"
    )
    outbox = sub.add_parser("outbox", help="Transactional outbox inspection and repair")
    outbox_sub = outbox.add_subparsers(dest="outbox_command", required=True)
    outbox_sub.add_parser("status", help="Report per-consumer delivery progress and lag")
    outbox_sub.add_parser(
        "reconcile",
        help="Discharge aggregate outbox rows every registered consumer already delivered",
    )
    memory = sub.add_parser("memory", help="Derived memory index management")
    memory_sub = memory.add_subparsers(dest="memory_command", required=True)
    reindex = memory_sub.add_parser(
        "reindex", help="Rebuild the derived LanceDB memory index from the authority store"
    )
    reindex.add_argument("--workspace", default=None, help="Limit the rebuild to one workspace")
    index_status = memory_sub.add_parser(
        "index-status", help="Report derived-index health and staleness"
    )
    index_status.add_argument("--workspace", default=None, help="Limit the report to one workspace")
    args = parser.parse_args(argv)
    if args.command == "db":
        return _database_command(args)
    if args.command == "project":
        return _project_command(args)
    if args.command == "memory":
        return _memory_command(args)
    if args.command == "outbox":
        return _outbox_command(args)
    if args.command == "doctor":
        report = collect_doctor_report()
        print(json.dumps(report, indent=2) if args.as_json else format_doctor_report(report))
        return 0 if report["summary"]["required_ok"] else 1
    if args.command == "seed":
        import asyncio

        state = build_state()

        async def seed() -> None:
            result = await state.control.seed_demo()
            run_id = result["run"].id
            for _ in range(200):
                if state.store.list_approvals(run_id=run_id) or state.store.get_run(
                    run_id
                ).state.value in {"completed", "failed"}:
                    break
                await asyncio.sleep(0.025)
            print(f"demo data seeded: run={run_id} state={state.store.get_run(run_id).state.value}")

        asyncio.run(seed())
        return 0
    return 2


def _database_command(args: argparse.Namespace) -> int:
    from punty.config import get_settings
    from punty.store.factory import is_postgres_url

    settings = get_settings()
    if not is_postgres_url(settings.db_url):
        print(
            "PUNTY_DB_URL is a SQLite URL; the SQLite adapter creates its schema on open. "
            "Point PUNTY_DB_URL at PostgreSQL to use Alembic.",
            file=sys.stderr,
        )
        return 2
    from punty.store.postgres import current_revision, downgrade_migrations, run_migrations

    if args.db_command == "upgrade":
        run_migrations(settings.db_url, args.revision)
    elif args.db_command == "downgrade":
        downgrade_migrations(settings.db_url, args.revision)
    print(
        json.dumps(
            {"database": settings.database_display, "revision": current_revision(settings.db_url)}
        )
    )
    return 0


def _memory_command(args: argparse.Namespace) -> int:
    """Rebuild or inspect the derived memory index.

    LanceDB is derived from the authority store: it may be discarded, lost, or arrive
    late (``LANCEDB_URI`` set after memories already exist). Both of those leave the
    index divergent until it is rebuilt from SQL, which is what this command does.
    """

    from punty.config import get_settings
    from punty.memory.lance import LanceMemoryIndex
    from punty.memory.store import MemoryStore
    from punty.store.factory import create_store

    settings = get_settings()
    store = create_store(settings)
    try:
        memory = MemoryStore(store, LanceMemoryIndex(settings.lancedb_uri))
        if args.memory_command == "reindex":
            result = memory.rebuild_index(args.workspace)
            result["health"] = memory.index_health(args.workspace)
            print(json.dumps(result, indent=2))
            return 0 if result.get("rebuilt") or not settings.lancedb_uri else 1
        health = memory.index_health(args.workspace)
        print(json.dumps(health, indent=2))
        return 0 if not health.get("stale") else 1
    finally:
        close = getattr(store, "close", None)
        if close is not None:
            close()


def _outbox_command(args: argparse.Namespace) -> int:
    """Report or repair outbox bookkeeping.

    Backlog is a per-consumer property: ``status`` reads ``outbox_consumers`` /
    ``outbox_deliveries``, which is what an alarm should watch. The aggregate
    ``event_outbox.state`` column is derived from those and could be stranded
    ``pending`` by a concurrent-discharge write skew; ``reconcile`` repairs rows
    left behind by that defect and is a no-op on a healthy database.
    """
    from punty.config import get_settings
    from punty.store.factory import create_store

    store = create_store(get_settings())
    try:
        if args.outbox_command == "reconcile":
            print(json.dumps({"rows_discharged": store.reconcile_outbox_discharge()}, indent=2))
            return 0
        statuses = [
            {
                "consumer": status.consumer,
                "last_global_sequence": status.last_global_sequence,
                "pending": status.pending,
                "failed_attempts": status.failed_attempts,
                "lease_owner": status.lease_owner,
                "updated_at": status.updated_at,
            }
            for status in store.outbox_consumer_status()
        ]
        print(json.dumps({"consumers": statuses}, indent=2))
        return 0
    finally:
        close = getattr(store, "close", None)
        if close is not None:
            close()


def _project_command(args: argparse.Namespace) -> int:
    from punty.config import get_settings
    from punty.store.factory import create_store
    from punty.store.projector import ProjectorLeaseUnavailable, ReadModelProjector

    store = create_store(get_settings())
    projector = ReadModelProjector(store)
    try:
        try:
            projected = projector.rebuild() if args.rebuild else projector.drain()
        except ProjectorLeaseUnavailable as refusal:
            # A rebuild deletes every projection row before it writes any, so it
            # refuses to run underneath a live API projector rather than delete that
            # projector's work from under it. That refusal is the command working,
            # not crashing: an operator gets the reason and the current holder on one
            # line of stderr and a non-zero status, instead of a traceback that reads
            # like a bug in the tool. The status matters most here -- a repair script
            # that only checks for a crash cannot otherwise tell "rebuilt" from
            # "did not run".
            print(f"punty project --rebuild: {refusal}", file=sys.stderr)
            return 1
    finally:
        # Hand the consumer back, or a running API service would back off from
        # projecting until this command's lease expired. Owner-scoped in the store,
        # so the refusal path above cannot evict the holder it just deferred to.
        store.release_consumer_lease(projector.name, projector.owner)
        # In the `finally` because the early return above skips anything after it,
        # which would leak this command's connection on exactly the path an
        # operator retries in a loop.
        close = getattr(store, "close", None)
        if close is not None:
            close()
    print(
        json.dumps({"mode": "rebuild" if args.rebuild else "drain", "events_projected": projected})
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
