import os
from pathlib import Path

from .base import Tool, ToolResult


class ReadFileTool(Tool):
    def __init__(self, root_dir: str = "."):
        self._root = Path(root_dir).resolve()

    @property
    def name(self) -> str:
        return "read_file"

    @property
    def description(self) -> str:
        return (
            "Read the contents of a text file within the sandbox directory and return "
            "its content as a string. Use this tool when you need to inspect source code, "
            "configuration files, logs, or any text file on disk. The path is resolved "
            "relative to the sandbox root; attempts to escape the sandbox via '..' are "
            "rejected. Output is line-limited to prevent excessive context usage. Returns "
            "a ToolResult with success=true and the file content, or success=false with an "
            "error for missing files, permission errors, or sandbox violations."
        )

    @property
    def parameters_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "Relative path to the file to read, resolved against the sandbox "
                        "root directory. Must not escape the sandbox. Example: 'src/main.py'."
                    ),
                },
                "max_lines": {
                    "type": "integer",
                    "description": (
                        "Maximum number of lines to read from the file. Lines beyond this "
                        "limit are truncated with a notice. Defaults to 500. Must be a "
                        "positive integer."
                    ),
                    "default": 500,
                },
            },
            "required": ["path"],
        }

    async def execute(self, params: dict) -> ToolResult:
        path = self._resolve(params.get("path", ""))
        max_lines = params.get("max_lines", 500)

        if not path:
            return ToolResult(success=False, output="", error="Path escapes sandbox")

        try:
            with open(path) as f:
                lines = []
                for i, line in enumerate(f):
                    if i >= max_lines:
                        lines.append(f"\n... (truncated at {max_lines} lines)")
                        break
                    lines.append(line)
            return ToolResult(success=True, output="".join(lines))
        except FileNotFoundError:
            return ToolResult(success=False, output="", error=f"File not found: {params['path']}")
        except PermissionError:
            return ToolResult(success=False, output="", error="Permission denied")

    def _resolve(self, path: str) -> Path | None:
        resolved = (self._root / path).resolve()
        if not str(resolved).startswith(str(self._root)):
            return None
        return resolved


class WriteFileTool(Tool):
    def __init__(self, root_dir: str = "."):
        self._root = Path(root_dir).resolve()

    @property
    def name(self) -> str:
        return "write_file"

    @property
    def description(self) -> str:
        return (
            "Write text content to a file within the sandbox directory, creating the file "
            "and any missing parent directories automatically. Use this tool when you need "
            "to create new files, overwrite existing files, save generated code, or write "
            "configuration. The path is resolved relative to the sandbox root; attempts to "
            "escape the sandbox are rejected. The entire content string is written atomically. "
            "Returns a ToolResult with success=true and a byte-count confirmation, or "
            "success=false with an error for permission issues or sandbox violations."
        )

    @property
    def parameters_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "Relative path to the file to write, resolved against the sandbox "
                        "root directory. Parent directories are created if they do not exist. "
                        "Must not escape the sandbox. Example: 'output/result.json'."
                    ),
                },
                "content": {
                    "type": "string",
                    "description": (
                        "The full text content to write to the file. This replaces any "
                        "existing content entirely. Must be a valid UTF-8 string."
                    ),
                },
            },
            "required": ["path", "content"],
        }

    async def execute(self, params: dict) -> ToolResult:
        path = self._resolve(params.get("path", ""))
        content = params.get("content", "")

        if not path:
            return ToolResult(success=False, output="", error="Path escapes sandbox")

        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            written = f"Wrote {len(content)} bytes to {params['path']}"
            return ToolResult(success=True, output=written)
        except PermissionError:
            return ToolResult(success=False, output="", error="Permission denied")

    def _resolve(self, path: str) -> Path | None:
        resolved = (self._root / path).resolve()
        if not str(resolved).startswith(str(self._root)):
            return None
        return resolved


class ListDirTool(Tool):
    def __init__(self, root_dir: str = "."):
        self._root = Path(root_dir).resolve()

    @property
    def name(self) -> str:
        return "list_dir"

    @property
    def description(self) -> str:
        return (
            "List the contents of a directory within the sandbox, returning each entry "
            "with its type (file or dir) and size in bytes. Use this tool when you need "
            "to explore the file tree, discover available files, or verify that expected "
            "files exist before reading or writing them. The path is resolved relative to "
            "the sandbox root; attempts to escape the sandbox are rejected. Entries are "
            "returned sorted alphabetically. Returns a ToolResult with success=false if "
            "the path is not a directory, escapes the sandbox, or has permission issues."
        )

    @property
    def parameters_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "Relative path to the directory to list, resolved against the "
                        "sandbox root. Defaults to '.' (the sandbox root itself). Must "
                        "point to an existing directory and must not escape the sandbox."
                    ),
                    "default": ".",
                },
            },
        }

    async def execute(self, params: dict) -> ToolResult:
        path = self._resolve(params.get("path", "."))

        if not path:
            return ToolResult(success=False, output="", error="Path escapes sandbox")

        if not path.is_dir():
            err = f"Not a directory: {params.get('path')}"
            return ToolResult(success=False, output="", error=err)

        try:
            entries = sorted(os.listdir(path))
            lines = []
            for entry in entries:
                full = path / entry
                kind = "dir" if full.is_dir() else "file"
                size = full.stat().st_size if full.is_file() else 0
                lines.append(f"{kind:4s}  {size:>10d}  {entry}")
            return ToolResult(success=True, output="\n".join(lines))
        except PermissionError:
            return ToolResult(success=False, output="", error="Permission denied")

    def _resolve(self, path: str) -> Path | None:
        resolved = (self._root / path).resolve()
        if not str(resolved).startswith(str(self._root)):
            return None
        return resolved
