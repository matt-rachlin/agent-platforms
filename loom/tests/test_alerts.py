"""Alert channels — payload shape, config selection, and fail-soft behavior.

No real side effects fire: the subprocess-backed channels (``notify-send``,
``gpuw say``) are exercised against a monkeypatched ``loom.alerts.subprocess``,
and the labjobs channel against a monkeypatched ``loom.alerts.Job`` recorder.
"""

from __future__ import annotations

import logging
import subprocess
from typing import ClassVar

import loom.alerts as alerts
from loom.alerts import AlertKind, Notifier, notify


class _RecordedRun:
    """Stand-in for ``subprocess.run`` that records its invocation."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict]] = []  # type: ignore[type-arg]

    def __call__(self, argv, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append((list(argv), kwargs))
        return None


class _RecordedPopen:
    """Stand-in for ``subprocess.Popen`` that records its invocation."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict]] = []  # type: ignore[type-arg]

    def __call__(self, argv, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append((list(argv), kwargs))
        return None


# --------------------------------------------------------------------------- #
# stdout / log channels
# --------------------------------------------------------------------------- #


def test_stdout_channel_prints_kind_run_and_message(capsys) -> None:  # type: ignore[no-untyped-def]
    delivered = notify(AlertKind.BUDGET, "run-42", "over budget", channels=("stdout",))
    assert delivered == ["stdout"]
    out = capsys.readouterr().out
    assert "budget" in out
    assert "run-42" in out
    assert "over budget" in out


def test_log_channel_emits_via_loom_alerts_logger(caplog) -> None:  # type: ignore[no-untyped-def]
    with caplog.at_level(logging.WARNING, logger="loom.alerts"):
        delivered = notify("stall", "run-7", "no event for 400s", channels=("log",))
    assert delivered == ["log"]
    assert any("run-7" in rec.message or "run-7" in rec.getMessage() for rec in caplog.records)


# --------------------------------------------------------------------------- #
# notify-send (desktop) — payload + urgency, subprocess mocked
# --------------------------------------------------------------------------- #


def test_notify_send_payload_and_critical_urgency(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    run = _RecordedRun()
    monkeypatch.setattr(alerts.subprocess, "run", run)
    delivered = notify(AlertKind.BUDGET, "run-1", "tokens over ceiling", channels=("notify_send",))
    assert delivered == ["notify_send"]
    assert len(run.calls) == 1
    argv, kwargs = run.calls[0]
    assert argv[0] == "notify-send"
    assert "loom budget: run-1" in argv  # title
    assert "tokens over ceiling" in argv  # body
    urgency = argv[argv.index("--urgency") + 1]
    assert urgency == "critical"
    assert kwargs["check"] is False
    assert kwargs["timeout"] == 5


def test_notify_send_stall_is_normal_urgency_and_hyphen_alias(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    run = _RecordedRun()
    monkeypatch.setattr(alerts.subprocess, "run", run)
    # config files may say "notify-send"; it selects the notify_send channel
    delivered = notify(AlertKind.STALL, "run-2", "stalled", channels=("notify-send",))
    assert delivered == ["notify_send"]
    argv, _ = run.calls[0]
    assert argv[argv.index("--urgency") + 1] == "normal"


# --------------------------------------------------------------------------- #
# voice (`gpuw say`) — fire-and-forget subprocess, mocked
# --------------------------------------------------------------------------- #


def test_voice_channel_speaks_short_plain_prose(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    popen = _RecordedPopen()
    monkeypatch.setattr(alerts.subprocess, "Popen", popen)
    run_id = "run-01J0ULIDULIDULID"
    delivered = notify(
        AlertKind.CONFIRMATION, run_id, f"awaiting confirmation on {run_id}", channels=("voice",)
    )
    assert delivered == ["voice"]
    argv, kwargs = popen.calls[0]
    assert argv[:2] == ["gpuw", "say"]
    spoken = argv[2]
    assert run_id not in spoken  # never read ULIDs aloud
    assert len(spoken.split()) <= 20  # house rule: short sentence
    # fire-and-forget: output discarded, nothing to block on
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL


# --------------------------------------------------------------------------- #
# labjobs channel — Job recorder, no real TUI
# --------------------------------------------------------------------------- #


def test_labjobs_channel_registers_a_job_with_the_message(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    class FakeBar:
        def __init__(self) -> None:
            self.updates: list[tuple[int | None, str | None]] = []

        def update(self, current=None, message=None):  # type: ignore[no-untyped-def]
            self.updates.append((current, message))

    class FakeJob:
        instances: ClassVar[list[FakeJob]] = []

        def __init__(self, label: str) -> None:
            self.label = label
            self.bars: list[FakeBar] = []
            FakeJob.instances.append(self)

        def __enter__(self):  # type: ignore[no-untyped-def]
            return self

        def __exit__(self, *args):  # type: ignore[no-untyped-def]
            return False

        def bar(self, name, total):  # type: ignore[no-untyped-def]
            b = FakeBar()
            self.bars.append(b)
            return b

    monkeypatch.setattr(alerts, "Job", FakeJob)
    delivered = notify(AlertKind.ERROR, "run-9", "run errored: boom", channels=("labjobs",))
    assert delivered == ["labjobs"]
    job = FakeJob.instances[-1]
    assert "error" in job.label
    assert "run-9" in job.label
    assert job.bars[0].updates == [(1, "run errored: boom")]


# --------------------------------------------------------------------------- #
# fail-soft: broken/unknown channels never raise, others still deliver
# --------------------------------------------------------------------------- #


def test_broken_channel_is_skipped_and_others_deliver(monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    def exploding_run(argv, **kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("desktop bus is gone")

    monkeypatch.setattr(alerts.subprocess, "run", exploding_run)
    delivered = notify(
        AlertKind.BUDGET, "run-3", "still delivered", channels=("notify_send", "stdout")
    )
    assert delivered == ["stdout"]  # notify_send failed soft, stdout still fired
    assert "still delivered" in capsys.readouterr().out


def test_unknown_channel_is_skipped_with_warning(caplog) -> None:  # type: ignore[no-untyped-def]
    with caplog.at_level(logging.WARNING, logger="loom.alerts"):
        delivered = notify(AlertKind.STALL, "run-4", "msg", channels=("carrier-pigeon",))
    assert delivered == []
    assert any("unknown alert channel" in rec.getMessage() for rec in caplog.records)


def test_registry_override_injects_recorder_channels() -> None:
    seen: list[tuple[str, str, str]] = []

    def recorder(kind: str, run_id: str, message: str) -> None:
        seen.append((kind, run_id, message))

    delivered = notify(
        "budget", "run-5", "hello", channels=("custom",), registry={"custom": recorder}
    )
    assert delivered == ["custom"]
    assert seen == [("budget", "run-5", "hello")]


def test_notifier_binds_configured_channels(capsys) -> None:  # type: ignore[no-untyped-def]
    notifier = Notifier(channels=("stdout",))
    delivered = notifier(AlertKind.STALL, "run-6", "bound channels")
    assert delivered == ["stdout"]
    assert "bound channels" in capsys.readouterr().out
