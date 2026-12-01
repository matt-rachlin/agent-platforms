from __future__ import annotations

from collections.abc import Iterable

import jsonschema

from punty.errors import Conflict, NotFound
from punty.tools.models import ToolManifest


class ToolRegistry:
    """Validated in-memory discovery index.

    Persistence is owned by :class:`ToolPlatformService`; the registry remains a
    small deterministic index so model discovery never performs database I/O.
    """

    def __init__(self) -> None:
        self._manifests: dict[str, ToolManifest] = {}

    def register(self, manifest: ToolManifest, *, replace: bool = False) -> None:
        # Pydantic already checks schema syntax. Building validators here guarantees
        # that any custom format/configuration error is found before publication.
        jsonschema.Draft202012Validator(manifest.input_schema)
        jsonschema.Draft202012Validator(manifest.output_schema)
        current = self._manifests.get(manifest.name)
        if current is not None and not replace:
            raise Conflict(f"Tool {manifest.name!r} is already registered")
        if current is not None and current.package_id != manifest.package_id:
            raise Conflict(
                f"Tool {manifest.name!r} belongs to another package and cannot be replaced"
            )
        self._manifests[manifest.name] = manifest

    def register_many(self, manifests: Iterable[ToolManifest], *, replace: bool = False) -> None:
        prepared = list(manifests)
        names = [item.name for item in prepared]
        if len(names) != len(set(names)):
            raise Conflict("A tool package cannot contain duplicate manifest names")
        # Validate the entire batch first so publication is all-or-nothing.
        for manifest in prepared:
            current = self._manifests.get(manifest.name)
            if current is not None and not replace:
                raise Conflict(f"Tool {manifest.name!r} is already registered")
            if current is not None and current.package_id != manifest.package_id:
                raise Conflict(
                    f"Tool {manifest.name!r} belongs to another package and cannot be replaced"
                )
        for manifest in prepared:
            self.register(manifest, replace=replace)

    def unregister_package(self, package_id: str) -> None:
        self._manifests = {
            name: manifest
            for name, manifest in self._manifests.items()
            if manifest.package_id != package_id
        }

    def get(self, name: str) -> ToolManifest:
        try:
            return self._manifests[name]
        except KeyError as exc:
            raise NotFound("tool manifest", name) from exc

    def list(self, *, include_disabled: bool = True) -> list[ToolManifest]:
        values = list(self._manifests.values())
        if not include_disabled:
            values = [item for item in values if item.enabled]
        return sorted(values, key=lambda item: item.name)

    def set_enabled(self, name: str, enabled: bool) -> ToolManifest:
        current = self.get(name)
        # Policy decides whether a release capability may be enabled; the registry
        # faithfully reflects that durable operator decision for every tool source.
        manifest = current.model_copy(update={"enabled": enabled})
        self._manifests[name] = manifest
        return manifest
