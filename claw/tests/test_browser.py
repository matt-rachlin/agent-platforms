import os
import tempfile

import pytest

from claw.tools.browser import BrowserTool


@pytest.fixture
def tmp_dir():
    with tempfile.TemporaryDirectory() as d:
        yield d


@pytest.mark.asyncio
async def test_navigate():
    tool = BrowserTool()
    result = await tool.execute({"action": "navigate", "url": "https://example.com"})
    assert result.success
    assert "Example Domain" in result.output


@pytest.mark.asyncio
async def test_screenshot(tmp_dir):
    tool = BrowserTool(screenshot_dir=tmp_dir)
    result = await tool.execute({"action": "screenshot", "url": "https://example.com"})
    assert result.success
    assert "screenshot_" in result.output
    # Verify file was created
    files = os.listdir(tmp_dir)
    assert any(f.endswith(".png") for f in files)


@pytest.mark.asyncio
async def test_evaluate():
    tool = BrowserTool()
    result = await tool.execute(
        {
            "action": "evaluate",
            "url": "https://example.com",
            "expression": "document.title",
        }
    )
    assert result.success
    assert "Example Domain" in result.output


@pytest.mark.asyncio
async def test_missing_action():
    tool = BrowserTool()
    result = await tool.execute({})
    assert not result.success
    assert "required" in result.error.lower()


@pytest.mark.asyncio
async def test_navigate_missing_url():
    tool = BrowserTool()
    result = await tool.execute({"action": "navigate"})
    assert not result.success
    assert "url" in result.error.lower()


@pytest.mark.asyncio
async def test_unknown_action():
    tool = BrowserTool()
    result = await tool.execute({"action": "destroy"})
    assert not result.success
    assert "Unknown action" in result.error


@pytest.mark.asyncio
async def test_click_missing_selector():
    tool = BrowserTool()
    result = await tool.execute({"action": "click"})
    assert not result.success
    assert "selector" in result.error.lower()


def test_tool_spec():
    tool = BrowserTool()
    spec = tool.to_spec()
    assert spec.function.name == "browser"
    assert "action" in spec.function.parameters["properties"]
    assert "url" in spec.function.parameters["properties"]
