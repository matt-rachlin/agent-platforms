import os
import tempfile

import pytest

from claw.tools.filesystem import ListDirTool, ReadFileTool, WriteFileTool
from claw.tools.registry import ToolRegistry
from claw.tools.shell import ShellTool


@pytest.fixture
def tmp_dir():
    with tempfile.TemporaryDirectory() as d:
        yield d


@pytest.fixture
def registry(tmp_dir):
    reg = ToolRegistry()
    reg.register(ShellTool(working_dir=tmp_dir))
    reg.register(ReadFileTool(root_dir=tmp_dir))
    reg.register(WriteFileTool(root_dir=tmp_dir))
    reg.register(ListDirTool(root_dir=tmp_dir))
    return reg


def test_registry_list(registry):
    names = registry.list_names()
    assert "shell" in names
    assert "read_file" in names
    assert "write_file" in names
    assert "list_dir" in names


def test_registry_get_specs(registry):
    specs = registry.get_specs()
    assert len(specs) == 4

    # Filter by allowed
    specs = registry.get_specs(allowed=["shell"])
    assert len(specs) == 1
    assert specs[0].function.name == "shell"


@pytest.mark.asyncio
async def test_shell_tool(tmp_dir):
    tool = ShellTool(working_dir=tmp_dir)
    result = await tool.execute({"command": "echo hello"})
    assert result.success
    assert "hello" in result.output


@pytest.mark.asyncio
async def test_shell_tool_timeout(tmp_dir):
    tool = ShellTool(working_dir=tmp_dir)
    result = await tool.execute({"command": "sleep 10", "timeout": 1})
    assert not result.success
    assert "timed out" in result.error


@pytest.mark.asyncio
async def test_shell_tool_error(tmp_dir):
    tool = ShellTool(working_dir=tmp_dir)
    result = await tool.execute({"command": "false"})
    assert not result.success


@pytest.mark.asyncio
async def test_write_and_read_file(tmp_dir):
    write_tool = WriteFileTool(root_dir=tmp_dir)
    result = await write_tool.execute({"path": "test.txt", "content": "hello world"})
    assert result.success

    read_tool = ReadFileTool(root_dir=tmp_dir)
    result = await read_tool.execute({"path": "test.txt"})
    assert result.success
    assert "hello world" in result.output


@pytest.mark.asyncio
async def test_write_file_nested(tmp_dir):
    tool = WriteFileTool(root_dir=tmp_dir)
    result = await tool.execute({"path": "sub/dir/file.txt", "content": "nested"})
    assert result.success
    assert os.path.exists(os.path.join(tmp_dir, "sub", "dir", "file.txt"))


@pytest.mark.asyncio
async def test_read_file_not_found(tmp_dir):
    tool = ReadFileTool(root_dir=tmp_dir)
    result = await tool.execute({"path": "nonexistent.txt"})
    assert not result.success
    assert "not found" in result.error.lower()


@pytest.mark.asyncio
async def test_list_dir(tmp_dir):
    # Create some files
    open(os.path.join(tmp_dir, "a.txt"), "w").close()
    open(os.path.join(tmp_dir, "b.txt"), "w").close()
    os.mkdir(os.path.join(tmp_dir, "subdir"))

    tool = ListDirTool(root_dir=tmp_dir)
    result = await tool.execute({"path": "."})
    assert result.success
    assert "a.txt" in result.output
    assert "b.txt" in result.output
    assert "subdir" in result.output


@pytest.mark.asyncio
async def test_sandbox_escape_blocked(tmp_dir):
    read_tool = ReadFileTool(root_dir=tmp_dir)
    result = await read_tool.execute({"path": "../../etc/passwd"})
    assert not result.success
    assert "sandbox" in result.error.lower()

    write_tool = WriteFileTool(root_dir=tmp_dir)
    result = await write_tool.execute({"path": "/etc/evil", "content": "bad"})
    assert not result.success


@pytest.mark.asyncio
async def test_registry_execute(registry, tmp_dir):
    result = await registry.execute("shell", {"command": "echo registry_test"})
    assert result.success
    assert "registry_test" in result.output


@pytest.mark.asyncio
async def test_registry_execute_unknown():
    reg = ToolRegistry()
    result = await reg.execute("nonexistent", {})
    assert not result.success
    assert "Unknown tool" in result.error
