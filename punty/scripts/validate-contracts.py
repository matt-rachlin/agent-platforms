#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
from pathlib import Path

import jsonschema
import yaml
from referencing import Registry, Resource

from punty.tools.builtins import builtin_tools
from punty.tools.external_catalog import external_tools

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = ROOT / "schemas"
PACKAGE_SCHEMA_MIRRORS = {
    "layout-manifest.schema.json": (
        ROOT / "packages/widget-runtime/schemas/layout-manifest.schema.json"
    ),
    "widget-manifest.schema.json": (
        ROOT / "packages/widget-runtime/schemas/widget-manifest.schema.json"
    ),
}


def load(name: str):
    return json.loads((SCHEMAS / name).read_text())


def main() -> int:
    schema_docs = {p.name: json.loads(p.read_text()) for p in SCHEMAS.glob("*.schema.json")}
    for schema_name, mirror_path in PACKAGE_SCHEMA_MIRRORS.items():
        mirror = json.loads(mirror_path.read_text())
        if schema_docs[schema_name] != mirror:
            raise ValueError(
                f"{mirror_path.relative_to(ROOT)} has drifted from authoritative "
                f"schemas/{schema_name}"
            )
    resources = []
    for path, schema in schema_docs.items():
        jsonschema.Draft202012Validator.check_schema(schema)
        uri = schema.get("$id")
        if uri:
            resources.append((uri, Resource.from_contents(schema)))
        resources.append(((SCHEMAS / path).as_uri(), Resource.from_contents(schema)))
    registry = Registry().with_resources(resources)
    checks = [
        ("agent.schema.json", ROOT / "examples/agents"),
        ("hook-definition.schema.json", ROOT / "examples/hooks"),
        ("skill-definition.schema.json", ROOT / "examples/skills"),
        ("team.schema.json", ROOT / "examples/teams"),
        ("tool-manifest.schema.json", ROOT / "examples/tools"),
        ("workspace-git-policy.schema.json", ROOT / "examples/git"),
        ("widget-manifest.schema.json", ROOT / "examples/widgets"),
        ("layout-manifest.schema.json", ROOT / "examples/layouts"),
    ]
    count = 0
    for schema_name, directory in checks:
        validator = jsonschema.Draft202012Validator(schema_docs[schema_name], registry=registry)
        for path in sorted(directory.glob("*")):
            if path.suffix not in {".yaml", ".yml", ".json"}:
                continue
            value = (
                yaml.safe_load(path.read_text())
                if path.suffix in {".yaml", ".yml"}
                else json.loads(path.read_text())
            )
            validator.validate(value)
            count += 1
    tool_validator = jsonschema.Draft202012Validator(
        schema_docs["tool-manifest.schema.json"], registry=registry
    )
    runtime_tools = [*builtin_tools(), *external_tools()]
    for manifest in runtime_tools:
        tool_validator.validate(manifest.model_dump(mode="json"))
    vocab = json.loads((SCHEMAS / "event-vocabulary.json").read_text())
    groups = vocab.get("groups")
    kinds = vocab.get("event_kinds") or vocab.get("kinds")
    if isinstance(groups, dict):
        names = [name for values in groups.values() for name in values]
    elif isinstance(kinds, dict):
        names = list(kinds)
    elif isinstance(kinds, list):
        names = [v if isinstance(v, str) else v.get("name") for v in kinds]
    else:
        raise ValueError("event vocabulary has no kinds")
    if len(names) != len(set(names)):
        raise ValueError("event vocabulary contains duplicates")
    print(
        f"validated {len(schema_docs)} JSON schemas, {count} examples, {len(runtime_tools)} runtime tools, and {len(names)} event kinds"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
