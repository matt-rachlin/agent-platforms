"""Logging configuration for the control plane.

Before this module existed the service configured logging nowhere: no
``basicConfig``, no ``dictConfig``, no handler and no level. Every
``logging.getLogger(__name__)`` call in the codebase therefore emitted through an
unconfigured root logger — WARNING and above, unformatted, to stderr — and
``PUNTY_LOG_LEVEL`` was read into :class:`~punty.config.Settings` and consumed by
nothing. A control plane that mediates authority, sandboxed execution and model
spend has to be able to answer "what happened at 03:00".

Two output shapes, because they serve different readers:

``text``
    A human at a terminal during development.

``json``
    One object per line for a log shipper. Chosen automatically when stderr is not
    a TTY, so a systemd or container deployment gets structured output without
    having to know to ask for it.

Correlation is carried in :class:`contextvars`, so a value bound once for a
request or a run appears on every record emitted underneath it — including from
library code that knows nothing about this module.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

# Safe to import at module scope despite this module being the one everything logs
# through: punty.models.redaction depends on nothing outside the standard library,
# and punty.models has an empty package __init__. Keep it that way.
from punty.models.redaction import STANDARD_LOG_RECORD_FIELDS, redact_text

# Bound per request and per run. ContextVars follow asyncio tasks, so a value set
# at the edge is visible to everything that task awaits without threading an
# argument through every call.
correlation_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "punty_correlation_id", default=None
)
run_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("punty_run_id", default=None)

# Attributes present on every LogRecord. Anything outside this set was passed by
# the caller via ``extra=`` and is worth emitting.
_STANDARD_RECORD_FIELDS = STANDARD_LOG_RECORD_FIELDS

_CONFIGURED = False


class _RedactingFormatter(logging.Formatter):
    """Base that redacts the one string a log *filter* structurally cannot reach.

    ``record.exc_text`` is ``None`` while filters run — it is materialised by a
    formatter afterwards — so a credential inside an exception message or anywhere
    in its ``__cause__`` chain reached the handler in clear text even with
    :class:`~punty.models.redaction.RedactingLogFilter` installed. The traceback is
    only ever a string here, at format time, so this is the only layer that can mask
    it, and ``logging.Formatter.format`` calls this hook itself, so the text
    formatter is covered by inheritance alone.

    ``record.stack_info`` is deliberately *not* handled here. Unlike ``exc_text`` it
    is materialised by ``Logger.findCaller`` before the record exists, so the filter
    both sees and redacts it. One live implementation per leak, so deleting either
    one is caught by a test rather than covered for by the other.
    """

    def formatException(self, ei: Any) -> str:  # noqa: N802 - logging's own spelling
        return redact_text(super().formatException(ei))


class _JsonFormatter(_RedactingFormatter):
    """One JSON object per line, with correlation and caller-supplied fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        correlation = correlation_id.get()
        if correlation is not None:
            payload["correlation_id"] = correlation
        run = run_id.get()
        if run is not None:
            payload["run_id"] = run
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        for key, value in record.__dict__.items():
            if key in _STANDARD_RECORD_FIELDS or key.startswith("_"):
                continue
            # These are caller-supplied ``extra=`` fields and were published here
            # verbatim, so ``extra={"config": {"api_key": ...}}`` leaked a credential
            # that the identical dict passed as a ``%``-arg would have had masked.
            # RedactingLogFilter now walks record.__dict__ and has already replaced
            # them, which covers every handler carrying the filter rather than only
            # the two formatters in this module. It is not repeated here: a second
            # copy would keep the tests green if either one were deleted.
            #
            # A caller's ``extra`` may hold anything; keep the line parseable. The
            # repr is re-redacted because reaching this branch means the value was
            # not JSON-representable and so was never inspected as text.
            try:
                json.dumps(value)
            except (TypeError, ValueError):
                value = redact_text(repr(value))
            payload[key] = value
        return json.dumps(payload, separators=(",", ":"))


class _TextFormatter(_RedactingFormatter):
    """Human-readable, with correlation appended only when it is set."""

    def __init__(self) -> None:
        super().__init__(
            fmt="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        parts = [
            f"{label}={value}"
            for label, value in (
                ("correlation_id", correlation_id.get()),
                ("run_id", run_id.get()),
            )
            if value is not None
        ]
        return f"{line} [{' '.join(parts)}]" if parts else line


def _resolve_format(explicit: str | None) -> str:
    if explicit:
        return explicit.strip().lower()
    configured = os.getenv("PUNTY_LOG_FORMAT", "").strip().lower()
    if configured in {"json", "text"}:
        return configured
    # A pipe, a journal or a container log driver wants structure; a terminal does not.
    return "text" if sys.stderr.isatty() else "json"


def configure_logging(
    level: str = "INFO",
    *,
    log_format: str | None = None,
    force: bool = False,
) -> None:
    """Install the root handler. Idempotent unless ``force`` is set.

    Called from the application lifespan and from the CLI, either of which may be
    the process entry point.
    """

    global _CONFIGURED
    if _CONFIGURED and not force:
        return

    resolved_level = logging.getLevelNamesMapping().get(str(level).strip().upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        _JsonFormatter() if _resolve_format(log_format) == "json" else _TextFormatter()
    )
    # Redaction is attached to the handler as it is built, not bolted on afterwards.
    # Installing it separately meant any later reconfiguration replaced the handler
    # and silently dropped credential redaction with it. The filter covers the
    # message, its arguments and structured fields; the formatter above covers the
    # exception traceback, which no filter can see.
    from punty.models.redaction import RedactingLogFilter

    handler.addFilter(RedactingLogFilter())

    root = logging.getLogger()
    # Replace rather than append: re-configuring must not double every line, and
    # uvicorn installs its own handlers when it owns the process.
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(resolved_level)

    # uvicorn's loggers propagate to root once their own handlers are removed, so
    # access and error lines pick up the same format and correlation.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        library = logging.getLogger(name)
        library.handlers.clear()
        library.propagate = True

    _CONFIGURED = True


@contextmanager
def bound_correlation(*, correlation: str | None = None, run: str | None = None) -> Iterator[None]:
    """Bind correlation for the duration of a block, restoring it afterwards."""

    tokens = []
    if correlation is not None:
        tokens.append((correlation_id, correlation_id.set(correlation)))
    if run is not None:
        tokens.append((run_id, run_id.set(run)))
    try:
        yield
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)
