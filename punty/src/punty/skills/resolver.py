from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

from punty.errors import Conflict, InvalidDefinition, NotFound
from punty.skills.authority import load_context_bound_entry
from punty.skills.models import (
    SkillCatalogEntry,
    SkillReference,
    SkillResolution,
    SkillResolutionCandidate,
    SkillResolveContext,
    SkillScope,
    SkillStatus,
)
from punty.skills.repository import SkillRepository

_PLAIN_COMMAND = re.compile(r"^/([a-z][a-z0-9-]{0,31})(?:\s+(.*))?$", re.DOTALL)
_NAMESPACED_COMMAND = re.compile(
    r"^/skill:(system|user|workspace|run)/([a-z][a-z0-9-]{0,31})(?:\s+(.*))?$",
    re.DOTALL,
)
_PRECEDENCE = {
    SkillScope.SYSTEM: 0,
    SkillScope.USER: 1,
    SkillScope.WORKSPACE: 2,
    SkillScope.RUN: 3,
}


@dataclass(frozen=True, slots=True)
class ParsedSkillCommand:
    command: str
    namespace: SkillScope | None
    arguments_text: str
    arguments: tuple[str, ...]


class SlashCommandParser:
    """Strict parser for plain and explicitly namespaced slash commands."""

    def parse(self, command_text: str) -> ParsedSkillCommand:
        namespaced = _NAMESPACED_COMMAND.fullmatch(command_text)
        if namespaced:
            namespace = SkillScope(namespaced.group(1))
            command = namespaced.group(2)
            arguments_text = namespaced.group(3) or ""
        else:
            plain = _PLAIN_COMMAND.fullmatch(command_text)
            if not plain:
                raise InvalidDefinition(
                    "skill command must use /command or /skill:<scope>/command syntax"
                )
            namespace = None
            command = plain.group(1)
            arguments_text = plain.group(2) or ""
        try:
            arguments = tuple(shlex.split(arguments_text, posix=True))
        except ValueError as exc:
            raise InvalidDefinition(f"invalid quoted slash-command arguments: {exc}") from exc
        return ParsedSkillCommand(command, namespace, arguments_text, arguments)


class SkillResolver:
    def __init__(
        self, repository: SkillRepository, parser: SlashCommandParser | None = None
    ) -> None:
        self.repository = repository
        self.parser = parser or SlashCommandParser()

    def resolve(self, command_text: str, context: SkillResolveContext) -> SkillResolution:
        parsed = self.parser.parse(command_text)
        matching: list[SkillResolutionCandidate] = []
        unavailable: list[str] = []
        for entry in self.repository.list_catalog(
            workspace_id=context.workspace_id,
            user_id=context.user_id,
            run_id=context.run_id,
        ):
            version = entry.version
            matched_alias = parsed.command in version.aliases
            if parsed.command != version.command and not matched_alias:
                continue
            if parsed.namespace is not None and entry.definition.scope is not parsed.namespace:
                continue
            reason = self._unavailable_reason(entry, context)
            if reason is not None:
                unavailable.append(reason)
                continue
            matching.append(
                SkillResolutionCandidate(
                    entry=entry,
                    matched_name=parsed.command,
                    matched_alias=matched_alias,
                )
            )
        matching.sort(
            key=lambda candidate: (
                _PRECEDENCE[candidate.entry.definition.scope],
                candidate.entry.definition.created_at,
            ),
            reverse=True,
        )
        selected: SkillResolutionCandidate | None = None
        if matching:
            highest = _PRECEDENCE[matching[0].entry.definition.scope]
            highest_candidates = [
                item for item in matching if _PRECEDENCE[item.entry.definition.scope] == highest
            ]
            if len(highest_candidates) == 1:
                selected = highest_candidates[0]
            else:
                unavailable.append(
                    "multiple enabled skills have equal resolution precedence; use a stable skill_id"
                )
        return SkillResolution(
            command=parsed.command,
            arguments_text=parsed.arguments_text,
            selected=selected,
            candidates=matching,
            collision=len(matching) > 1,
            unavailable_reasons=sorted(set(unavailable)),
        )

    def resolve_reference(
        self, reference: SkillReference, context: SkillResolveContext
    ) -> SkillCatalogEntry:
        if reference.skill_id is not None:
            return load_context_bound_entry(
                self.repository,
                reference.skill_id,
                context,
                operation="Skill resolution",
                semantic_version=reference.version,
                expected_scope=reference.scope,
                require_enabled=True,
            )
        assert reference.command is not None
        prefix = f"/skill:{reference.scope.value}" if reference.scope else ""
        command_text = f"{prefix}/{reference.command}" if prefix else f"/{reference.command}"
        resolution = self.resolve(command_text, context)
        if reference.scope is None and resolution.collision:
            scopes = ", ".join(item.entry.definition.scope.value for item in resolution.candidates)
            raise Conflict(
                "ambiguous slash command has enabled candidates in "
                f"{scopes}; use /skill:<scope>/{reference.command}"
            )
        if resolution.selected is None:
            if resolution.unavailable_reasons:
                raise Conflict("; ".join(resolution.unavailable_reasons))
            raise NotFound("skill command", reference.command)
        selected = resolution.selected.entry
        if reference.version is not None:
            selected = SkillCatalogEntry(
                definition=selected.definition,
                version=self.repository.get_version(selected.definition.id, reference.version),
            )
        return selected

    @staticmethod
    def _unavailable_reason(entry: SkillCatalogEntry, context: SkillResolveContext) -> str | None:
        definition = entry.definition
        if definition.status is not SkillStatus.ENABLED:
            return f"{definition.scope.value}:{definition.name} is {definition.status.value}"
        if definition.scope in {SkillScope.WORKSPACE, SkillScope.RUN}:
            if not context.workspace_trusted:
                return f"{definition.scope.value}:{definition.name} requires a trusted workspace"
            if definition.workspace_id != context.workspace_id:
                return f"{definition.scope.value}:{definition.name} belongs to another workspace"
        if definition.scope is SkillScope.USER and definition.owner != context.user_id:
            return f"user:{definition.name} belongs to another user"
        if definition.scope is SkillScope.RUN and (
            context.run_id is None or definition.owner != context.run_id
        ):
            return f"run:{definition.name} is outside the current run"
        return None


__all__ = ["ParsedSkillCommand", "SkillResolver", "SlashCommandParser"]
