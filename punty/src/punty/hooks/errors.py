"""Typed Hook execution failures with bounded, operator-readable diagnostics.

A sandboxed Hook that cannot run is an operational fact the operator has to be able to
diagnose. Before this module the sandbox boundary raised a bare ``RuntimeError``: the
API returned an untyped ``500``, and the durable evidence held only hashes and byte
counts, so "why did my Hook fail?" had no answer anywhere in the system.

Two boundaries are deliberately different:

* the **durable invocation record** and the **API problem document** carry a bounded,
  redacted diagnostic excerpt, because the local operator owns both the Hook source and
  the workspace it read;
* the **canonical event journal** keeps only structural fields (exit code, error code,
  byte counts), because untrusted Hook output must not become permanent event content.
"""

from __future__ import annotations

from typing import Any

from punty.errors import PuntyError
from punty.models.redaction import redact_text

#: Diagnostics are evidence, not a log sink: enough to identify the failure, small
#: enough to store inline in a problem document and an invocation record.
MAX_DIAGNOSTIC_BYTES = 2_000


def bounded_diagnostic_text(value: object, *, limit: int = MAX_DIAGNOSTIC_BYTES) -> str:
    """Return the redacted trailing excerpt of untrusted sandbox output."""

    if not isinstance(value, str) or not value:
        return ""
    text = redact_text(value)
    encoded = text.encode("utf-8", "replace")
    if len(encoded) <= limit:
        return text
    return "...(truncated)" + encoded[-limit:].decode("utf-8", "replace")


class SandboxedHookExecutionFailed(PuntyError):
    """The governed sandbox ran (or refused to run) the Hook and it did not succeed."""

    def __init__(self, diagnostics: dict[str, Any]) -> None:
        exit_code = diagnostics.get("exit_code")
        error_code = diagnostics.get("error_code")
        summary = str(diagnostics.get("error_message") or "").strip()
        stderr_excerpt = str(diagnostics.get("stderr_excerpt") or "").strip()
        cause = summary
        if not cause and stderr_excerpt:
            cause = stderr_excerpt.splitlines()[-1]
        detail = (
            "The sandboxed Hook handler did not complete successfully "
            f"(status={diagnostics.get('status', 'failed')}, exit_code={exit_code}, "
            f"error_code={error_code})."
        )
        if cause:
            detail = f"{detail} {cause}"
        super().__init__(
            code="hook_execution_failed",
            title="Hook execution failed",
            detail=detail[: MAX_DIAGNOSTIC_BYTES + 200],
            status_code=502,
            extra={"diagnostics": diagnostics},
        )
        self.diagnostics = diagnostics


class HookExecutionTimedOut(PuntyError):
    """The Hook handler did not return inside its declared execution timeout.

    ``asyncio.wait_for`` raises a bare ``TimeoutError``, which no error handler mapped:
    the operator test/simulate routes answered ``text/plain`` "Internal Server Error"
    with no indication that the Hook had simply run too long. A timeout is an
    operational fact about the Hook, exactly like a failed sandbox, so it carries the
    same typed problem shape and the same bounded diagnostics.
    """

    def __init__(self, *, hook_id: str, timeout_ms: int, attempts: int) -> None:
        seconds = timeout_ms / 1000
        super().__init__(
            code="hook_execution_timeout",
            title="Hook execution timed out",
            detail=(
                f"Hook {hook_id!r} did not complete within its declared "
                f"{seconds:g}s timeout after {attempts} attempt(s)."
            ),
            status_code=504,
            extra={
                "diagnostics": {
                    "status": "timed_out",
                    "exit_code": None,
                    "error_code": "hook_execution_timeout",
                    "hook_id": hook_id,
                    "timeout_ms": timeout_ms,
                    "attempts": attempts,
                    "diagnostics_present": True,
                }
            },
        )
        self.diagnostics: dict[str, Any] = (self.extra or {})["diagnostics"]


def sandbox_diagnostics(result: object) -> dict[str, Any]:
    """Project one execution result into bounded Hook failure diagnostics."""

    if not isinstance(result, dict):
        return {"status": "unavailable", "diagnostics_present": False}
    error = result.get("error")
    error_code = error.get("code") if isinstance(error, dict) else None
    error_message = error.get("message") if isinstance(error, dict) else None
    stdout = result.get("stdout") if isinstance(result.get("stdout"), str) else ""
    stderr = result.get("stderr") if isinstance(result.get("stderr"), str) else ""
    diagnostics: dict[str, Any] = {
        "status": str(result.get("status", "failed"))[:64],
        "exit_code": result.get("exit_code") if isinstance(result.get("exit_code"), int) else None,
        "error_code": str(error_code)[:120] if error_code is not None else None,
        "error_message": bounded_diagnostic_text(error_message),
        "stdout_bytes": len(str(stdout).encode("utf-8")),
        "stderr_bytes": len(str(stderr).encode("utf-8")),
        "stderr_excerpt": bounded_diagnostic_text(stderr),
        "stdout_excerpt": bounded_diagnostic_text(stdout, limit=512),
    }
    diagnostics["diagnostics_present"] = bool(
        diagnostics["error_message"]
        or diagnostics["stderr_excerpt"]
        or diagnostics["stdout_excerpt"]
    )
    return diagnostics


def structural_failure_payload(error: BaseException) -> dict[str, Any]:
    """Return the event-safe (content-free) view of a Hook failure."""

    diagnostics = getattr(error, "diagnostics", None)
    if not isinstance(diagnostics, dict):
        return {}
    return {
        "execution_status": diagnostics.get("status"),
        "exit_code": diagnostics.get("exit_code"),
        "error_code": diagnostics.get("error_code"),
        "stdout_bytes": diagnostics.get("stdout_bytes"),
        "stderr_bytes": diagnostics.get("stderr_bytes"),
        "diagnostics_present": bool(diagnostics.get("diagnostics_present")),
    }


def durable_failure_detail(error: BaseException, *, limit: int = MAX_DIAGNOSTIC_BYTES) -> str:
    """Return the bounded operator-facing cause stored on the invocation record.

    Only sandbox diagnostics qualify. An arbitrary handler exception message is never
    stored: an in-process builtin runs inside the control plane and its exception text
    can carry provider credentials, which must not reach durable evidence. The sandboxed
    runner is the opposite case — no network, no secret refs, an empty environment, and a
    read-only workspace mount — so its bounded output is safely the operator's own.
    """

    diagnostics = getattr(error, "diagnostics", None)
    if not isinstance(diagnostics, dict):
        return ""
    parts = [
        f"status={diagnostics.get('status')}",
        f"exit_code={diagnostics.get('exit_code')}",
        f"error_code={diagnostics.get('error_code')}",
    ]
    for label in ("error_message", "stderr_excerpt", "stdout_excerpt"):
        value = str(diagnostics.get(label) or "").strip()
        if value:
            parts.append(f"{label}={value}")
    return bounded_diagnostic_text("; ".join(parts), limit=limit)


__all__ = [
    "MAX_DIAGNOSTIC_BYTES",
    "HookExecutionTimedOut",
    "SandboxedHookExecutionFailed",
    "bounded_diagnostic_text",
    "durable_failure_detail",
    "sandbox_diagnostics",
    "structural_failure_payload",
]
