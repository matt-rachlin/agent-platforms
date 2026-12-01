"""``loom bridge`` — the mission bridge's CLI surface (ADR-063).

Mounted by cli.py calling :func:`register` (the wave-1 convention: feature
packages attach their own sub-app, never edit cli.py). Two commands:

- ``loom bridge list`` — the bodies with a reviewed adapter + a lab
  verification posture (the intersection :func:`loom.lab_bridge.build_from_lab`
  exposes).
- ``loom bridge run <body> [key=value ...]`` — run a real deployed body as a
  watchable + steerable Loom run: prints the ``run_id`` up front so ``loom
  watch`` / ``loom dashboard`` can attach while the body executes, and wires
  the command channel so ``loom steer <run_id> interrupt`` (or a
  ``kill_subtree`` from the TUI/MCP surface) stops it via the lab's ADR-026
  kill path. The named-partial verbs (pause/inject/…) are policy-denied with
  an audited ``CommandRejected`` — see :mod:`loom.lab_bridge`.

Job values parse as JSON when they can (``max_tool_calls=4`` → int) and fall
back to the raw string (``slug=exp-046-foo``). ``--json`` supplies a whole job
object; ``key=value`` pairs override it.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import typer


def parse_job(pairs: list[str] | None, json_job: str = "") -> dict[str, Any]:
    """Build the job dict from ``--json`` plus ``key=value`` pairs (pairs win).

    Raises :class:`ValueError` on malformed input (surfaced as exit code 2).
    """
    job: dict[str, Any] = {}
    if json_job.strip():
        try:
            parsed = json.loads(json_job)
        except json.JSONDecodeError as exc:
            raise ValueError(f"--json is not valid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("--json must be a JSON object")
        job.update(parsed)
    for pair in pairs or []:
        key, sep, val = pair.partition("=")
        if not sep or not key:
            raise ValueError(f"job field {pair!r} is not key=value")
        try:
            job[key] = json.loads(val)
        except json.JSONDecodeError:
            job[key] = val
    return job


def register(app: typer.Typer) -> None:
    """Attach the ``loom bridge`` sub-commands to ``app`` (call from cli.py)."""
    import typer as _typer

    from loom import lab_bridge

    bridge_app = _typer.Typer(
        no_args_is_help=True,
        help="Run real lab bodies as watchable + steerable Loom runs (ADR-063).",
    )

    def _require_specs() -> dict[str, Any]:
        if not lab_bridge.lab_available():
            _typer.echo("lab packages not installed — run `uv sync --extra lab-bridge`", err=True)
            raise _typer.Exit(code=1)
        return lab_bridge.build_from_lab()

    @bridge_app.command("list")
    def list_bodies() -> None:
        """List the bridgeable bodies (adapter + lab verification posture)."""
        specs = _require_specs()
        if not specs:
            _typer.echo("(no bridgeable bodies — adapter table and posture map are disjoint)")
            return
        for name in sorted(specs):
            spec = specs[name]
            surface = f"{len(spec.tools)} tools" if spec.tools else "closed-book"
            _typer.echo(
                f"{name:10} posture={spec.verification_posture:9} {surface:12} {spec.description}"
            )

    @bridge_app.command("run")
    def run_body(
        body: str = _typer.Argument(..., help="Bridged body name (see `loom bridge list`)."),
        args: list[str] | None = _typer.Argument(
            None, help="Job fields as key=value (value parsed as JSON when possible)."
        ),
        json_job: str = _typer.Option(
            "", "--json", help="Job dict as a JSON object; key=value pairs override it."
        ),
        steer: bool = _typer.Option(
            True,
            "--steer/--no-steer",
            help="Wire the run's command channel (interrupt / kill_subtree from the "
            "TUI, `loom steer`, or the MCP control surface).",
        ),
    ) -> None:
        """Run a body as a watchable + steerable Loom run; prints run_id first."""
        from ulid import ULID

        from loom.bus import Bus
        from loom.job import Job
        from loom.store import EventStore

        specs = _require_specs()
        spec = specs.get(body)
        if spec is None:
            _typer.echo(
                f"unknown body {body!r}; bridgeable: {', '.join(sorted(specs)) or '(none)'}",
                err=True,
            )
            raise _typer.Exit(code=2)
        try:
            job_input = parse_job(args, json_job)
        except ValueError as exc:
            _typer.echo(str(exc), err=True)
            raise _typer.Exit(code=2) from exc

        bus = Bus()
        store = EventStore(bus=bus)
        store.ensure_schema()
        rid = f"bridge-{ULID()}"

        _typer.echo(f"run_id     = {rid}")
        _typer.echo(f"body       = {spec.name}  posture={spec.verification_posture}")
        _typer.echo(f"bus        = {'up' if bus.enabled else 'down (Postgres-only)'}")
        if steer and bus.enabled:
            _typer.echo(f"steer with : loom steer {rid} interrupt   (or kill_subtree via the TUI)")
        elif steer:
            _typer.echo("steer      : unavailable — bus down, run is observe-only", err=True)
        _typer.echo(f"watch with : loom watch {rid}")

        with Job(f"loom bridge run {body}") as job_ctx:
            bar = job_ctx.bar("run", total=1)
            try:
                result, _ = lab_bridge.run_callable(
                    spec,
                    job_input,
                    store,
                    run_id=rid,
                    bus=bus if steer and bus.enabled else None,
                )
            except KeyError as exc:
                bar.update(1, message="bad input")
                _typer.echo(f"job is missing required field {exc}", err=True)
                raise _typer.Exit(code=2) from exc
            except Exception as exc:  # CLI boundary; the RunErrored fact is already logged
                bar.update(1, message="errored")
                _typer.echo(f"body errored: {type(exc).__name__}: {exc}", err=True)
                raise _typer.Exit(code=1) from exc
            bar.update(1, message="done")

        raw = result.raw if isinstance(result.raw, dict) else {}
        stop = raw.get("stop")
        if stop is not None:
            _typer.echo(f"stop       = {stop}")
        _typer.echo("")
        _typer.echo(result.final)

    app.add_typer(bridge_app, name="bridge")
