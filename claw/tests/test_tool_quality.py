"""Tests that all tool descriptions meet Anthropic tool-design quality criteria."""

import re

import pytest

from claw.tools.browser import BrowserTool
from claw.tools.filesystem import ListDirTool, ReadFileTool, WriteFileTool
from claw.tools.shell import ShellTool

# Tools that can be instantiated with simple sandbox dirs.
# AgentTool is excluded because it requires complex dependencies (registry, LLM, pool).
TOOLS = [
    ShellTool(working_dir="/tmp"),
    ReadFileTool(root_dir="/tmp"),
    WriteFileTool(root_dir="/tmp"),
    ListDirTool(root_dir="/tmp"),
    BrowserTool(screenshot_dir="/tmp"),
]

TRIGGER_PHRASES = [
    "use this tool when",
    "use this tool to",
    "use this when",
]


@pytest.mark.parametrize("tool", TOOLS, ids=lambda t: t.name)
def test_description_minimum_word_count(tool):
    """Tool descriptions must be at least 50 words."""
    words = tool.description.split()
    assert len(words) >= 50, (
        f"Tool '{tool.name}' description has {len(words)} words, needs >= 50"
    )


@pytest.mark.parametrize("tool", TOOLS, ids=lambda t: t.name)
def test_description_contains_trigger_phrase(tool):
    """Tool descriptions must contain a trigger phrase like 'use this tool when'."""
    desc_lower = tool.description.lower()
    has_trigger = any(phrase in desc_lower for phrase in TRIGGER_PHRASES)
    assert has_trigger, (
        f"Tool '{tool.name}' description missing trigger phrase. "
        f"Expected one of: {TRIGGER_PHRASES}"
    )


@pytest.mark.parametrize("tool", TOOLS, ids=lambda t: t.name)
def test_all_parameters_have_descriptions(tool):
    """Every parameter in the schema must have a non-empty description."""
    schema = tool.parameters_schema
    properties = schema.get("properties", {})
    assert properties, f"Tool '{tool.name}' has no properties defined"

    for param_name, param_def in properties.items():
        desc = param_def.get("description", "")
        assert desc and len(desc.strip()) > 0, (
            f"Tool '{tool.name}' parameter '{param_name}' is missing a description"
        )


@pytest.mark.parametrize("tool", TOOLS, ids=lambda t: t.name)
def test_description_mentions_return_format(tool):
    """Tool descriptions should document what is returned."""
    desc_lower = tool.description.lower()
    assert "return" in desc_lower, (
        f"Tool '{tool.name}' description does not mention return format"
    )


@pytest.mark.parametrize("tool", TOOLS, ids=lambda t: t.name)
def test_description_mentions_error_scenarios(tool):
    """Tool descriptions should mention at least one error scenario."""
    desc_lower = tool.description.lower()
    has_error_mention = any(
        phrase in desc_lower
        for phrase in ["error", "fail", "success=false", "rejected"]
    )
    assert has_error_mention, (
        f"Tool '{tool.name}' description does not mention error scenarios"
    )


@pytest.mark.parametrize("tool", TOOLS, ids=lambda t: t.name)
def test_parameter_descriptions_have_types_or_constraints(tool):
    """Parameter descriptions should mention type info, constraints, or examples."""
    schema = tool.parameters_schema
    properties = schema.get("properties", {})
    type_indicators = re.compile(
        r"(string|integer|boolean|number|must|default|example|one of|required|positive)",
        re.IGNORECASE,
    )
    for param_name, param_def in properties.items():
        desc = param_def.get("description", "")
        has_type = param_def.get("type") is not None
        has_enum = param_def.get("enum") is not None
        desc_has_info = bool(type_indicators.search(desc))
        assert has_type or has_enum or desc_has_info, (
            f"Tool '{tool.name}' parameter '{param_name}' description lacks "
            f"type info, constraints, or examples"
        )
