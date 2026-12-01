"""Effective memory policy derived from a workspace's knowledge bases.

A knowledge base is a *named, governed view* over a memory source. The rows in
``knowledge_bases`` are therefore not decoration: an attached knowledge base whose
source is workspace memory governs whether that memory may be read into inference,
whether agents and operators may write to it, and what state a new write lands in.

Resolution rules, all "most restrictive wins" so that attaching a knowledge base can
only ever narrow authority:

* Only *attached* knowledge bases govern. Detaching one removes it from retrieval and
  from write governance; it does not delete it.
* Only knowledge bases whose ``source``/``kind`` names workspace memory govern
  workspace memory. External sources (a URL, a repository) are indexed separately and
  do not constrain the built-in memory store.
* ``memory_write_mode`` is ordered ``read_only < candidate < accepted``; the minimum
  across governing knowledge bases wins.
* ``permissions`` must contain ``read`` on every governing knowledge base for memory to
  be retrievable into context.
* ``retrieval.limit`` bounds how many memories retrieval may return; the minimum wins.
* With no governing knowledge base the workspace keeps the built-in defaults
  (readable, ``candidate`` writes, no extra retrieval bound), which is the behaviour a
  workspace has before an operator ever creates one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from punty.store.base import SqlStore

WRITE_MODE_RANK: dict[str, int] = {"read_only": 0, "candidate": 1, "accepted": 2}
DEFAULT_WRITE_MODE = "candidate"

#: A knowledge base governs the built-in workspace memory when it names it as its
#: source. ``workspace-memory`` is the default source written by the create route.
_MEMORY_SOURCES = {"workspace-memory", "memory", "workspace_memory"}
_MEMORY_KINDS = {"memory"}


@dataclass(frozen=True)
class MemoryPolicy:
    """Effective governance for one workspace's built-in memory."""

    write_mode: str = DEFAULT_WRITE_MODE
    readable: bool = True
    retrieval_limit: int | None = None
    governing_knowledge_base_ids: tuple[str, ...] = ()
    knowledge_base_count: int = 0
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def writable(self) -> bool:
        return self.write_mode != "read_only"

    @property
    def new_memory_state(self) -> str:
        """The state a newly created memory lands in under this policy."""

        return "accepted" if self.write_mode == "accepted" else "candidate"

    def bounded_limit(self, requested: int) -> int:
        if self.retrieval_limit is None:
            return requested
        return max(0, min(requested, self.retrieval_limit))

    def as_metadata(self) -> dict[str, Any]:
        return {
            "write_mode": self.write_mode,
            "readable": self.readable,
            "retrieval_limit": self.retrieval_limit,
            "governing_knowledge_bases": list(self.governing_knowledge_base_ids),
            "knowledge_base_count": self.knowledge_base_count,
        }


def governs_workspace_memory(knowledge_base: dict[str, Any]) -> bool:
    source = str(knowledge_base.get("source", "")).strip().lower()
    kind = str(knowledge_base.get("kind", "")).strip().lower()
    return source in _MEMORY_SOURCES or kind in _MEMORY_KINDS


def resolve_memory_policy(store: SqlStore, workspace_id: str) -> MemoryPolicy:
    """Return the effective memory policy for ``workspace_id``."""

    knowledge_bases = store.list_knowledge_bases(workspace_id)
    governing = [
        item
        for item in knowledge_bases
        if bool(item.get("attached")) and governs_workspace_memory(item)
    ]
    if not governing:
        return MemoryPolicy(
            knowledge_base_count=len(knowledge_bases),
            detail={"reason": "no attached knowledge base governs workspace memory"},
        )
    write_mode: str | None = None
    readable = True
    retrieval_limit: int | None = None
    for item in governing:
        candidate_mode = str(item.get("memory_write_mode") or DEFAULT_WRITE_MODE)
        candidate_rank = WRITE_MODE_RANK.get(candidate_mode, WRITE_MODE_RANK[DEFAULT_WRITE_MODE])
        # Most restrictive of the governing knowledge bases wins; the first one seen
        # sets the baseline rather than the workspace default.
        if write_mode is None or candidate_rank < WRITE_MODE_RANK[write_mode]:
            write_mode = candidate_mode
        permissions = {str(value).lower() for value in item.get("permissions", [])}
        if "read" not in permissions:
            readable = False
        limit = item.get("retrieval", {}).get("limit")
        if isinstance(limit, int) and limit >= 0:
            retrieval_limit = limit if retrieval_limit is None else min(retrieval_limit, limit)
    return MemoryPolicy(
        write_mode=write_mode or DEFAULT_WRITE_MODE,
        readable=readable,
        retrieval_limit=retrieval_limit,
        governing_knowledge_base_ids=tuple(str(item["id"]) for item in governing),
        knowledge_base_count=len(knowledge_bases),
        detail={"reason": "resolved from attached knowledge bases"},
    )
