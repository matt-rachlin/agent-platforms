from __future__ import annotations

import builtins
from collections.abc import Callable
from typing import Any

from punty.errors import Conflict, PolicyDenied
from punty.events.models import Actor, EventEnvelope
from punty.ids import new_id
from punty.skills.authority import load_context_bound_entry
from punty.skills.compiler import SkillCompiler
from punty.skills.eventing import SkillEventEmitter
from punty.skills.models import (
    SkillCatalogEntry,
    SkillCatalogSummary,
    SkillCreateRequest,
    SkillDefinitionRecord,
    SkillDeleteResult,
    SkillPackagePayload,
    SkillResolution,
    SkillResolveContext,
    SkillScope,
    SkillStatus,
)
from punty.skills.repository import SkillRepository
from punty.skills.resolver import SkillResolver
from punty.workspace.authority import require_active_trusted_workspace

TrustProvider = Callable[[str], bool]


class SkillRegistry:
    """Transactional management and resolution boundary for durable Skills."""

    def __init__(
        self,
        repository: SkillRepository,
        compiler: SkillCompiler,
        resolver: SkillResolver,
        events: SkillEventEmitter,
        trust_provider: TrustProvider,
    ) -> None:
        self.repository = repository
        self.compiler = compiler
        self.resolver = resolver
        self.events = events
        self.trust_provider = trust_provider

    def list(
        self,
        *,
        workspace_id: str | None = None,
        user_id: str | None = None,
        run_id: str | None = None,
        statuses: set[SkillStatus] | None = None,
    ) -> list[SkillCatalogEntry]:
        return self.repository.list_catalog(
            workspace_id=workspace_id,
            user_id=user_id,
            run_id=run_id,
            statuses=statuses,
        )

    def list_summaries(
        self,
        *,
        workspace_id: str | None = None,
        user_id: str | None = None,
        run_id: str | None = None,
        statuses: set[SkillStatus] | None = None,
    ) -> builtins.list[SkillCatalogSummary]:
        return self.repository.list_catalog_summaries(
            workspace_id=workspace_id,
            user_id=user_id,
            run_id=run_id,
            statuses=statuses,
        )

    def get(self, skill_id: str) -> SkillCatalogEntry:
        return self.repository.get_catalog_entry(skill_id)

    def get_for_context(
        self,
        skill_id: str,
        *,
        workspace_id: str | None,
        run_id: str | None,
        actor: Actor,
    ) -> SkillCatalogEntry:
        if workspace_id is None:
            raise Conflict("loading Skill content requires workspace_id")
        return load_context_bound_entry(
            self.repository,
            skill_id,
            SkillResolveContext(
                workspace_id=workspace_id,
                run_id=run_id,
                user_id=actor.id,
                workspace_trusted=self.trust_provider(workspace_id),
            ),
            operation="Skill content access",
        )

    async def create(self, request: SkillCreateRequest, actor: Actor) -> SkillCatalogEntry:
        require_active_trusted_workspace(
            self.repository.store,
            request.workspace_id,
            operation="Skill creation",
        )
        scope = self._payload_scope(request.package)
        trusted = self.trust_provider(request.workspace_id)
        compiled = self.compiler.compile_payload(
            request.package,
            source_scope=scope,
            workspace_trusted=trusted,
        )
        self._validate_owner(
            compiled.manifest.scope, compiled.manifest.owner, request.run_id, actor
        )
        storage_workspace_id = (
            request.workspace_id if scope in {SkillScope.WORKSPACE, SkillScope.RUN} else None
        )
        correlation_id = request.correlation_id or new_id("corr")

        def _unit() -> tuple[SkillCatalogEntry, list[EventEnvelope]]:
            with self.repository.store.unit_of_work():
                emitted: list[EventEnvelope] = []
                entry = self.repository.create(compiled, workspace_id=storage_workspace_id)
                payload = self._entry_payload(entry, trusted)
                emitted.append(
                    self.events.append(
                        "skill.definition_created",
                        workspace_id=request.workspace_id,
                        aggregate_type="skill_definition",
                        aggregate_id=entry.definition.id,
                        actor=actor,
                        run_id=request.run_id,
                        correlation_id=correlation_id,
                        causation_id=request.causation_id,
                        payload=payload,
                    )
                )
                emitted.append(
                    self.events.append(
                        "skill.version_created",
                        workspace_id=request.workspace_id,
                        aggregate_type="skill_definition",
                        aggregate_id=entry.definition.id,
                        actor=actor,
                        run_id=request.run_id,
                        correlation_id=correlation_id,
                        payload=payload,
                        causation_id=emitted[0].event_id,
                    )
                )
                return entry, emitted

        return await self.events.commit_and_publish(self.repository.store, _unit)

    async def add_version(
        self,
        skill_id: str,
        *,
        workspace_id: str,
        run_id: str | None,
        package: SkillPackagePayload,
        actor: Actor,
        expected_version: int | None = None,
        correlation_id: str | None = None,
        causation_id: str | None = None,
    ) -> SkillCatalogEntry:
        require_active_trusted_workspace(
            self.repository.store,
            workspace_id,
            operation="Skill version creation",
        )
        current = self.repository.get_definition(skill_id)
        self._validate_context(current, workspace_id, request_run_id=run_id, actor=actor)
        trusted = self.trust_provider(workspace_id)
        compiled = self.compiler.compile_payload(
            package,
            source_scope=current.scope,
            workspace_trusted=trusted,
        )
        storage_workspace_id = (
            workspace_id if current.scope in {SkillScope.WORKSPACE, SkillScope.RUN} else None
        )
        command_correlation_id = correlation_id or new_id("corr")

        def _unit() -> tuple[SkillCatalogEntry, EventEnvelope]:
            with self.repository.store.unit_of_work():
                entry = self.repository.add_version(
                    skill_id,
                    compiled,
                    workspace_id=storage_workspace_id,
                    expected_version=expected_version,
                )
                event = self.events.append(
                    "skill.version_created",
                    workspace_id=workspace_id,
                    aggregate_type="skill_definition",
                    aggregate_id=skill_id,
                    actor=actor,
                    run_id=run_id,
                    correlation_id=command_correlation_id,
                    causation_id=causation_id,
                    payload=self._entry_payload(entry, trusted),
                )
                return entry, event

        return await self.events.commit_and_publish(self.repository.store, _unit)

    async def set_status(
        self,
        skill_id: str,
        status: SkillStatus,
        *,
        workspace_id: str,
        run_id: str | None,
        actor: Actor,
        expected_version: int | None = None,
        correlation_id: str | None = None,
        causation_id: str | None = None,
    ) -> SkillDefinitionRecord:
        require_active_trusted_workspace(
            self.repository.store,
            workspace_id,
            operation="Skill status mutation",
        )
        current = self.repository.get_definition(skill_id)
        self._validate_context(current, workspace_id, request_run_id=run_id, actor=actor)
        trusted = self.trust_provider(workspace_id)
        if current.scope in {SkillScope.WORKSPACE, SkillScope.RUN}:
            self.compiler.require_trust(current.scope, trusted)
        event_kind = {
            SkillStatus.ENABLED: "skill.enabled",
            SkillStatus.DISABLED: "skill.disabled",
            SkillStatus.DEPRECATED: "skill.deprecated",
        }.get(status)
        if event_kind is None:
            raise ValueError("status transition must enable, disable, or deprecate a skill")
        command_correlation_id = correlation_id or new_id("corr")

        def _unit() -> tuple[SkillDefinitionRecord, EventEnvelope]:
            with self.repository.store.unit_of_work():
                definition = self.repository.set_status(
                    skill_id, status, expected_version=expected_version
                )
                event = self.events.append(
                    event_kind,
                    workspace_id=workspace_id,
                    aggregate_type="skill_definition",
                    aggregate_id=skill_id,
                    actor=actor,
                    run_id=run_id,
                    correlation_id=command_correlation_id,
                    causation_id=causation_id,
                    payload={
                        "skill_id": skill_id,
                        "status": definition.status.value,
                        "definition_version": definition.version,
                        "workspace_trusted": trusted,
                    },
                )
                return definition, event

        return await self.events.commit_and_publish(self.repository.store, _unit)

    async def delete(
        self,
        skill_id: str,
        *,
        workspace_id: str,
        run_id: str | None,
        actor: Actor,
        expected_version: int | None = None,
        correlation_id: str | None = None,
        causation_id: str | None = None,
    ) -> SkillDeleteResult:
        require_active_trusted_workspace(
            self.repository.store,
            workspace_id,
            operation="Skill deletion",
        )
        current = self.repository.get_definition(skill_id)
        self._validate_context(current, workspace_id, request_run_id=run_id, actor=actor)
        trusted = self.trust_provider(workspace_id)
        if current.scope in {SkillScope.WORKSPACE, SkillScope.RUN}:
            self.compiler.require_trust(current.scope, trusted)
        command_correlation_id = correlation_id or new_id("corr")

        def _unit() -> tuple[tuple[Any, bool], EventEnvelope]:
            with self.repository.store.unit_of_work():
                definition, deleted = self.repository.delete_or_deprecate(
                    skill_id, expected_version=expected_version
                )
                event = self.events.append(
                    "skill.deleted" if deleted else "skill.deprecated",
                    workspace_id=workspace_id,
                    aggregate_type="skill_definition",
                    aggregate_id=skill_id,
                    actor=actor,
                    run_id=run_id,
                    correlation_id=command_correlation_id,
                    causation_id=causation_id,
                    payload={
                        "skill_id": skill_id,
                        "deleted": deleted,
                        "definition_version": definition.version if definition else current.version,
                        "workspace_trusted": trusted,
                    },
                )
                return (definition, deleted), event

        definition, deleted = await self.events.commit_and_publish(self.repository.store, _unit)
        return SkillDeleteResult(
            skill_id=skill_id,
            deleted=deleted,
            definition=definition,
        )

    async def resolve(
        self,
        command_text: str,
        context: SkillResolveContext,
        actor: Actor,
        *,
        correlation_id: str | None = None,
        causation_id: str | None = None,
    ) -> SkillResolution:
        require_active_trusted_workspace(
            self.repository.store,
            context.workspace_id,
            operation="Skill resolution",
        )
        # Arguments may contain paths or other sensitive operator input. Resolution
        # events need only the slash-command identity; raw argument text is never
        # part of the canonical audit contract.
        command_token = command_text.lstrip().split(maxsplit=1)[0]

        def _unit() -> tuple[Any, list[EventEnvelope]]:
            with self.repository.store.unit_of_work():
                requested = self.events.append(
                    "skill.resolution_requested",
                    workspace_id=context.workspace_id,
                    aggregate_type="skill_resolution",
                    aggregate_id=correlation_id or context.workspace_id,
                    actor=actor,
                    run_id=context.run_id,
                    correlation_id=correlation_id,
                    causation_id=causation_id,
                    payload={
                        "command": command_token,
                        "workspace_trusted": context.workspace_trusted,
                    },
                )
                resolution = self.resolver.resolve(command_text, context)
                event = self.events.append(
                    "skill.resolved"
                    if resolution.selected is not None
                    else "skill.resolution_failed",
                    workspace_id=context.workspace_id,
                    aggregate_type="skill_definition"
                    if resolution.selected
                    else "skill_resolution",
                    aggregate_id=(
                        resolution.selected.entry.definition.id
                        if resolution.selected
                        else correlation_id or context.workspace_id
                    ),
                    actor=actor,
                    run_id=context.run_id,
                    correlation_id=correlation_id,
                    causation_id=requested.event_id,
                    payload={
                        "command": resolution.command,
                        "skill_id": (
                            resolution.selected.entry.definition.id if resolution.selected else None
                        ),
                        "skill_version_id": (
                            resolution.selected.entry.version.id if resolution.selected else None
                        ),
                        "collision": resolution.collision,
                        "candidate_skill_ids": [
                            item.entry.definition.id for item in resolution.candidates
                        ],
                        "unavailable_reasons": resolution.unavailable_reasons,
                        "workspace_trusted": context.workspace_trusted,
                    },
                )
                return resolution, [requested, event]

        return await self.events.commit_and_publish(self.repository.store, _unit)

    @staticmethod
    def _payload_scope(package: SkillPackagePayload) -> SkillScope:
        raw = package.manifest.get("scope")
        if not isinstance(raw, str):
            raise ValueError("skill manifest scope is required")
        return SkillScope(raw)

    @staticmethod
    def _entry_payload(entry: SkillCatalogEntry, trusted: bool) -> dict[str, object]:
        return {
            "skill_id": entry.definition.id,
            "skill_version_id": entry.version.id,
            "semantic_version": entry.version.semantic_version,
            "definition_version": entry.definition.version,
            "scope": entry.definition.scope.value,
            "status": entry.definition.status.value,
            "content_hash": entry.version.content_hash,
            "provenance": entry.version.provenance,
            "workspace_trusted": trusted,
        }

    @staticmethod
    def _validate_owner(scope: SkillScope, owner: str, run_id: str | None, actor: Actor) -> None:
        if scope is SkillScope.USER and owner != actor.id:
            raise PolicyDenied("a user-scoped skill owner must match the authenticated actor")
        if scope is SkillScope.RUN and (run_id is None or owner != run_id):
            raise Conflict("a run-local skill owner must equal the command run_id")

    @classmethod
    def _validate_context(
        cls,
        definition: SkillDefinitionRecord,
        workspace_id: str,
        request_run_id: str | None,
        actor: Actor,
    ) -> None:
        if definition.workspace_id is not None and definition.workspace_id != workspace_id:
            raise PolicyDenied("skill belongs to another workspace")
        cls._validate_owner(definition.scope, definition.owner, request_run_id, actor)


__all__ = ["SkillRegistry", "TrustProvider"]
