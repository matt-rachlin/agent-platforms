# Milestone L2 (storage half) — PostgreSQL authority, outbox, projections, checkpoints

**Branch:** `l2-postgres` · **Base:** `873e9b0` (`local-completion`) · **Date:** 2026-08-09
**Scope:** durable authority store only. NATS JetStream (`l2-nats`) and LanceDB (`l2-lance`) are not in this branch.

## 1. What changed and why

The store was a single SQLite class with the SQL inlined, and `EventJournal` reached
past it to execute raw SQLite SQL. That made "swap in PostgreSQL" impossible without
either forking the SQL or breaking the journal.

The SQL now lives once, in `SqlStore` (`src/punty/store/base.py`). Two thin
subclasses supply only what genuinely differs:

| Concern | SQLite (`store/sqlite.py`) | PostgreSQL (`store/postgres.py`) |
|---|---|---|
| Connections | one per call, process RLock | `psycopg_pool.ConnectionPool` |
| Parameter style | `?` | `%s` via `SqlStore.sql()` |
| JSON binding | text | `psycopg.types.json.Jsonb` → `jsonb` |
| `events.global_sequence` | `AUTOINCREMENT` + `lastrowid` | identity + `RETURNING` |
| Chain serialisation | `BEGIN IMMEDIATE` (single writer) | `pg_advisory_xact_lock` per chain |
| Outbox claim | plain select (single writer) | `FOR UPDATE SKIP LOCKED` |
| Schema | `schema.sql` on open | Alembic `upgrade head` |

`EventJournal` no longer contains SQL. It validates the closed vocabulary and delegates;
the hash arithmetic moved to `src/punty/events/chain.py` so both adapters build
byte-identical canonical bodies. A journal written under SQLite verifies unchanged after
being restored into PostgreSQL (`test_events_written_under_sqlite_verify_when_replayed_into_postgres`).

**SQLite remains the default.** `PUNTY_DB_URL` selects the adapter
(`store/factory.py`); nothing else in the wiring changes.

## 2. Transactional outbox

`SqlStore.transaction()` is re-entrant: a nested call joins the open transaction instead
of starting a second one. `unit_of_work()` exposes that as a boundary, so

```python
with store.unit_of_work():
    store.update_run_state(run_id, RunState.RUNNING, expected_version=1)
    journal.append_sync(EventAppend(...))   # events row + event_outbox row
```

commits the state mutation, the canonical event and the outbox row together. Every
`append_event` writes its outbox row in the same statement batch as the event, so an
event can never exist without a publishable record of it.

## 3. Optimistic concurrency

Version checks are compare-and-set inside a single `UPDATE ... WHERE id=? AND version=?`,
not read-then-write: under PostgreSQL READ COMMITTED a read-then-write pair lets two
writers both observe version N and both succeed. `runs` and `workspaces` already carried
`version`; migration 0002 adds it to `tasks`, `agent_instances` and `approvals`, and
`TaskView`/`AgentInstanceView` expose it so a caller can supply `expected_version`.

## 4. Projections

`ReadModelProjector` (`store/projector.py`) consumes the outbox and maintains
`rm_run_summary`, `rm_transcript`, `rm_task_board`, `rm_approval_queue`, `rm_cost_ledger`.
Claim, apply, mark-published and offset advance happen in one transaction, so a crash
mid-batch redelivers the batch rather than half-applying it. Handlers are idempotent
(upsert guarded by `last_global_sequence`), and `rebuild()` reprojects from the `events`
table alone — the projections are derived, never authoritative.

## 5. Checkpoints

`graph_checkpoints` / `graph_checkpoint_writes` plus `PuntyCheckpointSaver`
(`store/checkpoints.py`), a real `langgraph.checkpoint.base.BaseCheckpointSaver`.
Blobs are serializer-tagged by LangGraph's own serde and stored base64, so the rows are
identical under either adapter. Importing the module requires the `agents` extra; the
tests skip without it. L3 wires this into the runtime.

## 6. Deliberate decisions

- **Timestamps are `text`, not `timestamptz`.** `occurred_at` is inside the hashed event
  body; any server-side reformatting on read-back would break the chain. The harness
  writes RFC 3339 UTC and stores exactly those bytes.
- **`reset()` drops an explicit table list**, never `DROP SCHEMA public`, so the adapter
  can share a database with other tenants.
- **Two revisions, not one.** 0001 is the pre-existing schema; 0002 is this milestone.
  That makes "upgrade an already-migrated, populated database" a real test rather than a
  re-run of the initial create.
- **`psycopg` (sync) was added to the `production` extra.** The store interface is
  synchronous; `asyncpg` is async-only. Alembic uses the same driver via
  `postgresql+psycopg://`. `asyncpg` is left in place for the future async repository.

## 7. Operations

```bash
make db-up                 # rootless container, named volume, 127.0.0.1:5434
export PUNTY_DB_URL=postgresql://harness:harness@127.0.0.1:5434/harness
make migrate               # alembic upgrade head
make migrate-status        # applied revision
make project               # drain the outbox into the read models
make project ARGS=--rebuild
```

`deploy/compose.yaml` mounted the PostgreSQL volume at `/var/lib/postgresql/data`; the
`postgres`/`pgvector` 18 images refuse to start that way (the cluster lives in a
major-version subdirectory). Fixed to `/var/lib/postgresql`.

## 8. Status

- Implemented and tested here: adapter parity, optimistic CAS, hash chain + tamper
  detection + concurrent appenders, outbox atomicity, projector consume/replay/rebuild,
  migrations empty + upgrade + idempotent + downgrade, LangGraph checkpoint restart,
  full demo vertical slice on PostgreSQL.
- Implemented but not target-host validated: nothing in this branch — every test above
  ran on this host against the real container.
- Not in scope: NATS relay off the outbox (`l2-nats`), LanceDB (`l2-lance`), async
  repositories, connection-level TLS, backup/restore drills.
