"""Bounded JSON notebook runner intended exclusively for a sandbox process.

The API never imports this module while authorizing a tool call. ``ToolBroker``
translates the declarative notebook request to this fixed module invocation, which is
then launched by the configured Podman (or explicitly development-only local) backend.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import traceback
from pathlib import Path
from typing import Any

MAX_NOTEBOOK_BYTES = 10_000_000
MAX_CAPTURE_CHARS = 1_000_000
MAX_TOTAL_CAPTURE_CHARS = 2_000_000
MAX_CELLS = 1_000
RESULT_PREFIX = "PUNTY_NOTEBOOK_RESULT="


def _path_under(root: Path, value: str, *, must_exist: bool) -> Path:
    candidate = (root / value).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("notebook path escapes the workspace") from exc
    if must_exist:
        if not candidate.is_file() or candidate.is_symlink():
            raise ValueError("input notebook must be a regular workspace file")
        if candidate.stat().st_size > MAX_NOTEBOOK_BYTES:
            raise ValueError("input notebook exceeds the 10 MB limit")
    else:
        current = root
        for part in candidate.relative_to(root).parent.parts:
            current /= part
            if current.is_symlink():
                raise ValueError("output notebook path traverses a symbolic link")
        candidate.parent.mkdir(parents=True, exist_ok=True)
    return candidate


def _source(cell: dict[str, Any]) -> str:
    value = cell.get("source", "")
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return "".join(value)
    raise ValueError("notebook cell source must be a string or string array")


def execute_notebook(
    notebook: dict[str, Any], parameters: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    cells = notebook.get("cells")
    if not isinstance(cells, list) or len(cells) > MAX_CELLS:
        raise ValueError("notebook must contain at most 1,000 cells")
    namespace: dict[str, Any] = {
        "__name__": "__notebook__",
        "parameters": parameters,
    }
    executed = 0
    failed = 0
    total_capture = 0
    for cell_index, raw_cell in enumerate(cells):
        if not isinstance(raw_cell, dict):
            raise ValueError("notebook cells must be objects")
        if raw_cell.get("cell_type") != "code":
            continue
        source = _source(raw_cell)
        stdout = io.StringIO()
        stderr = io.StringIO()
        outputs: list[dict[str, Any]] = []
        error: BaseException | None = None
        try:
            compiled = compile(source, f"<notebook-cell-{cell_index + 1}>", "exec")
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                exec(compiled, namespace, namespace)  # noqa: S102 - sandbox is the boundary
        except BaseException as exc:  # notebook semantics record cell exceptions
            error = exc
        stdout_value = stdout.getvalue()[:MAX_CAPTURE_CHARS]
        stderr_value = stderr.getvalue()[:MAX_CAPTURE_CHARS]
        remaining = max(0, MAX_TOTAL_CAPTURE_CHARS - total_capture)
        stdout_value = stdout_value[:remaining]
        total_capture += len(stdout_value)
        remaining = max(0, MAX_TOTAL_CAPTURE_CHARS - total_capture)
        stderr_value = stderr_value[:remaining]
        total_capture += len(stderr_value)
        if stdout_value:
            outputs.append({"output_type": "stream", "name": "stdout", "text": stdout_value})
        if stderr_value:
            outputs.append({"output_type": "stream", "name": "stderr", "text": stderr_value})
        executed += 1
        raw_cell["execution_count"] = executed
        if error is not None:
            failed += 1
            trace = traceback.format_exception(type(error), error, error.__traceback__)
            outputs.append(
                {
                    "output_type": "error",
                    "ename": type(error).__name__,
                    "evalue": str(error)[:20_000],
                    "traceback": [line[:20_000] for line in trace[-50:]],
                }
            )
        raw_cell["outputs"] = outputs
        if error is not None:
            break
    notebook.setdefault("metadata", {})
    notebook.setdefault("nbformat", 4)
    notebook.setdefault("nbformat_minor", 5)
    summary = {
        "executed_cells": executed,
        "failed_cells": failed,
        "succeeded": failed == 0,
        "capture_truncated": total_capture >= MAX_TOTAL_CAPTURE_CHARS,
        "kernel": "python",
        "runner_pid": os.getpid(),
    }
    return notebook, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--parameters-json", required=True)
    parser.add_argument("--overwrite", action="store_true")
    options = parser.parse_args(argv)
    root = Path.cwd().resolve()
    source = _path_under(root, options.input, must_exist=True)
    target = _path_under(root, options.output, must_exist=False)
    if target.exists() and not options.overwrite:
        raise FileExistsError(f"output notebook already exists: {options.output}")
    notebook = json.loads(source.read_text(encoding="utf-8"))
    parameters = json.loads(options.parameters_json)
    if not isinstance(notebook, dict) or not isinstance(parameters, dict):
        raise ValueError("notebook and parameters must be JSON objects")
    executed, summary = execute_notebook(notebook, parameters)
    encoded = json.dumps(executed, ensure_ascii=False, sort_keys=True).encode()
    if len(encoded) > MAX_NOTEBOOK_BYTES * 2:
        raise ValueError("output notebook exceeds the 20 MB limit")
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    temporary.write_bytes(encoded)
    os.replace(temporary, target)
    print(
        RESULT_PREFIX
        + json.dumps(
            {
                "result": {
                    **summary,
                    "input_path": options.input,
                    "output_path": options.output,
                    "size_bytes": len(encoded),
                }
            },
            sort_keys=True,
        )
    )
    # A cell exception is notebook output, not a runner transport failure.  Returning
    # zero lets the broker deliver the structured ``succeeded=false`` result and the
    # executed notebook instead of discarding both as an executor failure.
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through sandbox subprocess
    raise SystemExit(main())
