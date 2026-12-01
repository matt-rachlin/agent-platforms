"""Loom skills — model-triggered, progressively-disclosed capabilities (§7).

A skill is a **directory** containing ``SKILL.md``: YAML frontmatter
(``name`` + ``description`` ≤1024 chars — "what + when") over a markdown body,
optionally with sibling resource/script files. The three disclosure levels:

- **L1 (metadata)** — ``name`` + ``description`` for every discovered skill,
  injected into the system prompt at run start. Cheap, always present.
- **L2 (the body)** — the full ``SKILL.md``. The model reads it *on demand* via
  the ordinary ``read_file`` tool once it decides the skill is relevant.
- **L3 (resources/scripts)** — sibling files, read/run on demand through the same
  read/shell tools. Script *output* enters context, never the source.

**Triggering is a model decision, not a dispatcher.** There is no skill router:
the worker injects L1 text and the model pulls L2/L3 itself. This module only
*discovers* skills and *renders* the L1 block; :func:`inject_skill_metadata`
folds that block into a system prompt.

Pluggability (Slice 5): a :class:`SkillRegistry` makes skills registrable and
swappable — each skill carries a ``version`` (frontmatter ``version:``, default
``"1"``), a name may hold several versions, and :meth:`SkillRegistry.set_default`
swaps which version :meth:`SkillRegistry.active` serves without touching the
runtime (the worker keeps taking a plain ``list[Skill]``). A process-wide
default instance ships as :data:`registry`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

#: `description` is capped at 1024 chars (context-package §7); longer text is
#: truncated for the L1 block rather than dropping the whole skill.
MAX_DESCRIPTION = 1024

#: Default sibling directory scanned for skills within a loom project.
DEFAULT_SKILLS_DIRNAME = "skills"

#: Version assumed when a ``SKILL.md`` header carries no ``version:`` field.
DEFAULT_SKILL_VERSION = "1"


@dataclass(frozen=True)
class Skill:
    """A discovered skill: its L1 metadata + a path to the ``SKILL.md`` (L2).

    ``path`` is the ``SKILL.md`` file the model reads on demand; ``directory`` is
    its folder (where L3 resources/scripts live). ``body`` is the markdown after
    the frontmatter — retained for tooling, but NOT injected at L1. ``version``
    comes from the optional frontmatter ``version:`` field (Slice 5).
    """

    name: str
    description: str
    path: Path
    directory: Path
    body: str = ""
    version: str = DEFAULT_SKILL_VERSION

    def l1_line(self) -> str:
        """One L1 catalog line: ``- <name> — <description> (read: <path>)``."""
        return f"- {self.name} — {self.description} (read: {self.path})"


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Split ``---``-fenced YAML frontmatter from the markdown body.

    Returns ``(fields, body)``. Only the flat ``key: value`` subset needed for a
    ``SKILL.md`` header is parsed (``name`` / ``description``), with quotes and a
    ``>``/``|`` folded/literal scalar for a multi-line description supported. A
    document without a leading ``---`` fence yields ``({}, text)`` — a
    "no frontmatter" signal the caller treats as malformed-skip.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() in {"---", "..."}:
            end = i
            break
    if end is None:
        return {}, text  # unterminated frontmatter → malformed
    fields = _parse_flat_yaml(lines[1:end])
    body = "\n".join(lines[end + 1 :]).lstrip("\n")
    return fields, body


def _parse_flat_yaml(lines: list[str]) -> dict[str, str]:
    """Parse a flat ``key: value`` block, honoring quotes + block scalars.

    Deliberately minimal (no external YAML dep): enough for a skill header. A
    line that isn't ``key: value`` and isn't a block-scalar continuation is
    ignored rather than raising, so a stray comment doesn't discard the skill.
    """
    fields: dict[str, str] = {}
    i = 0
    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        i += 1
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key = key.strip()
        value = value.strip()
        if value in {"|", ">", "|-", ">-"}:  # block scalar → gather indented lines
            block: list[str] = []
            while i < len(lines) and (not lines[i].strip() or lines[i].startswith((" ", "\t"))):
                block.append(lines[i].strip())
                i += 1
            joiner = "\n" if value.startswith("|") else " "
            fields[key] = joiner.join(b for b in block if b).strip()
            continue
        fields[key] = _unquote(value)
    return fields


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def load_skill(skill_md: Path) -> Skill | None:
    """Parse one ``SKILL.md`` into a :class:`Skill`, or ``None`` if malformed.

    Malformed = unreadable, no frontmatter fence, or missing ``name`` /
    ``description``. Never raises — a bad skill is skipped, not fatal.
    """
    try:
        text = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    fields, body = parse_frontmatter(text)
    name = fields.get("name", "").strip()
    description = fields.get("description", "").strip()
    if not name or not description:
        return None
    if len(description) > MAX_DESCRIPTION:
        description = description[: MAX_DESCRIPTION - 1].rstrip() + "…"
    version = fields.get("version", "").strip() or DEFAULT_SKILL_VERSION
    return Skill(
        name=name,
        description=description,
        path=skill_md,
        directory=skill_md.parent,
        body=body,
        version=version,
    )


def discover_skills(dirs: list[Path]) -> list[Skill]:
    """Discover skills under each of ``dirs`` (each ``<dir>/*/SKILL.md``).

    Deterministic (sorted by name); malformed skills are silently skipped; a
    later directory's skill with the same ``name`` shadows an earlier one, so a
    project skill dir can override a shared one. Missing dirs are ignored.
    """
    found: dict[str, Skill] = {}
    for d in dirs:
        if not d.is_dir():
            continue
        for skill_md in sorted(d.glob("*/SKILL.md")):
            skill = load_skill(skill_md)
            if skill is not None:
                found[skill.name] = skill
    return sorted(found.values(), key=lambda s: s.name)


def render_l1(skills: list[Skill]) -> str:
    """Render the L1 metadata block injected into the system prompt.

    Empty string when there are no skills (nothing is injected). The block tells
    the model the skills exist and *how* to open one (read its ``SKILL.md``) —
    the model decides when, per §7.
    """
    if not skills:
        return ""
    lines = [
        "## Available skills",
        "",
        "You have access to these skills. Each is a `SKILL.md` you can open with the "
        "read_file tool when its description matches the task — then follow its "
        "instructions and read/run any files it references. Decide yourself when a "
        "skill applies; nothing is auto-invoked.",
        "",
    ]
    lines.extend(s.l1_line() for s in skills)
    return "\n".join(lines)


def inject_skill_metadata(system_prompt: str, skills: list[Skill]) -> str:
    """Return ``system_prompt`` with the L1 skill block appended (if any)."""
    block = render_l1(skills)
    if not block:
        return system_prompt
    return f"{system_prompt}\n\n{block}"


def project_skill_dirs(project_root: Path, extra: list[Path] | None = None) -> list[Path]:
    """The skills search path: the project ``skills/`` dir plus any ``extra``.

    ``extra`` (e.g. from ``LOOM_SKILLS_PATH``) is searched *after* the project
    dir, so a project skill shadows a shared one of the same name.
    """
    dirs = [project_root / DEFAULT_SKILLS_DIRNAME]
    if extra:
        dirs.extend(extra)
    return dirs


# --------------------------------------------------------------------------- #
# Skill registry — registration / discovery / versioning (Slice 5)
# --------------------------------------------------------------------------- #


def _version_key(version: str) -> tuple[tuple[int, int] | tuple[int, str], ...]:
    """Sort key: numeric dotted segments sort numerically, others lexically."""
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in version.split("."))


class SkillRegistry:
    """A versioned ``name → Skill`` table (twin of :mod:`loom.registry`).

    Each name holds one or more versions plus a *default* version — the one
    :meth:`get` serves unpinned and :meth:`active` hands to the worker. Swapping
    the default (:meth:`set_default`) changes what every subsequent run receives
    without any runtime edit: the worker keeps taking ``list[Skill]`` and the
    caller keeps building it from :meth:`active`.
    """

    def __init__(self) -> None:
        self._skills: dict[str, dict[str, Skill]] = {}
        self._defaults: dict[str, str] = {}

    def register(self, skill: Skill, *, default: bool = True) -> None:
        """Add (or replace) ``skill`` at its :attr:`Skill.version`.

        ``default=True`` (the default) also makes that version the name's
        served version — re-registering is therefore the swap-in operation.
        """
        by_version = self._skills.setdefault(skill.name, {})
        by_version[skill.version] = skill
        if default or skill.name not in self._defaults:
            self._defaults[skill.name] = skill.version

    def get(self, name: str, version: str | None = None) -> Skill:
        """The registered skill — the default version, or a pinned one."""
        try:
            by_version = self._skills[name]
        except KeyError:
            known = ", ".join(self.names()) or "(none)"
            raise KeyError(f"unknown skill {name!r}; known: {known}") from None
        picked = version if version is not None else self._defaults[name]
        try:
            return by_version[picked]
        except KeyError:
            known = ", ".join(self.versions(name))
            raise KeyError(
                f"unknown version {picked!r} for skill {name!r}; known: {known}"
            ) from None

    def names(self) -> list[str]:
        """Sorted list of registered skill names."""
        return sorted(self._skills)

    def versions(self, name: str) -> list[str]:
        """The registered versions of ``name``, sorted (numeric-aware)."""
        if name not in self._skills:
            known = ", ".join(self.names()) or "(none)"
            raise KeyError(f"unknown skill {name!r}; known: {known}")
        return sorted(self._skills[name], key=_version_key)

    def set_default(self, name: str, version: str) -> None:
        """Swap which version :meth:`get`/:meth:`active` serve for ``name``."""
        if version not in self._skills.get(name, {}):
            known = ", ".join(self.versions(name)) if name in self._skills else "(none)"
            raise KeyError(
                f"cannot default skill {name!r} to unregistered version {version!r}; known: {known}"
            )
        self._defaults[name] = version

    def unregister(self, name: str, version: str | None = None) -> None:
        """Remove one version (or all versions) of ``name``.

        Removing the default re-points it at the highest remaining version;
        removing the last version drops the name.
        """
        if name not in self._skills:
            known = ", ".join(self.names()) or "(none)"
            raise KeyError(f"unknown skill {name!r}; known: {known}")
        if version is None:
            del self._skills[name]
            del self._defaults[name]
            return
        if version not in self._skills[name]:
            raise KeyError(
                f"unknown version {version!r} for skill {name!r}; "
                f"known: {', '.join(self.versions(name))}"
            )
        del self._skills[name][version]
        if not self._skills[name]:
            del self._skills[name]
            del self._defaults[name]
            return
        if self._defaults[name] == version:
            self._defaults[name] = self.versions(name)[-1]

    def active(self) -> list[Skill]:
        """The default version of every registered skill, sorted by name.

        This is the list handed to ``run_worker(skills=...)`` /
        :func:`inject_skill_metadata` — the registry's serving surface.
        """
        return [self.get(name) for name in self.names()]

    def discover(self, dirs: list[Path], *, default: bool = True) -> list[Skill]:
        """Discover skills under ``dirs`` and register each; return them.

        Same semantics as :func:`discover_skills` (sorted, malformed skipped,
        later dirs shadow earlier ones), then registered at their frontmatter
        version — so filesystem discovery and programmatic registration land in
        the same table.
        """
        found = discover_skills(dirs)
        for skill in found:
            self.register(skill, default=default)
        return found


#: The default process-wide skill registry (twin of ``loom.pipeline.registry``).
registry = SkillRegistry()
