"""Two ways a Skill invocation used to be abandoned mid-flight.

**Cancellation.** ``SkillInvocationService._execute`` caught ``TimeoutError``,
``InvalidDefinition`` and ``Exception``. ``asyncio.CancelledError`` is a
``BaseException``, so it passed through every arm: a server restart, an ASGI
lifespan shutdown, or a cancelled request task left the invocation persisted as
``running`` with ``skill.invocation_started`` as its last event. Nothing sweeps
skill invocations at startup, ``SkillInvocationService.cancel`` is not reachable
over HTTP, and ``run_termination`` does not mention skills -- so that row had no
path out and an operator could not see it. In a control plane whose product is
authoritative lifecycle, that is the same complaint the runtime-task leak was.

**A lost resolution race.** ``SkillPlatform.resolve_approval``'s two recovery arms
both call ``deny_unusable_approval``, which compare-and-sets on
``approval_required``. When the invocation has already moved -- which is precisely
the situation the arms exist to handle -- that call raises ``Conflict`` from inside
the handler whose only job is to absorb one, and it escapes as an unhandled 409 for
work another resolver had already carried to an outcome.

Both interleavings here are driven by an ``asyncio.Event`` inside the adapter, so
the ordering is exact rather than hoped for.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from punty.domain import ApprovalAuthoritySummary, ApprovalIntent, ApprovalResource
from punty.domain import approval_request_sha256 as _sha
from punty.errors import PolicyDenied
from punty.events.models import Actor
from punty.policy.models import GrantSet
from punty.skills.compiler import SkillCompiler
from punty.skills.evaluation import SkillEvaluationService
from punty.skills.eventing import SkillEventEmitter
from punty.skills.invocation import (
    DelegateSkillAdapter,
    InlineSkillAdapter,
    SkillInvocationService,
    WorkflowSkillAdapter,
)
from punty.skills.models import (
    SkillCatalogEntry,
    SkillEvaluationResult,
    SkillEvaluationStatus,
    SkillExecutionMode,
    SkillExecutionResult,
    SkillInvocationRecord,
    SkillInvocationState,
    SkillInvokeRequest,
    SkillReference,
)
from punty.skills.platform import SkillPlatform
from punty.skills.registry import SkillRegistry
from punty.skills.repository import SkillRepository
from punty.skills.resolver import SkillResolver

# The focused Skills fixture: a real LocalStore with the authoritative schema, a
# recording journal, and the package/catalogue helpers. `repository` is a fixture and
# is re-exported here deliberately so pytest resolves it in this module too.
from tests.test_skills import (  # noqa: F401
    RecordingJournal,
    grants,
    insert,
    package,
    repository,
)


def _service(
    repo: SkillRepository,
    journal: RecordingJournal,
    handler: Any,
    requester: Any = None,
) -> SkillInvocationService:
    return SkillInvocationService(
        repo,
        SkillResolver(repo),
        SkillEventEmitter(journal),
        lambda _workspace_id: True,
        {
            SkillExecutionMode.INLINE: InlineSkillAdapter(handler),
            SkillExecutionMode.DELEGATE: DelegateSkillAdapter(handler),
            SkillExecutionMode.WORKFLOW: WorkflowSkillAdapter(handler),
        },
        requester,
    )


@pytest.mark.asyncio
async def test_a_cancelled_skill_invocation_is_terminalized_not_left_running(
    repository: SkillRepository,  # noqa: F811
) -> None:
    entry = insert(repository, package(name="interruptible"))
    journal = RecordingJournal()
    entered = asyncio.Event()
    never = asyncio.Event()
    seen: dict[str, str] = {}

    async def handler(context: Any) -> SkillExecutionResult:
        seen["invocation_id"] = context.invocation_id
        entered.set()
        # The adapter is mid-side-effect when the process goes away.
        await never.wait()
        raise AssertionError("the adapter must not complete in this test")

    service = _service(repository, journal, handler)
    task = asyncio.create_task(
        service.invoke(
            SkillInvokeRequest(
                workspace_id="ws_example",
                skill_ref=SkillReference(skill_id=entry.definition.id),
                arguments={"path": "src"},
            ),
            actor=Actor(type="operator", id="user_local"),
            invoker_grants=grants("workspace.read"),
            workspace_grants=grants("workspace.read"),
        )
    )
    await entered.wait()
    assert repository.get_invocation(seen["invocation_id"]).state is SkillInvocationState.RUNNING

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    record = repository.get_invocation(seen["invocation_id"])
    assert record.state is SkillInvocationState.FAILED
    assert record.error is not None
    # Fail closed and say why: a `running` row cannot prove whether the adapter
    # already performed its side effect, so recovery records a failure and never
    # replays it.
    assert "indeterminate" in record.error
    failed = [item for item in journal.appended if item.event_kind == "skill.invocation_failed"]
    assert len(failed) == 1
    assert failed[0].payload["side_effect_replayed"] is False
    # The event was published, not merely written: an operator watching the stream
    # learns about this without polling the table.
    assert failed[0] in journal.hub.events


class _Requester:
    """Creates the real approval row and the exact intent the platform revalidates.

    ``action`` is the one lever the tests move: anything other than ``skill.invoke``
    makes ``_require_skill_approval_intent`` refuse the binding, which is how the
    recovery arms are reached without reaching inside the platform.
    """

    def __init__(self, repo: SkillRepository, action: str = "skill.invoke") -> None:
        self.repo = repo
        self.action = action

    async def request(
        self,
        invocation: SkillInvocationRecord,
        entry: SkillCatalogEntry,
        effective_grants: GrantSet,
        approval_class: str,
    ) -> str:
        intent = ApprovalIntent(
            producer="skill_platform",
            kind="skill_invocation",
            continuation_kind="skill",
            continuation_id=invocation.id,
            actor_type="operator",
            actor_id="user_local",
            workspace_id=invocation.workspace_id,
            run_id=invocation.run_id,
            agent_instance_id=invocation.agent_instance_id,
            action=self.action,
            resource=ApprovalResource(
                type="skill_version",
                id=entry.version.id,
                name=f"/{entry.version.command}",
                version=entry.version.semantic_version,
                operation="skill.invoke",
                side_effect="read_only",
                authority_class=approval_class,
                invocation_id=invocation.id,
                arguments_sha256=_sha(invocation.arguments),
                authority=ApprovalAuthoritySummary(
                    tools=tuple(sorted(effective_grants.tools)),
                    max_side_effect="read_only",
                    allow_network=effective_grants.allow_network,
                    readable_scopes=tuple(sorted(effective_grants.readable_paths)),
                    writable_scopes=tuple(sorted(effective_grants.writable_paths)),
                    connection_refs=tuple(sorted(effective_grants.connection_ids)),
                    network_scope="deny",
                ),
            ),
            request_sha256=_sha({"skill_invocation_id": invocation.id}),
        )
        return self.repo.store.create_approval(
            invocation.workspace_id,
            invocation.run_id,
            "skill_invocation",
            "Approve Skill invocation",
            "Attenuated capability review",
            intent.model_dump(mode="json"),
            continuation_kind="skill",
            continuation_id=invocation.id,
        ).id


def _platform(
    repo: SkillRepository, journal: RecordingJournal, service: SkillInvocationService
) -> SkillPlatform:
    async def evaluator(_entry, _suite_ref, _authority):  # type: ignore[no-untyped-def]
        return SkillEvaluationResult(status=SkillEvaluationStatus.FAILED)

    return SkillPlatform(
        SkillRegistry(
            repo,
            SkillCompiler(),
            SkillResolver(repo),
            SkillEventEmitter(journal),
            lambda _workspace_id: True,
        ),
        service,
        SkillEvaluationService(
            repo,
            SkillEventEmitter(journal),
            lambda _workspace_id: True,
            evaluator,
        ),
        lambda _agent_id: grants("workspace.read"),
        lambda _workspace_id: grants("workspace.read"),
    )


@pytest.mark.asyncio
async def test_the_losing_resolver_reports_the_recorded_outcome_instead_of_a_409(
    repository: SkillRepository,  # noqa: F811
) -> None:
    """A second resolution of a decided approval must not blow up the first.

    The interleaving, exactly: resolver A takes the invocation to ``running`` and
    suspends inside the adapter. Resolver B, reading that ``running`` row, cannot
    tell a live owner from a crashed one and quarantines it as ``failed`` -- its
    compare-and-set targets precisely the state A legitimately wrote, so it
    succeeds. A then finds its own completion refused, and lands in the recovery arm.

    What this test binds is only the last step: the arm returns what actually
    happened instead of raising ``Conflict`` out of the handler. It deliberately does
    *not* claim the quarantine itself is right -- B's recorded reason still blames a
    process restart that did not occur, and fixing that needs the dispatch lease
    owner threaded in from ``ControlService``, which is not this module's to change.
    """

    entry = insert(repository, package(name="contended", approval_class="operator.external"))
    journal = RecordingJournal()
    entered = asyncio.Event()
    release = asyncio.Event()
    executions: list[str] = []

    async def handler(context: Any) -> SkillExecutionResult:
        executions.append(context.invocation_id)
        entered.set()
        await release.wait()
        return SkillExecutionResult(value={"ok": True})

    service = _service(repository, journal, handler, _Requester(repository))
    pending = await service.invoke(
        SkillInvokeRequest(
            workspace_id="ws_example",
            skill_ref=SkillReference(skill_id=entry.definition.id),
            arguments={"path": "src"},
        ),
        actor=Actor(type="operator", id="user_local"),
        invoker_grants=grants("workspace.read"),
        workspace_grants=grants("workspace.read"),
    )
    assert pending.state is SkillInvocationState.APPROVAL_REQUIRED
    approval_id = pending.approval_id or ""
    repository.store.decide_approval(approval_id, approved=True, comment="ok", scope="once")

    platform = _platform(repository, journal, service)

    first = asyncio.create_task(platform.resolve_approval(approval_id))
    await entered.wait()
    assert repository.get_invocation(pending.id).state is SkillInvocationState.RUNNING

    second = await platform.resolve_approval(approval_id)
    assert second.state is SkillInvocationState.FAILED

    release.set()
    # Before the fix this raised `Conflict: Skill invocation is not awaiting
    # approval` -- from the handler whose entire job is to absorb a Conflict.
    losing = await first

    assert losing.id == pending.id
    assert losing.state is SkillInvocationState.FAILED
    assert losing.state is repository.get_invocation(pending.id).state
    # The adapter ran once. The race costs the operator their approved work; it must
    # not additionally cost them a duplicate side effect or a stack trace.
    assert executions == [pending.id]


@pytest.mark.asyncio
async def test_an_approval_binding_failure_still_denies_the_invocation(
    repository: SkillRepository,  # noqa: F811
) -> None:
    """The uncontended recovery arm keeps its original behaviour.

    Absorbing a ``Conflict`` from ``deny_unusable_approval`` must not turn into
    absorbing the denial itself: when nothing else has moved the invocation, the arm
    still records ``denied`` with its reason code.
    """

    entry = insert(repository, package(name="mismatched", approval_class="operator.external"))
    journal = RecordingJournal()

    async def handler(_context: Any) -> SkillExecutionResult:
        raise AssertionError("the adapter must never run for an unusable approval")

    # A consent record that does not bind this invocation: the platform revalidates
    # the structural intent before it will load immutable Skill content.
    service = _service(
        repository, journal, handler, _Requester(repository, action="skill.something_else")
    )
    pending = await service.invoke(
        SkillInvokeRequest(
            workspace_id="ws_example",
            skill_ref=SkillReference(skill_id=entry.definition.id),
            arguments={"path": "src"},
        ),
        actor=Actor(type="operator", id="user_local"),
        invoker_grants=grants("workspace.read"),
        workspace_grants=grants("workspace.read"),
    )
    approval_id = pending.approval_id or ""
    repository.store.decide_approval(approval_id, approved=True, comment="ok", scope="once")

    platform = _platform(repository, journal, service)
    denied = await platform.resolve_approval(approval_id)

    assert denied.state is SkillInvocationState.DENIED
    reasons = [
        item.payload.get("reason_code")
        for item in journal.appended
        if item.event_kind == "skill.invocation_denied"
    ]
    assert reasons == ["skill_approval_binding_invalid"]


@pytest.mark.asyncio
async def test_the_recovery_arm_absorbs_a_lost_race_and_nothing_else(
    repository: SkillRepository,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The absorption stays narrow.

    ``_deny_or_report_current`` exists to swallow one signal: "somebody else already
    decided this invocation". Widened to ``except Exception`` it would also swallow a
    policy refusal or a programming error from ``deny_unusable_approval`` and report
    a stale record as though it were an outcome, which is how a silent-failure bug
    gets built out of a bug fix.
    """

    entry = insert(repository, package(name="narrow", approval_class="operator.external"))
    journal = RecordingJournal()

    async def handler(_context: Any) -> SkillExecutionResult:
        raise AssertionError("the adapter must never run for an unusable approval")

    service = _service(
        repository, journal, handler, _Requester(repository, action="skill.something_else")
    )
    pending = await service.invoke(
        SkillInvokeRequest(
            workspace_id="ws_example",
            skill_ref=SkillReference(skill_id=entry.definition.id),
            arguments={"path": "src"},
        ),
        actor=Actor(type="operator", id="user_local"),
        invoker_grants=grants("workspace.read"),
        workspace_grants=grants("workspace.read"),
    )
    approval_id = pending.approval_id or ""
    repository.store.decide_approval(approval_id, approved=True, comment="ok", scope="once")

    async def refuse(*_args: Any, **_kwargs: Any) -> SkillInvocationRecord:
        raise PolicyDenied("the operator lost authority over this invocation")

    monkeypatch.setattr(service, "deny_unusable_approval", refuse)
    platform = _platform(repository, journal, service)

    with pytest.raises(PolicyDenied, match="lost authority"):
        await platform.resolve_approval(approval_id)
