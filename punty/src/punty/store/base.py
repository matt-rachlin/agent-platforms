"""Backend-independent authority store.

``SqlStore`` owns every statement whose semantics must be identical on SQLite
and PostgreSQL. Subclasses supply only what genuinely differs: connection
management, parameter style, JSON parameter binding, identity generation for
``events.global_sequence``, chain serialisation, and schema creation.

Everything that touches correctness of the durable authority — optimistic
version checks, hash-chain construction, and the transactional outbox — lives
here exactly once, so the two adapters cannot drift.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, ClassVar

from pydantic import TypeAdapter

from punty.control.lifecycle_states import (
    expected_states,
    require_agent_transition,
    require_run_transition,
)
from punty.control.task_state import require_task_transition
from punty.domain import (
    AgentInstanceView,
    AgentMessageView,
    AgentState,
    ApprovalState,
    ApprovalView,
    ArtifactView,
    MessageState,
    RunState,
    RunView,
    TaskState,
    TaskView,
    TeamInstanceView,
    TeamState,
    WorkspaceState,
    WorkspaceTrustState,
    WorkspaceView,
)
from punty.errors import Conflict, NotFound, PolicyDenied
from punty.events import chain
from punty.events.models import EventAppend, EventEnvelope
from punty.ids import new_id
from punty.scheduling.models import (
    PendingScheduleDispatch,
    ScheduleClaim,
    ScheduleStatus,
    ScheduleTiming,
    ScheduleView,
)
from punty.scheduling.recurrence import (
    format_instant,
    next_after_claim,
    parse_instant,
)
from punty.store import conformance
from punty.time import iso_now
from punty.tools.models import (
    McpServerCreate,
    McpServerUpdate,
    McpServerView,
    ToolConnectionCreate,
    ToolConnectionUpdate,
    ToolConnectionView,
    ToolHealth,
    ToolInvocationView,
    ToolManifest,
    ToolPackageCreate,
    ToolPackageUpdate,
    ToolPackageView,
)

Connection = Any
Row = Mapping[str, Any]

_logger = logging.getLogger(__name__)

OUTBOX_PENDING = "pending"
OUTBOX_PUBLISHED = "published"
OUTBOX_FAILED = "failed"

#: Subject prefix for the outbox relay. The NATS milestone consumes these
#: subjects; the in-process projector consumes the same events through its own
#: delivery rows, never through the relay's.
OUTBOX_TOPIC_PREFIX = "harness.events"

#: Canonical outbox consumer names. Each one has its own delivery rows and its own
#: cursor, so neither can starve the other.
OUTBOX_CONSUMER_READ_MODELS = "read_models"
OUTBOX_CONSUMER_NATS_RELAY = "nats_relay"

_SCHEDULE_TIMING_ADAPTER: TypeAdapter[ScheduleTiming] = TypeAdapter(ScheduleTiming)


#: Call sites already reported by :func:`_warn_unguarded_state_write`, so a hot
#: loop reports once rather than once per iteration.
_UNGUARDED_STATE_WRITE_SITES: set[tuple[str, int]] = set()


def forget_unguarded_state_writes() -> None:
    """Empty the report-once registry. For tests and long-lived supervisors."""
    _UNGUARDED_STATE_WRITE_SITES.clear()


def _caller_outside_store() -> tuple[str, int, str]:
    """Locate the first frame outside this module.

    ``logging``'s own ``stacklevel=`` would find the same frame, but only after
    deciding to emit; the location is needed *before* that, to decide whether this
    site has already been reported. ``sys._getframe`` is what ``logging`` uses for
    the same job and is O(1) per hop.
    """
    frame: Any = sys._getframe(1)
    while frame is not None and frame.f_code.co_filename == __file__:
        frame = frame.f_back
    if frame is None:  # pragma: no cover - the store is never the outermost frame
        return ("<unknown>", 0, "<unknown>")
    return (frame.f_code.co_filename, frame.f_lineno, frame.f_code.co_qualname)


def _warn_unguarded_state_write(entity: str, requested: StrEnum) -> None:
    """Report a lifecycle write that named no expected state.

    An unguarded write can no longer corrupt a terminal outcome -- the transition
    table is applied either way -- but it is still a read-decide-write with no
    compare-and-set, so a caller that lost a race overwrites the winner with a
    legal-but-wrong state and never finds out. Passing ``expected=`` is the fix;
    until every call site has, the ones that have not are named here, once each,
    rather than being silently equivalent to the guarded form.
    """

    filename, lineno, qualname = _caller_outside_store()
    if (filename, lineno) in _UNGUARDED_STATE_WRITE_SITES:
        return
    _UNGUARDED_STATE_WRITE_SITES.add((filename, lineno))
    _logger.warning(
        "unguarded %s state write to %s at %s:%d (%s): pass expected= so a lost race "
        "is reported instead of clobbering the winner",
        entity,
        requested.value,
        filename,
        lineno,
        qualname,
    )


def dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def loads(value: Any, default: Any) -> Any:
    """Decode a JSON column that may arrive as text (SQLite) or native (jsonb)."""
    if value is None or value == "":
        return default
    if isinstance(value, str | bytes | bytearray):
        return json.loads(value)
    return value


@dataclass(frozen=True, slots=True)
class OutboxRecord:
    id: str
    event_id: str
    global_sequence: int
    event_kind: str
    topic: str
    workspace_id: str
    run_id: str | None
    envelope: dict[str, Any]
    state: str
    attempts: int
    created_at: str
    published_at: str | None
    last_error: str | None

    def to_envelope(self) -> EventEnvelope:
        return EventEnvelope.model_validate(self.envelope)


@dataclass(frozen=True, slots=True)
class ConsumerStatus:
    """Durable progress of one outbox consumer."""

    consumer: str
    last_global_sequence: int
    pending: int
    failed_attempts: int
    lease_owner: str | None
    lease_expires_at: str | None
    updated_at: str


@dataclass(frozen=True, slots=True)
class CheckpointRecord:
    thread_id: str
    checkpoint_ns: str
    checkpoint_id: str
    parent_checkpoint_id: str | None
    run_id: str | None
    workspace_id: str | None
    serializer: str
    checkpoint: str
    metadata: dict[str, Any]
    created_at: str


@dataclass(frozen=True, slots=True)
class CheckpointWriteRecord:
    thread_id: str
    checkpoint_ns: str
    checkpoint_id: str
    task_id: str
    task_path: str
    idx: int
    channel: str
    serializer: str
    value: str


@dataclass(slots=True)
class UnitOfWork:
    """Handle for an open write transaction.

    Any store call made inside ``with store.unit_of_work():`` — including
    ``EventJournal.append_sync`` and therefore the outbox insert — joins this
    same transaction and commits or rolls back with it.
    """

    store: SqlStore
    connection: Connection
    events: list[EventEnvelope] = field(default_factory=list)


class _TransactionLocal(threading.local):
    def __init__(self) -> None:
        self.connection: Connection | None = None
        self.unit: UnitOfWork | None = None


class SqlStore(ABC):
    """Shared authority-store implementation over a DB-API 2 connection."""

    paramstyle: ClassVar[str] = "qmark"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tx = _TransactionLocal()

    # Backend hooks ----------------------------------------------------------------
    @abstractmethod
    def _open_write_connection(self) -> Connection: ...

    @abstractmethod
    def _open_read_connection(self) -> Connection: ...

    @abstractmethod
    def _release(self, connection: Connection, *, write: bool) -> None: ...

    @abstractmethod
    def _begin(self, connection: Connection) -> None: ...

    @abstractmethod
    def _insert_event_row(
        self, connection: Connection, statement: str, params: tuple[Any, ...]
    ) -> int:
        """Insert one events row and return its assigned ``global_sequence``."""

    @abstractmethod
    def initialize(self) -> None:
        """Create or migrate the schema."""

    @abstractmethod
    def reset(self) -> None:
        """Drop all harness data and recreate an empty schema."""

    @abstractmethod
    def live_columns(self) -> dict[str, tuple[str, ...]]:
        """Return ``{table: (column, ...)}`` as the live database actually is."""

    def schema_drift(self) -> conformance.SchemaDrift:
        """Compare the live database against the canonical ``schema.sql``."""
        return conformance.compare(self.live_columns())

    def assert_schema_conformance(self, target: str = "database") -> conformance.SchemaDrift:
        """Fail closed when the live database is missing canonical structure.

        A missing column is not a degraded mode: every ``SELECT *`` read of that
        table raises, so the service would answer with scattered 500s instead of
        one legible startup failure. Extra columns are logged, not fatal — an
        operator may be mid-upgrade or sharing the database with another tenant.
        Set ``PUNTY_ALLOW_SCHEMA_DRIFT=true`` to downgrade the failure to a log
        line while a repair is being prepared.
        """
        drift = self.schema_drift()
        if drift.unexpected_columns:
            _logger.warning("schema has columns absent from schema.sql: %s", drift.describe())
        if drift.fatal:
            error = conformance.SchemaDriftError(drift, target)
            if os.getenv("PUNTY_ALLOW_SCHEMA_DRIFT", "").strip().lower() in {
                "1",
                "true",
                "yes",
            }:
                _logger.error("%s (continuing: PUNTY_ALLOW_SCHEMA_DRIFT is set)", error)
            else:
                raise error
        return drift

    def _lock_event_chain(
        self, connection: Connection, workspace_id: str, run_id: str | None
    ) -> None:
        """Serialise concurrent appends to one hash chain. SQLite needs no extra lock."""
        return None

    def _write_guard(self) -> Any:
        """Serialise every write. See :meth:`_read_guard` for what that costs a test."""
        return self._lock

    def _read_guard(self) -> Any:
        """Serialise every read too -- and note what this means for the test suite.

        Both guards are the same process-wide ``RLock``, so under the SQLite
        adapter no two store calls can overlap, in production or in a test. The
        PostgreSQL adapter replaces both with a no-op guard.

        The consequence is a blind spot, measured rather than assumed: the same
        three-way concurrent ``create_task`` yields ordinals ``[1, 2, 2]`` under
        SQLite and ``[1, 1, 1]`` under PostgreSQL, and a cancelled-run TOCTOU that
        reproduces under PostgreSQL cannot be provoked at all under SQLite,
        because the sleeping read holds this lock and blocks the concurrent write.
        ``tests/conftest.py`` pins ``PUNTY_DB_URL`` to SQLite for the fixture
        behind nearly the whole non-live suite.

        So: a green SQLite suite is not evidence about concurrency. Any test that
        gates a concurrency-sensitive change belongs on the ``any_store`` fixture,
        which runs it against both adapters --
        ``tests/test_lifecycle_state_machine.py`` is the worked example.
        """
        return self._lock

    def json_param(self, value: Any) -> Any:
        """Bind a JSON parameter in whatever form the driver requires."""
        return dumps(value)

    # SQL helpers ------------------------------------------------------------------
    def sql(self, statement: str) -> str:
        """Translate the canonical ``?`` parameter style for this backend."""
        if self.paramstyle == "qmark":
            return statement
        return statement.replace("%", "%%").replace("?", "%s")

    def execute(self, connection: Connection, statement: str, params: Iterable[Any] = ()) -> Any:
        return connection.execute(self.sql(statement), tuple(params))

    def fetchone(
        self, connection: Connection, statement: str, params: Iterable[Any] = ()
    ) -> Row | None:
        row = self.execute(connection, statement, params).fetchone()
        return None if row is None else row

    def fetchall(
        self, connection: Connection, statement: str, params: Iterable[Any] = ()
    ) -> list[Row]:
        return list(self.execute(connection, statement, params).fetchall())

    # Transactions -----------------------------------------------------------------
    @contextmanager
    def transaction(self) -> Iterator[Connection]:
        """Open (or join) a write transaction.

        Re-entrant on purpose: a nested call joins the outer transaction rather
        than opening a second one, which is what makes a state mutation and its
        outbox row commit together.
        """
        if self._tx.connection is not None:
            yield self._tx.connection
            return
        with self._write_guard():
            connection = self._open_write_connection()
            self._tx.connection = connection
            try:
                self._begin(connection)
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            finally:
                self._tx.connection = None
                self._tx.unit = None
                self._release(connection, write=True)

    @contextmanager
    def read_connection(self) -> Iterator[Connection]:
        if self._tx.connection is not None:
            yield self._tx.connection
            return
        with self._read_guard():
            connection = self._open_read_connection()
            try:
                yield connection
            finally:
                self._release(connection, write=False)

    @contextmanager
    def unit_of_work(self) -> Iterator[UnitOfWork]:
        """Group mutations and event appends into one atomic commit."""
        outermost = self._tx.connection is None
        with self.transaction() as connection:
            if not outermost and self._tx.unit is not None:
                yield self._tx.unit
                return
            unit = UnitOfWork(store=self, connection=connection)
            self._tx.unit = unit
            yield unit

    @property
    def in_transaction(self) -> bool:
        return self._tx.connection is not None

    def _record_event(self, event: EventEnvelope) -> None:
        if self._tx.unit is not None:
            self._tx.unit.events.append(event)

    # Lifecycle state transitions --------------------------------------------------
    def _apply_state_transition[StateT: StrEnum](
        self,
        *,
        table: str,
        entity: str,
        row_id: str,
        requested: StateT,
        parse: Callable[[Any], StateT],
        validate: Callable[[StateT, StateT], StateT],
        expected: StateT | Iterable[StateT] | None,
        expected_version: int | None,
        strict: bool,
        assignments: str = "",
        assignment_params: tuple[Any, ...] = (),
    ) -> bool:
        """Compare-and-set one lifecycle state column. Returns whether it applied.

        Three things happen here that no caller can forget to do:

        * the current state is read **under the row lock**, inside the same
          transaction as the UPDATE (``FOR UPDATE`` on PostgreSQL, ``BEGIN
          IMMEDIATE`` plus the process lock on SQLite), so the read-decide-write
          sequence is atomic against every other writer on both adapters;
        * ``validate`` applies the transition table, so an illegal edge -- most
          importantly any rewrite of a terminal outcome -- is refused even when the
          caller passed no ``expected``;
        * the UPDATE itself is conditional on the state *and* version that were
          observed, so if the row somehow moved anyway the write does not land.

        ``expected`` closes the caller's own window: a call site that read a state,
        awaited something, and then wrote passes the set it believed the row was in.
        ``strict`` chooses how a lost race is reported -- ``Conflict`` for
        ``update_*_state``, ``False`` for the ``try_update_*_state`` variants that
        want to treat losing as a no-op.
        """

        allowed = expected_states(expected)
        if allowed is None:
            _warn_unguarded_state_write(entity, requested)
        with self.transaction() as conn:
            row = self.fetchone(
                conn,
                f"SELECT state, version FROM {table} WHERE id=?" + self._for_update_clause(),
                (row_id,),
            )
            if row is None:
                raise NotFound(entity, row_id)
            current = parse(row["state"])
            current_version = int(row["version"])
            if expected_version is not None and current_version != expected_version:
                if not strict:
                    return False
                raise Conflict(
                    f"{entity.capitalize()} version is {current_version}; "
                    f"expected {expected_version}."
                )
            if allowed is not None and current not in allowed:
                if not strict:
                    return False
                raise Conflict(
                    f"{entity.capitalize()} {row_id} is {current.value}; the write expected "
                    + " or ".join(sorted(state.value for state in allowed))
                    + " and has therefore lost the race to another writer."
                )
            validate(current, requested)
            result = self.execute(
                conn,
                f"UPDATE {table} SET state=?{assignments}, version=version+1, updated_at=? "
                "WHERE id=? AND state=? AND version=?",
                (
                    requested.value,
                    *assignment_params,
                    iso_now(),
                    row_id,
                    current.value,
                    current_version,
                ),
            )
            if result.rowcount != 1:  # pragma: no cover - the row is locked above
                raise Conflict(
                    f"{entity.capitalize()} {row_id} changed inside its own locked "
                    "transaction; refusing the write."
                )
        return True

    # Workspaces -----------------------------------------------------------------
    def create_workspace(
        self,
        name: str,
        root_path: str,
        workspace_id: str | None = None,
        *,
        trust_state: WorkspaceTrustState = WorkspaceTrustState.TRUSTED,
        trust_evidence: dict[str, Any] | None = None,
    ) -> WorkspaceView:
        workspace_id = workspace_id or new_id("ws")
        now = iso_now()
        if trust_evidence is None and trust_state is WorkspaceTrustState.TRUSTED:
            # Direct authority-store callers have deliberately requested a trusted
            # workspace. Persist that fact so a future startup can distinguish the
            # creation from legacy rows that acquired only a migration default.
            trust_evidence = {
                "source": "authority_api",
                "git_activation_confirmed": True,
            }
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO workspaces(
                   id,name,root_path,state,trust_state,trust_evidence_json,trusted_at,
                   version,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    workspace_id,
                    name,
                    root_path,
                    WorkspaceState.ACTIVE.value,
                    trust_state.value,
                    self.json_param(trust_evidence or {}),
                    now if trust_state is WorkspaceTrustState.TRUSTED else None,
                    1,
                    now,
                    now,
                ),
            )
        return self.get_workspace(workspace_id)

    def list_workspaces(self) -> list[WorkspaceView]:
        with self.read_connection() as conn:
            rows = self.fetchall(conn, "SELECT * FROM workspaces ORDER BY created_at")
        return [self._workspace(row) for row in rows]

    def get_workspace(self, workspace_id: str) -> WorkspaceView:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT * FROM workspaces WHERE id=?", (workspace_id,))
        if row is None:
            raise NotFound("workspace", workspace_id)
        return self._workspace(row)

    def update_workspace(
        self,
        workspace_id: str,
        *,
        name: str | None = None,
        state: WorkspaceState | None = None,
    ) -> WorkspaceView:
        """Rename, archive, or restore a workspace without deleting its authority data."""

        current = self.get_workspace(workspace_id)
        next_name = name.strip() if name is not None else current.name
        if not next_name:
            raise ValueError("workspace name cannot be empty")
        next_state = state or current.state
        now = iso_now()
        with self.transaction() as conn:
            cursor = self.execute(
                conn,
                """UPDATE workspaces
                   SET name=?,state=?,version=version+1,updated_at=?
                   WHERE id=? AND version=?""",
                (next_name, next_state.value, now, workspace_id, current.version),
            )
            if cursor.rowcount != 1:
                raise Conflict("workspace was updated concurrently")
        return self.get_workspace(workspace_id)

    def update_workspace_trust(
        self,
        workspace_id: str,
        trust_state: WorkspaceTrustState,
        evidence: dict[str, Any],
    ) -> WorkspaceView:
        current = self.get_workspace(workspace_id)
        now = iso_now()
        with self.transaction() as conn:
            cursor = self.execute(
                conn,
                """UPDATE workspaces
                   SET trust_state=?,trust_evidence_json=?,trusted_at=?,
                       version=version+1,updated_at=?
                   WHERE id=? AND version=?""",
                (
                    trust_state.value,
                    self.json_param(evidence),
                    now if trust_state is WorkspaceTrustState.TRUSTED else None,
                    now,
                    workspace_id,
                    current.version,
                ),
            )
            if cursor.rowcount != 1:
                raise Conflict("workspace trust was updated concurrently")
        return self.get_workspace(workspace_id)

    @staticmethod
    def _workspace(row: Row) -> WorkspaceView:
        return WorkspaceView(
            id=row["id"],
            name=row["name"],
            root_path=row["root_path"],
            state=WorkspaceState(row["state"]),
            trust_state=WorkspaceTrustState(row["trust_state"]),
            trust_evidence=dict(loads(row["trust_evidence_json"], {})),
            trusted_at=row["trusted_at"],
            version=int(row["version"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # Schedules ------------------------------------------------------------------
    def create_schedule(
        self,
        *,
        workspace_id: str,
        title: str,
        prompt: str,
        mode: str,
        agent_definition_id: str,
        model_profile: str,
        model_selection: str | None,
        budget_usd: float,
        enabled: bool,
        schedule: ScheduleTiming,
        next_run_at: str | None,
        schedule_id: str | None = None,
    ) -> ScheduleView:
        self.get_workspace(workspace_id)
        self.get_agent_definition(agent_definition_id)
        schedule_id = schedule_id or new_id("schedule")
        now = iso_now()
        status = ScheduleStatus.SCHEDULED if enabled else ScheduleStatus.PAUSED
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO schedules(
                id,workspace_id,title,prompt,mode,agent_definition_id,model_profile,
                model_selection,budget_usd,enabled,status,schedule_json,next_run_at,
                version,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    schedule_id,
                    workspace_id,
                    title,
                    prompt,
                    mode,
                    agent_definition_id,
                    model_profile,
                    model_selection,
                    budget_usd,
                    enabled,
                    status.value,
                    self.json_param(schedule.model_dump(mode="json")),
                    next_run_at,
                    1,
                    now,
                    now,
                ),
            )
        return self.get_schedule(schedule_id)

    def list_schedules(
        self, workspace_id: str, *, include_archived: bool = False
    ) -> list[ScheduleView]:
        self.get_workspace(workspace_id)
        with self.read_connection() as conn:
            if include_archived:
                rows = self.fetchall(
                    conn,
                    "SELECT * FROM schedules WHERE workspace_id=? ORDER BY created_at DESC",
                    (workspace_id,),
                )
            else:
                rows = self.fetchall(
                    conn,
                    "SELECT * FROM schedules WHERE workspace_id=? AND status<>? "
                    "ORDER BY created_at DESC",
                    (workspace_id, ScheduleStatus.ARCHIVED.value),
                )
        return [self._schedule(row) for row in rows]

    def get_schedule(self, schedule_id: str) -> ScheduleView:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT * FROM schedules WHERE id=?", (schedule_id,))
        if row is None:
            raise NotFound("schedule", schedule_id)
        return self._schedule(row)

    def update_schedule(
        self,
        *,
        schedule_id: str,
        title: str,
        prompt: str,
        mode: str,
        agent_definition_id: str,
        model_profile: str,
        model_selection: str | None,
        budget_usd: float,
        enabled: bool,
        status: ScheduleStatus,
        schedule: ScheduleTiming,
        next_run_at: str | None,
        expected_version: int,
    ) -> ScheduleView:
        self.get_agent_definition(agent_definition_id)
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE schedules SET
                title=?,prompt=?,mode=?,agent_definition_id=?,model_profile=?,
                model_selection=?,budget_usd=?,enabled=?,status=?,schedule_json=?,
                next_run_at=?,claim_token=NULL,claimed_at=NULL,last_error=NULL,
                archived_at=NULL,version=version+1,updated_at=?
                WHERE id=? AND version=? AND status<>?""",
                (
                    title,
                    prompt,
                    mode,
                    agent_definition_id,
                    model_profile,
                    model_selection,
                    budget_usd,
                    enabled,
                    status.value,
                    self.json_param(schedule.model_dump(mode="json")),
                    next_run_at,
                    iso_now(),
                    schedule_id,
                    expected_version,
                    ScheduleStatus.ARCHIVED.value,
                ),
            )
            if result.rowcount != 1:
                current = self.fetchone(
                    conn, "SELECT version,status FROM schedules WHERE id=?", (schedule_id,)
                )
                if current is None:
                    raise NotFound("schedule", schedule_id)
                if current["status"] == ScheduleStatus.ARCHIVED.value:
                    raise Conflict("Archived schedules cannot be edited; create a new schedule.")
                raise Conflict(
                    f"Schedule version is {int(current['version'])}; expected {expected_version}."
                )
            cancellable_states = ["claimed"] if enabled else ["claimed", "run_created"]
            for occurrence_state in cancellable_states:
                self.execute(
                    conn,
                    """UPDATE schedule_occurrences SET state=?,error=?,updated_at=?
                    WHERE schedule_id=? AND state=?""",
                    (
                        "cancelled",
                        "schedule configuration changed before dispatch",
                        iso_now(),
                        schedule_id,
                        occurrence_state,
                    ),
                )
        return self.get_schedule(schedule_id)

    def archive_schedule(self, schedule_id: str) -> ScheduleView:
        now = iso_now()
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE schedules SET enabled=?,status=?,next_run_at=NULL,
                claim_token=NULL,claimed_at=NULL,archived_at=?,version=version+1,updated_at=?
                WHERE id=? AND status<>?""",
                (
                    False,
                    ScheduleStatus.ARCHIVED.value,
                    now,
                    now,
                    schedule_id,
                    ScheduleStatus.ARCHIVED.value,
                ),
            )
            if result.rowcount != 1:
                current = self.fetchone(conn, "SELECT id FROM schedules WHERE id=?", (schedule_id,))
                if current is None:
                    raise NotFound("schedule", schedule_id)
            for occurrence_state in ("claimed", "run_created"):
                self.execute(
                    conn,
                    """UPDATE schedule_occurrences SET state=?,error=?,updated_at=?
                    WHERE schedule_id=? AND state=?""",
                    (
                        "cancelled",
                        "schedule archived before dispatch",
                        now,
                        schedule_id,
                        occurrence_state,
                    ),
                )
        return self.get_schedule(schedule_id)

    def claim_due_schedules(
        self,
        now: datetime,
        *,
        limit: int = 25,
        stale_after_seconds: float = 300.0,
    ) -> list[ScheduleClaim]:
        """Lease due occurrences without consuming them.

        ``(schedule_id, scheduled_for)`` is the durable idempotency key. A stale
        lease can be reclaimed while the schedule still points at that occurrence.
        The schedule advances only when :meth:`materialize_schedule_claim` creates
        the corresponding run in the same transaction.
        """

        if limit < 1:
            return []
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("scheduler clock must be timezone-aware")
        now_utc = now.astimezone(UTC)
        now_text = format_instant(now_utc)
        stale_before = format_instant(now_utc - timedelta(seconds=stale_after_seconds))
        claimed: list[ScheduleClaim] = []
        with self.transaction() as conn:
            rows = self.fetchall(
                conn,
                """SELECT * FROM schedules
                WHERE enabled=? AND status=? AND next_run_at IS NOT NULL AND next_run_at<=?
                AND (claim_token IS NULL OR claimed_at IS NULL OR claimed_at<=?)
                AND EXISTS(
                  SELECT 1 FROM workspaces w
                  WHERE w.id=schedules.workspace_id AND w.state=? AND w.trust_state=?
                )
                ORDER BY next_run_at,id LIMIT ?"""
                + self._skip_locked_clause(),
                (
                    True,
                    ScheduleStatus.SCHEDULED.value,
                    now_text,
                    stale_before,
                    WorkspaceState.ACTIVE.value,
                    WorkspaceTrustState.TRUSTED.value,
                    limit,
                ),
            )
            for row in rows:
                scheduled_for = str(row["next_run_at"])
                token = new_id("claim")
                occurrence = self.fetchone(
                    conn,
                    """SELECT * FROM schedule_occurrences
                    WHERE schedule_id=? AND scheduled_for=?""",
                    (row["id"], scheduled_for),
                )
                if occurrence is None:
                    occurrence_id = new_id("occurrence")
                    self.execute(
                        conn,
                        """INSERT INTO schedule_occurrences(
                        id,schedule_id,scheduled_for,state,claim_token,claimed_at,created_at,updated_at
                        ) VALUES(?,?,?,?,?,?,?,?)""",
                        (
                            occurrence_id,
                            row["id"],
                            scheduled_for,
                            "claimed",
                            token,
                            now_text,
                            now_text,
                            now_text,
                        ),
                    )
                elif occurrence["state"] == "claimed" and (
                    occurrence["claimed_at"] is None
                    or str(occurrence["claimed_at"]) <= stale_before
                ):
                    occurrence_id = str(occurrence["id"])
                    reclaimed = self.execute(
                        conn,
                        """UPDATE schedule_occurrences SET claim_token=?,claimed_at=?,updated_at=?
                        WHERE id=? AND state=? AND (claimed_at IS NULL OR claimed_at<=?)""",
                        (token, now_text, now_text, occurrence_id, "claimed", stale_before),
                    )
                    if reclaimed.rowcount != 1:
                        continue
                else:
                    continue
                scheduled = self.execute(
                    conn,
                    """UPDATE schedules SET claim_token=?,claimed_at=?,version=version+1,updated_at=?
                    WHERE id=? AND version=? AND next_run_at=? AND enabled=? AND status=?""",
                    (
                        token,
                        now_text,
                        now_text,
                        row["id"],
                        int(row["version"]),
                        scheduled_for,
                        True,
                        ScheduleStatus.SCHEDULED.value,
                    ),
                )
                if scheduled.rowcount != 1:
                    self.execute(
                        conn,
                        "UPDATE schedule_occurrences SET state=?,updated_at=? WHERE id=? AND claim_token=?",
                        ("cancelled", now_text, occurrence_id, token),
                    )
                    continue
                updated = self.fetchone(conn, "SELECT * FROM schedules WHERE id=?", (row["id"],))
                if updated is None:  # pragma: no cover - protected by foreign key
                    continue
                claimed.append(
                    ScheduleClaim(
                        schedule=self._schedule(updated),
                        occurrence_id=occurrence_id,
                        claim_token=token,
                        scheduled_for=scheduled_for,
                    )
                )
        return claimed

    def materialize_schedule_claim(
        self,
        claim: ScheduleClaim,
        *,
        root_agent: str,
        handed_off_at: datetime,
        run_id: str | None = None,
    ) -> RunView:
        """Atomically turn a leased occurrence into a durable run and advance it."""

        handed_at = format_instant(handed_off_at)
        with self.transaction() as conn:
            schedule_row = self.fetchone(
                conn,
                "SELECT * FROM schedules WHERE id=?" + self._for_update_clause(),
                (claim.schedule.id,),
            )
            occurrence = self.fetchone(
                conn,
                "SELECT * FROM schedule_occurrences WHERE id=?" + self._for_update_clause(),
                (claim.occurrence_id,),
            )
            if schedule_row is None or occurrence is None:
                raise Conflict("The scheduled occurrence no longer exists.")
            workspace_row = self.fetchone(
                conn,
                "SELECT state,trust_state FROM workspaces WHERE id=?" + self._for_update_clause(),
                (schedule_row["workspace_id"],),
            )
            if (
                workspace_row is None
                or workspace_row["state"] != WorkspaceState.ACTIVE.value
                or workspace_row["trust_state"] != WorkspaceTrustState.TRUSTED.value
            ):
                raise Conflict("Schedules require a currently active and trusted workspace.")
            definition_row = self.fetchone(
                conn,
                "SELECT status FROM agent_definitions WHERE id=?" + self._for_update_clause(),
                (schedule_row["agent_definition_id"],),
            )
            if definition_row is None or definition_row["status"] != "active":
                raise Conflict("The scheduled root agent definition is no longer active.")
            if (
                schedule_row["status"] != ScheduleStatus.SCHEDULED.value
                or not bool(schedule_row["enabled"])
                or schedule_row["claim_token"] != claim.claim_token
                or schedule_row["next_run_at"] != claim.scheduled_for
                or occurrence["state"] != "claimed"
                or occurrence["claim_token"] != claim.claim_token
            ):
                raise Conflict("The scheduled occurrence claim is no longer active.")

            timing = _SCHEDULE_TIMING_ADAPTER.validate_python(
                loads(schedule_row["schedule_json"], {})
            )
            following = next_after_claim(
                timing,
                parse_instant(claim.scheduled_for),
                handed_off_at,
            )
            one_time = following is None
            run = self.create_run(
                workspace_id=schedule_row["workspace_id"],
                title=schedule_row["title"],
                root_agent=root_agent,
                model_profile=schedule_row["model_profile"],
                budget_usd=float(schedule_row["budget_usd"]),
                run_id=run_id,
                root_agent_definition_id=str(schedule_row["agent_definition_id"]),
            )
            if schedule_row["model_selection"]:
                run = self.update_run_model_profile(
                    run.id,
                    str(schedule_row["model_profile"]),
                    str(schedule_row["model_selection"]),
                )
            occurrence_updated = self.execute(
                conn,
                """UPDATE schedule_occurrences SET state=?,run_id=?,handed_off_at=?,updated_at=?
                WHERE id=? AND state=? AND claim_token=?""",
                (
                    "run_created",
                    run.id,
                    handed_at,
                    handed_at,
                    claim.occurrence_id,
                    "claimed",
                    claim.claim_token,
                ),
            )
            schedule_updated = self.execute(
                conn,
                """UPDATE schedules SET next_run_at=?,last_run_at=?,last_run_id=?,enabled=?,
                status=?,claim_token=NULL,claimed_at=NULL,last_error=NULL,
                version=version+1,updated_at=? WHERE id=? AND version=? AND claim_token=?""",
                (
                    None if following is None else format_instant(following),
                    handed_at,
                    run.id,
                    not one_time,
                    (
                        ScheduleStatus.COMPLETED.value
                        if one_time
                        else ScheduleStatus.SCHEDULED.value
                    ),
                    handed_at,
                    claim.schedule.id,
                    int(schedule_row["version"]),
                    claim.claim_token,
                ),
            )
            if occurrence_updated.rowcount != 1 or schedule_updated.rowcount != 1:
                raise Conflict("The scheduled occurrence changed during durable handoff.")
        return self.get_run(run.id)

    def list_pending_schedule_dispatches(self, limit: int = 25) -> list[PendingScheduleDispatch]:
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn,
                """SELECT o.id AS occurrence_id,o.run_id,s.* FROM schedule_occurrences o
                JOIN schedules s ON s.id=o.schedule_id
                JOIN workspaces w ON w.id=s.workspace_id
                WHERE o.state=? AND o.run_id IS NOT NULL AND s.status<>? AND w.state=?
                AND w.trust_state=?
                ORDER BY o.handed_off_at,o.id LIMIT ?""",
                (
                    "run_created",
                    ScheduleStatus.ARCHIVED.value,
                    WorkspaceState.ACTIVE.value,
                    WorkspaceTrustState.TRUSTED.value,
                    limit,
                ),
            )
        return [
            PendingScheduleDispatch(
                occurrence_id=str(row["occurrence_id"]),
                schedule=self._schedule(row),
                run_id=str(row["run_id"]),
            )
            for row in rows
        ]

    def begin_schedule_dispatch(self, occurrence_id: str, run_id: str) -> bool:
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE schedule_occurrences SET state=?,dispatch_started_at=?,updated_at=?
                WHERE id=? AND run_id=? AND state=? AND EXISTS(
                  SELECT 1 FROM schedules s JOIN workspaces w ON w.id=s.workspace_id
                  WHERE s.id=schedule_occurrences.schedule_id AND s.status<>? AND w.state=?
                  AND w.trust_state=?
                )""",
                (
                    "dispatching",
                    iso_now(),
                    iso_now(),
                    occurrence_id,
                    run_id,
                    "run_created",
                    ScheduleStatus.ARCHIVED.value,
                    WorkspaceState.ACTIVE.value,
                    WorkspaceTrustState.TRUSTED.value,
                ),
            )
        return int(result.rowcount) == 1

    def finish_schedule_dispatch(
        self,
        occurrence_id: str,
        *,
        error: str | None,
    ) -> None:
        now = iso_now()
        with self.transaction() as conn:
            occurrence = self.fetchone(
                conn,
                "SELECT schedule_id,run_id FROM schedule_occurrences WHERE id=?",
                (occurrence_id,),
            )
            if occurrence is None:
                raise NotFound("schedule occurrence", occurrence_id)
            self.execute(
                conn,
                """UPDATE schedule_occurrences SET state=?,error=?,dispatched_at=?,updated_at=?
                WHERE id=? AND state=?""",
                (
                    "failed" if error else "dispatched",
                    error[:2_000] if error else None,
                    None if error else now,
                    now,
                    occurrence_id,
                    "dispatching",
                ),
            )
            self.execute(
                conn,
                """UPDATE schedules SET last_error=?,version=version+1,updated_at=?
                WHERE id=? AND last_run_id=?""",
                (
                    error[:2_000] if error else None,
                    now,
                    occurrence["schedule_id"],
                    occurrence["run_id"],
                ),
            )

    def fail_schedule_claim(self, claim: ScheduleClaim, error: str) -> None:
        """Release a pre-handoff claim so it can be retried on the next poll."""

        failed_at = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """UPDATE schedule_occurrences SET claimed_at=?,error=?,updated_at=?
                WHERE id=? AND state=? AND claim_token=?""",
                (
                    failed_at,
                    error[:2_000],
                    failed_at,
                    claim.occurrence_id,
                    "claimed",
                    claim.claim_token,
                ),
            )
            self.execute(
                conn,
                """UPDATE schedules SET claim_token=NULL,claimed_at=NULL,last_error=?,
                version=version+1,updated_at=? WHERE id=? AND claim_token=?""",
                (error[:2_000], failed_at, claim.schedule.id, claim.claim_token),
            )

    def record_manual_schedule_run(
        self,
        schedule_id: str,
        *,
        run_id: str | None,
        error: str | None,
        ran_at: str,
    ) -> ScheduleView:
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE schedules SET last_run_at=?,last_run_id=COALESCE(?,last_run_id),
                last_error=?,version=version+1,updated_at=? WHERE id=? AND status<>?""",
                (
                    ran_at,
                    run_id,
                    error[:2_000] if error else None,
                    iso_now(),
                    schedule_id,
                    ScheduleStatus.ARCHIVED.value,
                ),
            )
            if result.rowcount != 1:
                current = self.fetchone(conn, "SELECT id FROM schedules WHERE id=?", (schedule_id,))
                if current is None:
                    raise NotFound("schedule", schedule_id)
                raise Conflict("Archived schedules cannot be run.")
        return self.get_schedule(schedule_id)

    @staticmethod
    def _schedule(row: Row) -> ScheduleView:
        return ScheduleView(
            id=row["id"],
            workspace_id=row["workspace_id"],
            title=row["title"],
            prompt=row["prompt"],
            mode=row["mode"],
            agent_definition_id=row["agent_definition_id"],
            model_profile=row["model_profile"],
            model_selection=row["model_selection"],
            budget_usd=float(row["budget_usd"]),
            enabled=bool(row["enabled"]),
            status=ScheduleStatus(row["status"]),
            schedule=_SCHEDULE_TIMING_ADAPTER.validate_python(loads(row["schedule_json"], {})),
            next_run_at=row["next_run_at"],
            last_run_at=row["last_run_at"],
            last_run_id=row["last_run_id"],
            last_error=row["last_error"],
            version=int(row["version"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            archived_at=row["archived_at"],
        )

    # Runs -----------------------------------------------------------------------
    def create_run(
        self,
        workspace_id: str,
        title: str,
        root_agent: str,
        model_profile: str,
        budget_usd: float,
        run_id: str | None = None,
        root_agent_definition_id: str | None = None,
    ) -> RunView:
        self.get_workspace(workspace_id)
        if root_agent_definition_id:
            self.get_agent_definition(root_agent_definition_id)
        run_id = run_id or new_id("run")
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO runs
                (id,workspace_id,title,state,root_agent,model_profile,budget_usd,spent_usd,metadata_json,version,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    run_id,
                    workspace_id,
                    title,
                    RunState.CREATED.value,
                    root_agent,
                    model_profile,
                    budget_usd,
                    0.0,
                    self.json_param(
                        {"root_agent_definition_id": root_agent_definition_id}
                        if root_agent_definition_id
                        else {}
                    ),
                    1,
                    now,
                    now,
                ),
            )
        return self.get_run(run_id)

    def list_runs(self, workspace_id: str | None = None) -> list[RunView]:
        with self.read_connection() as conn:
            if workspace_id:
                rows = self.fetchall(
                    conn,
                    "SELECT * FROM runs WHERE workspace_id=? ORDER BY created_at DESC",
                    (workspace_id,),
                )
            else:
                rows = self.fetchall(conn, "SELECT * FROM runs ORDER BY created_at DESC")
        return [self._run(row) for row in rows]

    def get_run(self, run_id: str) -> RunView:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT * FROM runs WHERE id=?", (run_id,))
        if row is None:
            raise NotFound("run", run_id)
        return self._run(row)

    def update_run_state(
        self,
        run_id: str,
        state: RunState,
        expected_version: int | None = None,
        *,
        expected: RunState | Iterable[RunState] | None = None,
    ) -> RunView:
        """Move a run to ``state``, refusing any transition the machine forbids.

        ``expected`` is the compare-and-set: name the state (or set of states) the
        caller believes the run is in, and the write is refused with ``Conflict``
        if the run left that set in the meantime. Omitting it leaves the caller's
        own read-decide-write window open -- the transition table still applies, so
        a terminal outcome cannot be rewritten, but a legal-but-stale write can
        still clobber a concurrent winner. Use
        :meth:`try_update_run_state` where losing the race should be a no-op rather
        than an error.

        ``expected_version`` is the older optimistic check and still works; it is
        strictly weaker than ``expected`` for lifecycle purposes because any other
        write to the row (a cost addition, a model-profile change) also bumps the
        version.
        """
        self._apply_state_transition(
            table="runs",
            entity="run",
            row_id=run_id,
            requested=RunState(state),
            parse=RunState,
            validate=require_run_transition,
            expected=expected,
            expected_version=expected_version,
            strict=True,
        )
        return self.get_run(run_id)

    def try_update_run_state(
        self,
        run_id: str,
        state: RunState,
        expected_version: int | None = None,
        *,
        expected: RunState | Iterable[RunState],
    ) -> RunView | None:
        """Compare-and-set variant that returns ``None`` when the race was lost.

        For call sites whose correct response to "someone else already moved this
        run" is to stop quietly -- terminating a run that another writer has
        already terminated, for instance. An *illegal* transition still raises:
        losing a race is an expected outcome, asking for ``completed -> running``
        is a bug.
        """
        applied = self._apply_state_transition(
            table="runs",
            entity="run",
            row_id=run_id,
            requested=RunState(state),
            parse=RunState,
            validate=require_run_transition,
            expected=expected,
            expected_version=expected_version,
            strict=False,
        )
        return self.get_run(run_id) if applied else None

    def add_run_cost(self, run_id: str, cost: float) -> RunView:
        with self.transaction() as conn:
            updated = self.execute(
                conn,
                "UPDATE runs SET spent_usd=spent_usd+?, version=version+1, updated_at=? WHERE id=?",
                (cost, iso_now(), run_id),
            )
            if updated.rowcount != 1:
                raise NotFound("run", run_id)
        return self.get_run(run_id)

    def update_run_model_profile(
        self, run_id: str, model_profile: str, model_selection: str | None = None
    ) -> RunView:
        with self.transaction() as conn:
            row = self.fetchone(conn, "SELECT metadata_json FROM runs WHERE id=?", (run_id,))
            if row is None:
                raise NotFound("run", run_id)
            metadata = dict(loads(row["metadata_json"], {}))
            metadata["model_selection"] = model_selection
            updated = self.execute(
                conn,
                "UPDATE runs SET model_profile=?, metadata_json=?, version=version+1, updated_at=? WHERE id=?",
                (model_profile, self.json_param(metadata), iso_now(), run_id),
            )
            if updated.rowcount != 1:
                raise NotFound("run", run_id)
        return self.get_run(run_id)

    @staticmethod
    def _run(row: Row) -> RunView:
        metadata = dict(loads(row["metadata_json"], {}))
        return RunView(
            id=row["id"],
            workspace_id=row["workspace_id"],
            title=row["title"],
            state=RunState(row["state"]),
            root_agent=row["root_agent"],
            root_agent_definition_id=metadata.get("root_agent_definition_id"),
            model_profile=row["model_profile"],
            budget_usd=float(row["budget_usd"]),
            model_selection=metadata.get("model_selection"),
            spent_usd=float(row["spent_usd"]),
            version=int(row["version"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # Tasks ----------------------------------------------------------------------
    def create_task(
        self,
        run_id: str,
        title: str,
        description: str,
        ordinal: int,
        state: TaskState = TaskState.QUEUED,
        task_id: str | None = None,
        assignee_agent_instance_id: str | None = None,
    ) -> TaskView:
        self.get_run(run_id)
        task_id = task_id or new_id("task")
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO tasks
                (id,run_id,title,description,state,assignee_agent_instance_id,ordinal,metadata_json,version,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    task_id,
                    run_id,
                    title,
                    description,
                    state.value if isinstance(state, TaskState) else state,
                    assignee_agent_instance_id,
                    ordinal,
                    self.json_param({}),
                    1,
                    now,
                    now,
                ),
            )
        return self.get_task(task_id)

    def list_tasks(self, run_id: str) -> list[TaskView]:
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn, "SELECT * FROM tasks WHERE run_id=? ORDER BY ordinal", (run_id,)
            )
        return [self._task(row) for row in rows]

    def get_task(self, task_id: str) -> TaskView:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT * FROM tasks WHERE id=?", (task_id,))
        if row is None:
            raise NotFound("task", task_id)
        return self._task(row)

    def update_task_state(
        self,
        task_id: str,
        state: TaskState,
        assignee_agent_instance_id: str | None = None,
        expected_version: int | None = None,
        *,
        expected: TaskState | Iterable[TaskState] | None = None,
        clear_assignee: bool = False,
    ) -> TaskView:
        """Move a task to ``state``, refusing any transition the machine forbids.

        See :meth:`update_run_state` for ``expected``. ``assignee_agent_instance_id``
        keeps its existing "``None`` means leave it alone" meaning; pass
        ``clear_assignee=True`` to unassign, which the COALESCE could not express.
        """
        assignments, params = self._assignee_assignment(
            assignee_agent_instance_id, clear_assignee=clear_assignee
        )
        self._apply_state_transition(
            table="tasks",
            entity="task",
            row_id=task_id,
            requested=TaskState(state),
            parse=TaskState,
            validate=require_task_transition,
            expected=expected,
            expected_version=expected_version,
            strict=True,
            assignments=assignments,
            assignment_params=params,
        )
        return self.get_task(task_id)

    def try_update_task_state(
        self,
        task_id: str,
        state: TaskState,
        assignee_agent_instance_id: str | None = None,
        expected_version: int | None = None,
        *,
        expected: TaskState | Iterable[TaskState],
        clear_assignee: bool = False,
    ) -> TaskView | None:
        """Compare-and-set variant that returns ``None`` when the race was lost."""
        assignments, params = self._assignee_assignment(
            assignee_agent_instance_id, clear_assignee=clear_assignee
        )
        applied = self._apply_state_transition(
            table="tasks",
            entity="task",
            row_id=task_id,
            requested=TaskState(state),
            parse=TaskState,
            validate=require_task_transition,
            expected=expected,
            expected_version=expected_version,
            strict=False,
            assignments=assignments,
            assignment_params=params,
        )
        return self.get_task(task_id) if applied else None

    @staticmethod
    def _assignee_assignment(
        assignee_agent_instance_id: str | None, *, clear_assignee: bool
    ) -> tuple[str, tuple[Any, ...]]:
        if clear_assignee:
            if assignee_agent_instance_id is not None:
                raise ValueError("clear_assignee cannot be combined with an assignee")
            return ", assignee_agent_instance_id=NULL", ()
        return (
            ", assignee_agent_instance_id=COALESCE(?,assignee_agent_instance_id)",
            (assignee_agent_instance_id,),
        )

    def delete_task(self, task_id: str) -> TaskView:
        """Remove a task only when doing so cannot orphan active work.

        Queued, unassigned tasks have not been handed off and are safe to remove.
        Terminal tasks are also safe because their work has already ended. Assigned,
        running, and blocked tasks must be explicitly cancelled or finished first.
        The caller is responsible for recording the canonical ``task.removed`` event
        in the same unit of work.
        """

        with self.transaction() as conn:
            row = self.fetchone(
                conn,
                "SELECT * FROM tasks WHERE id=?" + self._for_update_clause(),
                (task_id,),
            )
            if row is None:
                raise NotFound("task", task_id)
            task = self._task(row)
            terminal = {
                TaskState.COMPLETED,
                TaskState.FAILED,
                TaskState.CANCELLED,
            }
            safe_queued = task.state is TaskState.QUEUED and task.assignee_agent_instance_id is None
            if task.state not in terminal and not safe_queued:
                raise Conflict(
                    f"Cannot remove task {task_id} while it is {task.state.value}. "
                    "Unassign a queued task, or cancel or finish active work, before "
                    "removing it."
                )
            deleted = self.execute(
                conn,
                "DELETE FROM tasks WHERE id=? AND version=?",
                (task_id, task.version),
            )
            if deleted.rowcount != 1:
                raise Conflict("Task changed concurrently; refresh it and try again.")
        return task

    @staticmethod
    def _task(row: Row) -> TaskView:
        return TaskView(
            id=row["id"],
            run_id=row["run_id"],
            title=row["title"],
            description=row["description"],
            state=TaskState(row["state"]),
            assignee_agent_instance_id=row["assignee_agent_instance_id"],
            ordinal=int(row["ordinal"]),
            version=int(row["version"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # Agent definitions / instances ----------------------------------------------
    def upsert_agent_definition(
        self, definition: dict[str, Any], content_hash: str
    ) -> dict[str, Any]:
        identifier = definition.get("id") or new_id("agentdef")
        version = str(definition.get("version") or "1.0.0")
        now = iso_now()
        with self.transaction() as conn:
            existing = self.fetchone(
                conn,
                "SELECT id FROM agent_definitions WHERE name=? AND version=?",
                (definition["name"], version),
            )
            if existing:
                identifier = existing["id"]
                self.execute(
                    conn,
                    """UPDATE agent_definitions SET title=?,description=?,source=?,status=?,definition_json=?,content_hash=?,updated_at=?
                    WHERE id=?""",
                    (
                        definition.get("title", definition["name"]),
                        definition["description"],
                        definition["source"],
                        definition.get("status", "active"),
                        self.json_param(definition | {"id": identifier, "version": version}),
                        content_hash,
                        now,
                        identifier,
                    ),
                )
            else:
                self.execute(
                    conn,
                    """INSERT INTO agent_definitions
                    (id,name,title,description,source,status,version,definition_json,content_hash,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        identifier,
                        definition["name"],
                        definition.get("title", definition["name"]),
                        definition["description"],
                        definition["source"],
                        definition.get("status", "active"),
                        version,
                        self.json_param(definition | {"id": identifier, "version": version}),
                        content_hash,
                        now,
                        now,
                    ),
                )
        return self.get_agent_definition(identifier)

    def list_agent_definitions(self) -> list[dict[str, Any]]:
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn, "SELECT definition_json FROM agent_definitions ORDER BY name, version DESC"
            )
        return [dict(loads(row["definition_json"], {})) for row in rows]

    def get_agent_definition(self, definition_id: str) -> dict[str, Any]:
        with self.read_connection() as conn:
            row = self.fetchone(
                conn, "SELECT definition_json FROM agent_definitions WHERE id=?", (definition_id,)
            )
        if row is None:
            raise NotFound("agent definition", definition_id)
        return dict(loads(row["definition_json"], {}))

    def find_agent_definition_by_name(self, name: str) -> dict[str, Any]:
        with self.read_connection() as conn:
            row = self.fetchone(
                conn,
                "SELECT definition_json FROM agent_definitions WHERE name=? ORDER BY created_at DESC LIMIT 1",
                (name,),
            )
        if row is None:
            raise NotFound("agent definition", name)
        return dict(loads(row["definition_json"], {}))

    def create_agent_instance(
        self,
        run_id: str,
        definition_id: str,
        name: str,
        title: str,
        model_profile: str,
        effective_grants: Iterable[str],
        parent_agent_instance_id: str | None = None,
        workspace_path: str | None = None,
        state: AgentState = AgentState.CREATED,
        instance_id: str | None = None,
    ) -> AgentInstanceView:
        self.get_run(run_id)
        self.get_agent_definition(definition_id)
        instance_id = instance_id or new_id("agentinst")
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO agent_instances
                (id,run_id,definition_id,name,title,state,parent_agent_instance_id,model_profile,workspace_path,
                 effective_grants_json,metadata_json,version,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    instance_id,
                    run_id,
                    definition_id,
                    name,
                    title,
                    state.value if isinstance(state, AgentState) else state,
                    parent_agent_instance_id,
                    model_profile,
                    workspace_path,
                    self.json_param(sorted(set(effective_grants))),
                    self.json_param({}),
                    1,
                    now,
                    now,
                ),
            )
        return self.get_agent_instance(instance_id)

    def list_agent_instances(self, run_id: str) -> list[AgentInstanceView]:
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn, "SELECT * FROM agent_instances WHERE run_id=? ORDER BY created_at", (run_id,)
            )
        return [self._agent_instance(row) for row in rows]

    def get_agent_instance(self, instance_id: str) -> AgentInstanceView:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT * FROM agent_instances WHERE id=?", (instance_id,))
        if row is None:
            raise NotFound("agent instance", instance_id)
        return self._agent_instance(row)

    def bind_agent_worktree(
        self,
        instance_id: str,
        worktree_id: str,
        workspace_path: str,
        *,
        expected_version: int | None = None,
    ) -> AgentInstanceView:
        """Persist the governed checkout identity after allocation.

        The worktree row is checked in the same transaction so callers cannot bind an
        agent to another run's checkout or invent a non-authoritative path.
        """

        with self.transaction() as conn:
            agent = self.fetchone(
                conn,
                "SELECT run_id,version,metadata_json FROM agent_instances WHERE id=?",
                (instance_id,),
            )
            if agent is None:
                raise NotFound("agent instance", instance_id)
            worktree = self.fetchone(
                conn,
                "SELECT run_id,agent_instance_id,path FROM git_worktrees WHERE id=?",
                (worktree_id,),
            )
            if worktree is None:
                raise NotFound("Git worktree", worktree_id)
            if (
                worktree["agent_instance_id"] != instance_id
                or worktree["run_id"] != agent["run_id"]
                or worktree["path"] != workspace_path
            ):
                raise Conflict("Git worktree attribution does not match the agent instance")
            metadata = dict(loads(agent["metadata_json"], {}))
            metadata["git_worktree_id"] = worktree_id
            statement = (
                "UPDATE agent_instances SET workspace_path=?,metadata_json=?,"
                "version=version+1,updated_at=? WHERE id=?"
            )
            params: list[Any] = [
                workspace_path,
                self.json_param(metadata),
                iso_now(),
                instance_id,
            ]
            if expected_version is not None:
                statement += " AND version=?"
                params.append(expected_version)
            cursor = self.execute(conn, statement, params)
            if cursor.rowcount != 1:
                raise Conflict("Agent instance changed while its Git worktree was allocated")
        return self.get_agent_instance(instance_id)

    def bind_agent_worktree_task(self, instance_id: str, task_id: str) -> None:
        """Attach a real same-run task after staged agent/worktree creation."""

        with self.transaction() as conn:
            agent = self.fetchone(
                conn,
                "SELECT run_id,metadata_json FROM agent_instances WHERE id=?",
                (instance_id,),
            )
            if agent is None:
                raise NotFound("agent instance", instance_id)
            task = self.fetchone(conn, "SELECT run_id FROM tasks WHERE id=?", (task_id,))
            if task is None:
                raise NotFound("task", task_id)
            if task["run_id"] != agent["run_id"]:
                raise Conflict("Git worktree task must belong to the agent run")
            metadata = dict(loads(agent["metadata_json"], {}))
            worktree_id = metadata.get("git_worktree_id")
            if not isinstance(worktree_id, str):
                raise Conflict("agent instance has no governed Git worktree")
            worktree = self.fetchone(
                conn,
                "SELECT agent_instance_id,run_id,task_id FROM git_worktrees WHERE id=?",
                (worktree_id,),
            )
            if worktree is None or worktree["agent_instance_id"] != instance_id:
                raise Conflict("agent Git worktree attribution is invalid")
            if worktree["run_id"] != task["run_id"]:
                raise Conflict("Git worktree task must belong to the same run")
            if worktree["task_id"] not in {None, task_id}:
                raise Conflict("Git worktree is already attributed to another task")
            self.execute(
                conn,
                "UPDATE git_worktrees SET task_id=?,version=version+1,updated_at=? WHERE id=?",
                (task_id, iso_now(), worktree_id),
            )

    def update_agent_state(
        self,
        instance_id: str,
        state: AgentState,
        expected_version: int | None = None,
        *,
        expected: AgentState | Iterable[AgentState] | None = None,
    ) -> AgentInstanceView:
        """Move an agent instance to ``state``. See :meth:`update_run_state`."""
        self._apply_state_transition(
            table="agent_instances",
            entity="agent instance",
            row_id=instance_id,
            requested=AgentState(state),
            parse=AgentState,
            validate=require_agent_transition,
            expected=expected,
            expected_version=expected_version,
            strict=True,
        )
        return self.get_agent_instance(instance_id)

    def try_update_agent_state(
        self,
        instance_id: str,
        state: AgentState,
        expected_version: int | None = None,
        *,
        expected: AgentState | Iterable[AgentState],
    ) -> AgentInstanceView | None:
        """Compare-and-set variant that returns ``None`` when the race was lost."""
        applied = self._apply_state_transition(
            table="agent_instances",
            entity="agent instance",
            row_id=instance_id,
            requested=AgentState(state),
            parse=AgentState,
            validate=require_agent_transition,
            expected=expected,
            expected_version=expected_version,
            strict=False,
        )
        return self.get_agent_instance(instance_id) if applied else None

    @staticmethod
    def _agent_instance(row: Row) -> AgentInstanceView:
        metadata = dict(loads(row["metadata_json"], {}))
        return AgentInstanceView(
            id=row["id"],
            run_id=row["run_id"],
            definition_id=row["definition_id"],
            name=row["name"],
            title=row["title"],
            state=AgentState(row["state"]),
            parent_agent_instance_id=row["parent_agent_instance_id"],
            model_profile=row["model_profile"],
            workspace_path=row["workspace_path"],
            worktree_id=(
                str(metadata["git_worktree_id"])
                if isinstance(metadata.get("git_worktree_id"), str)
                else None
            ),
            version=int(row["version"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def get_effective_grants(self, instance_id: str) -> set[str]:
        with self.read_connection() as conn:
            row = self.fetchone(
                conn, "SELECT effective_grants_json FROM agent_instances WHERE id=?", (instance_id,)
            )
        if row is None:
            raise NotFound("agent instance", instance_id)
        return set(loads(row["effective_grants_json"], []))

    # Teams and agent messages ---------------------------------------------------
    def create_team_instance(
        self,
        run_id: str,
        topology: str,
        root_agent_instance_id: str | None,
        member_ids: list[str],
        definition: dict[str, Any] | None = None,
        team_id: str | None = None,
    ) -> TeamInstanceView:
        self.get_run(run_id)
        team_id = team_id or new_id("teaminst")
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO team_instances
                (id,run_id,topology,state,root_agent_instance_id,member_ids_json,definition_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    team_id,
                    run_id,
                    topology,
                    TeamState.RUNNING.value,
                    root_agent_instance_id,
                    self.json_param(member_ids),
                    self.json_param(definition or {}),
                    now,
                    now,
                ),
            )
        return self.get_team_instance(team_id)

    def get_team_instance(self, team_id: str) -> TeamInstanceView:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT * FROM team_instances WHERE id=?", (team_id,))
        if row is None:
            raise NotFound("team instance", team_id)
        return TeamInstanceView(
            id=row["id"],
            run_id=row["run_id"],
            topology=row["topology"],
            state=TeamState(row["state"]),
            root_agent_instance_id=row["root_agent_instance_id"],
            member_ids=list(loads(row["member_ids_json"], [])),
            definition=dict(loads(row["definition_json"], {})),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def list_team_instances(self, run_id: str) -> list[TeamInstanceView]:
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn, "SELECT id FROM team_instances WHERE run_id=? ORDER BY created_at", (run_id,)
            )
        return [self.get_team_instance(row["id"]) for row in rows]

    def update_team_state(self, team_id: str, state: TeamState) -> TeamInstanceView:
        with self.transaction() as conn:
            result = self.execute(
                conn,
                "UPDATE team_instances SET state=?,updated_at=? WHERE id=?",
                (state.value, iso_now(), team_id),
            )
            if result.rowcount != 1:
                raise NotFound("team instance", team_id)
        return self.get_team_instance(team_id)

    def create_agent_message(
        self,
        *,
        workspace_id: str,
        run_id: str,
        sender_agent_instance_id: str,
        recipient_agent_instance_id: str | None,
        message_type: str,
        content: str,
        refs: list[dict[str, Any]],
        correlation_id: str,
        causation_id: str | None = None,
        task_id: str | None = None,
        message_id: str | None = None,
        expires_at: str | None = None,
    ) -> AgentMessageView:
        message_id = message_id or new_id("msg")
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO agent_messages
                (id,workspace_id,run_id,task_id,sender_agent_instance_id,recipient_agent_instance_id,message_type,
                 state,content,refs_json,correlation_id,causation_id,created_at,expires_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    message_id,
                    workspace_id,
                    run_id,
                    task_id,
                    sender_agent_instance_id,
                    recipient_agent_instance_id,
                    message_type,
                    MessageState.QUEUED.value,
                    content,
                    self.json_param(refs),
                    correlation_id,
                    causation_id,
                    now,
                    expires_at,
                ),
            )
        return self.get_agent_message(message_id)

    def get_agent_message(self, message_id: str) -> AgentMessageView:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT * FROM agent_messages WHERE id=?", (message_id,))
        if row is None:
            raise NotFound("agent message", message_id)
        return AgentMessageView(
            id=row["id"],
            workspace_id=row["workspace_id"],
            run_id=row["run_id"],
            task_id=row["task_id"],
            sender_agent_instance_id=row["sender_agent_instance_id"],
            recipient_agent_instance_id=row["recipient_agent_instance_id"],
            message_type=row["message_type"],
            state=MessageState(row["state"]),
            content=row["content"],
            refs=list(loads(row["refs_json"], [])),
            correlation_id=row["correlation_id"],
            causation_id=row["causation_id"],
            created_at=row["created_at"],
            delivered_at=row["delivered_at"],
            expires_at=row["expires_at"],
        )

    def list_agent_messages(
        self, run_id: str, recipient_agent_instance_id: str | None = None
    ) -> list[AgentMessageView]:
        with self.read_connection() as conn:
            if recipient_agent_instance_id:
                rows = self.fetchall(
                    conn,
                    "SELECT id FROM agent_messages WHERE run_id=? AND recipient_agent_instance_id=? ORDER BY created_at",
                    (run_id, recipient_agent_instance_id),
                )
            else:
                rows = self.fetchall(
                    conn,
                    "SELECT id FROM agent_messages WHERE run_id=? ORDER BY created_at",
                    (run_id,),
                )
        return [self.get_agent_message(row["id"]) for row in rows]

    def deliver_agent_message(self, message_id: str) -> AgentMessageView:
        with self.transaction() as conn:
            result = self.execute(
                conn,
                "UPDATE agent_messages SET state=?, delivered_at=? WHERE id=? AND state=?",
                (MessageState.DELIVERED.value, iso_now(), message_id, MessageState.QUEUED.value),
            )
            if result.rowcount != 1:
                row = self.fetchone(conn, "SELECT id FROM agent_messages WHERE id=?", (message_id,))
                if row is None:
                    raise NotFound("agent message", message_id)
        return self.get_agent_message(message_id)

    # Persistent tool platform ---------------------------------------------------
    def create_tool_package(
        self, request: ToolPackageCreate, package_id: str | None = None
    ) -> ToolPackageView:
        package_id = package_id or new_id("toolpkg")
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO tool_packages(
                id,name,version,description,source,version_pin,enabled,status,
                health_status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    package_id,
                    request.name,
                    request.version,
                    request.description or "",
                    request.source,
                    request.version_pin,
                    request.enabled,
                    "installed" if request.enabled else "disabled",
                    ToolHealth.UNKNOWN.value,
                    now,
                    now,
                ),
            )
            for manifest in request.manifests:
                bound = manifest.model_copy(
                    update={"package_id": package_id, "enabled": request.enabled}
                )
                self.execute(
                    conn,
                    """INSERT INTO tool_manifests(
                    name,package_id,version,manifest_json,enabled,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?)""",
                    (
                        bound.name,
                        package_id,
                        bound.version,
                        self.json_param(bound.model_dump(mode="json")),
                        bound.enabled,
                        now,
                        now,
                    ),
                )
        return self.get_tool_package(package_id)

    def list_tool_packages(self) -> list[ToolPackageView]:
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn,
                """SELECT p.*,COUNT(m.name) AS manifest_count
                FROM tool_packages p LEFT JOIN tool_manifests m ON m.package_id=p.id
                GROUP BY p.id ORDER BY p.name,p.version""",
            )
        return [self._tool_package(row) for row in rows]

    def get_tool_package(self, package_id: str) -> ToolPackageView:
        with self.read_connection() as conn:
            row = self.fetchone(
                conn,
                """SELECT p.*,COUNT(m.name) AS manifest_count
                FROM tool_packages p LEFT JOIN tool_manifests m ON m.package_id=p.id
                WHERE p.id=? GROUP BY p.id""",
                (package_id,),
            )
        if row is None:
            raise NotFound("tool package", package_id)
        return self._tool_package(row)

    def update_tool_package(self, package_id: str, request: ToolPackageUpdate) -> ToolPackageView:
        current = self.get_tool_package(package_id)
        description = (
            request.description if request.description is not None else current.description
        )
        enabled = request.enabled if request.enabled is not None else current.enabled
        version_pin = (
            request.version_pin
            if "version_pin" in request.model_fields_set
            else current.version_pin
        )
        status = "installed" if enabled else "disabled"
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """UPDATE tool_packages SET description=?,version_pin=?,enabled=?,status=?,
                updated_at=? WHERE id=?""",
                (description, version_pin, enabled, status, now, package_id),
            )
            self.execute(
                conn,
                "UPDATE tool_manifests SET enabled=?,updated_at=? WHERE package_id=?",
                (enabled, now, package_id),
            )
            rows = self.fetchall(
                conn,
                "SELECT name,manifest_json FROM tool_manifests WHERE package_id=?",
                (package_id,),
            )
            for row in rows:
                payload = dict(loads(row["manifest_json"], {}))
                payload["enabled"] = bool(enabled)
                self.execute(
                    conn,
                    "UPDATE tool_manifests SET manifest_json=? WHERE name=?",
                    (self.json_param(payload), row["name"]),
                )
        return self.get_tool_package(package_id)

    def set_tool_package_health(
        self, package_id: str, health: ToolHealth, message: str | None
    ) -> ToolPackageView:
        current = self.get_tool_package(package_id)
        status = (
            "disabled"
            if not current.enabled
            else "installed"
            if health in {ToolHealth.HEALTHY, ToolHealth.UNKNOWN}
            else "unavailable"
            if health is ToolHealth.UNAVAILABLE
            else "error"
        )
        with self.transaction() as conn:
            self.execute(
                conn,
                """UPDATE tool_packages SET health_status=?,health_message=?,status=?,
                updated_at=? WHERE id=?""",
                (health.value, message, status, iso_now(), package_id),
            )
        return self.get_tool_package(package_id)

    def delete_tool_package(self, package_id: str) -> ToolPackageView:
        current = self.get_tool_package(package_id)
        with self.transaction() as conn:
            self.execute(conn, "DELETE FROM tool_packages WHERE id=?", (package_id,))
        return current

    def list_persistent_tool_manifests(self, package_id: str | None = None) -> list[ToolManifest]:
        with self.read_connection() as conn:
            if package_id:
                rows = self.fetchall(
                    conn,
                    "SELECT manifest_json,enabled FROM tool_manifests WHERE package_id=? ORDER BY name",
                    (package_id,),
                )
            else:
                rows = self.fetchall(
                    conn,
                    """SELECT m.manifest_json,m.enabled FROM tool_manifests m
                    JOIN tool_packages p ON p.id=m.package_id ORDER BY m.name""",
                )
        return [
            ToolManifest.model_validate(
                {**dict(loads(row["manifest_json"], {})), "enabled": bool(row["enabled"])}
            )
            for row in rows
        ]

    def set_persistent_tool_enabled(self, name: str, enabled: bool) -> ToolManifest:
        with self.transaction() as conn:
            row = self.fetchone(
                conn, "SELECT manifest_json FROM tool_manifests WHERE name=?", (name,)
            )
            if row is None:
                raise NotFound("persistent tool manifest", name)
            payload = dict(loads(row["manifest_json"], {}))
            payload["enabled"] = enabled
            self.execute(
                conn,
                "UPDATE tool_manifests SET enabled=?,manifest_json=?,updated_at=? WHERE name=?",
                (enabled, self.json_param(payload), iso_now(), name),
            )
        return ToolManifest.model_validate(payload)

    def list_tool_enable_overrides(self) -> dict[str, bool]:
        """Return durable operator enablement choices for release-owned tools."""

        with self.read_connection() as conn:
            rows = self.fetchall(
                conn, "SELECT name,enabled FROM tool_enable_overrides ORDER BY name"
            )
        return {str(row["name"]): bool(row["enabled"]) for row in rows}

    def set_tool_enable_override(self, name: str, enabled: bool) -> None:
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO tool_enable_overrides(name,enabled,updated_at)
                VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET
                enabled=excluded.enabled,updated_at=excluded.updated_at""",
                (name, enabled, now),
            )

    def replace_tool_package_manifests(
        self, package_id: str, manifests: list[ToolManifest]
    ) -> ToolPackageView:
        package = self.get_tool_package(package_id)
        now = iso_now()
        with self.transaction() as conn:
            self.execute(conn, "DELETE FROM tool_manifests WHERE package_id=?", (package_id,))
            for manifest in manifests:
                bound = manifest.model_copy(
                    update={"package_id": package_id, "enabled": package.enabled}
                )
                self.execute(
                    conn,
                    """INSERT INTO tool_manifests(
                    name,package_id,version,manifest_json,enabled,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?)""",
                    (
                        bound.name,
                        package_id,
                        bound.version,
                        self.json_param(bound.model_dump(mode="json")),
                        bound.enabled,
                        now,
                        now,
                    ),
                )
            self.execute(
                conn, "UPDATE tool_packages SET updated_at=? WHERE id=?", (now, package_id)
            )
        return self.get_tool_package(package_id)

    @staticmethod
    def _tool_package(row: Row) -> ToolPackageView:
        return ToolPackageView(
            id=row["id"],
            name=row["name"],
            version=row["version"],
            description=row["description"],
            source=row["source"],
            version_pin=row["version_pin"],
            enabled=bool(row["enabled"]),
            status=row["status"],
            health_status=ToolHealth(row["health_status"]),
            health_message=row["health_message"],
            manifest_count=int(row["manifest_count"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def create_tool_connection(
        self, request: ToolConnectionCreate, connection_id: str | None = None
    ) -> ToolConnectionView:
        if request.workspace_id:
            self.get_workspace(request.workspace_id)
        connection_id = connection_id or new_id("connection")
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO tool_connections(
                id,workspace_id,name,provider,transport,base_url,allowed_hosts_json,
                allowed_ports_json,allow_private_network,authorities_json,scopes_json,secret_names_json,
                config_json,enabled,status,health_status,version,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    connection_id,
                    request.workspace_id,
                    request.name,
                    request.provider,
                    request.transport,
                    request.base_url,
                    self.json_param(request.allowed_hosts),
                    self.json_param(sorted(request.allowed_ports)),
                    request.allow_private_network,
                    self.json_param(sorted(item.value for item in request.authorities)),
                    self.json_param(sorted(request.scopes)),
                    self.json_param(sorted(request.secret_names)),
                    self.json_param(request.config),
                    request.enabled,
                    "configured" if request.enabled else "disabled",
                    ToolHealth.UNKNOWN.value,
                    1,
                    now,
                    now,
                ),
            )
        return self.get_tool_connection(connection_id)

    def list_tool_connections(self, workspace_id: str | None = None) -> list[ToolConnectionView]:
        with self.read_connection() as conn:
            if workspace_id:
                rows = self.fetchall(
                    conn,
                    "SELECT * FROM tool_connections WHERE workspace_id IS NULL OR workspace_id=? ORDER BY name",
                    (workspace_id,),
                )
            else:
                rows = self.fetchall(conn, "SELECT * FROM tool_connections ORDER BY name")
            configured = self._configured_secret_names(conn, [str(row["id"]) for row in rows])
        return [self._tool_connection(row, configured.get(str(row["id"]), set())) for row in rows]

    def get_tool_connection(self, connection_id: str) -> ToolConnectionView:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT * FROM tool_connections WHERE id=?", (connection_id,))
            configured = self._configured_secret_names(conn, [connection_id])
        if row is None:
            raise NotFound("tool connection", connection_id)
        return self._tool_connection(row, configured.get(connection_id, set()))

    def update_tool_connection(
        self, connection_id: str, request: ToolConnectionUpdate
    ) -> ToolConnectionView:
        current = self.get_tool_connection(connection_id)
        fields = request.model_fields_set
        name = request.name if request.name is not None else current.name
        base_url = request.base_url if "base_url" in fields else current.base_url
        hosts = (
            request.allowed_hosts if request.allowed_hosts is not None else current.allowed_hosts
        )
        ports = (
            request.allowed_ports if request.allowed_ports is not None else current.allowed_ports
        )
        private = (
            request.allow_private_network
            if request.allow_private_network is not None
            else current.allow_private_network
        )
        authorities = (
            request.authorities if request.authorities is not None else current.authorities
        )
        scopes = request.scopes if request.scopes is not None else current.scopes
        secrets = request.secret_names if request.secret_names is not None else current.secret_names
        config = request.config if request.config is not None else current.config
        enabled = request.enabled if request.enabled is not None else current.enabled
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE tool_connections SET name=?,base_url=?,allowed_hosts_json=?,
                allowed_ports_json=?,allow_private_network=?,authorities_json=?,scopes_json=?,secret_names_json=?,
                config_json=?,enabled=?,status=?,version=version+1,updated_at=?
                WHERE id=? AND version=?""",
                (
                    name,
                    base_url,
                    self.json_param(hosts),
                    self.json_param(sorted(ports)),
                    private,
                    self.json_param(sorted(item.value for item in authorities)),
                    self.json_param(sorted(scopes)),
                    self.json_param(sorted(secrets)),
                    self.json_param(config),
                    enabled,
                    "configured" if enabled else "disabled",
                    iso_now(),
                    connection_id,
                    current.version,
                ),
            )
            if result.rowcount != 1:
                raise Conflict("tool connection was updated concurrently")
            removed_secret_names = current.secret_names - set(secrets)
            for removed_name in removed_secret_names:
                self.execute(
                    conn,
                    "DELETE FROM tool_secrets WHERE connection_id=? AND name=?",
                    (connection_id, removed_name),
                )
        return self.get_tool_connection(connection_id)

    def set_tool_connection_health(
        self, connection_id: str, health: ToolHealth, message: str | None
    ) -> ToolConnectionView:
        current = self.get_tool_connection(connection_id)
        status = (
            "disabled"
            if not current.enabled
            else "configured"
            if health in {ToolHealth.HEALTHY, ToolHealth.UNKNOWN}
            else "unavailable"
            if health is ToolHealth.UNAVAILABLE
            else "error"
        )
        with self.transaction() as conn:
            self.execute(
                conn,
                """UPDATE tool_connections SET health_status=?,health_message=?,status=?,
                version=version+1,updated_at=? WHERE id=?""",
                (health.value, message, status, iso_now(), connection_id),
            )
        return self.get_tool_connection(connection_id)

    def delete_tool_connection(self, connection_id: str) -> ToolConnectionView:
        current = self.get_tool_connection(connection_id)
        with self.transaction() as conn:
            self.execute(conn, "DELETE FROM tool_connections WHERE id=?", (connection_id,))
        return current

    def put_tool_secret(self, connection_id: str, name: str, ciphertext: str) -> None:
        self.get_tool_connection(connection_id)
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO tool_secrets(connection_id,name,ciphertext,key_version,created_at,updated_at)
                VALUES(?,?,?,?,?,?) ON CONFLICT(connection_id,name) DO UPDATE SET
                ciphertext=excluded.ciphertext,key_version=excluded.key_version,
                updated_at=excluded.updated_at""",
                (connection_id, name, ciphertext, 1, now, now),
            )

    def delete_tool_secret(self, connection_id: str, name: str) -> None:
        """Permanently remove one encrypted credential without returning its value."""

        self.get_tool_connection(connection_id)
        with self.transaction() as conn:
            result = self.execute(
                conn,
                "DELETE FROM tool_secrets WHERE connection_id=? AND name=?",
                (connection_id, name),
            )
            if result.rowcount != 1:
                raise NotFound("tool connection secret", f"{connection_id}/{name}")

    def get_tool_secret_ciphertexts(self, connection_id: str) -> dict[str, str]:
        self.get_tool_connection(connection_id)
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn,
                "SELECT name,ciphertext FROM tool_secrets WHERE connection_id=?",
                (connection_id,),
            )
        return {str(row["name"]): str(row["ciphertext"]) for row in rows}

    def _configured_secret_names(
        self, conn: Connection, connection_ids: list[str]
    ) -> dict[str, set[str]]:
        if not connection_ids:
            return {}
        placeholders = ",".join("?" for _ in connection_ids)
        rows = self.fetchall(
            conn,
            f"SELECT connection_id,name FROM tool_secrets WHERE connection_id IN ({placeholders})",
            connection_ids,
        )
        result: dict[str, set[str]] = {}
        for row in rows:
            result.setdefault(str(row["connection_id"]), set()).add(str(row["name"]))
        return result

    @staticmethod
    def _tool_connection(row: Row, configured: set[str]) -> ToolConnectionView:
        return ToolConnectionView(
            id=row["id"],
            workspace_id=row["workspace_id"],
            name=row["name"],
            provider=row["provider"],
            transport=row["transport"],
            base_url=row["base_url"],
            allowed_hosts=list(loads(row["allowed_hosts_json"], [])),
            allowed_ports=set(loads(row["allowed_ports_json"], [443])),
            allow_private_network=bool(row["allow_private_network"]),
            authorities=set(loads(row["authorities_json"], [])),
            scopes=set(loads(row["scopes_json"], [])),
            secret_names=set(loads(row["secret_names_json"], [])),
            configured_secret_names=configured,
            config=dict(loads(row["config_json"], {})),
            enabled=bool(row["enabled"]),
            status=row["status"],
            health_status=ToolHealth(row["health_status"]),
            health_message=row["health_message"],
            version=int(row["version"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def create_mcp_server(
        self, request: McpServerCreate, server_id: str | None = None
    ) -> McpServerView:
        if request.connection_id:
            self.get_tool_connection(request.connection_id)
        server_id = server_id or new_id("mcp")
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO mcp_servers(
                id,name,transport,command_json,url,version_pin,connection_id,enabled,
                allowed_tools_json,tool_authorities_json,discovered_tools_json,health_status,
                version,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    server_id,
                    request.name,
                    request.transport,
                    self.json_param(request.command),
                    request.url,
                    request.version_pin,
                    request.connection_id,
                    request.enabled,
                    self.json_param(sorted(request.allowed_tools)),
                    self.json_param(
                        {
                            name: authority.value
                            for name, authority in request.tool_authorities.items()
                        }
                    ),
                    self.json_param([]),
                    ToolHealth.UNKNOWN.value,
                    1,
                    now,
                    now,
                ),
            )
        return self.get_mcp_server(server_id)

    def list_mcp_servers(self) -> list[McpServerView]:
        with self.read_connection() as conn:
            rows = self.fetchall(conn, "SELECT * FROM mcp_servers ORDER BY name")
        return [self._mcp_server(row) for row in rows]

    def get_mcp_server(self, server_id: str) -> McpServerView:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT * FROM mcp_servers WHERE id=?", (server_id,))
        if row is None:
            raise NotFound("MCP server", server_id)
        return self._mcp_server(row)

    def update_mcp_server(self, server_id: str, request: McpServerUpdate) -> McpServerView:
        current = self.get_mcp_server(server_id)
        fields = request.model_fields_set
        connection_id = (
            request.connection_id if "connection_id" in fields else current.connection_id
        )
        if connection_id:
            self.get_tool_connection(connection_id)
        values = (
            request.name or current.name,
            self.json_param(request.command if request.command is not None else current.command),
            request.url if "url" in fields else current.url,
            request.version_pin or current.version_pin,
            connection_id,
            request.enabled if request.enabled is not None else current.enabled,
            self.json_param(
                sorted(
                    request.allowed_tools
                    if request.allowed_tools is not None
                    else current.allowed_tools
                )
            ),
            self.json_param(
                {
                    name: authority.value
                    for name, authority in (
                        request.tool_authorities
                        if request.tool_authorities is not None
                        else current.tool_authorities
                    ).items()
                }
            ),
            iso_now(),
            server_id,
            current.version,
        )
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE mcp_servers SET name=?,command_json=?,url=?,version_pin=?,
                connection_id=?,enabled=?,allowed_tools_json=?,tool_authorities_json=?,
                version=version+1,updated_at=?
                WHERE id=? AND version=?""",
                values,
            )
            if result.rowcount != 1:
                raise Conflict("MCP server was updated concurrently")
        return self.get_mcp_server(server_id)

    def set_mcp_server_health(
        self,
        server_id: str,
        health: ToolHealth,
        message: str | None,
        discovered_tools: list[dict[str, Any]] | None = None,
    ) -> McpServerView:
        self.get_mcp_server(server_id)
        with self.transaction() as conn:
            if discovered_tools is None:
                self.execute(
                    conn,
                    """UPDATE mcp_servers SET health_status=?,health_message=?,
                    version=version+1,updated_at=? WHERE id=?""",
                    (health.value, message, iso_now(), server_id),
                )
            else:
                self.execute(
                    conn,
                    """UPDATE mcp_servers SET health_status=?,health_message=?,
                    discovered_tools_json=?,version=version+1,updated_at=? WHERE id=?""",
                    (
                        health.value,
                        message,
                        self.json_param(discovered_tools),
                        iso_now(),
                        server_id,
                    ),
                )
        return self.get_mcp_server(server_id)

    def delete_mcp_server(self, server_id: str) -> McpServerView:
        current = self.get_mcp_server(server_id)
        with self.transaction() as conn:
            self.execute(conn, "DELETE FROM mcp_servers WHERE id=?", (server_id,))
        return current

    @staticmethod
    def _mcp_server(row: Row) -> McpServerView:
        discovered = list(loads(row["discovered_tools_json"], []))
        return McpServerView(
            id=row["id"],
            name=row["name"],
            transport=row["transport"],
            command=list(loads(row["command_json"], [])),
            url=row["url"],
            version_pin=row["version_pin"],
            connection_id=row["connection_id"],
            enabled=bool(row["enabled"]),
            allowed_tools=set(loads(row["allowed_tools_json"], [])),
            tool_authorities=dict(loads(row["tool_authorities_json"], {})),
            discovered_tools=discovered,
            discovered_tool_count=len(discovered),
            health_status=ToolHealth(row["health_status"]),
            health_message=row["health_message"],
            version=int(row["version"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def create_tool_invocation(
        self,
        *,
        invocation_id: str,
        tool_call_id: str,
        workspace_id: str,
        run_id: str,
        agent_instance_id: str,
        tool_name: str,
        approval_id: str,
        request: dict[str, Any],
        envelope: dict[str, Any],
    ) -> ToolInvocationView:
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO tool_invocations(
                id,tool_call_id,workspace_id,run_id,agent_instance_id,tool_name,state,
                approval_id,request_json,envelope_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    invocation_id,
                    tool_call_id,
                    workspace_id,
                    run_id,
                    agent_instance_id,
                    tool_name,
                    "awaiting_approval",
                    approval_id,
                    self.json_param(request),
                    self.json_param(envelope),
                    now,
                    now,
                ),
            )
            return self.get_tool_invocation(invocation_id)

    def record_tool_test(
        self,
        *,
        workspace_id: str,
        run_id: str,
        agent_instance_id: str,
        tool_name: str,
        request: dict[str, Any],
        result: dict[str, Any],
    ) -> ToolInvocationView:
        invocation_id = new_id("toolinv")
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO tool_invocations(
                id,tool_call_id,workspace_id,run_id,agent_instance_id,tool_name,state,
                approval_id,request_json,envelope_json,result_json,created_at,updated_at,completed_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    invocation_id,
                    new_id("toolcall"),
                    workspace_id,
                    run_id,
                    agent_instance_id,
                    tool_name,
                    "succeeded",
                    None,
                    self.json_param(request),
                    self.json_param({}),
                    self.json_param(result),
                    now,
                    now,
                    now,
                ),
            )
            # Read back inside the same transaction. A failure here (a mapper that
            # cannot decode the row, for instance) must roll the insert back rather
            # than leave a committed invocation behind an error response.
            return self.get_tool_invocation(invocation_id)

    def list_tool_invocations(
        self, run_id: str | None = None, limit: int = 100
    ) -> list[ToolInvocationView]:
        limit = max(1, min(limit, 500))
        with self.read_connection() as conn:
            if run_id:
                rows = self.fetchall(
                    conn,
                    "SELECT * FROM tool_invocations WHERE run_id=? ORDER BY created_at DESC LIMIT ?",
                    (run_id, limit),
                )
            else:
                rows = self.fetchall(
                    conn,
                    "SELECT * FROM tool_invocations ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                )
        return [self._tool_invocation(row) for row in rows]

    def get_tool_invocation(self, invocation_id: str) -> ToolInvocationView:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT * FROM tool_invocations WHERE id=?", (invocation_id,))
        if row is None:
            raise NotFound("tool invocation", invocation_id)
        return self._tool_invocation(row)

    def get_tool_invocation_envelope(self, invocation_id: str) -> dict[str, Any]:
        with self.read_connection() as conn:
            row = self.fetchone(
                conn, "SELECT envelope_json FROM tool_invocations WHERE id=?", (invocation_id,)
            )
        if row is None:
            raise NotFound("tool invocation", invocation_id)
        return dict(loads(row["envelope_json"], {}))

    def get_tool_invocation_by_approval(self, approval_id: str) -> ToolInvocationView | None:
        with self.read_connection() as conn:
            row = self.fetchone(
                conn, "SELECT * FROM tool_invocations WHERE approval_id=?", (approval_id,)
            )
        return None if row is None else self._tool_invocation(row)

    def claim_tool_invocation(
        self, invocation_id: str, *, lease_seconds: int = 300
    ) -> ToolInvocationView:
        lease_seconds = max(30, min(lease_seconds, 7200))
        now = iso_now()
        expires = (
            (datetime.now(UTC) + timedelta(seconds=lease_seconds))
            .isoformat()
            .replace("+00:00", "Z")
        )
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE tool_invocations SET state='running',updated_at=?,
                lease_expires_at=?,attempt_count=attempt_count+1
                WHERE id=? AND state='awaiting_approval'""",
                (now, expires, invocation_id),
            )
            if result.rowcount != 1:
                row = self.fetchone(
                    conn, "SELECT state FROM tool_invocations WHERE id=?", (invocation_id,)
                )
                if row is None:
                    raise NotFound("tool invocation", invocation_id)
                raise Conflict(f"Tool invocation is already {row['state']}")
        return self.get_tool_invocation(invocation_id)

    def fail_stale_tool_invocation(self, invocation_id: str, reason: str) -> ToolInvocationView:
        """Resolve an expired in-flight write without ever repeating it implicitly."""

        now = iso_now()
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE tool_invocations SET state='failed',error=?,updated_at=?,
                completed_at=?,lease_expires_at=NULL,continuation_state='pending'
                WHERE id=? AND state='running' AND lease_expires_at IS NOT NULL
                AND lease_expires_at<=?""",
                (reason[:1000], now, now, invocation_id, now),
            )
            if result.rowcount != 1:
                row = self.fetchone(
                    conn, "SELECT state FROM tool_invocations WHERE id=?", (invocation_id,)
                )
                if row is None:
                    raise NotFound("tool invocation", invocation_id)
                raise Conflict(
                    f"Tool invocation {invocation_id!r} is {row['state']!r} or its lease is active"
                )
        return self.get_tool_invocation(invocation_id)

    def reset_stale_tool_invocation(self, invocation_id: str) -> ToolInvocationView:
        """Return a provably not-started expired invocation to its approved queue."""

        now = iso_now()
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE tool_invocations SET state='awaiting_approval',updated_at=?,
                lease_expires_at=NULL WHERE id=? AND state='running'
                AND lease_expires_at IS NOT NULL AND lease_expires_at<=?""",
                (now, invocation_id, now),
            )
            if result.rowcount != 1:
                raise Conflict("Tool invocation lease is still active or no longer running")
        return self.get_tool_invocation(invocation_id)

    def finish_tool_invocation(
        self, invocation_id: str, *, result: dict[str, Any] | None, error: str | None
    ) -> ToolInvocationView:
        state = "succeeded" if error is None else "failed"
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """UPDATE tool_invocations SET state=?,result_json=?,error=?,
                updated_at=?,completed_at=?,lease_expires_at=NULL,
                continuation_state='pending' WHERE id=? AND state='running'""",
                (
                    state,
                    self.json_param(result) if result is not None else None,
                    error,
                    now,
                    now,
                    invocation_id,
                ),
            )
        return self.get_tool_invocation(invocation_id)

    def deny_tool_invocation(self, invocation_id: str) -> ToolInvocationView:
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """UPDATE tool_invocations SET state='denied',error='operator denied approval',
                updated_at=?,completed_at=?,continuation_state='pending'
                WHERE id=? AND state='awaiting_approval'""",
                (now, now, invocation_id),
            )
        return self.get_tool_invocation(invocation_id)

    def revoke_tool_invocation(self, invocation_id: str, reason: str) -> ToolInvocationView:
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """UPDATE tool_invocations SET state='denied',error=?,updated_at=?,completed_at=?,
                continuation_state='pending' WHERE id=? AND state='awaiting_approval'""",
                (reason[:1000], now, now, invocation_id),
            )
        return self.get_tool_invocation(invocation_id)

    def claim_tool_continuation(
        self,
        invocation_id: str,
        *,
        owner: str | None = None,
        lease_seconds: int = 120,
    ) -> bool:
        """Lease a durable pending continuation for dispatch.

        Only a never-started pending continuation is claimable. Once dispatch begins,
        an expired lease is indeterminate and must never be replayed automatically:
        the runtime may have committed message or artifact effects before crashing.
        """

        owner = owner or new_id("lease")
        lease_seconds = max(30, min(lease_seconds, 600))
        now = iso_now()
        expires = (
            (datetime.now(UTC) + timedelta(seconds=lease_seconds))
            .isoformat()
            .replace("+00:00", "Z")
        )
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE tool_invocations SET continuation_state='dispatching',
                continuation_lease_owner=?,continuation_lease_expires_at=?,updated_at=?
                WHERE id=? AND state IN ('succeeded','failed','denied')
                AND continuation_state='pending'""",
                (owner, expires, now, invocation_id),
            )
            if result.rowcount == 1:
                return True
            row = self.fetchone(
                conn, "SELECT id FROM tool_invocations WHERE id=?", (invocation_id,)
            )
            if row is None:
                raise NotFound("tool invocation", invocation_id)
            return False

    def renew_tool_continuation(
        self, invocation_id: str, owner: str, *, lease_seconds: int = 120
    ) -> None:
        lease_seconds = max(30, min(lease_seconds, 600))
        expires = (
            (datetime.now(UTC) + timedelta(seconds=lease_seconds))
            .isoformat()
            .replace("+00:00", "Z")
        )
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE tool_invocations SET continuation_lease_expires_at=?,updated_at=?
                WHERE id=? AND continuation_state='dispatching'
                AND continuation_lease_owner=?""",
                (expires, iso_now(), invocation_id, owner),
            )
            if result.rowcount != 1:
                raise Conflict("Tool continuation dispatch lease was lost")

    def finish_tool_continuation(
        self, invocation_id: str, *, owner: str | None = None
    ) -> ToolInvocationView:
        now = iso_now()
        with self.transaction() as conn:
            result = self.execute(
                conn,
                # The owner predicate is composed in Python rather than passed as a
                # parameter inside `? IS NULL`: PostgreSQL cannot infer a type for a bare
                # parameter there and rejects the statement with IndeterminateDatatype.
                # SQLite accepts it, which is why this shape survived the test suite while
                # failing every approval decision on a real deployment.
                """UPDATE tool_invocations SET continuation_state='dispatched',
                continuation_dispatched_at=?,continuation_lease_owner=NULL,
                continuation_lease_expires_at=NULL,updated_at=?
                WHERE id=? AND continuation_state='dispatching'"""
                + ("" if owner is None else " AND continuation_lease_owner=?"),
                (now, now, invocation_id) if owner is None else (now, now, invocation_id, owner),
            )
            if result.rowcount != 1:
                raise Conflict("Tool continuation is not currently leased for dispatch")
        return self.get_tool_invocation(invocation_id)

    def mark_tool_continuation_indeterminate(
        self, invocation_id: str, *, owner: str | None = None
    ) -> ToolInvocationView:
        """Quarantine a started continuation whose completion cannot be proven.

        This is intentionally terminal for automatic recovery. An operator may inspect
        the stable continuation turn before deciding whether any manual follow-up is
        appropriate, but the platform never risks duplicating model/artifact effects.
        """

        with self.transaction() as conn:
            self.execute(
                conn,
                # Same untypeable-parameter shape. This one runs from
                # `tool_broker.recover()` in the application lifespan, so it could refuse
                # to boot the service, not merely fail a request.
                """UPDATE tool_invocations SET continuation_state='indeterminate',
                continuation_lease_owner=NULL,continuation_lease_expires_at=NULL,updated_at=?
                WHERE id=? AND continuation_state='dispatching'"""
                + ("" if owner is None else " AND continuation_lease_owner=?"),
                (iso_now(), invocation_id) if owner is None else (iso_now(), invocation_id, owner),
            )
        return self.get_tool_invocation(invocation_id)

    def list_recoverable_tool_invocations(self, limit: int = 100) -> list[ToolInvocationView]:
        now = iso_now()
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn,
                """SELECT ti.* FROM tool_invocations ti
                LEFT JOIN approvals a ON a.id=ti.approval_id WHERE
                (ti.state='awaiting_approval' AND a.state IS NOT NULL AND a.state<>'pending')
                OR (ti.state='running' AND ti.lease_expires_at IS NOT NULL
                    AND ti.lease_expires_at<=?)
                OR (ti.state IN ('succeeded','failed','denied') AND
                    (ti.continuation_state='pending' OR
                     (ti.continuation_state='dispatching'
                      AND ti.continuation_lease_expires_at<=?)))
                ORDER BY ti.updated_at LIMIT ?""",
                (now, now, max(1, min(limit, 1000))),
            )
        return [self._tool_invocation(row) for row in rows]

    @staticmethod
    def _tool_invocation(row: Row) -> ToolInvocationView:
        return ToolInvocationView(
            id=row["id"],
            tool_call_id=row["tool_call_id"],
            workspace_id=row["workspace_id"],
            run_id=row["run_id"],
            agent_instance_id=row["agent_instance_id"],
            tool_name=row["tool_name"],
            state=row["state"],
            approval_id=row["approval_id"],
            request=dict(loads(row["request_json"], {})),
            result=None if row["result_json"] is None else dict(loads(row["result_json"], {})),
            error=row["error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row["completed_at"],
            lease_expires_at=row["lease_expires_at"],
            attempt_count=int(row["attempt_count"]),
            continuation_state=row["continuation_state"],
            continuation_lease_owner=row["continuation_lease_owner"],
            continuation_lease_expires_at=row["continuation_lease_expires_at"],
            continuation_dispatched_at=row["continuation_dispatched_at"],
        )

    # Approvals ------------------------------------------------------------------
    def create_approval(
        self,
        workspace_id: str,
        run_id: str | None,
        kind: str,
        title: str,
        summary: str,
        details: dict[str, Any],
        approval_id: str | None = None,
        continuation_kind: str = "runtime",
        continuation_id: str | None = None,
    ) -> ApprovalView:
        approval_id = approval_id or new_id("approval")
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO approvals
                (id,workspace_id,run_id,state,kind,title,summary,details_json,
                 continuation_kind,continuation_id,version,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    approval_id,
                    workspace_id,
                    run_id,
                    ApprovalState.PENDING.value,
                    kind,
                    title,
                    summary,
                    self.json_param(details),
                    continuation_kind,
                    continuation_id,
                    1,
                    now,
                ),
            )
        return self.get_approval(approval_id)

    def list_approvals(
        self, state: ApprovalState | None = None, run_id: str | None = None
    ) -> list[ApprovalView]:
        clauses: list[str] = []
        params: list[Any] = []
        if state:
            clauses.append("state=?")
            params.append(state.value if isinstance(state, ApprovalState) else state)
        if run_id:
            clauses.append("run_id=?")
            params.append(run_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn, f"SELECT * FROM approvals {where} ORDER BY created_at DESC", params
            )
        return [self._approval(row) for row in rows]

    def get_approval(self, approval_id: str) -> ApprovalView:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT * FROM approvals WHERE id=?", (approval_id,))
        if row is None:
            raise NotFound("approval", approval_id)
        return self._approval(row)

    def decide_approval(
        self, approval_id: str, approved: bool, comment: str | None, scope: str
    ) -> ApprovalView:
        if scope not in {"once", "run", "workspace"}:
            raise ValueError("unknown approval decision scope")
        if approved and scope != "once":
            raise PolicyDenied(
                "Reusable approval grants are unavailable; approvals may authorize "
                "only one exact continuation"
            )
        state = ApprovalState.APPROVED if approved else ApprovalState.DENIED
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE approvals SET state=?,decided_at=?,decision_comment=?,
                decision_scope=?,version=version+1,
                continuation_dispatch_state=CASE
                  WHEN continuation_id IS NOT NULL
                   AND continuation_kind IN ('tool','hook','skill','runtime')
                  THEN 'pending' ELSE 'none' END,
                continuation_lease_owner=NULL,continuation_lease_expires_at=NULL,
                continuation_last_error=NULL
                """
                "WHERE id=? AND state=?",
                (state.value, iso_now(), comment, scope, approval_id, ApprovalState.PENDING.value),
            )
            if result.rowcount != 1:
                row = self.fetchone(conn, "SELECT state FROM approvals WHERE id=?", (approval_id,))
                if row is None:
                    raise NotFound("approval", approval_id)
                raise Conflict(f"Approval is already {row['state']}.")
        return self.get_approval(approval_id)

    def claim_approval_continuation(
        self,
        approval_id: str,
        *,
        owner: str,
        lease_seconds: int = 120,
    ) -> ApprovalView | None:
        """Lease one decided approval continuation for idempotent dispatch."""

        lease_seconds = max(30, min(lease_seconds, 1800))
        now = iso_now()
        expires_at = (
            (datetime.now(UTC) + timedelta(seconds=lease_seconds))
            .isoformat()
            .replace("+00:00", "Z")
        )
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE approvals SET continuation_dispatch_state='dispatching',
                continuation_lease_owner=?,continuation_lease_expires_at=?,
                continuation_attempt_count=continuation_attempt_count+1,
                continuation_last_error=NULL
                WHERE id=? AND state<>'pending' AND continuation_id IS NOT NULL AND
                (continuation_dispatch_state='pending' OR
                 (continuation_dispatch_state='dispatching' AND
                  continuation_lease_expires_at IS NOT NULL AND
                  continuation_lease_expires_at<=?))""",
                (owner, expires_at, approval_id, now),
            )
        return self.get_approval(approval_id) if result.rowcount == 1 else None

    def finish_approval_continuation(
        self,
        approval_id: str,
        *,
        owner: str,
    ) -> ApprovalView:
        now = iso_now()
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE approvals SET continuation_dispatch_state='dispatched',
                continuation_lease_owner=NULL,continuation_lease_expires_at=NULL,
                continuation_dispatched_at=?,continuation_last_error=NULL
                WHERE id=? AND continuation_dispatch_state='dispatching'
                AND continuation_lease_owner=?""",
                (now, approval_id, owner),
            )
            if result.rowcount != 1:
                row = self.fetchone(
                    conn,
                    "SELECT continuation_dispatch_state FROM approvals WHERE id=?",
                    (approval_id,),
                )
                if row is None:
                    raise NotFound("approval", approval_id)
                if row["continuation_dispatch_state"] != "dispatched":
                    raise Conflict("Approval continuation lease is no longer owned")
        return self.get_approval(approval_id)

    def renew_approval_continuation(
        self,
        approval_id: str,
        *,
        owner: str,
        lease_seconds: int = 120,
    ) -> ApprovalView:
        lease_seconds = max(30, min(lease_seconds, 1800))
        expires_at = (
            (datetime.now(UTC) + timedelta(seconds=lease_seconds))
            .isoformat()
            .replace("+00:00", "Z")
        )
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE approvals SET continuation_lease_expires_at=?
                WHERE id=? AND continuation_dispatch_state='dispatching'
                AND continuation_lease_owner=?""",
                (expires_at, approval_id, owner),
            )
            if result.rowcount != 1:
                row = self.fetchone(conn, "SELECT id FROM approvals WHERE id=?", (approval_id,))
                if row is None:
                    raise NotFound("approval", approval_id)
                raise Conflict("Approval continuation lease is no longer owned")
        return self.get_approval(approval_id)

    def release_approval_continuation(
        self,
        approval_id: str,
        *,
        owner: str,
        error_code: str,
    ) -> ApprovalView:
        """Return a failed dispatch to the durable inbox without storing raw errors."""

        bounded_error = error_code[:120]
        with self.transaction() as conn:
            result = self.execute(
                conn,
                """UPDATE approvals SET continuation_dispatch_state='pending',
                continuation_lease_owner=NULL,continuation_lease_expires_at=NULL,
                continuation_last_error=?
                WHERE id=? AND continuation_dispatch_state='dispatching'
                AND continuation_lease_owner=?""",
                (bounded_error, approval_id, owner),
            )
            if result.rowcount != 1:
                row = self.fetchone(conn, "SELECT id FROM approvals WHERE id=?", (approval_id,))
                if row is None:
                    raise NotFound("approval", approval_id)
                raise Conflict("Approval continuation lease is no longer owned")
        return self.get_approval(approval_id)

    def list_recoverable_approval_continuations(
        self,
        *,
        limit: int = 100,
    ) -> list[ApprovalView]:
        now = iso_now()
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn,
                """SELECT * FROM approvals WHERE state<>'pending'
                AND continuation_id IS NOT NULL AND
                (continuation_dispatch_state='pending' OR
                 (continuation_dispatch_state='dispatching' AND
                  continuation_lease_expires_at IS NOT NULL AND
                  continuation_lease_expires_at<=?))
                ORDER BY created_at LIMIT ?""",
                (now, max(1, min(limit, 1000))),
            )
        return [self._approval(row) for row in rows]

    @staticmethod
    def _approval(row: Row) -> ApprovalView:
        return ApprovalView(
            id=row["id"],
            workspace_id=row["workspace_id"],
            run_id=row["run_id"],
            state=ApprovalState(row["state"]),
            kind=row["kind"],
            title=row["title"],
            summary=row["summary"],
            details=dict(loads(row["details_json"], {})),
            continuation_kind=row["continuation_kind"],
            continuation_id=row["continuation_id"],
            version=int(row["version"]),
            created_at=row["created_at"],
            decided_at=row["decided_at"],
            decision_comment=row["decision_comment"],
            decision_scope=row["decision_scope"],
            continuation_dispatch_state=row["continuation_dispatch_state"],
            continuation_attempt_count=int(row["continuation_attempt_count"]),
            continuation_dispatched_at=row["continuation_dispatched_at"],
        )

    # Artifacts ------------------------------------------------------------------
    def create_artifact_record(
        self,
        workspace_id: str,
        run_id: str | None,
        name: str,
        media_type: str,
        sha256: str,
        size_bytes: int,
        storage_path: str,
        metadata: dict[str, Any],
        artifact_id: str | None = None,
    ) -> ArtifactView:
        artifact_id = artifact_id or new_id("artifact")
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO artifacts(id,workspace_id,run_id,name,media_type,sha256,size_bytes,storage_path,metadata_json,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    artifact_id,
                    workspace_id,
                    run_id,
                    name,
                    media_type,
                    sha256,
                    size_bytes,
                    storage_path,
                    self.json_param(metadata),
                    now,
                ),
            )
        return self.get_artifact(artifact_id)

    def get_artifact(self, artifact_id: str) -> ArtifactView:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT * FROM artifacts WHERE id=?", (artifact_id,))
        if row is None:
            raise NotFound("artifact", artifact_id)
        return ArtifactView(
            id=row["id"],
            workspace_id=row["workspace_id"],
            run_id=row["run_id"],
            name=row["name"],
            media_type=row["media_type"],
            sha256=row["sha256"],
            size_bytes=int(row["size_bytes"]),
            storage_path=row["storage_path"],
            metadata=dict(loads(row["metadata_json"], {})),
            created_at=row["created_at"],
        )

    def list_artifacts(self, workspace_id: str, run_id: str | None = None) -> list[ArtifactView]:
        with self.read_connection() as conn:
            if run_id:
                rows = self.fetchall(
                    conn,
                    "SELECT id FROM artifacts WHERE workspace_id=? AND run_id=? ORDER BY created_at DESC",
                    (workspace_id, run_id),
                )
            else:
                rows = self.fetchall(
                    conn,
                    "SELECT id FROM artifacts WHERE workspace_id=? ORDER BY created_at DESC",
                    (workspace_id,),
                )
        return [self.get_artifact(row["id"]) for row in rows]

    # Context manifests -----------------------------------------------------------
    def create_context_manifest(self, manifest: dict[str, Any]) -> dict[str, Any]:
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO context_manifests
                (id,workspace_id,run_id,agent_instance_id,model_profile,manifest_json,created_at)
                VALUES(?,?,?,?,?,?,?)""",
                (
                    manifest["context_id"],
                    manifest["workspace_id"],
                    manifest["run_id"],
                    manifest["agent_instance_id"],
                    manifest["model_profile"],
                    self.json_param(manifest),
                    manifest["created_at"],
                ),
            )
        return self.get_context_manifest(manifest["context_id"])

    def get_context_manifest(self, context_id: str) -> dict[str, Any]:
        with self.read_connection() as conn:
            row = self.fetchone(
                conn, "SELECT manifest_json FROM context_manifests WHERE id=?", (context_id,)
            )
        if row is None:
            raise NotFound("context manifest", context_id)
        return dict(loads(row["manifest_json"], {}))

    def list_context_manifests(self, run_id: str) -> list[dict[str, Any]]:
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn,
                "SELECT manifest_json FROM context_manifests WHERE run_id=? ORDER BY created_at DESC",
                (run_id,),
            )
        return [dict(loads(row["manifest_json"], {})) for row in rows]

    # Knowledge bases ------------------------------------------------------------
    def create_knowledge_base(
        self,
        workspace_id: str,
        *,
        name: str,
        kind: str,
        source: str,
        permissions: list[str],
        retrieval: dict[str, Any],
        memory_write_mode: str,
        knowledge_base_id: str | None = None,
    ) -> dict[str, Any]:
        self.get_workspace(workspace_id)
        with self.read_connection() as conn:
            duplicate = self.fetchone(
                conn,
                "SELECT id FROM knowledge_bases WHERE workspace_id=? AND name=?",
                (workspace_id, name),
            )
        if duplicate is not None:
            raise Conflict(
                f"A knowledge base named {name!r} is already attached to this workspace."
            )
        knowledge_base_id = knowledge_base_id or new_id("kb")
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO knowledge_bases
                (id,workspace_id,name,kind,source,status,attached,permissions_json,retrieval_json,
                 memory_write_mode,size_bytes,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    knowledge_base_id,
                    workspace_id,
                    name,
                    kind,
                    source,
                    "ready",
                    1,
                    self.json_param(permissions),
                    self.json_param(retrieval),
                    memory_write_mode,
                    0,
                    now,
                    now,
                ),
            )
        return self.get_knowledge_base(knowledge_base_id)

    def get_knowledge_base(self, knowledge_base_id: str) -> dict[str, Any]:
        with self.read_connection() as conn:
            row = self.fetchone(
                conn, "SELECT * FROM knowledge_bases WHERE id=?", (knowledge_base_id,)
            )
        if row is None:
            raise NotFound("knowledge base", knowledge_base_id)
        return {
            "id": row["id"],
            "workspace_id": row["workspace_id"],
            "name": row["name"],
            "kind": row["kind"],
            "source": row["source"],
            "status": row["status"],
            "attached": bool(row["attached"]),
            "permissions": loads(row["permissions_json"], []),
            "retrieval": loads(row["retrieval_json"], {}),
            "memory_write_mode": row["memory_write_mode"],
            "size_bytes": int(row["size_bytes"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_knowledge_bases(self, workspace_id: str) -> list[dict[str, Any]]:
        self.get_workspace(workspace_id)
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn,
                "SELECT id FROM knowledge_bases WHERE workspace_id=? ORDER BY name,id",
                (workspace_id,),
            )
        return [self.get_knowledge_base(str(row["id"])) for row in rows]

    def update_knowledge_base(
        self,
        knowledge_base_id: str,
        *,
        attached: bool | None = None,
        retrieval: dict[str, Any] | None = None,
        memory_write_mode: str | None = None,
        reindex: bool = False,
    ) -> dict[str, Any]:
        current = self.get_knowledge_base(knowledge_base_id)
        next_attached = current["attached"] if attached is None else attached
        next_retrieval = current["retrieval"] if retrieval is None else retrieval
        next_write_mode = (
            current["memory_write_mode"] if memory_write_mode is None else memory_write_mode
        )
        status = "ready" if reindex or current["status"] == "ready" else current["status"]
        with self.transaction() as conn:
            self.execute(
                conn,
                """UPDATE knowledge_bases
                SET attached=?,retrieval_json=?,memory_write_mode=?,status=?,updated_at=?
                WHERE id=?""",
                (
                    int(next_attached),
                    self.json_param(next_retrieval),
                    next_write_mode,
                    status,
                    iso_now(),
                    knowledge_base_id,
                ),
            )
        return self.get_knowledge_base(knowledge_base_id)

    # Memory ---------------------------------------------------------------------
    def create_memory_item(
        self,
        workspace_id: str,
        namespace: str,
        kind: str,
        content: str,
        metadata: dict[str, Any],
        source_refs: list[str],
        state: str = "candidate",
        memory_id: str | None = None,
    ) -> dict[str, Any]:
        memory_id = memory_id or new_id("mem")
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO memory_items
                (id,workspace_id,namespace,kind,state,content,metadata_json,source_refs_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    memory_id,
                    workspace_id,
                    namespace,
                    kind,
                    state,
                    content,
                    self.json_param(metadata),
                    self.json_param(source_refs),
                    now,
                    now,
                ),
            )
        return self.get_memory_item(memory_id)

    def get_memory_item(self, memory_id: str) -> dict[str, Any]:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT * FROM memory_items WHERE id=?", (memory_id,))
        if row is None:
            raise NotFound("memory item", memory_id)
        return {
            "id": row["id"],
            "workspace_id": row["workspace_id"],
            "namespace": row["namespace"],
            "kind": row["kind"],
            "state": row["state"],
            "content": row["content"],
            "metadata": loads(row["metadata_json"], {}),
            "source_refs": loads(row["source_refs_json"], []),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def search_memory(
        self, workspace_id: str, query: str, namespace: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        clauses = ["workspace_id=?", "content LIKE ?"]
        params: list[Any] = [workspace_id, f"%{query}%"]
        if namespace:
            clauses.append("namespace=?")
            params.append(namespace)
        params.append(limit)
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn,
                f"SELECT id FROM memory_items WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                params,
            )
        return [self.get_memory_item(row["id"]) for row in rows]

    def update_memory_item(
        self, memory_id: str, *, content: str, namespace: str, kind: str, state: str
    ) -> dict[str, Any]:
        with self.transaction() as conn:
            updated = self.execute(
                conn,
                "UPDATE memory_items SET content=?,namespace=?,kind=?,state=?,updated_at=? WHERE id=?",
                (content, namespace, kind, state, iso_now(), memory_id),
            )
            if updated.rowcount != 1:
                raise NotFound("memory item", memory_id)
        return self.get_memory_item(memory_id)

    def delete_memory_item(self, memory_id: str) -> dict[str, Any]:
        item = self.get_memory_item(memory_id)
        with self.transaction() as conn:
            self.execute(conn, "DELETE FROM memory_items WHERE id=?", (memory_id,))
        return item

    def update_task(
        self,
        task_id: str,
        *,
        title: str,
        description: str,
        state: TaskState,
        assignee_agent_instance_id: str | None,
        expected: TaskState | Iterable[TaskState] | None = None,
    ) -> TaskView:
        """Edit a task's fields and state together.

        The state half goes through the same guarded compare-and-set as
        :meth:`update_task_state`: this used to be a plain UPDATE, so the operator
        edit endpoint was one of the write paths that could rewrite a terminal
        outcome regardless of what the caller had checked beforehand. Unlike
        ``update_task_state`` this one sets the assignee unconditionally, because
        an edit that omits an assignee means "unassign".
        """
        self._apply_state_transition(
            table="tasks",
            entity="task",
            row_id=task_id,
            requested=TaskState(state),
            parse=TaskState,
            validate=require_task_transition,
            expected=expected,
            expected_version=None,
            strict=True,
            assignments=", title=?, description=?, assignee_agent_instance_id=?",
            assignment_params=(title, description, assignee_agent_instance_id),
        )
        return self.get_task(task_id)

    # Execution jobs --------------------------------------------------------------
    def create_execution_job(self, envelope: dict[str, Any]) -> None:
        now = iso_now()
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO execution_jobs
                (id,workspace_id,run_id,agent_instance_id,tool_call_id,tool_name,backend,state,envelope_json,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    envelope["execution_id"],
                    envelope["workspace_id"],
                    envelope["run_id"],
                    envelope["agent_instance_id"],
                    envelope["tool_call_id"],
                    envelope["tool_name"],
                    envelope["backend"],
                    "queued",
                    self.json_param(envelope),
                    now,
                ),
            )

    def update_execution_job(
        self, execution_id: str, state: str, result: dict[str, Any] | None = None
    ) -> None:
        now = iso_now()
        started_at = now if state == "running" else None
        completed_at = (
            now if state in {"succeeded", "failed", "cancelled", "timed_out", "closed"} else None
        )
        with self.transaction() as conn:
            updated = self.execute(
                conn,
                """UPDATE execution_jobs SET state=?, result_json=COALESCE(?,result_json),
                started_at=COALESCE(started_at,?), completed_at=COALESCE(?,completed_at) WHERE id=?""",
                (
                    state,
                    self.json_param(result) if result is not None else None,
                    started_at,
                    completed_at,
                    execution_id,
                ),
            )
            if updated.rowcount != 1:
                raise NotFound("execution job", execution_id)

    def list_execution_jobs(self, run_id: str) -> list[dict[str, Any]]:
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn, "SELECT * FROM execution_jobs WHERE run_id=? ORDER BY created_at", (run_id,)
            )
        return [
            {
                "id": row["id"],
                "workspace_id": row["workspace_id"],
                "run_id": row["run_id"],
                "agent_instance_id": row["agent_instance_id"],
                "tool_call_id": row["tool_call_id"],
                "tool_name": row["tool_name"],
                "backend": row["backend"],
                "state": row["state"],
                "envelope": loads(row["envelope_json"], {}),
                "result": loads(row["result_json"], None),
                "created_at": row["created_at"],
                "started_at": row["started_at"],
                "completed_at": row["completed_at"],
            }
            for row in rows
        ]

    def get_execution_job(self, execution_id: str) -> dict[str, Any] | None:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT * FROM execution_jobs WHERE id=?", (execution_id,))
        if row is None:
            return None
        return {
            "id": row["id"],
            "workspace_id": row["workspace_id"],
            "run_id": row["run_id"],
            "agent_instance_id": row["agent_instance_id"],
            "tool_call_id": row["tool_call_id"],
            "tool_name": row["tool_name"],
            "backend": row["backend"],
            "state": row["state"],
            "envelope": loads(row["envelope_json"], {}),
            "result": loads(row["result_json"], None),
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "completed_at": row["completed_at"],
        }

    # Idempotency ----------------------------------------------------------------
    def get_idempotent_response(self, scope: str, key: str) -> dict[str, Any] | None:
        with self.read_connection() as conn:
            row = self.fetchone(
                conn, "SELECT response_json FROM idempotency WHERE scope=? AND key=?", (scope, key)
            )
        return None if row is None else dict(loads(row["response_json"], {}))

    def put_idempotent_response(self, scope: str, key: str, response: dict[str, Any]) -> None:
        with self.transaction() as conn:
            self.execute(
                conn,
                "INSERT INTO idempotency(scope,key,response_json,created_at) VALUES(?,?,?,?) "
                "ON CONFLICT (scope,key) DO NOTHING",
                (scope, key, self.json_param(response), iso_now()),
            )

    def claim_idempotent_command(
        self,
        scope: str,
        key: str,
        request_sha256: str,
        command: dict[str, Any],
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically reserve a mutation key before any side effect can begin."""

        pending = {
            "_command_state": "pending",
            "_request_sha256": request_sha256,
            "command": command,
        }
        with self.transaction() as conn:
            cursor = self.execute(
                conn,
                "INSERT INTO idempotency(scope,key,response_json,created_at) "
                "VALUES(?,?,?,?) ON CONFLICT (scope,key) DO NOTHING",
                (scope, key, self.json_param(pending), iso_now()),
            )
            row = self.fetchone(
                conn,
                "SELECT response_json FROM idempotency WHERE scope=? AND key=?",
                (scope, key),
            )
        if row is None:
            raise RuntimeError("idempotent command reservation disappeared")
        stored = dict(loads(row["response_json"], {}))
        if cursor.rowcount == 1:
            return "claimed", None
        if stored.get("_request_sha256") != request_sha256:
            return "mismatch", None
        if stored.get("_command_state") == "completed":
            response = stored.get("response")
            return "completed", response if isinstance(response, dict) else None
        if stored.get("_command_state") == "rejected":
            rejection = stored.get("rejection")
            return "rejected", rejection if isinstance(rejection, dict) else None
        if stored.get("_command_state") == "suspended":
            suspension = stored.get("suspension")
            return "suspended", suspension if isinstance(suspension, dict) else None
        return "pending", None

    def suspend_idempotent_command(
        self,
        scope: str,
        key: str,
        request_sha256: str,
        suspension: dict[str, Any],
    ) -> None:
        """Suspend pre-domain validation on one durable approval continuation."""

        with self.transaction() as conn:
            row = self.fetchone(
                conn,
                "SELECT response_json FROM idempotency WHERE scope=? AND key=?",
                (scope, key),
            )
            if row is None:
                raise Conflict("Idempotent command reservation is missing")
            stored = dict(loads(row["response_json"], {}))
            if stored.get("_request_sha256") != request_sha256:
                raise Conflict("Idempotent command fingerprint changed")
            if stored.get("_command_state") not in {"pending", "resuming"}:
                raise Conflict("Idempotent command cannot be suspended from its current state")
            stored["_command_state"] = "suspended"
            stored["suspension"] = suspension
            cursor = self.execute(
                conn,
                "UPDATE idempotency SET response_json=? WHERE scope=? AND key=?",
                (self.json_param(stored), scope, key),
            )
            if cursor.rowcount != 1:
                raise Conflict("Idempotent command suspension raced")

    def begin_idempotent_command_resume(
        self,
        scope: str,
        key: str,
        request_sha256: str,
        approval_id: str,
    ) -> None:
        """Claim exclusive resume ownership for one decided approval."""

        with self.transaction() as conn:
            row = self.fetchone(
                conn,
                "SELECT response_json FROM idempotency WHERE scope=? AND key=?",
                (scope, key),
            )
            if row is None:
                raise Conflict("Idempotent command reservation is missing")
            stored = dict(loads(row["response_json"], {}))
            claimed_value = dict(stored)
            suspension = stored.get("suspension")
            if stored.get("_request_sha256") != request_sha256:
                raise Conflict("Idempotent command fingerprint changed")
            if (
                stored.get("_command_state") != "suspended"
                or not isinstance(suspension, dict)
                or suspension.get("approval_id") != approval_id
            ):
                raise Conflict("Idempotent command suspension changed concurrently")
            stored["_command_state"] = "resuming"
            cursor = self.execute(
                conn,
                "UPDATE idempotency SET response_json=? "
                "WHERE scope=? AND key=? AND response_json=?",
                (
                    self.json_param(stored),
                    scope,
                    key,
                    self.json_param(claimed_value),
                ),
            )
            if cursor.rowcount != 1:
                raise Conflict("Idempotent command resume raced")

    def finish_idempotent_command_resume(
        self,
        scope: str,
        key: str,
        request_sha256: str,
        approval_id: str,
    ) -> None:
        """Return an exclusively resumed, fully validated command to pending work."""

        with self.transaction() as conn:
            row = self.fetchone(
                conn,
                "SELECT response_json FROM idempotency WHERE scope=? AND key=?",
                (scope, key),
            )
            if row is None:
                raise Conflict("Idempotent command reservation is missing")
            stored = dict(loads(row["response_json"], {}))
            suspension = stored.get("suspension")
            if stored.get("_request_sha256") != request_sha256:
                raise Conflict("Idempotent command fingerprint changed")
            if (
                stored.get("_command_state") != "resuming"
                or not isinstance(suspension, dict)
                or suspension.get("approval_id") != approval_id
            ):
                raise Conflict("Idempotent command resume ownership changed")
            stored["_command_state"] = "pending"
            stored.pop("suspension", None)
            cursor = self.execute(
                conn,
                "UPDATE idempotency SET response_json=? WHERE scope=? AND key=?",
                (self.json_param(stored), scope, key),
            )
            if cursor.rowcount != 1:
                raise Conflict("Idempotent command resume completion raced")

    def reject_idempotent_command(
        self,
        scope: str,
        key: str,
        request_sha256: str,
        rejection: dict[str, Any],
    ) -> None:
        """Terminally reject a claimed command before domain work has begun.

        Rejection is distinct from an indeterminate ``pending`` command and from a
        successful ``completed`` command. Only structural error data supplied by the
        shared command-validation contract belongs in ``rejection``.
        """

        with self.transaction() as conn:
            row = self.fetchone(
                conn,
                "SELECT response_json FROM idempotency WHERE scope=? AND key=?",
                (scope, key),
            )
            if row is None:
                raise Conflict("Idempotent command reservation is missing")
            stored = dict(loads(row["response_json"], {}))
            if stored.get("_request_sha256") != request_sha256:
                raise Conflict("Idempotent command fingerprint changed")
            if stored.get("_command_state") not in {"pending", "resuming", "suspended"}:
                raise Conflict("Idempotent command is already terminal")
            stored["_command_state"] = "rejected"
            stored.pop("suspension", None)
            stored["rejection"] = rejection
            cursor = self.execute(
                conn,
                "UPDATE idempotency SET response_json=? WHERE scope=? AND key=?",
                (self.json_param(stored), scope, key),
            )
            if cursor.rowcount != 1:
                raise Conflict("Idempotent command rejection raced")

    def complete_idempotent_command(
        self,
        scope: str,
        key: str,
        request_sha256: str,
        response: dict[str, Any],
    ) -> None:
        """Complete only the exact reservation owned by this request fingerprint."""

        with self.transaction() as conn:
            row = self.fetchone(
                conn,
                "SELECT response_json FROM idempotency WHERE scope=? AND key=?",
                (scope, key),
            )
            if row is None:
                raise Conflict("Idempotent command reservation is missing")
            stored = dict(loads(row["response_json"], {}))
            if stored.get("_request_sha256") != request_sha256:
                raise Conflict("Idempotent command fingerprint changed")
            if stored.get("_command_state") != "pending":
                raise Conflict("Idempotent command is already terminal")
            stored["_command_state"] = "completed"
            stored["response"] = response
            cursor = self.execute(
                conn,
                "UPDATE idempotency SET response_json=? WHERE scope=? AND key=?",
                (self.json_param(stored), scope, key),
            )
            if cursor.rowcount != 1:
                raise Conflict("Idempotent command completion raced")

    def list_pending_idempotent_commands(
        self,
        scope_prefix: str,
        *,
        limit: int = 1_000,
    ) -> list[dict[str, Any]]:
        """Return bounded pending reservations for an explicit recovery owner."""

        with self.read_connection() as conn:
            rows = self.fetchall(
                conn,
                "SELECT scope,key,response_json FROM idempotency "
                "WHERE scope LIKE ? ORDER BY created_at LIMIT ?",
                (f"{scope_prefix}%", max(limit * 10, limit)),
            )
        pending: list[dict[str, Any]] = []
        for row in rows:
            stored = dict(loads(row["response_json"], {}))
            if stored.get("_command_state") != "pending":
                continue
            pending.append(
                {
                    "scope": row["scope"],
                    "key": row["key"],
                    "request_sha256": stored.get("_request_sha256"),
                }
            )
            if len(pending) >= limit:
                break
        return pending

    # Canonical event journal ------------------------------------------------------
    def append_event(self, request: EventAppend) -> EventEnvelope:
        """Append one canonical event and its outbox row in a single transaction.

        The digest covers the previous digest plus the canonical body, so the
        row cannot be edited after the fact without breaking every later link.
        """
        occurred_at = iso_now()
        event_id = new_id("evt")
        correlation_id = request.correlation_id or new_id("corr")
        with self.transaction() as conn:
            self._lock_event_chain(conn, request.workspace_id, request.run_id)
            if request.run_id:
                row = self.fetchone(
                    conn,
                    "SELECT sequence,event_hash FROM events WHERE run_id=? ORDER BY sequence DESC LIMIT 1",
                    (request.run_id,),
                )
            else:
                row = self.fetchone(
                    conn,
                    "SELECT sequence,event_hash FROM events WHERE workspace_id=? AND run_id IS NULL "
                    "ORDER BY global_sequence DESC LIMIT 1",
                    (request.workspace_id,),
                )
            sequence = 1 if row is None else int(row["sequence"]) + 1
            previous_hash = None if row is None else str(row["event_hash"])
            body = chain.build_body(
                request,
                event_id=event_id,
                sequence=sequence,
                occurred_at=occurred_at,
                correlation_id=correlation_id,
                previous_hash=previous_hash,
            )
            event_hash = chain.compute_hash(previous_hash, body)
            global_sequence = self._insert_event_row(
                conn,
                self.sql(
                    """INSERT INTO events(
                      event_id,event_kind,event_version,sequence,occurred_at,workspace_id,run_id,turn_id,task_id,
                      agent_instance_id,aggregate_type,aggregate_id,actor_type,actor_id,correlation_id,causation_id,
                      payload_json,metadata_json,previous_hash,event_hash
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""
                ),
                (
                    event_id,
                    request.event_kind,
                    request.event_version,
                    sequence,
                    occurred_at,
                    request.workspace_id,
                    request.run_id,
                    request.turn_id,
                    request.task_id,
                    request.agent_instance_id,
                    request.aggregate.type,
                    request.aggregate.id,
                    request.actor.type,
                    request.actor.id,
                    correlation_id,
                    request.causation_id,
                    self.json_param(request.payload),
                    self.json_param(request.metadata),
                    previous_hash,
                    event_hash,
                ),
            )
            envelope = EventEnvelope(**body, global_sequence=global_sequence, event_hash=event_hash)
            self._insert_outbox_row(conn, envelope)
        self._record_event(envelope)
        return envelope

    def _insert_outbox_row(self, conn: Connection, envelope: EventEnvelope) -> None:
        outbox_id = new_id("outbox")
        self.execute(
            conn,
            """INSERT INTO event_outbox
            (id,event_id,global_sequence,event_kind,topic,workspace_id,run_id,envelope_json,state,attempts,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                outbox_id,
                envelope.event_id,
                envelope.global_sequence,
                envelope.event_kind,
                f"{OUTBOX_TOPIC_PREFIX}.{envelope.event_kind}",
                envelope.workspace_id,
                envelope.run_id,
                self.json_param(envelope.model_dump(mode="json")),
                OUTBOX_PENDING,
                0,
                envelope.occurred_at,
            ),
        )
        # Fan the row out to every registered consumer in the same transaction, so a
        # consumer can never be told about an event the journal did not commit — and
        # can never lose one to a different consumer's claim.
        self.execute(
            conn,
            """INSERT INTO outbox_deliveries
            (consumer,outbox_id,global_sequence,state,attempts,created_at)
            SELECT consumer,?,?,?,0,? FROM outbox_consumers""",
            (outbox_id, envelope.global_sequence, OUTBOX_PENDING, envelope.occurred_at),
        )

    def list_events(
        self,
        run_id: str,
        after_sequence: int = 0,
        limit: int = 500,
        kinds: set[str] | None = None,
    ) -> list[EventEnvelope]:
        clauses = ["run_id=?", "sequence>?"]
        params: list[Any] = [run_id, after_sequence]
        if kinds:
            placeholders = ",".join("?" for _ in kinds)
            clauses.append(f"event_kind IN ({placeholders})")
            params.extend(sorted(kinds))
        params.append(limit)
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn,
                f"SELECT * FROM events WHERE {' AND '.join(clauses)} ORDER BY sequence LIMIT ?",
                params,
            )
        return [chain.envelope_from_row(row) for row in rows]

    def latest_event_of_kind(
        self,
        run_id: str,
        event_kind: str,
        turn_id: str | None = None,
        aggregate_id: str | None = None,
    ) -> EventEnvelope | None:
        """The most recent event of one kind in a run, for causal linking.

        Producers need the ``evt_`` id of the event that caused theirs, and a process
        that restarted mid-run holds no in-memory handle on it. Reading it back from the
        journal keeps causation durable rather than best-effort.
        """

        clauses = ["run_id=?", "event_kind=?"]
        params: list[Any] = [run_id, event_kind]
        if turn_id is not None:
            clauses.append("turn_id=?")
            params.append(turn_id)
        if aggregate_id is not None:
            clauses.append("aggregate_id=?")
            params.append(aggregate_id)
        with self.read_connection() as conn:
            row = self.fetchone(
                conn,
                f"SELECT * FROM events WHERE {' AND '.join(clauses)} "
                "ORDER BY sequence DESC LIMIT 1",
                params,
            )
        return None if row is None else chain.envelope_from_row(row)

    def get_event(self, event_id: str) -> EventEnvelope:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT * FROM events WHERE event_id=?", (event_id,))
        if row is None:
            raise NotFound("event", event_id)
        return chain.envelope_from_row(row)

    def latest_event_sequence(self, run_id: str) -> int:
        with self.read_connection() as conn:
            row = self.fetchone(
                conn,
                "SELECT COALESCE(MAX(sequence),0) AS sequence FROM events WHERE run_id=?",
                (run_id,),
            )
        return 0 if row is None else int(row["sequence"])

    def list_workspace_events(
        self,
        workspace_id: str,
        after_global_sequence: int = 0,
        limit: int = 500,
        kinds: set[str] | None = None,
    ) -> list[EventEnvelope]:
        """Read run-scoped and runless workspace events in global append order."""

        clauses = ["workspace_id=?", "global_sequence>?"]
        params: list[Any] = [workspace_id, after_global_sequence]
        if kinds:
            placeholders = ",".join("?" for _ in kinds)
            clauses.append(f"event_kind IN ({placeholders})")
            params.extend(sorted(kinds))
        params.append(limit)
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn,
                f"SELECT * FROM events WHERE {' AND '.join(clauses)} "
                "ORDER BY global_sequence LIMIT ?",
                params,
            )
        return [chain.envelope_from_row(row) for row in rows]

    def list_workspace_scoped_events(
        self,
        workspace_id: str,
        after_sequence: int = 0,
        limit: int = 500,
        kinds: set[str] | None = None,
    ) -> list[EventEnvelope]:
        """Read only the runless workspace chain, in its own ``sequence`` order.

        ``append_event`` chains per run when ``run_id`` is set and per workspace when it
        is null, so these rows form a hash chain of their own. ``list_workspace_events``
        interleaves run-scoped rows and therefore cannot be verified as a chain; this
        read is the workspace chain and nothing else.
        """

        clauses = ["workspace_id=?", "run_id IS NULL", "sequence>?"]
        params: list[Any] = [workspace_id, after_sequence]
        if kinds:
            placeholders = ",".join("?" for _ in kinds)
            clauses.append(f"event_kind IN ({placeholders})")
            params.extend(sorted(kinds))
        params.append(limit)
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn,
                f"SELECT * FROM events WHERE {' AND '.join(clauses)} ORDER BY sequence LIMIT ?",
                params,
            )
        return [chain.envelope_from_row(row) for row in rows]

    def latest_workspace_scoped_event_sequence(self, workspace_id: str) -> int:
        with self.read_connection() as conn:
            row = self.fetchone(
                conn,
                "SELECT COALESCE(MAX(sequence),0) AS sequence FROM events "
                "WHERE workspace_id=? AND run_id IS NULL",
                (workspace_id,),
            )
        return 0 if row is None else int(row["sequence"])

    def latest_workspace_event_sequence(self, workspace_id: str) -> int:
        with self.read_connection() as conn:
            row = self.fetchone(
                conn,
                "SELECT COALESCE(MAX(global_sequence),0) AS sequence "
                "FROM events WHERE workspace_id=?",
                (workspace_id,),
            )
        return 0 if row is None else int(row["sequence"])

    def read_events_from(
        self, after_global_sequence: int = 0, limit: int = 1000
    ) -> list[EventEnvelope]:
        """Global ordered read used by projection rebuilds."""
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn,
                "SELECT * FROM events WHERE global_sequence>? ORDER BY global_sequence LIMIT ?",
                (after_global_sequence, limit),
            )
        return [chain.envelope_from_row(row) for row in rows]

    def count_events(self) -> int:
        with self.read_connection() as conn:
            row = self.fetchone(conn, "SELECT COUNT(*) AS total FROM events")
        return 0 if row is None else int(row["total"])

    # Transactional outbox ---------------------------------------------------------
    def claim_outbox_batch(self, limit: int = 100) -> list[OutboxRecord]:
        """Claim up to ``limit`` rows the outbox has not discharged yet.

        Operator/diagnostic path only. It consumes the *aggregate* ``state``
        column, which is shared by every consumer, so two consumers using it
        would starve each other. Runtime consumers use
        :meth:`claim_consumer_batch`, which gives each of them independent
        delivery rows.
        """
        with self.transaction() as conn:
            rows = self.fetchall(
                conn,
                "SELECT * FROM event_outbox WHERE state=? ORDER BY global_sequence LIMIT ?"
                + self._skip_locked_clause(),
                (OUTBOX_PENDING, limit),
            )
            return [self._outbox(row) for row in rows]

    def _skip_locked_clause(self) -> str:
        return ""

    def _for_update_clause(self) -> str:
        return ""

    def mark_outbox_published(self, outbox_ids: Iterable[str]) -> int:
        ids = list(outbox_ids)
        if not ids:
            return 0
        now = iso_now()
        with self.transaction() as conn:
            total = 0
            for outbox_id in ids:
                result = self.execute(
                    conn,
                    "UPDATE event_outbox SET state=?, published_at=?, attempts=attempts+1, last_error=NULL "
                    "WHERE id=? AND state=?",
                    (OUTBOX_PUBLISHED, now, outbox_id, OUTBOX_PENDING),
                )
                total += int(result.rowcount)
            return total

    def mark_outbox_failed(self, outbox_id: str, error: str) -> None:
        with self.transaction() as conn:
            self.execute(
                conn,
                "UPDATE event_outbox SET attempts=attempts+1, last_error=? WHERE id=?",
                (error[:2000], outbox_id),
            )

    def list_outbox(self, state: str | None = None, limit: int = 500) -> list[OutboxRecord]:
        with self.read_connection() as conn:
            if state is None:
                rows = self.fetchall(
                    conn, "SELECT * FROM event_outbox ORDER BY global_sequence LIMIT ?", (limit,)
                )
            else:
                rows = self.fetchall(
                    conn,
                    "SELECT * FROM event_outbox WHERE state=? ORDER BY global_sequence LIMIT ?",
                    (state, limit),
                )
        return [self._outbox(row) for row in rows]

    def count_outbox(self, state: str | None = None) -> int:
        with self.read_connection() as conn:
            if state is None:
                row = self.fetchone(conn, "SELECT COUNT(*) AS total FROM event_outbox")
            else:
                row = self.fetchone(
                    conn, "SELECT COUNT(*) AS total FROM event_outbox WHERE state=?", (state,)
                )
        return 0 if row is None else int(row["total"])

    def requeue_outbox(self) -> int:
        """Reset every outbox row to pending, for a full relay/projection replay.

        Every registered consumer is rewound with it: a replay that only reset the
        aggregate column would leave each consumer's own delivery rows published
        and nothing would actually be redelivered.
        """
        with self.transaction() as conn:
            result = self.execute(
                conn, "UPDATE event_outbox SET state=?, published_at=NULL", (OUTBOX_PENDING,)
            )
            self.execute(
                conn,
                "UPDATE outbox_deliveries SET state=?, published_at=NULL, last_error=NULL",
                (OUTBOX_PENDING,),
            )
            self.execute(
                conn,
                "UPDATE outbox_consumers SET last_global_sequence=0, updated_at=?",
                (iso_now(),),
            )
            return int(result.rowcount)

    # Per-consumer outbox delivery -----------------------------------------------------
    #
    # One ``event_outbox`` row is the durable record of intent; one
    # ``outbox_deliveries`` row per (consumer, event) is the durable record of
    # progress. The read-model projector and the NATS relay are logically
    # independent subscribers to the same journal, so they must not share a claim:
    # under a single ``state`` column whichever process claimed a row first
    # consumed it and the other never saw that event at all.
    #
    # Delivery rows are created in the same transaction as the event (see
    # :meth:`_insert_outbox_row`), so a consumer is never told about an event that
    # did not commit, and a committed event is never invisible to a registered
    # consumer. Progress is marked in the same transaction as the work it
    # represents, which makes a crash mid-batch a redelivery rather than a loss.
    def register_outbox_consumer(self, consumer: str, start_at: int = 0) -> int:
        """Register ``consumer`` and backfill its delivery rows. Idempotent.

        ``start_at`` is the global sequence the consumer is considered to have
        already handled; every outbox row above it becomes pending work. A new
        read-model projector registers at 0 and therefore rebuilds the projections
        from the whole journal.

        Returns the number of delivery rows created.
        """
        now = iso_now()
        with self.transaction() as conn:
            self._lock_consumer_registry(conn)
            existing = self.fetchone(
                conn, "SELECT consumer FROM outbox_consumers WHERE consumer=?", (consumer,)
            )
            if existing is None:
                self.execute(
                    conn,
                    """INSERT INTO outbox_consumers
                    (consumer,last_global_sequence,registered_at,updated_at)
                    VALUES(?,?,?,?) ON CONFLICT (consumer) DO NOTHING""",
                    (consumer, start_at, now, now),
                )
            # ``ON CONFLICT DO NOTHING`` keeps two processes registering the same
            # consumer at once from failing each other's startup.
            result = self.execute(
                conn,
                """INSERT INTO outbox_deliveries
                (consumer,outbox_id,global_sequence,state,attempts,created_at)
                SELECT ?,id,global_sequence,?,0,? FROM event_outbox
                WHERE global_sequence>?
                  AND NOT EXISTS (SELECT 1 FROM outbox_deliveries d
                                  WHERE d.consumer=? AND d.outbox_id=event_outbox.id)
                ON CONFLICT (consumer,outbox_id) DO NOTHING""",
                (consumer, OUTBOX_PENDING, now, start_at, consumer),
            )
            return int(result.rowcount)

    def _lock_consumer_registry(self, conn: Connection) -> None:
        """Serialise registration against in-flight appends.

        An append fans the new event out to the consumers it can see. Without this
        lock a consumer could register in the window between another transaction
        reading that list and committing its event, and would then never be told
        about that one event by either path. SQLite serialises writers already.
        """
        return None

    def outbox_consumer_exists(self, consumer: str) -> bool:
        with self.read_connection() as conn:
            return (
                self.fetchone(
                    conn, "SELECT consumer FROM outbox_consumers WHERE consumer=?", (consumer,)
                )
                is not None
            )

    def claim_consumer_batch(
        self,
        consumer: str,
        limit: int = 100,
        owner: str | None = None,
        lease_seconds: float = 60.0,
    ) -> list[OutboxRecord]:
        """Claim this consumer's next undelivered rows, in journal order.

        ``owner`` takes a lease on the consumer so that a second process (a second
        API replica, or an operator running ``punty project``) backs off instead
        of double-delivering. The lease is taken inside the caller's transaction,
        so for the projector — which applies and commits in one unit of work — the
        lease, the projections and the delivery marks are one atomic step.
        """
        with self.transaction() as conn:
            row = self.fetchone(
                conn,
                "SELECT * FROM outbox_consumers WHERE consumer=?" + self._for_update_clause(),
                (consumer,),
            )
            if row is None:
                return []
            if owner is not None and not self._take_consumer_lease(conn, row, owner, lease_seconds):
                return []
            rows = self.fetchall(
                conn,
                """SELECT o.* FROM outbox_deliveries d
                   JOIN event_outbox o ON o.id=d.outbox_id
                   WHERE d.consumer=? AND d.state=?
                   ORDER BY d.global_sequence LIMIT ?""",
                (consumer, OUTBOX_PENDING, limit),
            )
            return [self._outbox(item) for item in rows]

    def _take_consumer_lease(
        self, conn: Connection, row: Row, owner: str, lease_seconds: float
    ) -> bool:
        held_by = row["lease_owner"]
        expires_at = row["lease_expires_at"]
        if (
            held_by is not None
            and held_by != owner
            and expires_at is not None
            and str(expires_at) > iso_now()
        ):
            return False
        until = (
            (datetime.now(UTC) + timedelta(seconds=lease_seconds))
            .isoformat()
            .replace("+00:00", "Z")
        )
        self.execute(
            conn,
            "UPDATE outbox_consumers SET lease_owner=?, lease_expires_at=?, updated_at=? "
            "WHERE consumer=?",
            (owner, until, iso_now(), row["consumer"]),
        )
        return True

    def release_consumer_lease(self, consumer: str, owner: str) -> None:
        with self.transaction() as conn:
            self.execute(
                conn,
                "UPDATE outbox_consumers SET lease_owner=NULL, lease_expires_at=NULL, updated_at=? "
                "WHERE consumer=? AND lease_owner=?",
                (iso_now(), consumer, owner),
            )

    def mark_consumer_delivered(self, consumer: str, outbox_ids: Iterable[str]) -> int:
        """Mark rows delivered for one consumer and advance its cursor."""
        ids = list(outbox_ids)
        if not ids:
            return 0
        now = iso_now()
        with self.transaction() as conn:
            total = 0
            for outbox_id in ids:
                result = self.execute(
                    conn,
                    "UPDATE outbox_deliveries SET state=?, published_at=?, attempts=attempts+1, "
                    "last_error=NULL WHERE consumer=? AND outbox_id=? AND state<>?",
                    (OUTBOX_PUBLISHED, now, consumer, outbox_id, OUTBOX_PUBLISHED),
                )
                total += int(result.rowcount)
            self._advance_consumer_cursor(conn, consumer)
            self._discharge_outbox_rows(conn, ids)
            return total

    def mark_consumer_delivered_through(self, consumer: str, global_sequence: int) -> int:
        """Mark everything up to ``global_sequence`` delivered for one consumer.

        Used by a projection rebuild, which reads the canonical ``events`` table
        directly and therefore satisfies every pending delivery it passes.
        """
        now = iso_now()
        with self.transaction() as conn:
            ids = [
                str(row["outbox_id"])
                for row in self.fetchall(
                    conn,
                    "SELECT outbox_id FROM outbox_deliveries "
                    "WHERE consumer=? AND state<>? AND global_sequence<=?",
                    (consumer, OUTBOX_PUBLISHED, global_sequence),
                )
            ]
            if not ids:
                return 0
            result = self.execute(
                conn,
                "UPDATE outbox_deliveries SET state=?, published_at=?, last_error=NULL "
                "WHERE consumer=? AND state<>? AND global_sequence<=?",
                (OUTBOX_PUBLISHED, now, consumer, OUTBOX_PUBLISHED, global_sequence),
            )
            self._advance_consumer_cursor(conn, consumer)
            self._discharge_outbox_rows(conn, ids)
            return int(result.rowcount)

    def mark_consumer_failed(self, consumer: str, outbox_id: str, error: str) -> None:
        """Record a failed delivery attempt. The row stays pending for retry."""
        with self.transaction() as conn:
            self.execute(
                conn,
                "UPDATE outbox_deliveries SET attempts=attempts+1, last_error=? "
                "WHERE consumer=? AND outbox_id=?",
                (error[:2000], consumer, outbox_id),
            )

    def _advance_consumer_cursor(self, conn: Connection, consumer: str) -> None:
        """Move the cursor to the last contiguous delivered sequence.

        The cursor is the consumer's lag indicator, so it must not jump past a row
        that is still pending — ``MIN`` of the outstanding work bounds it.
        """
        row = self.fetchone(
            conn,
            "SELECT COALESCE(MIN(global_sequence),0) AS pending_from FROM outbox_deliveries "
            "WHERE consumer=? AND state<>?",
            (consumer, OUTBOX_PUBLISHED),
        )
        pending_from = 0 if row is None else int(row["pending_from"])
        delivered = self.fetchone(
            conn,
            "SELECT COALESCE(MAX(global_sequence),0) AS delivered FROM outbox_deliveries "
            "WHERE consumer=? AND state=?"
            + ("" if pending_from == 0 else " AND global_sequence<?"),
            (consumer, OUTBOX_PUBLISHED)
            if pending_from == 0
            else (consumer, OUTBOX_PUBLISHED, pending_from),
        )
        cursor = 0 if delivered is None else int(delivered["delivered"])
        self.execute(
            conn,
            "UPDATE outbox_consumers SET last_global_sequence=?, updated_at=? "
            "WHERE consumer=? AND last_global_sequence<?",
            (cursor, iso_now(), consumer, cursor),
        )

    def _discharge_outbox_rows(self, conn: Connection, outbox_ids: list[str]) -> int:
        """Publish the aggregate row once no consumer still owes work on it.

        The aggregate row is locked before the decision is taken. Without the lock
        this was a textbook write skew: two consumers discharging the same row in
        overlapping READ COMMITTED transactions each evaluated ``NOT EXISTS`` on
        its own snapshot, each saw the other's delivery as still pending, and
        neither updated. A false qualifier locks nothing, so nothing serialised
        them and the row stayed ``pending`` forever even though every consumer had
        in fact delivered it. Taking the row lock first makes the loser of the race
        re-read committed delivery state — READ COMMITTED gives the ``UPDATE`` a
        fresh snapshot once the lock is granted — and discharge the row.

        The rows are locked in journal order so that two consumers marking the same
        batch cannot deadlock against each other.
        """
        if not outbox_ids:
            return 0
        now = iso_now()
        placeholders = ",".join("?" for _ in outbox_ids)
        locked = [
            str(row["id"])
            for row in self.fetchall(
                conn,
                f"SELECT id FROM event_outbox WHERE id IN ({placeholders}) "
                "ORDER BY global_sequence" + self._for_update_clause(),
                tuple(outbox_ids),
            )
        ]
        discharged = 0
        for outbox_id in locked:
            result = self.execute(
                conn,
                """UPDATE event_outbox SET state=?, published_at=?, attempts=attempts+1
                   WHERE id=? AND state=?
                     AND EXISTS (SELECT 1 FROM outbox_deliveries d
                                 WHERE d.outbox_id=event_outbox.id)
                     AND NOT EXISTS (SELECT 1 FROM outbox_deliveries d
                                     WHERE d.outbox_id=event_outbox.id AND d.state<>?)""",
                (OUTBOX_PUBLISHED, now, outbox_id, OUTBOX_PENDING, OUTBOX_PUBLISHED),
            )
            discharged += int(result.rowcount)
        return discharged

    def reconcile_outbox_discharge(self) -> int:
        """Discharge aggregate rows every registered consumer has already delivered.

        A one-off repair for rows stranded ``pending`` by the write skew described
        in :meth:`_discharge_outbox_rows`. It is bookkeeping only: those events
        already reached every consumer, and per-consumer progress — the source an
        outbox-backlog alarm must read — is :meth:`outbox_consumer_status`, not the
        aggregate ``event_outbox.state`` column.

        Rows that no consumer ever owed (appended before any consumer registered,
        so they carry no delivery rows) are deliberately left pending: nothing has
        delivered them, and silently publishing them would erase real work.
        """
        with self.transaction() as conn:
            candidates = [
                str(row["id"])
                for row in self.fetchall(
                    conn,
                    """SELECT o.id FROM event_outbox o
                       WHERE o.state=?
                         AND EXISTS (SELECT 1 FROM outbox_deliveries d WHERE d.outbox_id=o.id)
                         AND NOT EXISTS (SELECT 1 FROM outbox_deliveries d
                                         WHERE d.outbox_id=o.id AND d.state<>?)
                       ORDER BY o.global_sequence""",
                    (OUTBOX_PENDING, OUTBOX_PUBLISHED),
                )
            ]
            # ``_discharge_outbox_rows`` re-checks both predicates under the row
            # lock, so a consumer registering between the scan and the update
            # cannot have its freshly backfilled delivery discharged from under it.
            return self._discharge_outbox_rows(conn, candidates)

    def count_consumer_pending(self, consumer: str) -> int:
        with self.read_connection() as conn:
            row = self.fetchone(
                conn,
                "SELECT COUNT(*) AS total FROM outbox_deliveries WHERE consumer=? AND state<>?",
                (consumer, OUTBOX_PUBLISHED),
            )
        return 0 if row is None else int(row["total"])

    def outbox_consumer_status(self, consumer: str | None = None) -> list[ConsumerStatus]:
        with self.read_connection() as conn:
            if consumer is None:
                rows = self.fetchall(conn, "SELECT * FROM outbox_consumers ORDER BY consumer")
            else:
                rows = self.fetchall(
                    conn, "SELECT * FROM outbox_consumers WHERE consumer=?", (consumer,)
                )
            statuses: list[ConsumerStatus] = []
            for row in rows:
                pending = self.fetchone(
                    conn,
                    "SELECT COUNT(*) AS total, COALESCE(SUM(attempts),0) AS attempts "
                    "FROM outbox_deliveries WHERE consumer=? AND state<>?",
                    (row["consumer"], OUTBOX_PUBLISHED),
                )
                statuses.append(
                    ConsumerStatus(
                        consumer=str(row["consumer"]),
                        last_global_sequence=int(row["last_global_sequence"]),
                        pending=0 if pending is None else int(pending["total"]),
                        failed_attempts=0 if pending is None else int(pending["attempts"]),
                        lease_owner=row["lease_owner"],
                        lease_expires_at=row["lease_expires_at"],
                        updated_at=str(row["updated_at"]),
                    )
                )
        return statuses

    def bootstrap_outbox_consumers(self) -> None:
        """Adopt a database written before per-consumer delivery existed.

        Until this change both the relay and the projector claimed the single
        aggregate ``state`` column, so a ``published`` row means "the one consumer
        that got there first took it". Deployments ran the relay and never started
        the projector, which is why the read models were empty while the journal
        held every event.

        The adoption rules follow from that history:

        * ``read_models`` resumes from ``projector_offsets``. On a deployment where
          the projector never ran that is 0, so every event in the outbox becomes
          pending work and the projections rebuild themselves on the next drain.
        * ``nats_relay`` is seeded only when the outbox contains published rows,
          which is the evidence that the legacy relay ran. It resumes above the
          highest published sequence so restarting does not re-publish the whole
          journal to JetStream.

        Already-published aggregate rows keep their ``published`` state and
        ``published_at``: that column records the legacy discharge and re-opening
        it would only produce a false backlog. Per-consumer progress is reported by
        :meth:`outbox_consumer_status`.
        """
        with self.transaction() as conn:
            has_rows = self.fetchone(conn, "SELECT id FROM event_outbox LIMIT 1")
            if has_rows is None:
                return  # A fresh database: consumers register themselves on first use.
            if (
                self.fetchone(
                    conn,
                    "SELECT consumer FROM outbox_consumers WHERE consumer=?",
                    (OUTBOX_CONSUMER_READ_MODELS,),
                )
                is None
            ):
                offset = self.fetchone(
                    conn,
                    "SELECT last_global_sequence FROM projector_offsets WHERE name=?",
                    (OUTBOX_CONSUMER_READ_MODELS,),
                )
                self.register_outbox_consumer(
                    OUTBOX_CONSUMER_READ_MODELS,
                    0 if offset is None else int(offset["last_global_sequence"]),
                )
            if (
                self.fetchone(
                    conn,
                    "SELECT consumer FROM outbox_consumers WHERE consumer=?",
                    (OUTBOX_CONSUMER_NATS_RELAY,),
                )
                is None
            ):
                published = self.fetchone(
                    conn,
                    "SELECT COALESCE(MAX(global_sequence),0) AS watermark FROM event_outbox "
                    "WHERE state=?",
                    (OUTBOX_PUBLISHED,),
                )
                watermark = 0 if published is None else int(published["watermark"])
                if watermark:
                    self.register_outbox_consumer(OUTBOX_CONSUMER_NATS_RELAY, watermark)

    @staticmethod
    def _outbox(row: Row) -> OutboxRecord:
        return OutboxRecord(
            id=row["id"],
            event_id=row["event_id"],
            global_sequence=int(row["global_sequence"]),
            event_kind=row["event_kind"],
            topic=row["topic"],
            workspace_id=row["workspace_id"],
            run_id=row["run_id"],
            envelope=dict(loads(row["envelope_json"], {})),
            state=row["state"],
            attempts=int(row["attempts"]),
            created_at=row["created_at"],
            published_at=row["published_at"],
            last_error=row["last_error"],
        )

    # Projector offsets --------------------------------------------------------------
    def get_projector_offset(self, name: str) -> int:
        with self.read_connection() as conn:
            row = self.fetchone(
                conn, "SELECT last_global_sequence FROM projector_offsets WHERE name=?", (name,)
            )
        return 0 if row is None else int(row["last_global_sequence"])

    def set_projector_offset(self, name: str, global_sequence: int) -> None:
        with self.transaction() as conn:
            self.execute(
                conn,
                "INSERT INTO projector_offsets(name,last_global_sequence,updated_at) VALUES(?,?,?) "
                "ON CONFLICT (name) DO UPDATE SET last_global_sequence=excluded.last_global_sequence, "
                "updated_at=excluded.updated_at",
                (name, global_sequence, iso_now()),
            )

    # LangGraph checkpoints ----------------------------------------------------------
    def put_checkpoint(self, record: CheckpointRecord) -> None:
        with self.transaction() as conn:
            self.execute(
                conn,
                """INSERT INTO graph_checkpoints
                (thread_id,checkpoint_ns,checkpoint_id,parent_checkpoint_id,run_id,workspace_id,serializer,
                 checkpoint_b64,metadata_json,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (thread_id,checkpoint_ns,checkpoint_id) DO UPDATE SET
                  parent_checkpoint_id=excluded.parent_checkpoint_id,
                  run_id=excluded.run_id,
                  workspace_id=excluded.workspace_id,
                  serializer=excluded.serializer,
                  checkpoint_b64=excluded.checkpoint_b64,
                  metadata_json=excluded.metadata_json""",
                (
                    record.thread_id,
                    record.checkpoint_ns,
                    record.checkpoint_id,
                    record.parent_checkpoint_id,
                    record.run_id,
                    record.workspace_id,
                    record.serializer,
                    record.checkpoint,
                    self.json_param(record.metadata),
                    record.created_at,
                ),
            )

    def get_checkpoint(
        self, thread_id: str, checkpoint_ns: str = "", checkpoint_id: str | None = None
    ) -> CheckpointRecord | None:
        with self.read_connection() as conn:
            if checkpoint_id is None:
                row = self.fetchone(
                    conn,
                    "SELECT * FROM graph_checkpoints WHERE thread_id=? AND checkpoint_ns=? "
                    "ORDER BY created_at DESC, checkpoint_id DESC LIMIT 1",
                    (thread_id, checkpoint_ns),
                )
            else:
                row = self.fetchone(
                    conn,
                    "SELECT * FROM graph_checkpoints WHERE thread_id=? AND checkpoint_ns=? AND checkpoint_id=?",
                    (thread_id, checkpoint_ns, checkpoint_id),
                )
        return None if row is None else self._checkpoint(row)

    def list_checkpoints(
        self,
        thread_id: str,
        checkpoint_ns: str = "",
        before_checkpoint_id: str | None = None,
        limit: int = 50,
    ) -> list[CheckpointRecord]:
        clauses = ["thread_id=?", "checkpoint_ns=?"]
        params: list[Any] = [thread_id, checkpoint_ns]
        if before_checkpoint_id is not None:
            clauses.append("checkpoint_id<?")
            params.append(before_checkpoint_id)
        params.append(limit)
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn,
                f"SELECT * FROM graph_checkpoints WHERE {' AND '.join(clauses)} "
                "ORDER BY created_at DESC, checkpoint_id DESC LIMIT ?",
                params,
            )
        return [self._checkpoint(row) for row in rows]

    def put_checkpoint_writes(self, writes: Iterable[CheckpointWriteRecord]) -> None:
        with self.transaction() as conn:
            for write in writes:
                self.execute(
                    conn,
                    """INSERT INTO graph_checkpoint_writes
                    (thread_id,checkpoint_ns,checkpoint_id,task_id,task_path,idx,channel,serializer,value_b64,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT (thread_id,checkpoint_ns,checkpoint_id,task_id,idx) DO UPDATE SET
                      channel=excluded.channel, serializer=excluded.serializer, value_b64=excluded.value_b64""",
                    (
                        write.thread_id,
                        write.checkpoint_ns,
                        write.checkpoint_id,
                        write.task_id,
                        write.task_path,
                        write.idx,
                        write.channel,
                        write.serializer,
                        write.value,
                        iso_now(),
                    ),
                )

    def list_checkpoint_writes(
        self, thread_id: str, checkpoint_ns: str, checkpoint_id: str
    ) -> list[CheckpointWriteRecord]:
        with self.read_connection() as conn:
            rows = self.fetchall(
                conn,
                "SELECT * FROM graph_checkpoint_writes WHERE thread_id=? AND checkpoint_ns=? AND checkpoint_id=? "
                "ORDER BY task_id, idx",
                (thread_id, checkpoint_ns, checkpoint_id),
            )
        return [
            CheckpointWriteRecord(
                thread_id=row["thread_id"],
                checkpoint_ns=row["checkpoint_ns"],
                checkpoint_id=row["checkpoint_id"],
                task_id=row["task_id"],
                task_path=row["task_path"] or "",
                idx=int(row["idx"]),
                channel=row["channel"],
                serializer=row["serializer"],
                value=row["value_b64"],
            )
            for row in rows
        ]

    def delete_checkpoint_thread(self, thread_id: str) -> None:
        with self.transaction() as conn:
            self.execute(
                conn, "DELETE FROM graph_checkpoint_writes WHERE thread_id=?", (thread_id,)
            )
            self.execute(conn, "DELETE FROM graph_checkpoints WHERE thread_id=?", (thread_id,))

    @staticmethod
    def _checkpoint(row: Row) -> CheckpointRecord:
        return CheckpointRecord(
            thread_id=row["thread_id"],
            checkpoint_ns=row["checkpoint_ns"],
            checkpoint_id=row["checkpoint_id"],
            parent_checkpoint_id=row["parent_checkpoint_id"],
            run_id=row["run_id"],
            workspace_id=row["workspace_id"],
            serializer=row["serializer"],
            checkpoint=row["checkpoint_b64"],
            metadata=dict(loads(row["metadata_json"], {})),
            created_at=row["created_at"],
        )


StoreFactory = Callable[[], SqlStore]

__all__ = [
    "OUTBOX_FAILED",
    "OUTBOX_PENDING",
    "OUTBOX_PUBLISHED",
    "OUTBOX_TOPIC_PREFIX",
    "CheckpointRecord",
    "CheckpointWriteRecord",
    "Connection",
    "OutboxRecord",
    "Row",
    "SqlStore",
    "StoreFactory",
    "UnitOfWork",
    "dumps",
    "loads",
]
