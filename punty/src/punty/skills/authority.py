"""Metadata-first authority checks for immutable Skill content."""

from __future__ import annotations

from punty.errors import Conflict, PolicyDenied
from punty.skills.models import (
    SkillCatalogEntry,
    SkillDefinitionRecord,
    SkillResolveContext,
    SkillScope,
    SkillStatus,
)
from punty.skills.repository import SkillRepository
from punty.workspace.authority import require_active_trusted_workspace


def get_context_bound_definition(
    repository: SkillRepository,
    skill_id: str,
    context: SkillResolveContext,
    *,
    operation: str,
    expected_scope: SkillScope | None = None,
    require_enabled: bool = False,
) -> SkillDefinitionRecord:
    """Authorize a Skill definition before its immutable content is parsed.

    ``skill_definitions`` contains only catalog metadata.  Reading and validating
    that row first prevents an exact stable ID from using a trusted decoy workspace
    to make the platform deserialize another workspace's manifest, instructions, or
    JSON schemas.
    """

    definition = repository.get_definition(skill_id)
    require_active_trusted_workspace(
        repository.store,
        context.workspace_id,
        operation=operation,
    )
    if not context.workspace_trusted:
        raise PolicyDenied(f"{operation} requires current workspace trust")

    if expected_scope is not None and definition.scope is not expected_scope:
        raise Conflict("skill scope does not match the exact skill reference")

    project_local = definition.scope in {SkillScope.WORKSPACE, SkillScope.RUN}
    if project_local:
        if definition.workspace_id is None:
            raise Conflict("project-local Skill has no workspace authority binding")
        require_active_trusted_workspace(
            repository.store,
            definition.workspace_id,
            operation=operation,
        )
        if definition.workspace_id != context.workspace_id:
            raise PolicyDenied("skill belongs to another workspace")
    elif definition.workspace_id is not None:
        raise Conflict("global or user Skill has an invalid workspace authority binding")

    if definition.scope is SkillScope.USER and definition.owner != context.user_id:
        raise PolicyDenied("user-scoped skill belongs to another actor")
    if definition.scope is SkillScope.RUN:
        if context.run_id is None or definition.owner != context.run_id:
            raise PolicyDenied("run-local skill belongs to another run")
        run = repository.store.get_run(context.run_id)
        if run.workspace_id != context.workspace_id:
            raise PolicyDenied("Skill run belongs to another workspace")

    if require_enabled and definition.status is not SkillStatus.ENABLED:
        raise Conflict(f"{definition.scope.value}:{definition.name} is {definition.status.value}")
    return definition


def load_context_bound_entry(
    repository: SkillRepository,
    skill_id: str,
    context: SkillResolveContext,
    *,
    operation: str,
    semantic_version: str | None = None,
    expected_scope: SkillScope | None = None,
    require_enabled: bool = False,
) -> SkillCatalogEntry:
    """Load an immutable version only after its metadata authority is accepted."""

    definition = get_context_bound_definition(
        repository,
        skill_id,
        context,
        operation=operation,
        expected_scope=expected_scope,
        require_enabled=require_enabled,
    )
    version = (
        repository.get_version(skill_id, semantic_version)
        if semantic_version is not None
        else repository.latest_version(skill_id)
    )
    return SkillCatalogEntry(definition=definition, version=version)


__all__ = ["get_context_bound_definition", "load_context_bound_entry"]
