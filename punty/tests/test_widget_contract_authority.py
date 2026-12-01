from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import jsonschema
import pytest

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = ROOT / "schemas"
PACKAGE_SCHEMAS = ROOT / "packages" / "widget-runtime" / "schemas"


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "schema_name",
    ["widget-manifest.schema.json", "layout-manifest.schema.json"],
)
def test_root_widget_contracts_are_valid_and_match_package_mirrors(
    schema_name: str,
) -> None:
    root_schema = _load(SCHEMAS / schema_name)

    jsonschema.Draft202012Validator.check_schema(root_schema)
    assert root_schema == _load(PACKAGE_SCHEMAS / schema_name)
    assert root_schema["$id"] == f"https://punty.local/schemas/{schema_name}"


def test_layout_contract_declares_exactly_the_six_hierarchical_node_kinds() -> None:
    schema = _load(SCHEMAS / "layout-manifest.schema.json")
    node_refs = {item["$ref"] for item in schema["$defs"]["node"]["oneOf"]}

    assert node_refs == {
        "#/$defs/split",
        "#/$defs/stack",
        "#/$defs/tabs",
        "#/$defs/widget",
        "#/$defs/overlaySlot",
        "#/$defs/conditional",
    }


def test_root_widget_and_current_layout_examples_validate() -> None:
    widget_schema = _load(SCHEMAS / "widget-manifest.schema.json")
    layout_schema = _load(SCHEMAS / "layout-manifest.schema.json")
    widget = _load(ROOT / "examples/widgets/task-list.widget.v1.json")
    layout = _load(ROOT / "examples/layouts/default-workbench.layout.v2.json")

    jsonschema.Draft202012Validator(widget_schema).validate(widget)
    jsonschema.Draft202012Validator(layout_schema).validate(layout)

    root_children = layout["root"]["children"]
    assert sum(child["size"] for child in root_children) == pytest.approx(1.0)
    configuration_tabs = root_children[2]["children"][2]["tabs"]
    assert [tab["title"] for tab in configuration_tabs] == [
        "Tools",
        "KB",
        "Skills",
        "Agents",
        "Hooks",
        "Cron",
        "Conf",
    ]


def test_legacy_layout_is_a_migration_fixture_not_a_current_manifest() -> None:
    schema = _load(SCHEMAS / "layout-manifest.schema.json")
    legacy = _load(ROOT / "examples/layouts/migrations/default-workbench.layout.v1.json")

    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(schema).validate(legacy)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_runtime_migration_placeholder_and_late_replacement_contracts() -> None:
    result = subprocess.run(
        [
            "node",
            "--experimental-strip-types",
            "--test",
            "tests/contracts/widget-runtime-platform-contract.test.mjs",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
