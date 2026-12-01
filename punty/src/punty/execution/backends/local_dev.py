from __future__ import annotations

import asyncio
import contextlib
import json
import os
from pathlib import Path
from time import perf_counter
from typing import Any

from punty.execution.backends.base import OneShotProcessBackend, ProcessLifecycle
from punty.execution.models import ExecutionEnvelope, ExecutionResult, ExecutionState
from punty.time import iso_now


class LocalDevExecutor(OneShotProcessBackend):
    """Development-only subprocess backend.

    It does not provide a container/kernel isolation boundary and must never be relabeled
    as production safe. It avoids shell parsing, restricts executable names, roots cwd,
    strips the environment, and applies a timeout so the vertical slice is testable.
    """

    name = "local_dev"
    DEFAULT_ALLOWED = {
        "python",
        "python3",
        "pytest",
        "git",
        "ls",
        "find",
        "cat",
        "sed",
        "grep",
        "printf",
        "pwd",
        "true",
        "false",
        "echo",
        "make",
        "npm",
        "node",
    }

    def __init__(self, enabled: bool, max_seconds: int, allowed: set[str] | None = None) -> None:
        self.enabled = enabled
        self.max_seconds = max_seconds
        self.allowed = allowed or set(self.DEFAULT_ALLOWED)

    async def execute_one_shot(
        self,
        envelope: ExecutionEnvelope,
        lifecycle: ProcessLifecycle,
    ) -> ExecutionResult:
        started_at = iso_now()
        started = perf_counter()
        if not self.enabled:
            return self._error(
                envelope, started_at, started, "backend_disabled", "Local executor is disabled."
            )
        argv_raw = envelope.arguments.get("argv")
        if (
            not isinstance(argv_raw, list)
            or not argv_raw
            or not all(isinstance(item, str) for item in argv_raw)
        ):
            return self._error(
                envelope,
                started_at,
                started,
                "invalid_arguments",
                "argv must be a non-empty string array.",
            )
        argv = list(argv_raw)
        executable = Path(argv[0]).name
        if executable not in self.allowed:
            return self._error(
                envelope,
                started_at,
                started,
                "command_not_allowed",
                f"{executable!r} is not allowed by the development backend.",
            )
        mount_root = Path(envelope.workspace_mount.source).resolve()
        cwd_relative = str(envelope.arguments.get("cwd") or ".")
        cwd = (mount_root / cwd_relative).resolve()
        try:
            cwd.relative_to(mount_root)
        except ValueError:
            return self._error(
                envelope,
                started_at,
                started,
                "cwd_escape",
                "cwd escapes the authorized workspace mount.",
            )
        cwd.mkdir(parents=True, exist_ok=True)
        requested_env = envelope.arguments.get("env") or {}
        if not isinstance(requested_env, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in requested_env.items()
        ):
            return self._error(
                envelope, started_at, started, "invalid_env", "env must be a string mapping."
            )
        env: dict[str, str] = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(cwd),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PUNTY_EXECUTION_ID": envelope.execution_id,
        }
        env.update(requested_env)
        timeout = min(envelope.resources.timeout_seconds, self.max_seconds)
        process: asyncio.subprocess.Process | None = None
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await lifecycle.after_spawn()
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(), timeout=timeout
            )
            await lifecycle.on_exit(return_code=process.returncode)
            status = ExecutionState.SUCCEEDED if process.returncode == 0 else ExecutionState.FAILED
            stdout = stdout_bytes.decode("utf-8", errors="replace")[-2_000_000:]
            structured_value: Any = None
            prefix = envelope.metadata.get("structured_stdout_prefix")
            if status is ExecutionState.SUCCEEDED and isinstance(prefix, str):
                for line in reversed(stdout.splitlines()):
                    if line.startswith(prefix):
                        try:
                            structured_value = json.loads(line.removeprefix(prefix))
                        except json.JSONDecodeError:
                            structured_value = None
                        break
            return ExecutionResult(
                execution_id=envelope.execution_id,
                tool_call_id=envelope.tool_call_id,
                status=status,
                exit_code=process.returncode,
                stdout=stdout,
                stderr=stderr_bytes.decode("utf-8", errors="replace")[-2_000_000:],
                structured_value=structured_value,
                trust="untrusted",
                started_at=started_at,
                completed_at=iso_now(),
                duration_ms=int((perf_counter() - started) * 1000),
                resource_usage={"backend": self.name, "isolation": "none-development-only"},
            )
        except TimeoutError:
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
            if process is not None:
                await lifecycle.on_exit(return_code=process.returncode)
            return ExecutionResult(
                execution_id=envelope.execution_id,
                tool_call_id=envelope.tool_call_id,
                status=ExecutionState.TIMED_OUT,
                exit_code=None,
                stderr=f"Execution exceeded {timeout} seconds.",
                trust="untrusted",
                started_at=started_at,
                completed_at=iso_now(),
                duration_ms=int((perf_counter() - started) * 1000),
                error={"code": "timeout", "detail": f"Execution exceeded {timeout} seconds."},
            )
        except asyncio.CancelledError:
            if process is not None:
                if process.returncode is None:
                    process.kill()
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(process.wait())
                if process.returncode is not None:
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.shield(lifecycle.on_exit(return_code=process.returncode))
            raise
        except Exception as exc:
            if process is not None:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
                await lifecycle.on_exit(return_code=process.returncode)
            return self._error(envelope, started_at, started, type(exc).__name__, str(exc))

    def _error(
        self, envelope: ExecutionEnvelope, started_at: str, started: float, code: str, detail: str
    ) -> ExecutionResult:
        return ExecutionResult(
            execution_id=envelope.execution_id,
            tool_call_id=envelope.tool_call_id,
            status=ExecutionState.FAILED,
            started_at=started_at,
            completed_at=iso_now(),
            duration_ms=int((perf_counter() - started) * 1000),
            error={"code": code, "detail": detail},
        )

    async def health(self) -> dict[str, Any]:
        return {"backend": self.name, "healthy": self.enabled, "production_safe": False}
