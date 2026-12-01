from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path


class EventVocabulary:
    def __init__(self, path: Path) -> None:
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.schema_version = int(raw["schema_version"])
        self.closed = bool(raw.get("closed", True))
        groups = raw.get("groups", {})
        self.groups: dict[str, tuple[str, ...]] = {
            str(group): tuple(str(kind) for kind in kinds) for group, kinds in groups.items()
        }
        self.kinds = frozenset(kind for kinds in self.groups.values() for kind in kinds)

    def validate(self, kind: str) -> str:
        if self.closed and kind not in self.kinds:
            raise ValueError(f"unknown closed-vocabulary event kind: {kind}")
        return kind

    def __contains__(self, kind: object) -> bool:
        return isinstance(kind, str) and kind in self.kinds

    def iter_kinds(self) -> Iterable[str]:
        return iter(sorted(self.kinds))
