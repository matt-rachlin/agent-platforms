from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
from dataclasses import asdict
from pathlib import Path
from time import monotonic
from typing import Annotated, Any, Never, cast
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse

from punty.api.dependencies import state
from punty.api.sse import run_event_stream, workspace_event_stream
from punty.api.system_capabilities import (
    SystemCapabilitiesView,
    project_platform_contracts,
)
from punty.app_state import AppState
from punty.artifacts.bridge import ARTIFACT_CSP, inject_artifact_bridge
from punty.artifacts.widgets import (
    WIDGET_MEDIA_TYPE,
    validate_widget_manifest,
    validate_widget_state,
)
from punty.control.task_state import (
    require_creatable_task_state,
    require_open_run,
)
from punty.domain import (
    EVENT_SNAPSHOT_COUNT_HEADER,
    EVENT_SNAPSHOT_HAS_MORE_HEADER,
    EVENT_SNAPSHOT_LIMIT_HEADER,
    EVENT_SNAPSHOT_MAX_PAGE_SIZE,
    EVENT_SNAPSHOT_NEXT_CURSOR_HEADER,
    AgentMessageCreate,
    ApprovalDecision,
    ApprovalState,
    EventContractView,
    EventStreamCursorView,
    KnowledgeBaseCreate,
    KnowledgeBaseUpdate,
    MessageCreate,
    MessageReceipt,
    RunCreate,
    RunUpdate,
    TaskState,
    TaskView,
    WorkspaceCreate,
    WorkspaceState,
    WorkspaceTrustDecision,
    WorkspaceTrustState,
    WorkspaceUpdate,
)
from punty.errors import Conflict, NotFound, PolicyDenied, PuntyError
from punty.events.models import Actor, AggregateRef, EventAppend, EventEnvelope
from punty.execution.models import execution_job_projection
from punty.hooks.models import HookInvocationContext
from punty.ids import new_id
from punty.memory.policy import governs_workspace_memory
from punty.memory.store import validate_memory_state
from punty.models.base import ChatMessage, ModelCatalogEntry, ModelRequest
from punty.models.discovery import apply_context_window, probe_ollama_context_window
from punty.models.providers.langchain_chat import provider_credential_configured
from punty.models.providers.ollama import OllamaProvider, is_cloud_alias
from punty.models.reasoning import (
    langchain_profile_reasoning_metadata,
    ollama_reasoning_metadata,
    openrouter_reasoning_metadata,
    registration_reasoning_metadata,
)
from punty.runtime.model_policy import (
    model_request_metadata,
    requirements_from_model_policy,
    resolve_model_policy,
)
from punty.scheduling.models import ScheduleCreate, ScheduleUpdate
from punty.store.base import SqlStore
from punty.store.executor import offload, offload_in_transaction, store_executor_health
from punty.store.visibility import SettledEventReader
from punty.workspace.authority import (
    require_active_trusted_workspace,
    require_trusted_workspace,
)
from punty.workspace.events import emit_file_changed
from punty.workspace.manager import (
    DEFAULT_LISTING_LIMIT,
    MAX_LISTING_LIMIT,
    WorkspaceContentTooLarge,
    WorkspaceFileTooLarge,
)

router = APIRouter(prefix="/api/v1")

#: FastAPI injects the live ``Response`` for a route that declares one. The sentinel
#: default keeps the route callable directly (tests call these functions in-process)
#: without making the parameter a request field.
NO_RESPONSE = cast(Response, None)


#: How many times the workspace snapshot re-asks the commit horizon before giving
#: the caller what has settled so far. A fresh :class:`SnapshotCommitHorizon`
#: starts with nothing settled and needs one further snapshot query to release a
#: prefix, so a single attempt would return an empty page on an idle database;
#: two is the uncontended cost, and the rest is headroom for a writer that is
#: mid-transaction. Each attempt is a query, not a sleep — there is no spin here.
SNAPSHOT_SETTLE_ATTEMPTS = 4


def _snapshot_page(
    response: Response,
    page: list[EventEnvelope],
    *,
    limit: int,
    cursor_field: str,
    withheld: bool = False,
) -> list[EventEnvelope]:
    """Trim an over-read page and label it so truncation is never silent.

    The body stays a bare JSON array — existing clients decode it unchanged — while the
    headers carry the pagination state: whether the journal continues past this page and
    the cursor value to resume from. ``/system/event-contract`` advertises the header
    names so a client can discover them rather than hard-code them.

    ``withheld`` means the page stops short of what is *visible* because the rest is
    not yet settled in commit order. That is still "there is more", so the caller is
    told to come back rather than being handed a cursor past the gap.
    """

    has_more = len(page) > limit or withheld
    events = page[:limit]
    response.headers[EVENT_SNAPSHOT_LIMIT_HEADER] = str(limit)
    response.headers[EVENT_SNAPSHOT_COUNT_HEADER] = str(len(events))
    response.headers[EVENT_SNAPSHOT_HAS_MORE_HEADER] = "true" if has_more else "false"
    if events:
        response.headers[EVENT_SNAPSHOT_NEXT_CURSOR_HEADER] = str(getattr(events[-1], cursor_field))
    return events


# Idempotency-Key ---------------------------------------------------------------
#
# ``get_idempotent_response`` then ``put_idempotent_response`` is a check-then-act
# pair, and the C1 conversion moved the read onto a worker thread, so the handler
# now yields the loop between them. Two requests carrying the same key -- a client
# that timed out and retried, which is the entire reason the header exists -- both
# missed the cache and both performed the side effect. ``put_idempotent_response``
# is ``ON CONFLICT DO NOTHING``, so the loser was discarded in silence: a second,
# orphaned run whose id no caller ever sees, or a second charged model turn that
# re-executes the turn's tool calls.
#
# ``claim_idempotent_command`` is the atomic claim the store already offered
# ``hooks``, ``skills`` and ``workspace_git``: one INSERT ... ON CONFLICT DO
# NOTHING plus a read of the winning row, in one transaction. Exactly one caller
# is told "claimed".

#: How long a caller that lost the claim waits for the winner before giving up.
#: The retry that motivates the header wants the winner's result, not a 409, and
#: the winner is normally milliseconds away. Bounded because the alternative is
#: holding an API worker for as long as the winner takes.
IDEMPOTENT_WAIT_SECONDS = 5.0

#: First poll interval while waiting. The winner's completion is a row change with
#: no notification channel, so this is a poll, and each poll is a write transaction
#: (the claim's INSERT ... ON CONFLICT DO NOTHING). Starting short keeps the common
#: case -- a winner milliseconds away -- fast.
IDEMPOTENT_POLL_SECONDS = 0.02

#: Ceiling the poll interval backs off to. At a flat 20 ms a winner that stalls for
#: the full budget would cost 250 no-op write transactions per waiting request, so a
#: retry storm against one slow key would hammer the authority database; backing off
#: to 200 ms bounds that at a few dozen while leaving the fast case untouched.
IDEMPOTENT_POLL_CEILING_SECONDS = 0.2


def _idempotent_failure_record(error: BaseException) -> dict[str, Any] | None:
    """Describe a failure faithfully enough to replay it, or ``None`` if unsafe.

    A decided domain refusal (``PuntyError``, or the ``ValueError`` the request
    validators raise) is deterministic: the same request would fail the same way,
    so recording it lets a retry with the same key see the same answer instead of
    re-running a side effect. Anything else -- an unexpected exception mid-write --
    leaves the claim ``pending``, which is the honest state: we do not know whether
    the run was created, and a retry is told so rather than creating a second one.
    """

    if isinstance(error, PuntyError):
        return {
            "kind": "punty_error",
            "code": error.code,
            "title": error.title,
            "detail": error.detail,
            "status_code": error.status_code,
            "extra": error.extra,
        }
    if isinstance(error, ValueError):
        return {"kind": "value_error", "detail": str(error)}
    return None


def _replay_idempotent_failure(record: dict[str, Any] | None, subject: str) -> Never:
    if record is None:  # pragma: no cover - written only by the branch above
        raise Conflict(f"The {subject} for this Idempotency-Key failed indeterminately")
    if record.get("kind") == "value_error":
        raise ValueError(str(record.get("detail", "")))
    raise PuntyError(
        code=str(record.get("code", "conflict")),
        title=str(record.get("title", "State conflict")),
        detail=str(record.get("detail", "")),
        status_code=int(record.get("status_code", 409)),
        extra=record.get("extra") if isinstance(record.get("extra"), dict) else None,
    )


async def _claim_idempotency_key(
    app: AppState,
    *,
    scope: str,
    key: str,
    fingerprint: str,
    subject: str,
) -> dict[str, Any] | None:
    """Return ``None`` when this caller owns the side effect, else the winner's reply.

    Raises rather than returning when the key cannot be honoured: a different body
    under the same key, a winner that failed deterministically, or a winner still
    in flight after :data:`IDEMPOTENT_WAIT_SECONDS`.
    """

    command = {"scope": scope, "key": key}
    deadline = monotonic() + IDEMPOTENT_WAIT_SECONDS
    poll = IDEMPOTENT_POLL_SECONDS
    checked_legacy = False
    while True:
        state, cached = await offload(
            app.store.claim_idempotent_command, scope, key, fingerprint, command
        )
        if state == "claimed":
            return None
        if state == "mismatch":
            raise Conflict(f"Idempotency-Key was already used with a different {subject}")
        if state == "completed":
            if cached is None:  # pragma: no cover - completion always stores a dict
                raise Conflict(f"The stored {subject} for this Idempotency-Key is unreadable")
            return cached
        if state == "rejected":
            _replay_idempotent_failure(cached, subject)
        if not checked_legacy:
            checked_legacy = True
            legacy = await offload(app.store.get_idempotent_response, scope, key)
            if legacy is not None and "_command_state" not in legacy:
                # Written by the pre-claim implementation. Serve it the way that
                # implementation did rather than turning an upgrade into a 409.
                if legacy.pop("_request_sha256", None) != fingerprint:
                    raise Conflict(f"Idempotency-Key was already used with a different {subject}")
                return legacy
        if monotonic() >= deadline:
            raise Conflict(
                f"A {subject} with this Idempotency-Key is already in progress; "
                "retry to collect its result"
            )
        await asyncio.sleep(poll)
        poll = min(poll * 2, IDEMPOTENT_POLL_CEILING_SECONDS)


async def _finish_idempotency_key(
    app: AppState,
    *,
    scope: str,
    key: str,
    fingerprint: str,
    payload: dict[str, Any],
) -> None:
    await offload(app.store.complete_idempotent_command, scope, key, fingerprint, payload)


async def _abandon_idempotency_key(
    app: AppState,
    *,
    scope: str,
    key: str,
    fingerprint: str,
    error: BaseException,
) -> None:
    record = _idempotent_failure_record(error)
    if record is None:
        # Indeterminate: leave the claim pending so a retry is refused rather than
        # duplicating a side effect that may already have landed.
        return
    with contextlib.suppress(Exception):
        # The original failure is what the caller must see; a bookkeeping failure
        # on top of it must not replace it.
        await offload(app.store.reject_idempotent_command, scope, key, fingerprint, record)


def _normalised_idempotency_key(value: str) -> str:
    key = value.strip()
    if not key or len(key) > 200:
        raise ValueError("Idempotency-Key must contain between 1 and 200 characters")
    return key


def _insert_task(
    store: SqlStore,
    run_id: str,
    title: str,
    description: str,
    requested_state: TaskState,
    assignee: str | None,
) -> TaskView:
    """Re-check the run and allocate the ordinal in the same transaction as the insert.

    A plain ``def``: ``SqlStore`` keeps its connection and unit of work in a
    ``threading.local``, so offloading these calls individually would run each on a
    different pool thread, each opening its own transaction. The caller offloads
    this whole function once.

    Two windows close here. The route decided ``require_open_run`` from a read taken
    two offloads earlier, so an operator cancelling in the gap got a task on a
    terminal run -- the exact thing that check exists to forbid; the run is read
    again here, next to the insert. And the ordinal was ``len(await offload(
    list_tasks, ...)) + 1``, a yield *inside the argument list of the write*, so
    concurrent creates all claimed the same number (measured: ``[1, 1, 1]`` on
    PostgreSQL, ``[1, 2, 2]`` on SQLite) and ``list_tasks``'s ``ORDER BY ordinal``
    became a tie.

    What this does not close: under PostgreSQL READ COMMITTED neither read takes a
    row lock, so two overlapping transactions can still both see ``queued`` and both
    see the same MAX. Closing that needs the ordinal allocated in the INSERT plus a
    unique index on ``(run_id, ordinal)``, and the run state checked under ``FOR
    UPDATE`` -- both store-layer changes.
    """

    with store.unit_of_work():
        require_open_run(store.get_run(run_id).state, "create a task")
        ordinal = len(store.list_tasks(run_id)) + 1
        task = store.create_task(run_id, title, description, ordinal)
        if requested_state is not TaskState.QUEUED or assignee:
            task = store.update_task(
                task.id,
                title=task.title,
                description=task.description,
                state=requested_state,
                assignee_agent_instance_id=assignee,
            )
        return task


def _operator_memory_authority(workspace_id: str) -> HookInvocationContext:
    return HookInvocationContext(
        workspace_id=workspace_id,
        actor_type="operator",
        actor_id="user_local",
        correlation_id=new_id("corr"),
    )


def _trusted_workspace(app: AppState, workspace_id: str) -> Any:
    workspace = app.store.get_workspace(workspace_id)
    if workspace.trust_state is not WorkspaceTrustState.TRUSTED:
        raise PolicyDenied("Workspace content is unavailable until workspace trust is granted")
    return workspace


@router.get("/health")
async def health(app: AppState = Depends(state)) -> dict[str, Any]:
    hook_producers = [
        *app.hooks.hook_producer_health(),
        *app.models.hook_producer_health(),
        *app.execution.hook_producer_health(),
        *app.memory.hook_producer_health(),
        *app.workspace.hook_producer_health(),
        *app.skill_platform.command_hooks.health(),
    ]
    return {
        "status": "ok",
        "mode": app.settings.mode,
        "database": app.settings.database_display,
        "database_backend": app.settings.database_backend,
        "execution_backends": await app.execution.health(),
        "event_vocabulary_size": len(app.vocabulary.kinds),
        "nats": await app.nats.health(),
        # Derived, optional, and rebuildable: reported with its staleness so a lost or
        # unconfigured index is visible rather than silently divergent.
        "lancedb": app.memory.index_health(),
        "hook_event_observer": app.hub.observer_health(),
        # Non-empty when an existing definition occupies a built-in Skill's identity.
        # The control plane serves without that built-in rather than refusing to
        # start, so the condition has to be visible somewhere an operator looks.
        "degraded_builtin_skills": list(app.skill_platform.degraded_builtins),
        # Operator sessions and the event wake-up hub are process-local, so a second
        # replica would reject the first's sessions and miss its events entirely.
        # Reported so a deployment that scaled this horizontally can detect the
        # mistake from outside rather than from a transcript with holes in it.
        "single_instance": True,
        "store_executor": store_executor_health(),
        "hook_producers": [item.model_dump(mode="json") for item in hook_producers],
    }


@router.get("/system/capabilities", response_model=SystemCapabilitiesView)
async def capabilities(app: AppState = Depends(state)) -> SystemCapabilitiesView:
    from punty.api.app import langgraph_runtime_available

    registered_tools = app.tool_registry.list()
    connector_tools = [
        tool for tool in registered_tools if tool.execution_backend in {"connector", "http", "mcp"}
    ]

    return SystemCapabilitiesView(
        mode=app.settings.mode,
        runtime=app.settings.runtime,
        features={
            "langgraph_runtime_available": langgraph_runtime_available(),
            "langgraph_runtime_active": app.settings.runtime == "langgraph",
            "durable_graph_checkpoints": app.settings.runtime == "langgraph",
            # A checkpoint is only written when a turn actually enters the root
            # graph, and that happens only under a configured team planner or when
            # resuming an interrupted thread. Reporting the graph as the live path
            # without one would overstate what a fresh turn exercises.
            "durable_graph_path_active": (
                app.settings.runtime == "langgraph"
                and app.settings.team_planner not in {"", "none", "off", "disabled"}
            ),
            "canonical_events": True,
            "sse": True,
            "dynamic_agents": True,
            "named_knowledge_bases": True,
            "fake_model": app.settings.fake_model_enabled,
            "openai_compatible_adapter": True,
            "ollama_adapter": True,
            "ollama_model_configured": bool(app.settings.ollama_model),
            "gpu_lease_enabled": app.settings.gpu_lease_enabled,
            "local_dev_executor": app.settings.local_executor_enabled,
            "podman_executor_configured": app.settings.podman_executor_enabled,
            "postgres_adapter_configured": app.settings.database_backend == "postgresql",
            "nats_adapter_configured": app.nats.configured,
            "lancedb_adapter_configured": app.memory_index.configured,
            "langchain_adapter_available": any(
                name in app.models.providers
                for name in ("anthropic", "openai", "google_genai", "bedrock_converse")
            ),
            "native_tool_executor": True,
            "durable_local_agent_messages": True,
            "durable_scheduler": app.settings.scheduler_enabled,
            "persistent_tool_packs": True,
            "encrypted_tool_connections": True,
            "official_mcp_client": True,
            "governed_connector_executor": True,
            "resumable_tool_approvals": True,
            "registered_tool_count": len(registered_tools),
            "native_tool_count": len(registered_tools) - len(connector_tools),
            "connector_tool_count": len(connector_tools),
        },
        platform_contracts=await project_platform_contracts(app),
    )


@router.get("/system/event-contract", response_model=EventContractView)
def event_contract(app: AppState = Depends(state)) -> EventContractView:
    """Describe the canonical event envelope and reconnect cursor contract."""

    return EventContractView(
        api_version="v1",
        envelope_version=1,
        vocabulary_schema_version=app.vocabulary.schema_version,
        vocabulary_closed=app.vocabulary.closed,
        event_kinds=list(app.vocabulary.iter_kinds()),
        cursor=EventStreamCursorView(),
    )


@router.get("/workspaces")
def list_workspaces(app: AppState = Depends(state)) -> Any:
    return app.store.list_workspaces()


@router.post("/workspaces", status_code=201)
async def create_workspace(request: WorkspaceCreate, app: AppState = Depends(state)) -> Any:
    return await app.control.create_workspace(request)


@router.get("/workspaces/{workspace_id}")
def get_workspace(workspace_id: str, app: AppState = Depends(state)) -> Any:
    return app.store.get_workspace(workspace_id)


@router.post("/workspaces/{workspace_id}/trust")
async def decide_workspace_trust(
    workspace_id: str,
    request: WorkspaceTrustDecision,
    app: AppState = Depends(state),
) -> Any:
    return await app.control.decide_workspace_trust(workspace_id, request)


@router.patch("/workspaces/{workspace_id}")
async def update_workspace(
    workspace_id: str,
    request: WorkspaceUpdate,
    app: AppState = Depends(state),
) -> Any:
    return await app.control.update_workspace(workspace_id, request)


@router.get("/workspaces/{workspace_id}/runs")
def list_workspace_runs(workspace_id: str, app: AppState = Depends(state)) -> Any:
    return app.store.list_runs(workspace_id)


@router.get("/workspaces/{workspace_id}/schedules")
def list_workspace_schedules(
    workspace_id: str,
    include_archived: bool = False,
    app: AppState = Depends(state),
) -> Any:
    return app.schedules.list(workspace_id, include_archived=include_archived)


@router.post("/workspaces/{workspace_id}/schedules", status_code=201)
async def create_schedule(
    workspace_id: str,
    request: ScheduleCreate,
    app: AppState = Depends(state),
) -> Any:
    return await app.schedules.create(workspace_id, request)


@router.get("/schedules/{schedule_id}")
def get_schedule(schedule_id: str, app: AppState = Depends(state)) -> Any:
    return app.schedules.get(schedule_id)


@router.patch("/schedules/{schedule_id}")
async def update_schedule(
    schedule_id: str,
    request: ScheduleUpdate,
    app: AppState = Depends(state),
) -> Any:
    return await app.schedules.update(schedule_id, request)


@router.delete("/schedules/{schedule_id}")
async def archive_schedule(schedule_id: str, app: AppState = Depends(state)) -> Any:
    return await app.schedules.archive(schedule_id)


@router.post("/schedules/{schedule_id}/enable")
async def enable_schedule(schedule_id: str, app: AppState = Depends(state)) -> Any:
    return await app.schedules.set_enabled(schedule_id, True)


@router.post("/schedules/{schedule_id}/disable")
async def disable_schedule(schedule_id: str, app: AppState = Depends(state)) -> Any:
    return await app.schedules.set_enabled(schedule_id, False)


@router.post("/schedules/{schedule_id}/run-now", status_code=201)
async def run_schedule_now(schedule_id: str, app: AppState = Depends(state)) -> Any:
    return await app.schedules.run_now(schedule_id)


@router.post("/workspaces/{workspace_id}/runs", status_code=201)
async def create_run(
    workspace_id: str,
    request: RunCreate,
    app: AppState = Depends(state),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    scope = f"create-run:{workspace_id}"
    fingerprint = hashlib.sha256(
        request.model_dump_json(exclude_none=False).encode("utf-8")
    ).hexdigest()
    if idempotency_key is None:
        _require_available_model_route(app, request.model_profile, None)
        run = await app.control.create_run(workspace_id, request)
        return run.model_dump(mode="json")

    key = _normalised_idempotency_key(idempotency_key)
    # Replaying a key with a different body is a client bug, not a retry, and the
    # store decides that inside the claim's transaction.
    cached = await _claim_idempotency_key(
        app, scope=scope, key=key, fingerprint=fingerprint, subject="run"
    )
    if cached is not None:
        return cached
    try:
        # Inside the claim so that a route the catalog cannot serve is decided once
        # and replayed, rather than re-evaluated per retry against a moving catalog.
        _require_available_model_route(app, request.model_profile, None)
        run = await app.control.create_run(workspace_id, request)
    except BaseException as error:
        await _abandon_idempotency_key(
            app, scope=scope, key=key, fingerprint=fingerprint, error=error
        )
        raise
    payload = run.model_dump(mode="json")
    await _finish_idempotency_key(
        app, scope=scope, key=key, fingerprint=fingerprint, payload=payload
    )
    return payload


@router.get("/runs")
def list_runs(workspace_id: str | None = None, app: AppState = Depends(state)) -> Any:
    return app.store.list_runs(workspace_id)


@router.get("/runs/{run_id}")
def get_run(run_id: str, app: AppState = Depends(state)) -> Any:
    return app.store.get_run(run_id)


def _require_available_model_route(
    app: AppState, model_profile: str, model_selection: str | None
) -> None:
    """Refuse a run route that no enabled, healthy catalog entry can serve.

    Accepting one produces a run whose very first turn dies with ``policy_denial``
    and is then permanently unusable, which is a worse outcome than a 422 at create
    time. ``PATCH /runs`` and schedule creation already checked this.
    """
    available = [entry for entry in app.models.list_catalog() if entry.enabled and entry.healthy]
    if model_selection is not None:
        selected = next(
            (entry for entry in available if f"{entry.provider}:{entry.model}" == model_selection),
            None,
        )
        if selected is None:
            raise ValueError(f"Unknown or unavailable model: {model_selection}")
        if model_profile not in selected.profiles:
            raise ValueError(f"Model {model_selection} does not support profile {model_profile}")
        return
    if not any(model_profile in entry.profiles for entry in available):
        raise ValueError(f"Unknown or unavailable model profile: {model_profile}")


@router.patch("/runs/{run_id}")
async def update_run(run_id: str, request: RunUpdate, app: AppState = Depends(state)) -> Any:
    _require_available_model_route(app, request.model_profile, request.model_selection)
    return await app.control.update_run_model_profile(
        run_id, request.model_profile, request.model_selection
    )


@router.post("/runs/{run_id}/messages", status_code=202, response_model=MessageReceipt)
async def send_message(
    run_id: str,
    request: MessageCreate,
    app: AppState = Depends(state),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> MessageReceipt:
    scope = f"send-message:{run_id}"
    fingerprint = hashlib.sha256(
        request.model_dump_json(exclude_none=False).encode("utf-8")
    ).hexdigest()
    if idempotency_key is None:
        return MessageReceipt.model_validate(await app.control.send_message(run_id, request))

    key = _normalised_idempotency_key(idempotency_key)
    cached = await _claim_idempotency_key(
        app, scope=scope, key=key, fingerprint=fingerprint, subject="message"
    )
    if cached is not None:
        return MessageReceipt.model_validate(cached)
    try:
        receipt = MessageReceipt.model_validate(await app.control.send_message(run_id, request))
    except BaseException as error:
        await _abandon_idempotency_key(
            app, scope=scope, key=key, fingerprint=fingerprint, error=error
        )
        raise
    await _finish_idempotency_key(
        app,
        scope=scope,
        key=key,
        fingerprint=fingerprint,
        payload=receipt.model_dump(mode="json"),
    )
    return receipt


@router.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: str, app: AppState = Depends(state)) -> Any:
    return await app.control.cancel_run(run_id)


@router.get("/runs/{run_id}/events")
async def events(
    run_id: str,
    request: Request,
    after_sequence: int = Query(default=0, ge=0),
    kinds: str | None = None,
    app: AppState = Depends(state),
) -> StreamingResponse:
    # Last-Event-ID is an event ID, so the client should also retain the sequence. The
    # query parameter is the canonical cursor in this bootstrap.
    await offload(app.store.get_run, run_id)
    kind_set = set(item.strip() for item in kinds.split(",") if item.strip()) if kinds else None
    return StreamingResponse(
        run_event_stream(request, app, run_id, after_sequence, kind_set),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/runs/{run_id}/events/snapshot")
def event_snapshot(
    run_id: str,
    response: Response,
    after_sequence: int = Query(default=0, ge=0),
    limit: int = Query(default=EVENT_SNAPSHOT_MAX_PAGE_SIZE, ge=1, le=EVENT_SNAPSHOT_MAX_PAGE_SIZE),
    app: AppState = Depends(state),
) -> Any:
    # A missing run must not read as an empty-but-healthy journal, so the run is
    # resolved before the page is read (the SSE sibling route does the same).
    app.store.get_run(run_id)
    # One row past the page tells us whether the page is the end of the journal.
    page = app.journal.list(run_id, after_sequence=after_sequence, limit=limit + 1)
    return _snapshot_page(response, page, limit=limit, cursor_field="sequence")


@router.get("/workspaces/{workspace_id}/events")
async def workspace_events(
    workspace_id: str,
    request: Request,
    after_global_sequence: int = Query(default=0, ge=0),
    kinds: str | None = None,
    app: AppState = Depends(state),
) -> StreamingResponse:
    await offload(app.store.get_workspace, workspace_id)
    kind_set = set(item.strip() for item in kinds.split(",") if item.strip()) if kinds else None
    return StreamingResponse(
        workspace_event_stream(
            request,
            app,
            workspace_id,
            after_global_sequence,
            kind_set,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# Page the workspace journal, handing out only cursors the stream can resume from.
#
# The SSE sibling was taught not to treat "the highest global_sequence I can see" as
# a high-water mark: that number is allocated at INSERT and published at COMMIT, so
# two overlapping appends can take 5 and 6 with 6 committing first. This route still
# published exactly that mark as X-Snapshot-Next-Cursor, so a UI that paged the
# snapshot and then opened the stream from the cursor it was given inherited a gap
# the stream itself can no longer see -- the event is lost with nothing logged and
# the journal's own hash chain still verifying.
#
# The same SettledEventReader therefore bounds this page. Its cursor only advances
# over sequences that can no longer gain a predecessor, so a late commit is
# delivered on the next page rather than skipped. The run-scoped sibling needs none
# of this: append_event holds pg_advisory_xact_lock on the chain from before it
# reads MAX(sequence) until it commits, so within one run allocation order *is*
# commit order.
#
# Deliberately a comment and not a docstring: FastAPI publishes a route docstring as
# the operation's OpenAPI description, and docs/implementation/openapi.json is a
# checked-in contract that tests/test_evolution_contract_authority.py compares
# against. Explaining an internal fix must not edit the published API contract.
@router.get("/workspaces/{workspace_id}/events/snapshot")
def workspace_event_snapshot(
    workspace_id: str,
    response: Response,
    after_global_sequence: int = Query(default=0, ge=0),
    limit: int = Query(default=EVENT_SNAPSHOT_MAX_PAGE_SIZE, ge=1, le=EVENT_SNAPSHOT_MAX_PAGE_SIZE),
    app: AppState = Depends(state),
) -> Any:
    app.store.get_workspace(workspace_id)

    def read(after: int, page_limit: int) -> list[EventEnvelope]:
        return app.journal.list_workspace(
            workspace_id, after_global_sequence=after, limit=page_limit
        )

    reader = SettledEventReader(
        app.store,
        read,
        start=after_global_sequence,
        label=f"workspace {workspace_id} event snapshot",
    )
    # One row past the page tells us whether the journal continues past it.
    page = reader.next_page(limit + 1)
    attempts = 1
    # Retry only while *nothing* settled. Once a prefix is deliverable the reader's
    # cursor has advanced past it, so asking again would return the next page and
    # drop this one; hand the prefix over and let the caller come back for the rest.
    while page.withheld and not page.events and attempts < SNAPSHOT_SETTLE_ATTEMPTS:
        page = reader.next_page(limit + 1)
        attempts += 1
    return _snapshot_page(
        response,
        page.events,
        limit=limit,
        cursor_field="global_sequence",
        withheld=page.withheld,
    )


@router.get("/runs/{run_id}/event-chain/verify")
def verify_event_chain(run_id: str, app: AppState = Depends(state)) -> dict[str, Any]:
    # Without this guard a typoed run id verifies as an empty, valid chain.
    app.store.get_run(run_id)
    valid, failed_event_id = app.journal.verify_chain(run_id)
    return {
        "valid": valid,
        "failed_event_id": failed_event_id,
        "latest_sequence": app.journal.latest_sequence(run_id),
    }


@router.get("/workspaces/{workspace_id}/event-chain/verify")
def verify_workspace_event_chain(
    workspace_id: str, app: AppState = Depends(state)
) -> dict[str, Any]:
    """Verify the runless workspace chain.

    Workspace-scoped events (registry, trust, repository, policy) are hash-chained
    independently of any run, so the run-scoped verifier never covers them.
    """

    app.store.get_workspace(workspace_id)
    valid, failed_event_id = app.journal.verify_workspace_chain(workspace_id)
    return {
        "valid": valid,
        "failed_event_id": failed_event_id,
        "latest_sequence": app.journal.latest_workspace_scoped_sequence(workspace_id),
    }


@router.get("/runs/{run_id}/tasks")
def list_tasks(run_id: str, app: AppState = Depends(state)) -> Any:
    return app.store.list_tasks(run_id)


@router.post("/runs/{run_id}/tasks", status_code=201)
async def create_task(run_id: str, body: dict[str, Any], app: AppState = Depends(state)) -> Any:
    run = await offload(app.store.get_run, run_id)
    require_open_run(run.state, "create a task")
    title = str(body.get("title", "")).strip()
    if not title:
        raise ValueError("task title is required")
    requested_state = require_creatable_task_state(
        TaskState(str(body.get("state", TaskState.QUEUED.value)))
    )
    assignee = body.get("assignee_agent_instance_id")
    if assignee:
        agent = await offload(app.store.get_agent_instance, str(assignee))
        if agent.run_id != run_id:
            raise ValueError("task assignee must belong to the same run")
    if assignee and requested_state is TaskState.QUEUED:
        requested_state = TaskState.ASSIGNED
    task = await offload_in_transaction(
        app.store,
        _insert_task,
        app.store,
        run_id,
        title,
        str(body.get("description", "")),
        requested_state,
        str(assignee) if assignee else None,
    )
    correlation_id = new_id("corr")
    await app.journal.append(
        EventAppend(
            event_kind="task.created",
            workspace_id=run.workspace_id,
            run_id=run_id,
            task_id=task.id,
            aggregate=AggregateRef(type="task", id=task.id),
            actor=Actor(type="operator", id="user_local"),
            payload=task.model_dump(mode="json"),
            correlation_id=correlation_id,
        )
    )
    lifecycle_kind = {
        TaskState.ASSIGNED: "task.assigned",
        TaskState.RUNNING: "task.started",
        TaskState.BLOCKED: "task.blocked",
        TaskState.COMPLETED: "task.completed",
        TaskState.FAILED: "task.failed",
        TaskState.CANCELLED: "task.cancelled",
    }.get(task.state)
    if lifecycle_kind:
        await app.journal.append(
            EventAppend(
                event_kind=lifecycle_kind,
                workspace_id=run.workspace_id,
                run_id=run_id,
                task_id=task.id,
                aggregate=AggregateRef(type="task", id=task.id),
                actor=Actor(type="operator", id="user_local"),
                payload=task.model_dump(mode="json"),
                correlation_id=correlation_id,
            )
        )
    return task


@router.patch("/tasks/{task_id}")
async def update_task(task_id: str, body: dict[str, Any], app: AppState = Depends(state)) -> Any:
    return await app.control.update_task(task_id, body)


@router.delete("/tasks/{task_id}")
async def delete_task(task_id: str, app: AppState = Depends(state)) -> TaskView:
    return await app.control.delete_task(task_id)


@router.get("/runs/{run_id}/contexts")
def list_contexts(run_id: str, app: AppState = Depends(state)) -> Any:
    app.store.get_run(run_id)
    return app.store.list_context_manifests(run_id)


@router.get("/contexts/{context_id}")
def get_context(context_id: str, app: AppState = Depends(state)) -> Any:
    return app.store.get_context_manifest(context_id)


@router.get("/runs/{run_id}/agents")
def list_agents(run_id: str, app: AppState = Depends(state)) -> Any:
    return app.store.list_agent_instances(run_id)


@router.get("/runs/{run_id}/teams")
def list_teams(run_id: str, app: AppState = Depends(state)) -> Any:
    return app.store.list_team_instances(run_id)


@router.get("/runs/{run_id}/agent-messages")
def list_agent_messages(
    run_id: str, recipient_agent_instance_id: str | None = None, app: AppState = Depends(state)
) -> Any:
    return app.store.list_agent_messages(run_id, recipient_agent_instance_id)


@router.post("/agent-messages", status_code=201)
async def send_agent_message(request: AgentMessageCreate, app: AppState = Depends(state)) -> Any:
    return await app.messaging.send(request)


@router.get("/runs/{run_id}/executions")
def list_execution_jobs(run_id: str, app: AppState = Depends(state)) -> Any:
    return [execution_job_projection(item) for item in app.store.list_execution_jobs(run_id)]


@router.get("/agent-definitions")
def list_agent_definitions(app: AppState = Depends(state)) -> Any:
    return app.agent_registry.list()


def _validate_agent_model_override(definition: dict[str, Any], app: AppState) -> None:
    raw_policy = definition.get("model_policy")
    run_profile = (
        str(raw_policy.get("profile", "logical/general"))
        if isinstance(raw_policy, dict)
        else "logical/general"
    )
    policy = resolve_model_policy(
        definition,
        run_profile=run_profile,
        run_selection=None,
    )
    if policy.selection is None:
        return
    entry = next(
        (
            item
            for item in app.models.list_catalog()
            if f"{item.provider}:{item.model}" == policy.selection and item.enabled and item.healthy
        ),
        None,
    )
    if entry is None:
        raise ValueError(f"Unknown or unavailable agent model override: {policy.selection}")
    probe = ModelRequest(
        request_id="modelreq_agent_policy_validation",
        workspace_id="workspace_agent_policy_validation",
        run_id="run_agent_policy_validation",
        agent_instance_id="agentinst_agent_policy_validation",
        profile=policy.profile,
        messages=[ChatMessage(role="user", content="validate model policy")],
        requirements=requirements_from_model_policy(definition),
        metadata=model_request_metadata(policy),
    )
    if not app.models.candidates(probe):
        raise ValueError(
            f"Agent model override {policy.selection} does not satisfy its profile, "
            "capability, context, provider, locality, or privacy policy"
        )


def _validate_agent_capability_references(definition: dict[str, Any], app: AppState) -> None:
    app.policy.validate_global_references(app.agent_factory.grants_from_definition(definition))


def _validate_agent_definition(definition: dict[str, Any], app: AppState) -> None:
    """Order matters: schema first, then references, then model routing.

    Capability-reference validation reads ``capabilities`` as already-typed data. Run
    against an unvalidated body it raised bare exceptions for a bad enum value, and
    iterated a string field character by character, producing an untyped 500 and a
    misleading diagnosis where every other schema violation returns a typed 422.
    """
    app.agent_registry.validate(definition)
    if definition.get("source") == "builtin":
        raise ValueError(
            "source 'builtin' is reserved for definitions that ship with the harness; "
            "use 'user', 'workspace', 'imported', or 'external'"
        )
    _validate_agent_capability_references(definition, app)
    _validate_agent_model_override(definition, app)


@router.post("/agent-definitions", status_code=201)
def create_agent_definition(definition: dict[str, Any], app: AppState = Depends(state)) -> Any:
    _validate_agent_definition(definition, app)
    supplied_id = definition.get("id")
    if supplied_id:
        try:
            app.agent_registry.get(str(supplied_id))
        except NotFound:
            pass
        else:
            # The natural clone flow is GET a definition, change the name, POST it
            # back. Creation mints identity; carrying the source definition's ID over
            # would collide on the primary key.
            definition = {**definition, "id": None}
    return app.agent_registry.register(definition)


@router.get("/agent-definitions/{definition_id}")
def get_agent_definition(definition_id: str, app: AppState = Depends(state)) -> Any:
    return app.agent_registry.get(definition_id)


@router.put("/agent-definitions/{definition_id}")
def update_agent_definition(
    definition_id: str, definition: dict[str, Any], app: AppState = Depends(state)
) -> Any:
    existing = app.agent_registry.get(definition_id)
    if definition.get("name") != existing.get("name"):
        raise ValueError("An existing agent definition's name cannot be changed; clone it instead")
    _validate_agent_definition(definition, app)
    version = str(definition.get("version") or "1.0.0")
    # A version pins content. Editing in place is only legal when the content is
    # unchanged; a real edit publishes a new version, which gets its own identity so
    # that every instance's recorded ``definition_version`` keeps meaning something.
    definition = {
        **definition,
        "id": definition_id if version == str(existing.get("version") or "1.0.0") else None,
    }
    return app.agent_registry.register(definition)


@router.delete("/agent-definitions/{definition_id}")
def retire_agent_definition(definition_id: str, app: AppState = Depends(state)) -> Any:
    definition = app.agent_registry.get(definition_id)
    definition["status"] = "retired"
    return app.agent_registry.register(definition)


def _model_route_view(entry: ModelCatalogEntry) -> dict[str, Any]:
    """A catalog entry plus the window facts derived from it.

    ``context_tokens`` alone cannot tell an operator whether a route was measured or
    guessed, nor that a 40 960-token model serves 20 480 tokens per request because the
    daemon splits its window between sequences. Both drive every context budget, so
    both are published rather than left to be inferred.
    """

    return {
        **entry.model_dump(mode="json"),
        "effective_context_tokens": entry.effective_context_tokens,
        "context_window_source": entry.context_window_source,
        "provider_context_request": entry.provider_context_request,
        # A route whose daemon loaded less than it asked for is serving a smaller window
        # than its catalog row suggests, and the difference is where silent truncation
        # comes from. Published so it is visible without reading usage events.
        "provider_loaded_less_than_requested": (
            entry.loaded_context_tokens is not None
            and 0 < entry.loaded_context_tokens < entry.provider_context_request
        ),
        # A remote route with no rates bills somewhere and records nothing, so every
        # call on it is invisible to ``budget_usd``. Published as a route-level fact
        # rather than left to be noticed one usage event at a time.
        "unpriced_remote_route": (
            not entry.local
            and entry.cost_input_per_million <= 0
            and entry.cost_output_per_million <= 0
        ),
    }


@router.get("/models")
def list_models(app: AppState = Depends(state)) -> Any:
    return [_model_route_view(entry) for entry in app.models.list_catalog()]


def _persist_operator_models(app: AppState) -> None:
    catalog_path = app.settings.data_dir / "model-catalog.json"
    saved = [
        item.model_dump(mode="json")
        for item in app.models.list_catalog()
        if item.metadata.get("operator_registered")
    ]
    catalog_path.write_text(json.dumps(saved, indent=2, sort_keys=True), encoding="utf-8")


@router.get("/model-providers")
def list_model_providers(app: AppState = Depends(state)) -> Any:
    specs = [
        (
            "ollama",
            "Ollama",
            "OLLAMA_BASE_URL (optional)",
            True,
            "Models exposed by the configured local Ollama daemon.",
        ),
        (
            "ollama-cloud",
            "Ollama Cloud",
            "OLLAMA_API_KEY",
            False,
            "Models exposed directly by ollama.com's native API.",
        ),
        (
            "openrouter",
            "OpenRouter",
            "OPENROUTER_API_KEY",
            False,
            "OpenAI-compatible access to OpenRouter's hosted catalog.",
        ),
        ("openai", "OpenAI", "OPENAI_API_KEY", False, "OpenAI chat model access."),
        (
            "anthropic",
            "Anthropic",
            "ANTHROPIC_API_KEY",
            False,
            "Claude access through the optional LangChain integration.",
        ),
        (
            "bedrock_converse",
            "Amazon Bedrock",
            "AWS default credential chain",
            False,
            "Bedrock Converse models in the configured AWS region.",
        ),
        (
            "google_genai",
            "Google Gemini",
            "GOOGLE_API_KEY or GEMINI_API_KEY",
            False,
            "Gemini access through the optional LangChain integration.",
        ),
    ]
    credential_checks = {
        "ollama": True,
        "ollama-cloud": bool(os.getenv("OLLAMA_API_KEY")),
        "openrouter": bool(os.getenv("OPENROUTER_API_KEY")),
        "openai": bool(os.getenv("OPENAI_API_KEY")),
        "anthropic": provider_credential_configured("anthropic"),
        # This is a local hint only. An EC2 instance role can still resolve at call
        # time even when no environment marker exists.
        "bedrock_converse": provider_credential_configured("bedrock_converse"),
        "google_genai": provider_credential_configured("google_genai"),
    }
    counts: dict[str, int] = {}
    for entry in app.models.list_catalog():
        counts[entry.provider] = counts.get(entry.provider, 0) + 1
    integrations = {
        "openai": "langchain-openai",
        "anthropic": "langchain-anthropic",
        "google_genai": "langchain-google-genai",
        "bedrock_converse": "langchain-aws",
    }
    return [
        {
            "id": identifier,
            "title": title,
            "credential_env": credential,
            "credential_configured": credential_checks[identifier],
            "adapter_registered": identifier in app.models.providers,
            "local": local,
            "description": description,
            "model_count": counts.get(identifier, 0),
            "optional_dependency": integrations.get(identifier),
        }
        for identifier, title, credential, local, description in specs
    ]


@router.get("/model-providers/{provider_name}/models")
async def discover_provider_models(provider_name: str, app: AppState = Depends(state)) -> Any:
    if provider_name in {"ollama", "ollama-cloud"}:
        url = (
            f"{app.settings.ollama_base_url.rstrip('/')}/api/tags"
            if provider_name == "ollama"
            else "https://ollama.com/api/tags"
        )
        headers = (
            {"Authorization": f"Bearer {os.environ['OLLAMA_API_KEY']}"}
            if provider_name == "ollama-cloud" and os.getenv("OLLAMA_API_KEY")
            else {}
        )
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            models = response.json().get("models", [])
            semaphore = asyncio.Semaphore(8)

            async def enrich_ollama(item: dict[str, Any]) -> dict[str, Any]:
                model_id = str(item.get("name") or item.get("model"))
                details: dict[str, Any] = {}
                async with semaphore:
                    try:
                        shown = await client.post(
                            f"{url.removesuffix('/api/tags')}/api/show",
                            json={"model": model_id},
                            headers=headers,
                        )
                        if shown.status_code == 200:
                            details = shown.json()
                    except httpx.HTTPError:
                        # Tags still provides a valid discoverable route; keep model
                        # facts explicitly unknown when enrichment is unavailable.
                        details = {}
                native_capabilities = set(details.get("capabilities") or [])
                reasoning_metadata = ollama_reasoning_metadata(
                    model_id, native_capabilities=native_capabilities
                )
                context_values = [
                    int(value)
                    for key, value in (details.get("model_info") or {}).items()
                    if str(key).endswith(".context_length") and isinstance(value, (int, float))
                ]
                return {
                    "id": model_id,
                    "name": model_id,
                    "context_length": max(context_values, default=0),
                    "description": (
                        f"{item.get('size', 0)} bytes · "
                        f"{item.get('details', {}).get('parameter_size', '')}"
                    ),
                    # /api/show proves tool calling explicitly. It does not expose a
                    # distinct structured-output capability flag.
                    "capabilities": [
                        *(["tools"] if "tools" in native_capabilities else []),
                        *(["reasoning"] if reasoning_metadata else []),
                    ],
                    "metadata": reasoning_metadata,
                    # The local daemon also lists hosted aliases. Registering one as
                    # local would let it satisfy a local_only requirement and would
                    # claim the prompt never leaves the host.
                    "local": provider_name == "ollama" and not is_cloud_alias(model_id),
                }

            return await asyncio.gather(*(enrich_ollama(item) for item in models))
    if provider_name == "openrouter":
        headers = (
            {"Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}"}
            if os.getenv("OPENROUTER_API_KEY")
            else {}
        )
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get("https://openrouter.ai/api/v1/models", headers=headers)
            response.raise_for_status()
        result = []
        for item in response.json().get("data", []):
            supported = set(item.get("supported_parameters") or [])
            capabilities = [
                name
                for name, parameter in (
                    ("tools", "tools"),
                    ("structured_output", "structured_outputs"),
                )
                if parameter in supported
            ]
            reasoning_metadata = openrouter_reasoning_metadata(item)
            if reasoning_metadata:
                capabilities.append("reasoning")
            pricing = item.get("pricing") or {}
            result.append(
                {
                    "id": str(item["id"]),
                    "name": str(item.get("name") or item["id"]),
                    "context_length": int(item.get("context_length") or 0),
                    "description": str(item.get("description") or ""),
                    "capabilities": capabilities,
                    "metadata": reasoning_metadata,
                    "local": False,
                    "input_price": float(pricing.get("prompt") or 0) * 1_000_000,
                    "output_price": float(pricing.get("completion") or 0) * 1_000_000,
                }
            )
        return result
    if provider_name == "openai":
        key = os.getenv("OPENAI_API_KEY")
        if not key:
            raise ValueError("OpenAI discovery requires OPENAI_API_KEY")
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"{app.settings.openai_base_url.rstrip('/')}/models",
                headers={"Authorization": f"Bearer {key}"},
            )
            response.raise_for_status()
        return [
            {
                "id": str(item["id"]),
                "name": str(item["id"]),
                "context_length": 0,
                "description": (
                    f"Owned by {item.get('owned_by', 'unknown')} · chat/tool capabilities "
                    "are not reported by the Models API"
                ),
                "capabilities": (
                    ["reasoning"]
                    if langchain_profile_reasoning_metadata("openai", str(item["id"]))
                    else []
                ),
                "metadata": langchain_profile_reasoning_metadata("openai", str(item["id"])),
                "local": False,
            }
            for item in response.json().get("data", [])
        ]
    if provider_name == "anthropic":
        key = os.getenv("ANTHROPIC_API_KEY")
        if not key:
            raise ValueError("Anthropic discovery requires ANTHROPIC_API_KEY")
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                "https://api.anthropic.com/v1/models",
                params={"limit": 1_000},
                headers={
                    "x-api-key": key,
                    "anthropic-version": "2023-06-01",
                },
            )
            response.raise_for_status()
        return [
            {
                "id": str(item["id"]),
                "name": str(item.get("display_name") or item["id"]),
                "context_length": 0,
                "description": "Claude model · verify model-specific capabilities before routing",
                "capabilities": (
                    ["reasoning"]
                    if langchain_profile_reasoning_metadata("anthropic", str(item["id"]))
                    else []
                ),
                "metadata": langchain_profile_reasoning_metadata("anthropic", str(item["id"])),
                "local": False,
            }
            for item in response.json().get("data", [])
        ]
    if provider_name == "google_genai":
        key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
        if not key:
            raise ValueError("Google Gemini discovery requires GOOGLE_API_KEY or GEMINI_API_KEY")
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                "https://generativelanguage.googleapis.com/v1beta/models",
                params={"pageSize": 1_000},
                headers={"x-goog-api-key": key},
            )
            response.raise_for_status()
        return [
            {
                "id": str(item.get("baseModelId") or item["name"].removeprefix("models/")),
                "name": str(item.get("displayName") or item["name"]),
                "context_length": int(item.get("inputTokenLimit") or 0),
                "description": str(item.get("description") or "Gemini generateContent model"),
                # The listing identifies generateContent support but does not prove tools.
                "capabilities": (
                    ["reasoning"]
                    if langchain_profile_reasoning_metadata(
                        "google_genai",
                        str(item.get("baseModelId") or item["name"].removeprefix("models/")),
                    )
                    else []
                ),
                "metadata": langchain_profile_reasoning_metadata(
                    "google_genai",
                    str(item.get("baseModelId") or item["name"].removeprefix("models/")),
                ),
                "local": False,
            }
            for item in response.json().get("models", [])
            if "generateContent" in set(item.get("supportedGenerationMethods") or [])
        ]
    if provider_name == "bedrock_converse":
        try:
            import boto3  # type: ignore[import-untyped]
        except ImportError:
            raise ValueError(
                "Install boto3 and configure an AWS profile to discover Bedrock models"
            ) from None

        def list_bedrock_models() -> dict[str, Any]:
            client = boto3.client("bedrock")
            return cast(
                dict[str, Any],
                client.list_foundation_models(byOutputModality="TEXT"),
            )

        try:
            bedrock_response = await asyncio.to_thread(list_bedrock_models)
        except Exception as exc:  # noqa: BLE001 - turn SDK failures into safe API diagnostics
            raise ValueError(
                "Bedrock discovery failed through the AWS default credential/region chain "
                f"({type(exc).__name__})"
            ) from None
        return [
            {
                "id": item["modelId"],
                "name": item["modelName"],
                "context_length": 0,
                "description": (
                    f"{item['providerName']} · verify Converse and tool support before routing"
                ),
                # list_foundation_models does not prove model-specific Converse/tool support.
                "capabilities": (
                    ["reasoning"]
                    if langchain_profile_reasoning_metadata(
                        "bedrock_converse", str(item["modelId"])
                    )
                    else []
                ),
                "metadata": langchain_profile_reasoning_metadata(
                    "bedrock_converse", str(item["modelId"])
                ),
                "local": False,
            }
            for item in bedrock_response.get("modelSummaries", [])
        ]
    known = {item["id"] for item in list_model_providers(app)}
    if provider_name not in known:
        raise ValueError(f"Unknown model provider: {provider_name}")
    return [
        {
            "id": entry.model,
            "name": entry.model,
            "context_length": entry.context_tokens,
            "description": "Configured model",
            "capabilities": sorted(entry.capabilities),
            "metadata": entry.metadata,
            "local": entry.local,
        }
        for entry in app.models.list_catalog()
        if entry.provider == provider_name
    ]


@router.post("/models", status_code=201)
def register_model(body: dict[str, Any], app: AppState = Depends(state)) -> Any:
    provider = str(body.get("provider", "")).strip()
    model = str(body.get("model", "")).strip()
    if not provider or not model:
        raise ValueError("provider and model are required")
    if provider not in app.models.providers:
        raise ValueError(
            f"Provider adapter {provider!r} is unavailable; configure its dependency and credentials, then restart"
        )
    credential_env = {
        "ollama-cloud": "OLLAMA_API_KEY",
        "openrouter": "OPENROUTER_API_KEY",
        "openai": "OPENAI_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
        "google_genai": "GOOGLE_API_KEY or GEMINI_API_KEY",
    }.get(provider)
    credential_configured = (
        provider_credential_configured(provider)
        if provider in {"openai", "anthropic", "google_genai"}
        else bool(os.getenv(credential_env or ""))
    )
    if credential_env and not credential_configured:
        raise ValueError(
            f"{provider} requires {credential_env}; configure it on the server before adding an active route"
        )
    capabilities = (
        {str(value) for value in body["capabilities"]} if "capabilities" in body else {"tools"}
    )
    reasoning_metadata = registration_reasoning_metadata(
        provider, model, capabilities, body.get("metadata")
    )
    if reasoning_metadata:
        capabilities.add("reasoning")
    else:
        capabilities.discard("reasoning")
    # The loopback Ollama daemon also serves hosted aliases that it proxies to
    # ollama.com. Those prompts leave the host, so such a route is neither local
    # nor eligible for the most restricted privacy class.
    on_host_ollama = provider == "ollama" and not is_cloud_alias(model)
    entry = ModelCatalogEntry(
        provider=provider,
        model=model,
        profiles=set(body.get("profiles") or ["logical/general"]),
        capabilities=capabilities,
        context_tokens=max(1, int(body.get("context_tokens") or 32_000)),
        # Locality is a routing/privacy fact owned by the server, not a browser hint.
        local=on_host_ollama or provider == "fake",
        enabled=True,
        priority=int(body.get("priority") or 20),
        cost_input_per_million=float(body.get("cost_input_per_million") or 0),
        cost_output_per_million=float(body.get("cost_output_per_million") or 0),
        metadata={
            "operator_registered": True,
            "privacy_class": "restricted" if on_host_ollama else "workspace",
            **reasoning_metadata,
        },
    )
    # Registration deliberately does not probe: it must stay a cheap, synchronous
    # operator action. The window is discovered at startup and by the refresh endpoint,
    # and until then the route's declared ``context_tokens`` is labelled as declared
    # rather than measured wherever it is used.
    app.models.register_model(entry)
    _persist_operator_models(app)
    return entry


@router.patch("/models/{provider}/{model:path}")
def update_model(
    provider: str, model: str, body: dict[str, Any], app: AppState = Depends(state)
) -> Any:
    current = next(
        (
            entry
            for entry in app.models.list_catalog()
            if entry.provider == provider and entry.model == model
        ),
        None,
    )
    if current is None:
        raise ValueError(f"Unknown model route: {provider}:{model}")
    changes: dict[str, Any] = {}
    if "enabled" in body:
        changes["enabled"] = bool(body["enabled"])
    if "healthy" in body:
        changes["healthy"] = bool(body["healthy"])
    if "priority" in body:
        changes["priority"] = int(body["priority"])
    if "context_tokens" in body:
        changes["context_tokens"] = max(1, int(body["context_tokens"]))
    if "discovered_context_tokens" in body:
        # An operator may correct or clear a probed window without deleting the route.
        raw_window = body["discovered_context_tokens"]
        changes["discovered_context_tokens"] = (
            None if raw_window is None else max(1, int(raw_window))
        )
    if "context_slots" in body:
        changes["context_slots"] = max(1, int(body["context_slots"]))
    if "loaded_context_tokens" in body:
        # The cap learned from what the daemon actually loaded. An operator clears it
        # with ``null`` after freeing VRAM, rather than waiting for a turn small enough
        # to fit the capped window to lift it.
        raw_loaded = body["loaded_context_tokens"]
        changes["loaded_context_tokens"] = None if raw_loaded is None else max(1, int(raw_loaded))
    for rate in ("cost_input_per_million", "cost_output_per_million"):
        if rate in body:
            # A hosted route registered without rates records every call at zero, so
            # ``budget_usd`` never binds on it. Correcting the rates has to be possible
            # without deleting and re-adding the route.
            changes[rate] = max(0.0, float(body[rate] or 0))
    if "num_ctx" in body:
        # The last-resort override for a provider whose window cannot be probed. It is
        # stored on metadata rather than as a field because it bypasses the derivation
        # entirely, and that should look like an exception in the record.
        raw_ctx = body["num_ctx"]
        metadata = {**current.metadata}
        if raw_ctx is None:
            metadata.pop("num_ctx", None)
        else:
            metadata["num_ctx"] = max(1, int(raw_ctx))
        changes["metadata"] = metadata
    if "profiles" in body:
        profiles = {str(value).strip() for value in body["profiles"] if str(value).strip()}
        if not profiles:
            raise ValueError("A model route must support at least one profile")
        changes["profiles"] = profiles
    if "capabilities" in body:
        updated_capabilities = {
            str(value).strip() for value in body["capabilities"] if str(value).strip()
        }
        reasoning_metadata = registration_reasoning_metadata(
            provider, model, updated_capabilities, current.metadata
        )
        if reasoning_metadata:
            updated_capabilities.add("reasoning")
            # Merge onto any metadata this same request already staged, so a combined
            # capability + window edit does not drop half of itself.
            changes["metadata"] = {
                **changes.get("metadata", current.metadata),
                **reasoning_metadata,
            }
        else:
            updated_capabilities.discard("reasoning")
        changes["capabilities"] = updated_capabilities
    updated = current.model_copy(update=changes)
    app.models.register_model(updated)
    _persist_operator_models(app)
    return _model_route_view(updated)


@router.delete("/models/{provider}/{model:path}")
def remove_model(provider: str, model: str, app: AppState = Depends(state)) -> Any:
    current = next(
        (
            entry
            for entry in app.models.list_catalog()
            if entry.provider == provider and entry.model == model
        ),
        None,
    )
    if current is None:
        raise ValueError(f"Unknown model route: {provider}:{model}")
    if not current.metadata.get("operator_registered"):
        raise ValueError("Built-in model routes can be disabled but not removed")
    app.models.catalog = [
        entry
        for entry in app.models.catalog
        if not (entry.provider == provider and entry.model == model)
    ]
    _persist_operator_models(app)
    return {"provider": provider, "model": model, "removed": True}


@router.post("/models/{provider}/{model:path}/refresh")
async def refresh_model_capabilities(
    provider: str, model: str, app: AppState = Depends(state)
) -> Any:
    """Re-probe mutable provider model facts without removing an existing route."""

    current = next(
        (
            entry
            for entry in app.models.list_catalog()
            if entry.provider == provider and entry.model == model
        ),
        None,
    )
    if current is None:
        raise ValueError(f"Unknown model route: {provider}:{model}")
    adapter = app.models.providers.get(provider)
    if provider not in {"ollama", "ollama-cloud"} or not isinstance(adapter, OllamaProvider):
        raise ValueError("Capability refresh is currently supported for Ollama routes")
    details = await adapter.show_model(model)
    reasoning_metadata = ollama_reasoning_metadata(
        model, native_capabilities=details.get("capabilities") or []
    )
    capabilities = set(current.capabilities) - {"reasoning"}
    metadata = {
        key: value for key, value in current.metadata.items() if not key.startswith("reasoning_")
    }
    if reasoning_metadata:
        capabilities.add("reasoning")
        metadata.update(reasoning_metadata)
    updated = current.model_copy(update={"capabilities": capabilities, "metadata": metadata})
    # The context window is a mutable provider fact like any other capability: a
    # retagged model can change it, and the budget for every turn is derived from it.
    try:
        probe = await probe_ollama_context_window(adapter, model)
    except (httpx.HTTPError, ValueError):
        probe = None
    updated = apply_context_window(updated, probe)
    app.models.register_model(updated)
    _persist_operator_models(app)
    return _model_route_view(updated)


@router.get("/models/health")
async def model_health(app: AppState = Depends(state)) -> Any:
    return await app.models.health()


@router.get("/models/leases")
def model_leases(app: AppState = Depends(state)) -> Any:
    """Local inference admission control: budget, held leases, and refusal counters."""
    return app.models.lease_status()


@router.get("/tools")
def list_tools(app: AppState = Depends(state)) -> Any:
    return app.tool_registry.list()


@router.patch("/tools/{tool_name}")
def update_tool(tool_name: str, body: dict[str, Any], app: AppState = Depends(state)) -> Any:
    return app.tool_platform.set_tool_enabled(tool_name, bool(body.get("enabled", True)))


@router.get("/approvals")
def list_approvals(
    approval_state: ApprovalState | None = Query(default=None, alias="state"),
    run_id: str | None = None,
    app: AppState = Depends(state),
) -> Any:
    return app.store.list_approvals(approval_state, run_id)


@router.get("/approvals/{approval_id}")
def get_approval(approval_id: str, app: AppState = Depends(state)) -> Any:
    return app.store.get_approval(approval_id)


@router.post("/approvals/{approval_id}/decision")
async def decide_approval(
    approval_id: str, request: ApprovalDecision, app: AppState = Depends(state)
) -> Any:
    return await app.control.decide_approval(approval_id, request)


@router.get("/workspaces/{workspace_id}/files")
def list_files(
    workspace_id: str,
    path: str = ".",
    app: AppState = Depends(state),
    *,
    limit: Annotated[int, Query(ge=1, le=MAX_LISTING_LIMIT)] = DEFAULT_LISTING_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
    response: Response = NO_RESPONSE,
) -> Any:
    """List one bounded page of workspace entries.

    The body stays a plain array for existing clients; truncation and the continuation
    offset are advertised in ``X-Punty-File-Listing-*`` headers. New clients should
    prefer ``GET .../files/page``, which returns the same page as a typed envelope.
    """

    workspace = _trusted_workspace(app, workspace_id)
    page = app.workspace.list_page(Path(workspace.root_path), path, limit=limit, offset=offset)
    if response is not None:
        response.headers["X-Punty-File-Listing-Limit"] = str(page.limit)
        response.headers["X-Punty-File-Listing-Offset"] = str(page.offset)
        response.headers["X-Punty-File-Listing-Count"] = str(len(page.entries))
        response.headers["X-Punty-File-Listing-Truncated"] = "true" if page.truncated else "false"
        if page.next_offset is not None:
            response.headers["X-Punty-File-Listing-Next-Offset"] = str(page.next_offset)
    return page.entries


@router.get("/workspaces/{workspace_id}/files/page")
def list_files_page(
    workspace_id: str,
    path: str = ".",
    app: AppState = Depends(state),
    *,
    limit: Annotated[int, Query(ge=1, le=MAX_LISTING_LIMIT)] = DEFAULT_LISTING_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """Return one page of the workspace walk with explicit truncation metadata."""

    workspace = _trusted_workspace(app, workspace_id)
    page = app.workspace.list_page(Path(workspace.root_path), path, limit=limit, offset=offset)
    return asdict(page)


@router.get("/workspaces/{workspace_id}/file")
def read_file(workspace_id: str, path: str, app: AppState = Depends(state)) -> dict[str, str]:
    workspace = _trusted_workspace(app, workspace_id)
    try:
        content = app.workspace.read_text(Path(workspace.root_path), path)
    except FileNotFoundError as exc:
        raise NotFound("workspace file", path) from exc
    return {"path": path, "content": content}


@router.put("/workspaces/{workspace_id}/file")
async def write_file(
    workspace_id: str, body: dict[str, Any], app: AppState = Depends(state)
) -> Any:
    workspace = _trusted_workspace(app, workspace_id)
    if workspace.state is WorkspaceState.ARCHIVED:
        raise Conflict("Archived workspaces are read-only")
    path = str(body.get("path", "")).strip()
    if not path:
        raise ValueError("file path is required")
    try:
        result = app.workspace.write_text(
            Path(workspace.root_path), path, str(body.get("content", ""))
        )
    except WorkspaceFileTooLarge as exc:
        raise WorkspaceContentTooLarge(str(exc)) from exc
    await emit_file_changed(
        app.journal,
        workspace_id=workspace.id,
        path=str(result["path"]),
        operation="updated" if result["overwritten"] else "created",
        source="operator_file_api",
        size_bytes=int(result["size_bytes"]),
        sha256=str(result["sha256"]),
    )
    return result


@router.delete("/workspaces/{workspace_id}/file")
async def delete_file(workspace_id: str, path: str, app: AppState = Depends(state)) -> Any:
    workspace = _trusted_workspace(app, workspace_id)
    if workspace.state is WorkspaceState.ARCHIVED:
        raise Conflict("Archived workspaces are read-only")
    try:
        result = app.workspace.delete_file(Path(workspace.root_path), path)
    except FileNotFoundError as exc:
        raise NotFound("workspace file", path) from exc
    await emit_file_changed(
        app.journal,
        workspace_id=workspace.id,
        path=str(result["path"]),
        operation="deleted",
        source="operator_file_api",
    )
    return result


@router.get("/workspaces/{workspace_id}/artifacts")
def list_artifacts(
    workspace_id: str, run_id: str | None = None, app: AppState = Depends(state)
) -> Any:
    require_trusted_workspace(
        app.store,
        workspace_id,
        operation="artifact listing",
    )
    return [
        artifact.model_dump(mode="json", exclude={"storage_path"})
        for artifact in app.store.list_artifacts(workspace_id, run_id)
    ]


@router.post("/workspaces/{workspace_id}/artifacts", status_code=201)
async def create_artifact(
    workspace_id: str, body: dict[str, Any], app: AppState = Depends(state)
) -> Any:
    require_active_trusted_workspace(
        app.store,
        workspace_id,
        operation="artifact creation",
    )
    name = str(body.get("name", "")).strip()
    if not name:
        raise ValueError("artifact name is required")
    media_type = str(body.get("media_type", "text/plain"))
    content = str(body.get("content", ""))
    if len(content.encode("utf-8")) > 2_000_000:
        raise ValueError("artifact content exceeds the 2 MB creation limit")
    if media_type == WIDGET_MEDIA_TYPE:
        validate_widget_manifest(json.loads(content))
    artifact = app.artifacts.put_bytes(
        workspace_id=workspace_id,
        run_id=body.get("run_id"),
        name=name,
        media_type=media_type,
        content=content.encode("utf-8"),
        metadata={"source": "operator"},
    )
    await app.journal.append(
        EventAppend(
            event_kind="artifact.created",
            workspace_id=workspace_id,
            run_id=body.get("run_id"),
            aggregate=AggregateRef(type="artifact", id=artifact.id),
            actor=Actor(type="operator", id="user_local"),
            payload=artifact.model_dump(mode="json", exclude={"storage_path"}),
            correlation_id=new_id("corr"),
        )
    )
    return artifact.model_dump(mode="json", exclude={"storage_path"})


@router.get("/artifacts/{artifact_id}")
def get_artifact(artifact_id: str, app: AppState = Depends(state)) -> Any:
    """Return one artifact's metadata without listing its whole workspace."""

    artifact = app.store.get_artifact(artifact_id)
    require_trusted_workspace(
        app.store,
        artifact.workspace_id,
        operation="artifact metadata access",
    )
    return artifact.model_dump(mode="json", exclude={"storage_path"})


def _verified_artifact_response(
    app: AppState,
    artifact: Any,
    *,
    headers: dict[str, str],
    disposition: str | None = None,
) -> StreamingResponse:
    """Stream artifact bytes only after they are proven to match the recorded digest."""

    chunks = app.artifacts.stream(artifact)
    response_headers = {
        **headers,
        "Content-Length": str(artifact.size_bytes),
        "X-Punty-Artifact-Sha256": artifact.sha256,
    }
    if disposition is not None:
        response_headers["Content-Disposition"] = disposition
    return StreamingResponse(chunks, media_type=artifact.media_type, headers=response_headers)


@router.get("/artifacts/{artifact_id}/download")
def download_artifact(artifact_id: str, app: AppState = Depends(state)) -> StreamingResponse:
    artifact = app.store.get_artifact(artifact_id)
    require_trusted_workspace(
        app.store,
        artifact.workspace_id,
        operation="artifact download",
    )
    return _verified_artifact_response(
        app,
        artifact,
        headers={"X-Content-Type-Options": "nosniff"},
        disposition=(f"attachment; filename*=UTF-8''{quote(artifact.name, safe='')}"),
    )


@router.get("/artifacts/{artifact_id}/preview")
def preview_artifact(artifact_id: str, app: AppState = Depends(state)) -> Any:
    artifact = app.store.get_artifact(artifact_id)
    require_trusted_workspace(
        app.store,
        artifact.workspace_id,
        operation="artifact preview",
    )
    if artifact.media_type == "text/html":
        document = app.artifacts.read_bytes(artifact).decode("utf-8", errors="replace")
        return HTMLResponse(
            inject_artifact_bridge(document, secrets.token_urlsafe(24)),
            headers={
                "Content-Security-Policy": ARTIFACT_CSP,
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
            },
        )
    return _verified_artifact_response(
        app,
        artifact,
        headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _artifact_state(artifact_id: str, app: AppState) -> dict[str, Any]:
    artifact = app.store.get_artifact(artifact_id)
    require_trusted_workspace(
        app.store,
        artifact.workspace_id,
        operation="artifact state access",
    )
    values: dict[str, Any] = {}
    committed_values: dict[str, Any] = {}
    interactions: list[dict[str, Any]] = []
    committed_revision = 0
    if artifact.run_id:
        for event in app.journal.list(artifact.run_id, limit=1_000_000):
            if event.payload.get("artifact_id") != artifact_id:
                continue
            if event.event_kind == "artifact.interaction_recorded":
                patch = event.payload.get("patch", {})
                if isinstance(patch, dict):
                    values.update(patch)
                interactions.append(
                    {
                        "event_id": event.event_id,
                        "sequence": event.sequence,
                        "occurred_at": event.occurred_at,
                        "patch": patch,
                        "interaction": event.payload.get("interaction", {}),
                        "actor": event.actor.model_dump(mode="json"),
                    }
                )
            elif event.event_kind == "artifact.state_committed":
                state_value = event.payload.get("state", {})
                if isinstance(state_value, dict):
                    committed_values = dict(state_value)
                committed_revision = int(event.payload.get("revision", len(interactions)))
    return {
        "artifact_id": artifact_id,
        "revision": len(interactions),
        "values": values,
        "draft_values": values,
        "committed_values": committed_values,
        "committed_revision": committed_revision,
        "dirty": values != committed_values,
        "interactions": interactions[-100:],
        "updated_at": interactions[-1]["occurred_at"] if interactions else None,
    }


@router.get("/artifacts/{artifact_id}/state")
def get_artifact_state(artifact_id: str, app: AppState = Depends(state)) -> Any:
    return _artifact_state(artifact_id, app)


@router.post("/artifacts/{artifact_id}/state")
async def update_artifact_state(
    artifact_id: str, body: dict[str, Any], app: AppState = Depends(state)
) -> Any:
    artifact = await offload(app.store.get_artifact, artifact_id)
    require_active_trusted_workspace(
        app.store,
        artifact.workspace_id,
        operation="artifact state update",
    )
    if not artifact.run_id:
        raise ValueError("interactive artifact state requires an artifact attached to a run")
    patch = body.get("patch")
    if not isinstance(patch, dict) or not patch:
        raise ValueError("patch must be a non-empty JSON object")
    if len(json.dumps(patch, ensure_ascii=False)) > 65_536:
        raise ValueError("artifact state patch exceeds 64 KiB")
    if any(str(key) in {"__proto__", "constructor", "prototype"} for key in patch):
        raise ValueError("artifact state patch contains a forbidden key")
    # DO NOT put an await between this read and the journal append below. The
    # base_revision check is optimistic concurrency with nothing behind it: it holds
    # only because everything from here to the append is synchronous, so the whole
    # check-then-append is one uninterrupted slice of loop time. Offloading the
    # append -- which the hardening roadmap contemplates -- voids it silently:
    # measured, two gathered patches declaring base_revision=0 both passed and both
    # landed revision 1, with zero Conflicts raised, and _artifact_state folds
    # patches in journal order so one client's edit is lost while the API reports
    # success to both. The real fix is a compare-and-set on the revision inside the
    # append's own transaction, which lives in the journal/store layer.
    before = _artifact_state(artifact_id, app)
    base_revision = body.get("base_revision")
    if base_revision is not None and int(base_revision) != int(before["revision"]):
        raise Conflict(f"Artifact revision is {before['revision']}; expected {int(base_revision)}.")
    if artifact.media_type == WIDGET_MEDIA_TYPE:
        manifest = json.loads(app.artifacts.read_bytes(artifact).decode("utf-8"))
        schema = manifest.get("stateSchema") if isinstance(manifest, dict) else None
        if isinstance(schema, dict):
            candidate = {**before["values"], **patch}
            validate_widget_state(schema, candidate)
    interaction = body.get("interaction", {})
    if not isinstance(interaction, dict):
        interaction = {"type": str(interaction)}
    if len(json.dumps(interaction, ensure_ascii=False)) > 16_384:
        raise ValueError("artifact interaction exceeds 16 KiB")
    await app.journal.append(
        EventAppend(
            event_kind="artifact.interaction_recorded",
            workspace_id=artifact.workspace_id,
            run_id=artifact.run_id,
            aggregate=AggregateRef(type="artifact", id=artifact.id),
            actor=Actor(type="tool", id="artifact_bridge"),
            payload={
                "artifact_id": artifact.id,
                "patch": patch,
                "interaction": interaction,
                "revision": int(before["revision"]) + 1,
            },
            correlation_id=new_id("corr"),
        )
    )
    return _artifact_state(artifact_id, app)


@router.post("/artifacts/{artifact_id}/state/commit")
async def commit_artifact_state(
    artifact_id: str, body: dict[str, Any], app: AppState = Depends(state)
) -> Any:
    artifact = await offload(app.store.get_artifact, artifact_id)
    require_active_trusted_workspace(
        app.store,
        artifact.workspace_id,
        operation="artifact state commit",
    )
    if not artifact.run_id:
        raise ValueError("interactive artifact state requires an artifact attached to a run")
    current = _artifact_state(artifact_id, app)
    if not current["values"]:
        raise ValueError("artifact has no state to submit")
    if not current["dirty"]:
        return current
    event = await app.journal.append(
        EventAppend(
            event_kind="artifact.state_committed",
            workspace_id=artifact.workspace_id,
            run_id=artifact.run_id,
            aggregate=AggregateRef(type="artifact", id=artifact.id),
            actor=Actor(type="operator", id="user_local"),
            payload={
                "artifact_id": artifact.id,
                "state": current["values"],
                "revision": current["revision"],
            },
            correlation_id=new_id("corr"),
        )
    )
    if bool(body.get("send_to_agent", True)):
        await app.control.send_message(
            artifact.run_id,
            MessageCreate(
                content=(
                    f'I submitted the interactive artifact "{artifact.name}" ({artifact.id}):\n'
                    f"{json.dumps(current['values'], ensure_ascii=False)}"
                ),
                mode="discuss",
                addressed_agent_id=body.get("addressed_agent_id"),
            ),
        )
    result = _artifact_state(artifact_id, app)
    result["commit_event_id"] = event.event_id
    return result


@router.post("/workspaces/{workspace_id}/memory/search")
async def search_memory(
    workspace_id: str,
    body: dict[str, Any],
    app: AppState = Depends(state),
) -> Any:
    return await app.memory.search_governed(
        workspace_id,
        str(body.get("query", "")),
        body.get("namespace"),
        int(body.get("limit", 20)),
        authority=_operator_memory_authority(workspace_id),
    )


def _knowledge_base_view(
    app: AppState,
    knowledge_base: dict[str, Any],
    index_health: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A knowledge base plus the effective policy and index state it actually produces."""

    workspace_id = str(knowledge_base["workspace_id"])
    view = dict(knowledge_base)
    view["governs_workspace_memory"] = governs_workspace_memory(knowledge_base)
    view["effective_memory_policy"] = app.memory.policy(workspace_id).as_metadata()
    view["index"] = (
        index_health if index_health is not None else app.memory.index_health(workspace_id)
    )
    return view


async def _emit_knowledge_base_event(
    app: AppState,
    event_kind: str,
    knowledge_base: dict[str, Any],
    payload: dict[str, Any],
) -> None:
    await app.journal.append(
        EventAppend(
            event_kind=event_kind,
            workspace_id=str(knowledge_base["workspace_id"]),
            aggregate=AggregateRef(type="knowledge_base", id=str(knowledge_base["id"])),
            actor=Actor(type="operator", id="user_local"),
            payload=payload,
            correlation_id=new_id("corr"),
        )
    )


@router.get("/workspaces/{workspace_id}/knowledge-bases")
def list_knowledge_bases(workspace_id: str, app: AppState = Depends(state)) -> Any:
    index_health = app.memory.index_health(workspace_id)
    return [
        _knowledge_base_view(app, item, index_health)
        for item in app.store.list_knowledge_bases(workspace_id)
    ]


@router.get("/knowledge-bases/{knowledge_base_id}")
def get_knowledge_base(knowledge_base_id: str, app: AppState = Depends(state)) -> Any:
    return _knowledge_base_view(app, app.store.get_knowledge_base(knowledge_base_id))


@router.post("/workspaces/{workspace_id}/knowledge-bases", status_code=201)
async def create_knowledge_base(
    workspace_id: str,
    request: KnowledgeBaseCreate,
    app: AppState = Depends(state),
) -> Any:
    knowledge_base = app.store.create_knowledge_base(
        workspace_id,
        name=request.name.strip(),
        kind=request.kind.strip(),
        source=request.source.strip(),
        permissions=request.permissions,
        retrieval=request.retrieval,
        memory_write_mode=request.memory_write_mode,
    )
    await _emit_knowledge_base_event(
        app,
        "knowledge_base.created",
        knowledge_base,
        {
            "knowledge_base_id": knowledge_base["id"],
            "name": knowledge_base["name"],
            "kind": knowledge_base["kind"],
            "source": knowledge_base["source"],
            "attached": knowledge_base["attached"],
            "permissions": knowledge_base["permissions"],
            "retrieval": knowledge_base["retrieval"],
            "memory_write_mode": knowledge_base["memory_write_mode"],
            "governs_workspace_memory": governs_workspace_memory(knowledge_base),
        },
    )
    return _knowledge_base_view(app, knowledge_base)


@router.patch("/knowledge-bases/{knowledge_base_id}")
async def update_knowledge_base(
    knowledge_base_id: str,
    request: KnowledgeBaseUpdate,
    app: AppState = Depends(state),
) -> Any:
    previous = await offload(app.store.get_knowledge_base, knowledge_base_id)
    knowledge_base = app.store.update_knowledge_base(
        knowledge_base_id,
        attached=request.attached,
        retrieval=request.retrieval,
        memory_write_mode=request.memory_write_mode,
    )
    changed = {
        field: {"from": previous[field], "to": knowledge_base[field]}
        for field in ("attached", "retrieval", "memory_write_mode")
        if previous[field] != knowledge_base[field]
    }
    await _emit_knowledge_base_event(
        app,
        "knowledge_base.updated",
        knowledge_base,
        {
            "knowledge_base_id": knowledge_base["id"],
            "name": knowledge_base["name"],
            "changed": changed,
            "reindex_requested": request.reindex,
            "governs_workspace_memory": governs_workspace_memory(knowledge_base),
        },
    )
    view = _knowledge_base_view(app, knowledge_base)
    if request.reindex:
        view["reindex"] = await _reindex_knowledge_base(app, knowledge_base)
        view["index"] = app.memory.index_health(str(knowledge_base["workspace_id"]))
    return view


async def _reindex_knowledge_base(app: AppState, knowledge_base: dict[str, Any]) -> dict[str, Any]:
    """Rebuild the derived index this knowledge base reads from, and say what happened."""

    workspace_id = str(knowledge_base["workspace_id"])
    correlation_id = new_id("corr")
    aggregate = AggregateRef(type="knowledge_base", id=str(knowledge_base["id"]))
    await app.journal.append(
        EventAppend(
            event_kind="knowledge.ingestion_started",
            workspace_id=workspace_id,
            aggregate=aggregate,
            actor=Actor(type="operator", id="user_local"),
            payload={
                "knowledge_base_id": knowledge_base["id"],
                "source": knowledge_base["source"],
                "scope": "workspace-memory",
            },
            correlation_id=correlation_id,
        )
    )
    if not governs_workspace_memory(knowledge_base):
        result: dict[str, Any] = {
            "rebuilt": False,
            "reason": (
                "this knowledge base does not index workspace memory; no ingestion "
                "adapter is implemented for its source"
            ),
            "indexed_rows": 0,
        }
    else:
        result = app.memory.rebuild_index(workspace_id)
    await app.journal.append(
        EventAppend(
            event_kind=(
                "knowledge.ingestion_completed"
                if result.get("rebuilt")
                else "knowledge.ingestion_failed"
            ),
            workspace_id=workspace_id,
            aggregate=aggregate,
            actor=Actor(type="system", id="memory_index"),
            payload={
                "knowledge_base_id": knowledge_base["id"],
                **{key: value for key, value in result.items() if key != "scope"},
            },
            correlation_id=correlation_id,
        )
    )
    return result


@router.get("/workspaces/{workspace_id}/memory")
async def list_memory(
    workspace_id: str, query: str = "", namespace: str | None = None, app: AppState = Depends(state)
) -> Any:
    (await offload(app.store.get_workspace, workspace_id))
    return await app.memory.search_governed(
        workspace_id,
        query,
        namespace,
        200,
        authority=_operator_memory_authority(workspace_id),
    )


@router.post("/workspaces/{workspace_id}/memory", status_code=201)
async def create_memory(
    workspace_id: str,
    body: dict[str, Any],
    app: AppState = Depends(state),
) -> Any:
    (await offload(app.store.get_workspace, workspace_id))
    content = str(body.get("content", "")).strip()
    if not content:
        raise ValueError("memory content is required")
    # An absent state defers to the workspace's knowledge-base write mode; an explicit
    # one is an operator promotion decision applied on top of it.
    requested_state = (
        validate_memory_state(str(body["state"])) if body.get("state") is not None else None
    )
    authority = _operator_memory_authority(workspace_id)
    item = await app.memory.create_candidate_governed(
        workspace_id=workspace_id,
        namespace=str(body.get("namespace", "project")),
        kind=str(body.get("kind", "semantic")),
        content=content,
        source_refs=[str(item) for item in body.get("source_refs", [])],
        metadata=dict(body.get("metadata", {})),
        authority=authority,
    )
    if requested_state is not None and requested_state != item["state"]:
        item = await app.memory.update_governed(
            item["id"],
            content=item["content"],
            namespace=item["namespace"],
            kind=item["kind"],
            state=requested_state,
            authority=authority,
        )
    return item


@router.put("/memory/{memory_id}")
async def update_memory(
    memory_id: str,
    body: dict[str, Any],
    app: AppState = Depends(state),
) -> Any:
    current = await offload(app.store.get_memory_item, memory_id)
    content = str(body.get("content", current["content"])).strip()
    if not content:
        raise ValueError("memory content is required")
    return await app.memory.update_governed(
        memory_id,
        content=content,
        namespace=str(body.get("namespace", current["namespace"])),
        kind=str(body.get("kind", current["kind"])),
        # The governance state machine is not writable from the wire: an unknown state
        # is rejected here and again in the memory facade.
        state=validate_memory_state(str(body.get("state", current["state"]))),
        authority=_operator_memory_authority(str(current["workspace_id"])),
    )


@router.delete("/memory/{memory_id}")
async def delete_memory(memory_id: str, app: AppState = Depends(state)) -> Any:
    current = await offload(app.store.get_memory_item, memory_id)
    return await app.memory.delete_governed(
        memory_id,
        authority=_operator_memory_authority(str(current["workspace_id"])),
    )


@router.post("/demo/reset")
async def reset_demo(app: AppState = Depends(state)) -> Any:
    app.store.reset()
    return await app.control.seed_demo()
