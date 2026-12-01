from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import jsonschema
import yaml
from referencing import Registry, Resource

from punty.errors import Conflict, InvalidDefinition
from punty.store.base import SqlStore

#: Fields excluded from the identity hash of a ``(name, version)`` pair.
#:
#: ``id`` is assigned by the store. ``status`` is a lifecycle marker
#: (draft/active/deprecated/retired) rather than declared behaviour, so retiring a
#: definition is not a content change and must not require a version bump.
_IDENTITY_EXCLUDED_KEYS = frozenset({"id", "status"})


class AgentRegistry:
    def __init__(self, store: SqlStore, schema_dir: Path) -> None:
        self.store = store
        self.schema_dir = schema_dir
        self.agent_schema = self._load_json("agent.schema.json")
        self.schema_store = {
            schema.get("$id", file.as_uri()): schema
            for file in schema_dir.glob("*.schema.json")
            for schema in [json.loads(file.read_text(encoding="utf-8"))]
        }
        for file in schema_dir.glob("*.schema.json"):
            schema = json.loads(file.read_text(encoding="utf-8"))
            self.schema_store[file.name] = schema
            self.schema_store[file.as_uri()] = schema
        resources: list[tuple[str, Resource[Any]]] = []
        for uri, schema in self.schema_store.items():
            if "://" in uri or uri.startswith("file:"):
                resources.append((uri, Resource.from_contents(schema)))
        self.registry = Registry().with_resources(resources)

    def _load_json(self, name: str) -> dict[str, Any]:
        loaded: dict[str, Any] = json.loads((self.schema_dir / name).read_text(encoding="utf-8"))
        return loaded

    def validate(self, definition: dict[str, Any]) -> None:
        try:
            jsonschema.Draft202012Validator(self.agent_schema, registry=self.registry).validate(
                definition
            )
        except jsonschema.ValidationError as exc:
            path = ".".join(str(part) for part in exc.absolute_path)
            raise InvalidDefinition(
                f"Agent definition failed schema validation at {path or '<root>'}: {exc.message}",
                {"path": list(exc.absolute_path), "validator": exc.validator},
            ) from exc

    @staticmethod
    def content_hash(definition: dict[str, Any]) -> str:
        """Hash of everything a ``(name, version)`` pair is supposed to pin."""
        canonical = json.dumps(
            {key: value for key, value in definition.items() if key not in _IDENTITY_EXCLUDED_KEYS},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def find_version(self, name: str, version: str) -> dict[str, Any] | None:
        return next(
            (
                item
                for item in self.store.list_agent_definitions()
                if item.get("name") == name and str(item.get("version") or "1.0.0") == version
            ),
            None,
        )

    def register(self, definition: dict[str, Any]) -> dict[str, Any]:
        """Register a definition, enforcing ``(name, version)`` content immutability.

        Instance lineage records ``definition_version``. If the content behind a
        version can change, that pointer no longer identifies what the instance ran
        with, and an escalation of ``maximum_side_effect`` becomes invisible to every
        already-recorded instance. Content changes therefore require a new version.

        Builtin definitions are exempt from each other: they ship with the code, so a
        release that edits one is a deployment, not an authority change made through
        the API. Every other source is enforced.
        """
        self.validate(definition)
        version = str(definition.get("version") or "1.0.0")
        digest = self.content_hash(definition)
        existing = self.find_version(str(definition["name"]), version)
        if (
            existing is not None
            and self.content_hash(existing) != digest
            and not (existing.get("source") == "builtin" and definition.get("source") == "builtin")
        ):
            raise Conflict(
                f"Agent definition {definition['name']!r} version {version} already "
                "exists with different content. A version pins content: publish a new "
                "version instead of redefining this one."
            )
        return self.store.upsert_agent_definition(definition, digest)

    def load_path(self, path: Path) -> dict[str, Any]:
        raw = path.read_text(encoding="utf-8")
        definition = (
            yaml.safe_load(raw) if path.suffix.lower() in {".yaml", ".yml"} else json.loads(raw)
        )
        if not isinstance(definition, dict):
            raise InvalidDefinition(f"Definition at {path} is not an object.")
        return self.register(definition)

    def load_directory(self, directory: Path) -> list[dict[str, Any]]:
        if not directory.exists():
            return []
        loaded: list[dict[str, Any]] = []
        for path in sorted(directory.iterdir()):
            if path.suffix.lower() in {".json", ".yaml", ".yml"}:
                loaded.append(self.load_path(path))
        return loaded

    def list(self) -> list[dict[str, Any]]:
        return self.store.list_agent_definitions()

    def get(self, definition_id: str) -> dict[str, Any]:
        return self.store.get_agent_definition(definition_id)

    def by_name(self, name: str) -> dict[str, Any]:
        return self.store.find_agent_definition_by_name(name)
