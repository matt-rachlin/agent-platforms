"""Alembic migrations against an empty database and an already-migrated one."""

from __future__ import annotations

from collections.abc import Callable

import pytest

pytest.importorskip("alembic")
pytest.importorskip("psycopg")

from punty.store.postgres import (  # noqa: E402
    PUNTY_TABLES,
    PostgresStore,
    current_revision,
    downgrade_migrations,
    normalize_dsn,
    run_migrations,
    sqlalchemy_url,
)

HEAD_REVISION = "0015"

CORE_TABLES = (
    "workspaces",
    "runs",
    "tasks",
    "agent_definitions",
    "agent_instances",
    "approvals",
    "artifacts",
    "memory_items",
    "events",
    "idempotency",
    "team_instances",
    "agent_messages",
    "execution_jobs",
    "context_manifests",
    "knowledge_bases",
)
DURABILITY_TABLES = (
    "event_outbox",
    "outbox_consumers",
    "outbox_deliveries",
    "projector_offsets",
    "rm_run_summary",
    "rm_transcript",
    "rm_task_board",
    "rm_approval_queue",
    "rm_cost_ledger",
    "graph_checkpoints",
    "graph_checkpoint_writes",
)
SCHEDULER_TABLES = ("schedules", "schedule_occurrences")
TOOL_PLATFORM_TABLES = (
    "tool_packages",
    "tool_manifests",
    "tool_connections",
    "tool_secrets",
    "mcp_servers",
    "tool_invocations",
    "tool_enable_overrides",
)
EVOLUTION_TABLES = (
    "skill_definitions",
    "skill_versions",
    "skill_invocations",
    "skill_evaluations",
    "hook_definitions",
    "hook_versions",
    "hook_invocations",
    "git_repositories",
    "git_worktrees",
    "git_integrations",
    "git_operations",
)


def _tables(dsn: str) -> set[str]:
    import psycopg

    with psycopg.connect(normalize_dsn(dsn)) as connection:
        rows = connection.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public'"
        ).fetchall()
    return {row[0] for row in rows}


def _columns(dsn: str, table: str) -> set[str]:
    import psycopg

    with psycopg.connect(normalize_dsn(dsn)) as connection:
        rows = connection.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name=%s", (table,)
        ).fetchall()
    return {row[0] for row in rows}


def _indexes(dsn: str, table: str) -> set[str]:
    import psycopg

    with psycopg.connect(normalize_dsn(dsn)) as connection:
        rows = connection.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname='public' AND tablename=%s",
            (table,),
        ).fetchall()
    return {row[0] for row in rows}


def _constraints(dsn: str, table: str) -> set[str]:
    import psycopg

    with psycopg.connect(normalize_dsn(dsn)) as connection:
        rows = connection.execute(
            "SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s)",
            (f"public.{table}",),
        ).fetchall()
    return {row[0] for row in rows}


def test_url_translation_targets_psycopg3() -> None:
    assert sqlalchemy_url("postgresql://u@h:5434/db") == "postgresql+psycopg://u@h:5434/db"
    assert sqlalchemy_url("postgresql+asyncpg://u@h:5434/db") == "postgresql+psycopg://u@h:5434/db"
    assert normalize_dsn("postgresql+psycopg://u@h:5434/db") == "postgresql://u@h:5434/db"


def test_migrations_apply_to_an_empty_database(pg_database: Callable[[], str]) -> None:
    dsn = pg_database()
    assert current_revision(dsn) is None
    assert _tables(dsn) == set()

    run_migrations(dsn, "head")

    assert current_revision(dsn) == HEAD_REVISION
    present = _tables(dsn)
    for table in (
        *CORE_TABLES,
        *DURABILITY_TABLES,
        *SCHEDULER_TABLES,
        *TOOL_PLATFORM_TABLES,
        *EVOLUTION_TABLES,
        "alembic_version",
    ):
        assert table in present, f"{table} missing after upgrade head"
    assert present <= set(PUNTY_TABLES), present - set(PUNTY_TABLES)


def test_migrations_upgrade_an_already_migrated_database_without_data_loss(
    pg_database: Callable[[], str],
) -> None:
    """The second revision is applied to a populated database, not a blank one."""
    import psycopg

    dsn = pg_database()
    run_migrations(dsn, "0001")
    assert current_revision(dsn) == "0001"
    assert "event_outbox" not in _tables(dsn)
    assert "version" not in _columns(dsn, "tasks")

    with psycopg.connect(normalize_dsn(dsn), autocommit=True) as connection:
        connection.execute(
            "INSERT INTO workspaces(id,name,root_path,state,version,created_at,updated_at) "
            "VALUES('ws_1','legacy','/tmp/legacy','active',1,'2026-08-09T00:00:00Z','2026-08-09T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO runs(id,workspace_id,title,state,root_agent,model_profile,budget_usd,spent_usd,"
            "metadata_json,version,created_at,updated_at) "
            "VALUES('run_1','ws_1','legacy run','created','root-architect','logical/general',1.0,0,"
            "'{}'::jsonb,1,'2026-08-09T00:00:00Z','2026-08-09T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO tasks(id,run_id,title,description,state,ordinal,metadata_json,created_at,updated_at) "
            "VALUES('task_1','run_1','legacy task','','queued',1,'{}'::jsonb,"
            "'2026-08-09T00:00:00Z','2026-08-09T00:00:00Z')"
        )

    run_migrations(dsn, "head")

    assert current_revision(dsn) == HEAD_REVISION
    assert "version" in _columns(dsn, "tasks")
    for table in DURABILITY_TABLES:
        assert table in _tables(dsn)
    for table in SCHEDULER_TABLES:
        assert table in _tables(dsn)
    for table in TOOL_PLATFORM_TABLES:
        assert table in _tables(dsn)
    for table in EVOLUTION_TABLES:
        assert table in _tables(dsn)
    assert {"trust_state", "trust_evidence_json", "trusted_at"} <= _columns(dsn, "workspaces")
    assert {"continuation_kind", "continuation_id"} <= _columns(dsn, "approvals")
    assert {
        "continuation_dispatch_state",
        "continuation_lease_owner",
        "continuation_lease_expires_at",
        "continuation_attempt_count",
        "continuation_dispatched_at",
        "continuation_last_error",
    } <= _columns(dsn, "approvals")
    assert "idx_approvals_continuation_dispatch" in _indexes(dsn, "approvals")

    with psycopg.connect(normalize_dsn(dsn)) as connection:
        row = connection.execute(
            "SELECT id, title, version FROM tasks WHERE id='task_1'"
        ).fetchone()
    assert row == ("task_1", "legacy task", 1)

    # The upgraded database is usable by the adapter without a reset.
    store = PostgresStore(dsn, migrate=False)
    try:
        task = store.get_task("task_1")
        assert task.version == 1
        updated = store.update_task_state("task_1", task.state, expected_version=1)
        assert updated.version == 2
    finally:
        store.close()


def test_upgrade_head_is_idempotent(pg_database: Callable[[], str]) -> None:
    dsn = pg_database()
    run_migrations(dsn, "head")
    before = _tables(dsn)
    run_migrations(dsn, "head")
    assert current_revision(dsn) == HEAD_REVISION
    assert _tables(dsn) == before


def test_0006_repairs_an_early_0005_tool_invocation_layout(
    pg_database: Callable[[], str],
) -> None:
    """A database stamped by the early 0005 build upgrades without losing rows."""
    import psycopg

    dsn = pg_database()
    run_migrations(dsn, "0005")
    with psycopg.connect(normalize_dsn(dsn), autocommit=True) as connection:
        connection.execute(
            "INSERT INTO workspaces(id,name,root_path,state,created_at,updated_at) VALUES("
            "'ws_legacy','legacy','/tmp/legacy','active',"
            "'2026-08-10T00:00:00Z','2026-08-10T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO runs("
            "id,workspace_id,title,state,root_agent,model_profile,budget_usd,spent_usd,"
            "created_at,updated_at) VALUES("
            "'run_legacy','ws_legacy','legacy','created','root','logical/general',1,0,"
            "'2026-08-10T00:00:00Z','2026-08-10T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO agent_definitions("
            "id,name,title,description,source,status,version,definition_json,content_hash,"
            "created_at,updated_at) VALUES("
            "'adef_legacy','legacy','Legacy','','operator','active','1.0.0','{}'::jsonb,'hash',"
            "'2026-08-10T00:00:00Z','2026-08-10T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO agent_instances("
            "id,run_id,definition_id,name,title,state,model_profile,created_at,updated_at) VALUES("
            "'agent_legacy','run_legacy','adef_legacy','legacy','Legacy','running',"
            "'logical/general','2026-08-10T00:00:00Z','2026-08-10T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO tool_invocations("
            "id,tool_call_id,workspace_id,run_id,agent_instance_id,tool_name,state,"
            "request_json,envelope_json,created_at,updated_at) VALUES("
            "'tinv_legacy','tc_legacy','ws_legacy','run_legacy','agent_legacy',"
            "'workspace.read','awaiting_approval','{}'::jsonb,'{}'::jsonb,"
            "'2026-08-10T00:00:00Z','2026-08-10T00:00:00Z')"
        )
        for column in (
            "continuation_lease_expires_at",
            "continuation_lease_owner",
            "continuation_state",
            "attempt_count",
            "lease_expires_at",
        ):
            connection.execute(f'ALTER TABLE tool_invocations DROP COLUMN "{column}"')

    assert current_revision(dsn) == "0005"
    run_migrations(dsn, "head")

    assert current_revision(dsn) == HEAD_REVISION
    assert {
        "lease_expires_at",
        "attempt_count",
        "continuation_state",
        "continuation_lease_owner",
        "continuation_lease_expires_at",
    } <= _columns(dsn, "tool_invocations")
    with psycopg.connect(normalize_dsn(dsn)) as connection:
        row = connection.execute(
            "SELECT id, state, attempt_count, continuation_state "
            "FROM tool_invocations WHERE id='tinv_legacy'"
        ).fetchone()
    assert row == ("tinv_legacy", "awaiting_approval", 0, "none")


def test_0011_does_not_replay_legacy_decided_approvals(
    pg_database: Callable[[], str],
) -> None:
    """A decision made before the outbox existed is never dispatched retroactively."""
    import psycopg

    dsn = pg_database()
    run_migrations(dsn, "0010")
    with psycopg.connect(normalize_dsn(dsn), autocommit=True) as connection:
        connection.execute(
            "INSERT INTO workspaces(id,name,root_path,state,created_at,updated_at) VALUES("
            "'ws_legacy_approval','legacy','/tmp/legacy','active',"
            "'2026-08-10T00:00:00Z','2026-08-10T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO runs("
            "id,workspace_id,title,state,root_agent,model_profile,budget_usd,spent_usd,"
            "created_at,updated_at) VALUES("
            "'run_legacy_approval','ws_legacy_approval','legacy','created','root',"
            "'logical/general',1,0,'2026-08-10T00:00:00Z','2026-08-10T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO approvals("
            "id,workspace_id,run_id,state,kind,title,summary,details_json,"
            "continuation_kind,continuation_id,created_at,decided_at,decision_scope) VALUES("
            "'apr_legacy','ws_legacy_approval','run_legacy_approval','approved',"
            "'runtime_review','Legacy review','Legacy decision','{}'::jsonb,"
            "'demo_runtime','runtime:demo:run_legacy_approval:review',"
            "'2026-08-10T00:00:00Z','2026-08-10T00:01:00Z','once')"
        )

    run_migrations(dsn, "head")

    assert current_revision(dsn) == HEAD_REVISION
    assert {
        "continuation_dispatch_state",
        "continuation_lease_owner",
        "continuation_lease_expires_at",
        "continuation_attempt_count",
        "continuation_dispatched_at",
        "continuation_last_error",
    } <= _columns(dsn, "approvals")
    assert "idx_approvals_continuation_dispatch" in _indexes(dsn, "approvals")
    with psycopg.connect(normalize_dsn(dsn)) as connection:
        row = connection.execute(
            "SELECT continuation_dispatch_state,continuation_attempt_count,"
            "continuation_lease_owner,continuation_dispatched_at "
            "FROM approvals WHERE id='apr_legacy'"
        ).fetchone()
    assert row == ("none", 0, None, None)

    store = PostgresStore(dsn, migrate=False)
    try:
        assert store.list_recoverable_approval_continuations() == []
    finally:
        store.close()


def test_0012_makes_skill_identity_owner_aware_without_losing_history(
    pg_database: Callable[[], str],
) -> None:
    import psycopg
    from sqlalchemy.exc import DBAPIError

    dsn = pg_database()
    run_migrations(dsn, "0011")
    with psycopg.connect(normalize_dsn(dsn), autocommit=True) as connection:
        connection.execute(
            "INSERT INTO workspaces(id,name,root_path,state,created_at,updated_at) VALUES("
            "'ws_skill_owner','skills','/tmp/skills','active',"
            "'2026-08-11T00:00:00Z','2026-08-11T00:00:00Z')"
        )
        for run_id in ("run_skill_one", "run_skill_two"):
            connection.execute(
                "INSERT INTO runs("
                "id,workspace_id,title,state,root_agent,model_profile,budget_usd,spent_usd,"
                "created_at,updated_at) VALUES(%s,'ws_skill_owner',%s,'created','root',"
                "'logical/general',1,0,'2026-08-11T00:00:00Z','2026-08-11T00:00:00Z')",
                (run_id, run_id),
            )
        connection.execute(
            "INSERT INTO skill_definitions("
            "id,name,title,description,scope,workspace_id,owner,status,created_at,updated_at) "
            "VALUES('skill_owner_one','private-review','Private review','Run private',"
            "'run','ws_skill_owner','run_skill_one','enabled',"
            "'2026-08-11T00:00:00Z','2026-08-11T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO skill_versions("
            "id,skill_id,semantic_version,command,execution_mode,manifest_json,"
            "compiled_manifest_json,content_hash,created_at) VALUES("
            "'skillver_owner_one','skill_owner_one','1.0.0','private-review','inline',"
            "'{}'::jsonb,'{}'::jsonb,'owner-one-hash','2026-08-11T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO skill_invocations("
            "id,skill_id,skill_version_id,workspace_id,run_id,state,correlation_id,"
            "created_at,updated_at) VALUES("
            "'skillinv_owner_one','skill_owner_one','skillver_owner_one','ws_skill_owner',"
            "'run_skill_one','completed','corr_owner_one',"
            "'2026-08-11T00:00:00Z','2026-08-11T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO skill_evaluations("
            "id,skill_version_id,status,created_at) VALUES("
            "'skilleval_owner_one','skillver_owner_one','passed','2026-08-11T00:00:00Z')"
        )
        with pytest.raises(psycopg.errors.UniqueViolation):
            connection.execute(
                "INSERT INTO skill_definitions("
                "id,name,title,description,scope,workspace_id,owner,status,created_at,updated_at) "
                "VALUES('skill_owner_two','private-review','Private review','Run private',"
                "'run','ws_skill_owner','run_skill_two','enabled',"
                "'2026-08-11T00:00:00Z','2026-08-11T00:00:00Z')"
            )

    assert "uq_skill_definitions_scope_name" in _constraints(dsn, "skill_definitions")
    run_migrations(dsn, "head")

    assert current_revision(dsn) == HEAD_REVISION
    assert "uq_skill_definitions_scope_name" not in _constraints(dsn, "skill_definitions")
    assert "idx_skill_definitions_scope_name" in _indexes(dsn, "skill_definitions")
    with psycopg.connect(normalize_dsn(dsn), autocommit=True) as connection:
        connection.execute(
            "INSERT INTO skill_definitions("
            "id,name,title,description,scope,workspace_id,owner,status,created_at,updated_at) "
            "VALUES('skill_owner_two','private-review','Private review','Run private',"
            "'run','ws_skill_owner','run_skill_two','enabled',"
            "'2026-08-11T00:00:00Z','2026-08-11T00:00:00Z')"
        )
        assert connection.execute(
            "SELECT COUNT(*) FROM skill_definitions WHERE name='private-review'"
        ).fetchone() == (2,)
        assert connection.execute(
            "SELECT skill_id,run_id,state FROM skill_invocations WHERE id='skillinv_owner_one'"
        ).fetchone() == ("skill_owner_one", "run_skill_one", "completed")
        assert connection.execute(
            "SELECT skill_version_id,status FROM skill_evaluations WHERE id='skilleval_owner_one'"
        ).fetchone() == ("skillver_owner_one", "passed")

    with pytest.raises(DBAPIError, match="cannot downgrade Skill owner identity"):
        downgrade_migrations(dsn, "0011")
    # The revisions above 0012 come down cleanly; 0012 itself refuses, so the
    # database stops there with the owner-aware identity still in force.
    assert current_revision(dsn) == "0012"
    assert "idx_skill_definitions_scope_name" in _indexes(dsn, "skill_definitions")
    assert "uq_skill_definitions_scope_name" not in _constraints(dsn, "skill_definitions")
    run_migrations(dsn, "head")
    assert current_revision(dsn) == HEAD_REVISION


def test_0013_indexes_causal_traversal_without_rewriting_history(
    pg_database: Callable[[], str],
) -> None:
    """Indexes only. A ``causation_id`` is inside the hashed body and is never edited."""

    import psycopg

    dsn = pg_database()
    run_migrations(dsn, "0012")
    with psycopg.connect(normalize_dsn(dsn), autocommit=True) as connection:
        connection.execute(
            "INSERT INTO workspaces(id,name,root_path,state,created_at,updated_at) "
            "VALUES('ws_causal','causal','/tmp/causal','active',"
            "'2026-08-11T00:00:00Z','2026-08-11T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO events("
            "event_id,event_kind,event_version,sequence,occurred_at,workspace_id,"
            "aggregate_type,aggregate_id,actor_type,actor_id,correlation_id,causation_id,"
            "payload_json,metadata_json,event_hash) VALUES("
            "'evt_legacy','agent.message_delivered',1,1,'2026-08-11T00:00:00Z','ws_causal',"
            "'agent_message','msg_legacy','system','test','corr_legacy','msg_legacy',"
            "'{}','{}','hash_legacy')"
        )

    run_migrations(dsn, "head")
    assert current_revision(dsn) == HEAD_REVISION

    indexes = _indexes(dsn, "events")
    assert {
        "idx_events_run_kind_sequence",
        "idx_events_causation",
        "idx_events_workspace_run_sequence",
    } <= indexes

    with psycopg.connect(normalize_dsn(dsn), autocommit=True) as connection:
        # The historical dangling reference survives untouched: rewriting it would
        # invalidate the hash chain. Only new appends are held to the contract.
        assert connection.execute(
            "SELECT causation_id FROM events WHERE event_id='evt_legacy'"
        ).fetchone() == ("msg_legacy",)

    downgrade_migrations(dsn, "0012")
    assert not (
        {
            "idx_events_run_kind_sequence",
            "idx_events_causation",
            "idx_events_workspace_run_sequence",
        }
        & _indexes(dsn, "events")
    )


def test_downgrade_returns_to_an_empty_schema(pg_database: Callable[[], str]) -> None:
    dsn = pg_database()
    run_migrations(dsn, "head")
    downgrade_migrations(dsn, "0001")
    assert current_revision(dsn) == "0001"
    assert "event_outbox" not in _tables(dsn)
    assert "version" not in _columns(dsn, "tasks")

    downgrade_migrations(dsn, "base")
    assert _tables(dsn) <= {"alembic_version"}

    run_migrations(dsn, "head")
    assert current_revision(dsn) == HEAD_REVISION


def test_store_initialize_migrates_a_fresh_database(pg_database: Callable[[], str]) -> None:
    dsn = pg_database()
    store = PostgresStore(dsn)
    try:
        assert current_revision(dsn) == HEAD_REVISION
        workspace = store.create_workspace("fresh", "/tmp/fresh")
        assert store.get_workspace(workspace.id).name == "fresh"
        store.reset()
        assert current_revision(dsn) == HEAD_REVISION
        assert store.list_workspaces() == []
    finally:
        store.close()
