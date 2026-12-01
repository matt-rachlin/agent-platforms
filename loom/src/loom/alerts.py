"""Pluggable notification channels for the autonomic layer (:mod:`loom.sentinel`).

The sentinel watches runs and needs to reach a human when something demands
attention — a budget trip, a stall, an errored run, or a pending confirmation
("a human is needed NOW"). This module is the delivery seam: a clean
:func:`notify` API over a registry of named channels, each of which is
**fail-soft** — a broken channel logs a warning and is skipped, it never
crashes the sentinel.

Shipped channels (config-selected by name, hyphens/underscores equivalent):

============== ==============================================================
``stdout``     print a one-line alert to stdout (always safe)
``log``        emit via the ``loom.alerts`` stdlib logger
``notify_send`` desktop notification via the ``notify-send`` binary
``voice``      speak a short plain-prose sentence via ``gpuw say`` —
               fire-and-forget subprocess, never waited on, never retried
``labjobs``    surface the alert in the labjobs TUI via :class:`loom.job.Job`
============== ==============================================================

Everything here is synchronous and dependency-free (stdlib subprocess only);
tests monkeypatch ``loom.alerts.subprocess`` / ``loom.alerts.Job`` so no real
desktop/voice side effects ever fire.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from loom.job import Job

logger = logging.getLogger("loom.alerts")

#: A channel is just a callable of ``(kind, run_id, message)``. Raising is
#: allowed — :func:`notify` catches and degrades per channel.
ChannelFn = Callable[[str, str, str], None]


class AlertKind(StrEnum):
    """The alert vocabulary the sentinel fires (see :mod:`loom.sentinel`)."""

    BUDGET = "budget"  # a run tripped its token/$ ceiling (interrupt published)
    STALL = "stall"  # no event for longer than the stall timeout
    ERROR = "error"  # a RunErrored fact landed
    CONFIRMATION = "confirmation"  # a ConfirmationRequested is pending — human needed NOW


#: Desktop urgency per kind — stall is informational, the rest need eyes.
_URGENCY: dict[str, str] = {
    AlertKind.BUDGET.value: "critical",
    AlertKind.ERROR.value: "critical",
    AlertKind.CONFIRMATION.value: "critical",
    AlertKind.STALL.value: "normal",
}

#: Short plain-prose sentences for the voice channel (house rule: <=20 words,
#: no markdown, no run-id ULIDs read aloud — "details in the terminal").
_VOICE_LINES: dict[str, str] = {
    AlertKind.BUDGET.value: "Loom sentinel interrupted a run over budget. Details in the terminal.",
    AlertKind.STALL.value: "A loom run has stalled. Details in the terminal.",
    AlertKind.ERROR.value: "A loom run errored. Details in the terminal.",
    AlertKind.CONFIRMATION.value: "A loom run is waiting for your confirmation.",
}


def _stdout_channel(kind: str, run_id: str, message: str) -> None:
    """One-line alert on stdout — the zero-dependency default."""
    print(f"[loom-sentinel] {kind:12} {run_id}  {message}")


def _log_channel(kind: str, run_id: str, message: str) -> None:
    """Alert via the stdlib logger (``loom.alerts``)."""
    logger.warning("%s %s: %s", kind, run_id, message)


def _notify_send_channel(kind: str, run_id: str, message: str) -> None:
    """Desktop notification via the ``notify-send`` binary."""
    urgency = _URGENCY.get(kind, "normal")
    title = f"loom {kind}: {run_id}"
    argv = ["notify-send", "--app-name", "loom", "--urgency", urgency, title, message]
    subprocess.run(argv, check=False, timeout=5, capture_output=True)  # noqa: S603 - fixed argv, no shell


def _voice_channel(kind: str, run_id: str, message: str) -> None:
    """Speak a short milestone via ``gpuw say`` — best-effort, fire-and-forget.

    The spoken line is a fixed plain-prose sentence per kind (never the raw
    message, which may contain ULIDs/paths that read badly aloud). The process
    is not waited on and its output is discarded — a hang or failure in the
    voice daemon can never block or crash the sentinel.
    """
    spoken = _VOICE_LINES.get(kind, f"Loom sentinel {kind} alert. Details in the terminal.")
    argv = ["gpuw", "say", spoken]
    subprocess.Popen(  # noqa: S603 - fixed argv, no shell; fire-and-forget by design
        argv,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )


def _labjobs_channel(kind: str, run_id: str, message: str) -> None:
    """Surface the alert as a momentary labjobs job (silent no-op if TUI down)."""
    with Job(f"loom sentinel {kind}: {run_id}") as job:
        bar = job.bar("alert", total=1)
        bar.update(1, message=message)


#: The default channel registry. Keys are canonical (underscored) names;
#: :func:`notify` normalizes hyphens so ``notify-send`` selects ``notify_send``.
CHANNELS: dict[str, ChannelFn] = {
    "stdout": _stdout_channel,
    "log": _log_channel,
    "notify_send": _notify_send_channel,
    "voice": _voice_channel,
    "labjobs": _labjobs_channel,
}

DEFAULT_CHANNELS: tuple[str, ...] = ("stdout",)


def _canonical(name: str) -> str:
    return name.strip().lower().replace("-", "_")


def notify(
    kind: AlertKind | str,
    run_id: str,
    message: str,
    *,
    channels: Sequence[str] = DEFAULT_CHANNELS,
    registry: Mapping[str, ChannelFn] | None = None,
) -> list[str]:
    """Deliver an alert on each named channel. Returns the channels that delivered.

    Fail-soft on every axis: an unknown channel name is skipped with a logged
    warning, and a channel that raises is caught, logged, and skipped — the
    caller (the sentinel daemon) can never be crashed by its own alerting.
    ``registry`` overrides the default :data:`CHANNELS` map (tests inject
    recorders here; production leaves it ``None``).
    """
    kind_str = str(kind.value) if isinstance(kind, AlertKind) else str(kind)
    table = CHANNELS if registry is None else registry
    delivered: list[str] = []
    for name in channels:
        canonical = _canonical(name)
        fn = table.get(canonical)
        if fn is None:
            logger.warning("unknown alert channel %r (known: %s)", name, ", ".join(sorted(table)))
            continue
        try:
            fn(kind_str, run_id, message)
        except Exception:
            logger.warning("alert channel %r failed", canonical, exc_info=True)
            continue
        delivered.append(canonical)
    return delivered


@dataclass(frozen=True)
class Notifier:
    """A :func:`notify` partial bound to a configured channel list.

    The sentinel builds one from its config and calls it as
    ``notifier(kind, run_id, message)`` — the injectable seam a test replaces
    with a recording callable.
    """

    channels: tuple[str, ...] = DEFAULT_CHANNELS

    def __call__(self, kind: AlertKind | str, run_id: str, message: str) -> list[str]:
        return notify(kind, run_id, message, channels=self.channels)
