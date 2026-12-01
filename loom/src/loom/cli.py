"""Loom CLI (Slices 0-1).

Slice 0:
``loom demo``  — append 3 fake events to a fresh run, then print replay +
projection (exercises the full store → bus path end-to-end).
``loom tail <run_id>`` — subscribe to the live bus and print events as they
arrive.
``loom init-db`` — create the ``events`` table if absent.

Slice 1:
``loom run <spec>``  — run a registered agent worker end-to-end, every step
appended to the log. ``--stub`` runs offline (scripted LLM); ``--watch`` opens
the live TUI while the worker runs in a background thread.
``loom watch <run_id>`` — attach the TUI to a run (backfill replay + live tail).
``loom demo-worker`` — run the ``echo`` stub worker and print its replay.
"""

from __future__ import annotations

import json
import os
import threading
from typing import TYPE_CHECKING

import typer
from ulid import ULID

from loom import registry
from loom.bus import Bus
from loom.commands import Command, CommandKind, Steering, publish_command
from loom.events import SOURCE_ORCHESTRATOR, Event, EventType, worker_source
from loom.job import Job
from loom.store import EventStore, RunState
from loom.worker import StubLLM, default_stub_script, run_worker

if TYPE_CHECKING:
    from loom.hooks import HookRegistry
    from loom.mcp_host import McpHost
    from loom.skills import Skill

app = typer.Typer(add_completion=False, help="Loom — event-sourced agent platform (Slices 0-2).")

pipeline_app = typer.Typer(
    add_completion=False,
    help="Mode-B: headless containerized agentic pipelines (ADR-065).",
)
app.add_typer(pipeline_app, name="pipeline")

# Wave-1 build-out (2026-07-11): each feature package mounts its own commands via
# a register(app) so it never had to edit this file during the parallel build.
from loom import registry as _registry  # noqa: E402
from loom.fork import register as _register_fork  # noqa: E402
from loom.policy import register as _register_policy  # noqa: E402

_register_fork(app)  # loom replay / fork
_registry.register(app)  # loom registry list / show
_register_policy(app)  # loom policy show

# Wave-2 build-out (2026-07-11): observability + control-plane surface. Same
# register(app) seam — each package owns its commands; this file only mounts.
from loom.bridge_cli import register as _register_bridge  # noqa: E402
from loom.bundle import register as _register_bundle  # noqa: E402
from loom.liveness import register as _register_liveness  # noqa: E402
from loom.query import register as _register_query  # noqa: E402
from loom.sentinel import register as _register_sentinel  # noqa: E402

_register_query(app)  # loom runs / grep  — cross-run discovery + full-text search
_register_bundle(app)  # loom export / import  — portable run bundles (tamper-evident)
_register_liveness(app)  # loom liveness / reap  — stale-run detection + terminal reaping
_register_sentinel(app)  # loom sentinel run / check  — budget-kill + alert daemon
_register_bridge(app)  # loom bridge list / run  — lab-body runs, watchable + killable

# Wave-3 build-out (2026-07-11): browser reach + comparison + external export.
from loom.diff import register as _register_diff  # noqa: E402
from loom.metrics import register as _register_metrics  # noqa: E402
from loom.web import register as _register_web  # noqa: E402

_register_web(app)  # loom web  — browser dashboard + live SSE stream + guarded steer
_register_diff(app)  # loom diff  — run-to-run divergence (request-hash aligned)
_register_metrics(app)  # loom metrics  — pull-based Prometheus/OTel exporter

# Wave-4 build-out (2026-07-11): observability of control itself.
from loom.audit import register as _register_audit  # noqa: E402

_register_audit(app)  # loom audit  — every steering action (accepted + denied), queryable

# Wave-5 build-out (2026-07-11): signed remote control plane. The durable,
# tamper-evident command journal is the always-on surface; the mTLS transport
# rides `loom web --remote` (opt-in) and `loom serve-control`.
from loom.command_journal import register as _register_journal  # noqa: E402

_register_journal(app)  # loom journal [verify]  — durable signed command record


def _print_state(state: RunState) -> None:
    typer.echo("  projection:")
    typer.echo(f"    status         = {state.status.value}")
    typer.echo(f"    agent          = {state.agent}")
    typer.echo(f"    goal           = {state.goal}")
    typer.echo(f"    event_count    = {state.event_count}")
    typer.echo(f"    last_seq       = {state.last_seq}")
    typer.echo(f"    last_action    = {state.last_action}")
    typer.echo(f"    last_observation = {state.last_observation}")
    typer.echo(f"    result         = {state.result!r}")
    typer.echo(f"    messages       = {state.messages}")


@app.command()
def init_db() -> None:
    """Create the events table + indexes (idempotent)."""
    store = EventStore()
    store.ensure_schema()
    typer.echo(f"schema ensured on {store.dsn}")


@app.command()
def demo() -> None:
    """Append RunStarted → ActionProposed → RunFinished, then replay + project."""
    bus = Bus()
    store = EventStore(bus=bus)
    store.ensure_schema()

    run_id = f"demo-{Event.new('x', EventType.RUN_STARTED, 'x').id}"
    typer.echo(f"run_id = {run_id}")
    typer.echo(f"bus enabled = {bus.enabled}")

    e1 = store.append_event(
        Event.new(
            run_id,
            EventType.RUN_STARTED,
            SOURCE_ORCHESTRATOR,
            {"agent": "demo-agent", "goal": "prove the backbone"},
        )
    )
    e2 = store.append_event(
        Event.new(
            run_id,
            EventType.ACTION_PROPOSED,
            worker_source("w1"),
            {"action": "echo", "args": {"text": "hello loom"}},
            caused_by=e1.id,
        )
    )
    store.append_event(
        Event.new(
            run_id,
            EventType.RUN_FINISHED,
            SOURCE_ORCHESTRATOR,
            {"result": "ok"},
            caused_by=e2.id,
        )
    )

    typer.echo("\nreplay:")
    for ev in store.replay(run_id):
        typer.echo(f"  seq={ev.seq} {ev.type.value:16} source={ev.source:14} id={ev.id}")

    typer.echo("")
    _print_state(store.project(run_id))


@app.command()
def tail(
    run_id: str = typer.Argument(..., help="Run whose live stream to follow."),
    from_start: bool = typer.Option(False, "--from-start", help="Replay from the first event."),
) -> None:
    """Subscribe to a run's live event stream and print events as they arrive."""
    bus = Bus()
    if not bus.enabled:
        typer.echo("bus unavailable (Valkey down or unreachable) — nothing to tail", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"tailing loom:events:{run_id} (Ctrl-C to stop)")
    with Job(f"loom tail {run_id}") as job:
        bar = job.bar("events", total=1_000_000)
        seen = 0
        try:
            for _stream_id, ev in bus.subscribe(run_id, last_id="0" if from_start else "$"):
                seen += 1
                bar.update(seen, message=ev.type.value)
                typer.echo(
                    f"seq={ev.seq} {ev.type.value:16} source={ev.source:14} "
                    f"payload={json.dumps(ev.payload, default=str)}"
                )
        except KeyboardInterrupt:  # pragma: no cover - interactive
            typer.echo("\nstopped")


def _load_primitives(
    *, want_skills: bool, want_rm_rf_hook: bool, want_mcp: bool
) -> tuple[list[Skill], HookRegistry | None, McpHost | None]:
    """Assemble the §7 primitives requested at the CLI (skills / hooks / MCP).

    Skills are discovered from the project ``skills/`` dir (+ ``$LOOM_SKILLS_PATH``);
    the hook is the shipped ``rm -rf`` blocker; MCP servers come from
    ``.mcp.json`` / ``$LOOM_MCP_CONFIG`` (an empty config → a no-op host).
    """
    from pathlib import Path

    from loom.hooks import HookRegistry, rm_rf_hook
    from loom.mcp_host import McpHost, load_mcp_config
    from loom.skills import discover_skills, project_skill_dirs

    found: list[Skill] = []
    if want_skills:
        extra = [Path(p) for p in os.environ.get("LOOM_SKILLS_PATH", "").split(os.pathsep) if p]
        found = discover_skills(project_skill_dirs(Path.cwd(), extra=extra))

    hooks: HookRegistry | None = None
    if want_rm_rf_hook:
        hooks = HookRegistry()
        hooks.register(rm_rf_hook())

    mcp_host: McpHost | None = None
    if want_mcp:
        mcp_host = McpHost(load_mcp_config())
    return found, hooks, mcp_host


def _print_replay(store: EventStore, run_id: str) -> None:
    typer.echo("\nreplay:")
    for ev in store.replay(run_id):
        summary = json.dumps(ev.payload, default=str)
        if len(summary) > 80:
            summary = summary[:79] + "…"
        typer.echo(f"  seq={ev.seq:<3} {ev.type.value:20} src={ev.source:14} {summary}")


@app.command()
def run(
    spec_name: str = typer.Argument(..., help="Registered agent spec (e.g. echo, shell)."),
    input: str = typer.Option("Say hello via the shell.", "--input", "-i", help="Task input."),
    stub: bool = typer.Option(False, "--stub", help="Run offline with the scripted StubLLM."),
    watch_ui: bool = typer.Option(
        False, "--watch", help="Open the live TUI while the worker runs in the background."
    ),
    max_turns: int = typer.Option(8, "--max-turns", help="Chat-loop turn cap."),
    skills: bool = typer.Option(
        True, "--skills/--no-skills", help="Discover project skills and inject their L1 metadata."
    ),
    hook_rm_rf: bool = typer.Option(
        False, "--hook-rm-rf", help="Register the PreToolUse hook that blocks `rm -rf`."
    ),
    mcp: bool = typer.Option(
        False, "--mcp", help="Attach MCP servers from .mcp.json / $LOOM_MCP_CONFIG as tools."
    ),
) -> None:
    """Run a registered agent worker end-to-end, event-sourced.

    Skills (``--skills``), a ``PreToolUse`` hook (``--hook-rm-rf``), and MCP
    servers (``--mcp``) are the ground-up §7 primitives — each wires into the
    same chat loop: skills inject L1 text into the system prompt, the hook
    intercepts tool transitions, MCP servers add namespaced tools.
    """
    try:
        spec = registry.get(spec_name)
    except KeyError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc

    bus = Bus()
    store = EventStore(bus=bus)
    store.ensure_schema()
    run_id = f"run-{ULID()}"
    llm = StubLLM(default_stub_script(spec)) if stub else None
    # Wire steering so the run is controllable from another shell / the TUI:
    #   loom steer <run_id> pause|resume|inject|interrupt|approve|deny
    # A confirmation-gated tool (shell_exec) blocks until `loom steer approve`.
    # Resolve the run's policy ($LOOM_POLICY_FILE or the open default) and the
    # signer trust store. A run whose policy sets require_signature=True then
    # rejects any command — even one XADD'd straight to the stream — that isn't
    # validly signed by a trusted signer (audit F1: the signature, not the
    # transport, is the trust anchor). When require_signature is False (the
    # default) the trust store is never consulted, so this is behaviour-neutral.
    from loom.policy import active_policy
    from loom.signing import TrustStore

    run_policy, _policy_src = active_policy()
    steering = Steering.for_run(
        bus, store, run_id, policy=run_policy, trust_store=TrustStore.default()
    )

    found_skills, hooks, mcp_host = _load_primitives(
        want_skills=skills, want_rm_rf_hook=hook_rm_rf, want_mcp=mcp
    )

    typer.echo(f"run_id     = {run_id}")
    typer.echo(f"spec       = {spec.name}  model={'stub' if stub else spec.model_id}")
    typer.echo(f"bus        = {'up' if bus.enabled else 'down (Postgres-only)'}")
    typer.echo(f"skills     = {', '.join(s.name for s in found_skills) or '(none)'}")
    typer.echo(f"hooks      = {'block rm -rf (PreToolUse)' if hook_rm_rf else '(none)'}")
    if mcp_host is not None and mcp_host.enabled:
        typer.echo(
            f"mcp        = {', '.join(m['function']['name'] for m in mcp_host.aggregated_tools()) or '(no tools)'}"
        )
    typer.echo(f"steer with : loom steer {run_id} <pause|resume|inject|interrupt|approve|deny>")
    typer.echo(f"watch with : loom watch {run_id}")

    def _drive() -> RunState:
        with Job(f"loom run {spec.name}") as job:
            bar = job.bar("turns", total=max_turns)

            class _BarSink:
                def append_event(self, event: Event) -> Event:
                    stored = store.append_event(event)
                    if stored.type is EventType.LLM_REQUESTED:
                        bar.update(min(stored.seq, max_turns), message=stored.type.value)
                    return stored

            # The handler and the worker share `store` (via _BarSink → store), so
            # command-derived facts get the same gap-free seq ordering.
            return run_worker(
                spec,
                input,
                _BarSink(),
                llm=llm,
                run_id=run_id,
                max_turns=max_turns,
                steering=steering,
                skills=found_skills or None,
                hooks=hooks,
                mcp_host=mcp_host,
            )

    if watch_ui:
        from loom.tui import WatchApp

        result: dict[str, RunState] = {}

        def _bg() -> None:
            result["state"] = _drive()

        worker_thread = threading.Thread(target=_bg, daemon=True)
        worker_thread.start()
        WatchApp(run_id, store, bus).run()
        worker_thread.join(timeout=5)
        state = result.get("state") or store.project(run_id)
    else:
        state = _drive()

    typer.echo("")
    _print_state(state)
    typer.echo(f"\nfinal status: {state.status.value}")


@app.command()
def steer(
    run_id: str = typer.Argument(..., help="Run to steer."),
    kind: str = typer.Argument(
        ..., help="pause | resume | inject | interrupt | approve | deny | query."
    ),
    message: str = typer.Option("", "--message", "-m", help="Text for an inject command."),
    source: str = typer.Option("human", "--source", help="human | controller."),
    priority: int = typer.Option(0, "--priority", help="Command priority (arbitration)."),
    sign: bool = typer.Option(
        False,
        "--sign",
        help="Ed25519-sign the command with the operator key — required to steer "
        "a run whose policy sets require_signature=True.",
    ),
    signer_name: str = typer.Option(
        "operator", "--signer-name", help="Key name under ~/.config/loom/keys/ to sign with."
    ),
) -> None:
    """Publish a steering command onto a run's command channel (ADR-064 §2).

    This is the seed of the Slice-3 external-controller path: a controller is
    just another command publisher on ``loom:commands:<run_id>``. ``--sign``
    attaches an Ed25519 signature so the command is accepted by a
    signature-required run (and recorded verifiably in the command journal).
    """
    try:
        cmd_kind = CommandKind(kind)
    except ValueError as exc:
        known = ", ".join(k.value for k in CommandKind)
        typer.echo(f"unknown command kind {kind!r}; known: {known}", err=True)
        raise typer.Exit(code=2) from exc
    if source not in {"human", "controller"}:
        typer.echo(f"invalid source {source!r}; expected human|controller", err=True)
        raise typer.Exit(code=2)

    bus = Bus()
    if not bus.enabled:
        typer.echo("bus unavailable (Valkey down) — cannot publish a command", err=True)
        raise typer.Exit(code=1)
    payload = {"message": message} if cmd_kind is CommandKind.INJECT and message else {}
    cmd = Command.new(run_id, cmd_kind, source=source, payload=payload, priority=priority)  # type: ignore[arg-type]
    signer = None
    if sign:
        from loom.signing import load_or_create_signer

        signer = load_or_create_signer(signer_name)
    sid = publish_command(bus, cmd, signer=signer)
    signed_note = f"  signed by {signer_name}" if sign else ""
    typer.echo(
        f"published {cmd_kind.value} → loom:commands:{run_id}  "
        f"(id={cmd.id}, stream={sid}){signed_note}"
    )


@app.command()
def serve_control(
    transport: str = typer.Option("stdio", "--transport", help="stdio | http."),
    port: int = typer.Option(8765, "--port", help="Port for the http transport."),
    host: str = typer.Option("127.0.0.1", "--host", help="Bind host (loopback only this slice)."),
) -> None:
    """Serve the Loom control surface as an MCP server (Slice 3, ADR-064 §3).

    Claude Code (or any MCP client) attaches here and gets the observe tools
    (list_runs / run_state / run_events / pending_confirmation) plus the single
    write path (steer) — the same event+command protocol the human TUI uses,
    privileged only in policy, never in transport. Binds loopback; a remote
    controller (mTLS-over-Tailscale) is Slice-6 hardening.

    Register it with Claude Code via a `.mcp.json` (see the README, Slice 3):

        {"mcpServers": {"loom-control": {
            "command": "uv",
            "args": ["run", "loom", "serve-control"]}}}
    """
    from loom.control_server import serve

    if transport not in {"stdio", "http"}:
        typer.echo(f"unknown transport {transport!r}; expected stdio|http", err=True)
        raise typer.Exit(code=2)
    if transport == "http":
        typer.echo(f"loom control MCP server → http://{host}:{port}/mcp (loopback)", err=True)
    serve(transport=transport, host=host, port=port)


@app.command()
def watch(
    run_id: str = typer.Argument(..., help="Run to attach the TUI to."),
) -> None:
    """Attach the watch TUI to a run: backfill replay + live-tail the bus."""
    from loom.tui import watch as _watch

    _watch(run_id)


@app.command()
def dashboard(
    run_filter: str = typer.Option(
        "", "--run", help="Only show runs whose id contains this substring."
    ),
) -> None:
    """Launch the control-plane dashboard: watch + steer ALL runs from one screen.

    The k9s/kubectl control plane (context-package §5): a run/agent tree, the
    selected run's live stream, a global activity firehose, per-run + roll-up
    meters, and steering keybindings (p/r/i/x/a/d) that publish commands onto the
    same ``loom:commands`` channel Slice 2/3 use. ``loom watch <run_id>`` stays
    the single-run view; this subsumes it with an optional ``--run`` filter.
    """
    from loom.dashboard import dashboard as _dashboard

    _dashboard(run_filter or None)


# ``loom top`` — an alias for ``loom dashboard`` (the k9s muscle-memory name).
@app.command()
def top(
    run_filter: str = typer.Option(
        "", "--run", help="Only show runs whose id contains this substring."
    ),
) -> None:
    """Alias for ``loom dashboard`` — the control-plane TUI."""
    from loom.dashboard import dashboard as _dashboard

    _dashboard(run_filter or None)


@app.command()
def demo_worker(
    input: str = typer.Option("Echo a friendly greeting.", "--input", "-i"),
) -> None:
    """Run the echo stub worker end-to-end (offline) and print its replay."""
    spec = registry.get("echo")
    bus = Bus()
    store = EventStore(bus=bus)
    store.ensure_schema()
    run_id = f"demo-worker-{ULID()}"
    typer.echo(f"run_id = {run_id}  (stub, offline)")

    state = run_worker(spec, input, store, llm=StubLLM(default_stub_script(spec)), run_id=run_id)
    _print_replay(store, run_id)
    typer.echo("")
    _print_state(state)


@pipeline_app.command("list")
def pipeline_list() -> None:
    """List the registered pipelines (name, version, description)."""
    import loom.pipelines  # noqa: F401 - registers the reference pipelines
    from loom.pipeline import registry as pipeline_registry

    specs = pipeline_registry.all()
    if not specs:
        typer.echo("(no pipelines registered)")
        return
    for spec in specs:
        typer.echo(f"{spec.name:24} v{spec.version:8} {spec.description}")


@pipeline_app.command("show")
def pipeline_show(
    name: str = typer.Argument(..., help="Pipeline name."),
    version: str = typer.Option("", "--version", help="Pin a specific version."),
) -> None:
    """Show a pipeline's pinned spec (schemas, agents, models, resources)."""
    import loom.pipelines  # noqa: F401 - registers the reference pipelines
    from loom.pipeline import registry as pipeline_registry

    try:
        spec = pipeline_registry.get(name, version=version or None)
    except (KeyError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(json.dumps(spec.model_dump(), indent=2, default=str))


@pipeline_app.command("new")
def pipeline_new(
    name: str = typer.Argument(..., help="New pipeline name (kebab-case, e.g. my-summarizer)."),
    dir: str = typer.Option(
        "",
        "--dir",
        help="Directory to write into (default: the loom.pipelines package).",
    ),
    register: bool = typer.Option(
        False,
        "--register",
        help="Append the registering import to __init__.py (default: print it, don't mutate).",
    ),
    force: bool = typer.Option(
        False, "--force", help="Overwrite existing files (default: refuse and exit non-zero)."
    ),
) -> None:
    """Scaffold a WORKING minimal pipeline + its pre-registered eval (design gap #12).

    Stamps ``<module>.py`` (a single-stage summarize pipeline) and
    ``<module>_eval.py`` from a template, so ``loom pipeline run <name> --stub``
    and ``loom pipeline eval <name> --stub`` pass out of the box. Refuses to
    overwrite existing files unless ``--force``. By default it prints the one-line
    import to add to ``src/loom/pipelines/__init__.py`` rather than mutating it;
    ``--register`` appends that line for you.
    """
    from pathlib import Path

    from loom.scaffold import InvalidPipelineName, register_line, render_pipeline

    try:
        files = render_pipeline(name)
    except InvalidPipelineName as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc

    if dir:
        target = Path(dir)
    else:
        import loom.pipelines as _pkg

        target = Path(_pkg.__file__).parent
    target.mkdir(parents=True, exist_ok=True)

    paths = {fn: target / fn for fn in files}
    existing = [str(p) for p in paths.values() if p.exists()]
    if existing and not force:
        typer.echo(
            "refusing to overwrite existing file(s): " + ", ".join(existing) + " (use --force)",
            err=True,
        )
        raise typer.Exit(code=1)

    for fn, content in files.items():
        paths[fn].write_text(content)
        typer.echo(f"wrote {paths[fn]}")

    line = register_line(name)
    init_path = target / "__init__.py"
    if register and init_path.exists():
        existing_text = init_path.read_text()
        if line in existing_text:
            typer.echo(f"already registered in {init_path}")
        else:
            with init_path.open("a") as fh:
                fh.write(line + "\n")
            typer.echo(f"registered in {init_path}")
    else:
        typer.echo("")
        typer.echo("To register the pipeline, add this line to src/loom/pipelines/__init__.py:")
        typer.echo(f"    {line}")


@pipeline_app.command("run")
def pipeline_run(
    name: str = typer.Argument(..., help="Registered pipeline name."),
    version: str = typer.Option("", "--version", help="Pin a specific version."),
    stub: bool = typer.Option(
        False, "--stub", help="Run offline with scripted StubLLM agents (no network)."
    ),
    cache: bool = typer.Option(
        False,
        "--cache",
        help="Serve identical LLM requests from the content-addressed cache (no token re-spend).",
    ),
) -> None:
    """Run a pipeline headless: JSON job on stdin → JSON result on stdout.

    Exit codes (ADR-065 §2): 0 ok, 2 bad input, 1 failed/errored, 3
    budget-exceeded. The result JSON (output + artifacts + status + cost +
    run_id + trust) goes to stdout; all diagnostics go to stderr, so stdout is a
    clean machine-parseable result. Artifacts are written to the artifact store
    (``~/outputs/loom/<run_id>/``). The run emits the same event log as an
    interactive run, so it is watchable in ``loom dashboard`` while it executes.
    """
    import sys

    import loom.pipelines  # noqa: F401 - registers the reference pipelines
    from loom.pipeline import PipelineStatus
    from loom.pipeline import registry as pipeline_registry
    from loom.pipeline_run import BadInput, exit_code_for, run_pipeline

    try:
        spec = pipeline_registry.get(name, version=version or None)
    except (KeyError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc

    raw = sys.stdin.read()
    try:
        job_input = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as exc:
        typer.echo(f"invalid JSON on stdin: {exc}", err=True)
        _emit_result_json(
            {"status": PipelineStatus.BAD_INPUT.value, "error": f"invalid JSON: {exc}"}
        )
        raise typer.Exit(code=2) from exc
    if not isinstance(job_input, dict):
        typer.echo("stdin must be a JSON object", err=True)
        _emit_result_json(
            {"status": PipelineStatus.BAD_INPUT.value, "error": "stdin not an object"}
        )
        raise typer.Exit(code=2)

    bus = Bus()
    store = EventStore(bus=bus)
    store.ensure_schema()
    typer.echo(
        f"pipeline={spec.name}@{spec.version}  mode={'stub' if stub else 'live'}  "
        f"bus={'up' if bus.enabled else 'down (Postgres-only)'}",
        err=True,
    )

    with Job(f"loom pipeline run {spec.name}") as job:
        bar = job.bar("pipeline", total=1)
        try:
            result = run_pipeline(spec, job_input, store, bus, stub=stub, use_cache=cache)
        except BadInput as exc:
            typer.echo(f"bad input: {exc}", err=True)
            _emit_result_json({"status": PipelineStatus.BAD_INPUT.value, "error": str(exc)})
            raise typer.Exit(code=2) from exc
        bar.update(1, message=result.status.value)

    typer.echo(
        f"run_id={result.run_id}  status={result.status.value}  trust={result.trust}  "
        f"tokens={result.cost.tokens}  artifacts={len(result.artifacts)}",
        err=True,
    )
    _emit_result_json(result.model_dump())
    code = exit_code_for(result.status)
    if code != 0:
        raise typer.Exit(code=code)


def _emit_result_json(payload: dict[str, object]) -> None:
    """Write the pipeline result JSON to stdout (the machine-parseable surface)."""
    typer.echo(json.dumps(payload, default=str))


@pipeline_app.command("resume")
def pipeline_resume(
    run_id: str = typer.Argument(..., help="run_id of the crashed/interrupted pipeline job."),
    cache: bool = typer.Option(
        True,
        "--cache/--no-cache",
        help="Re-serve identical LLM requests from the original run (the point of resume).",
    ),
) -> None:
    """Resume a crashed pipeline job from its event log (the log IS the checkpoint).

    Re-runs the job on a fresh run linked via ``resumed_from``, with the
    content-addressed cache on by default: stages identical to the original run
    re-serve their LLM turns with no token spend; execution proceeds for real
    from where the original stopped. Tools always re-execute. Same result JSON /
    exit-code taxonomy as ``pipeline run``.
    """
    import loom.pipelines  # noqa: F401 - registers the reference pipelines
    from loom.pipeline import PipelineStatus
    from loom.pipeline_run import exit_code_for, resume_pipeline

    bus = Bus()
    store = EventStore(bus=bus)
    store.ensure_schema()

    with Job(f"loom pipeline resume {run_id}") as job:
        bar = job.bar("pipeline", total=1)
        try:
            result = resume_pipeline(run_id, store, bus, use_cache=cache)
        except (ValueError, KeyError) as exc:
            typer.echo(str(exc), err=True)
            _emit_result_json({"status": PipelineStatus.BAD_INPUT.value, "error": str(exc)})
            raise typer.Exit(code=2) from exc
        bar.update(1, message=result.status.value)

    typer.echo(
        f"run_id={result.run_id}  resumed_from={run_id}  status={result.status.value}  "
        f"trust={result.trust}  tokens={result.cost.tokens}  artifacts={len(result.artifacts)}",
        err=True,
    )
    _emit_result_json(result.model_dump())
    code = exit_code_for(result.status)
    if code != 0:
        raise typer.Exit(code=code)


@pipeline_app.command("serve")
def pipeline_serve(
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Bind host. Loopback by default; a non-loopback bind is an "
        "explicit operator choice (exposes the job endpoint on the network).",
    ),
    port: int = typer.Option(8177, "--port", help="Bind port."),
    max_concurrent: int = typer.Option(
        2, "--max-concurrent", help="Max pipeline jobs running at once (pool width)."
    ),
    max_queue: int = typer.Option(
        16, "--max-queue", help="Max jobs queued+running before POST /jobs sheds load with 429."
    ),
    stub: bool = typer.Option(
        False, "--stub", help="Force every job offline (scripted StubLLM) — for tests/demos."
    ),
) -> None:
    """Serve pipelines as a long-lived HTTP job server (ADR-065 §2, Mode-B gap #9).

    The deployed-container counterpart to the one-shot ``pipeline run``: instead of
    one job on stdin then exit, this accepts jobs continuously over its lifetime.
    ``POST /jobs`` submits a job and returns a ``job_id`` immediately (202);
    ``GET /jobs/<job_id>`` polls its state/result; ``GET /healthz`` reports
    liveness + registered pipelines. Each job is an ordinary ``run_pipeline`` call,
    so it emits the same event log — watchable in ``loom dashboard`` and resumable
    via ``loom pipeline resume``. Load beyond ``--max-queue`` is shed with 429.
    Binds loopback unless ``--host`` is set otherwise. Ctrl-C shuts down cleanly.
    """
    from loom.serve import build_server

    server = build_server(
        host=host, port=port, max_concurrent=max_concurrent, max_queue=max_queue, stub=stub
    )
    bound_host, bound_port = server.address
    from loom.pipeline import registry as pipeline_registry

    typer.echo(
        f"loom pipeline serve → http://{bound_host}:{bound_port}  "
        f"(max_concurrent={max_concurrent}, max_queue={max_queue}, "
        f"mode={'stub' if stub else 'live'}, bus={'up' if server.bus_enabled else 'down'})",
        err=True,
    )
    typer.echo(f"pipelines: {', '.join(pipeline_registry.names()) or '(none)'}", err=True)
    typer.echo("POST /jobs  |  GET /jobs/<id>  |  GET /healthz   (Ctrl-C to stop)", err=True)

    import time

    with Job("loom pipeline serve") as job:
        bar = job.bar("uptime", total=1_000_000)
        # serve_forever runs on a background thread so this thread can tick the
        # labjobs heartbeat each second and catch Ctrl-C cleanly.
        server.start_background()
        heartbeat = 0
        try:
            while True:
                time.sleep(1.0)
                heartbeat += 1
                bar.update(heartbeat, message="serving")
        except KeyboardInterrupt:  # pragma: no cover - interactive
            typer.echo("\nshutting down …", err=True)
        finally:
            server.shutdown()


@pipeline_app.command("eval")
def pipeline_eval(
    name: str = typer.Argument(..., help="Pipeline whose pre-registered eval suite to run."),
    seeds: int = typer.Option(
        8, "--seeds", help="Seeds per case (reliability N; pass^k needs >=k)."
    ),
    judge: str = typer.Option(
        "", "--judge", help="Judge model id (cross-family with the synthesis model). Live judge."
    ),
    stub: bool = typer.Option(
        False,
        "--stub",
        help="Offline: stub pipeline + StubJudge (no network). NOT certification-grade.",
    ),
) -> None:
    """Run a pipeline's pre-registered eval suite → report + verdict (ADR-065 §5).

    Runs the frozen case set x ``--seeds`` seeds, applies the deterministic +
    judge checks, aggregates with bootstrap CIs and a pass^k reliability stat,
    grades against the suite's gates, and prints the verdict. Exit 0 if
    **CERTIFIED**, else 1 (NOT-CERTIFIED / INCONCLUSIVE). ``--stub`` runs the
    whole thing offline (StubJudge) — a smoke path, explicitly not a
    certification (the judge is not cross-family). A real certification passes a
    ``--judge`` model of a different family than the pipeline's synthesis model.
    """
    import loom.pipelines  # noqa: F401 - registers the reference pipelines + eval suites
    from loom.artifacts import default_artifact_root
    from loom.eval import (
        DEFAULT_JUDGE_MODEL,
        Judge,
        LiteLLMJudge,
        StubJudge,
        Verdict,
        resolve_suite,
        run_eval,
    )
    from loom.pipeline import registry as pipeline_registry

    try:
        suite = resolve_suite(name)
    except KeyError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc

    the_judge: Judge
    if judge:
        the_judge = LiteLLMJudge(model=judge)
    elif stub:
        the_judge = StubJudge()
    else:
        the_judge = LiteLLMJudge(model=DEFAULT_JUDGE_MODEL)

    bus = Bus()
    store = EventStore(bus=bus)
    store.ensure_schema()
    eval_root = default_artifact_root() / f"eval-{ULID()}"
    typer.echo(
        f"eval suite: {suite.pipeline_name}@{suite.version}  cases={len(suite.cases)}  "
        f"seeds={seeds}  judge={the_judge.model}  mode={'stub' if stub else 'live'}",
        err=True,
    )

    total = len(suite.cases) * seeds
    with Job(f"loom pipeline eval {name}") as job:
        bar = job.bar("cells", total=max(total, 1))

        def _progress(done: int, total_: int, label: str) -> None:
            bar.update(done, message=label)

        report = run_eval(
            suite,
            pipeline_registry,
            store,
            seeds=seeds,
            judge=the_judge,
            stub=stub,
            artifact_root=eval_root,
            progress=_progress,
        )

    _print_eval_report(report)
    if report.verdict is not Verdict.CERTIFIED:
        raise typer.Exit(code=1)


def _print_eval_report(report: object) -> None:
    """Render an :class:`loom.eval.EvalReport` (verdict, per-case, aggregate, gates)."""
    from loom.eval import EvalReport

    assert isinstance(report, EvalReport)
    typer.echo("")
    typer.echo(f"=== eval: {report.pipeline_name}@{report.version} (seeds={report.seeds}) ===")
    typer.echo(f"judge      : {report.judge_model}")
    typer.echo(f"judge note : {report.judge_note}")
    typer.echo("")
    typer.echo("per-case:")
    for c in report.cases:
        jm = f"{c.judge_mean:.2f}" if c.judge_mean is not None else "n/a"
        phk = f"{c.pass_hat_k:.3f}" if c.pass_hat_k is not None else "n/a (insufficient seeds)"
        typer.echo(
            f"  {c.name:28} det={c.deterministic_pass_rate:.2f} "
            f"CI[{c.det_ci_lo:.2f},{c.det_ci_hi:.2f}]  judge={jm}  "
            f"pass^{c.reliability_k}={phk}"
        )
    a = report.aggregate
    typer.echo("")
    typer.echo("aggregate:")
    typer.echo(
        f"  deterministic pass rate = {a.deterministic_pass_rate:.3f} "
        f"95% CI [{a.det_ci_lo:.3f}, {a.det_ci_hi:.3f}]  (n_cells={a.n_cells})"
    )
    if a.mean_judge_score is not None:
        typer.echo(
            f"  mean judge score        = {a.mean_judge_score:.3f} "
            f"95% CI [{a.judge_ci_lo:.3f}, {a.judge_ci_hi:.3f}]"
        )
    if a.mean_pass_hat_k is not None:
        typer.echo(f"  mean pass^k reliability  = {a.mean_pass_hat_k:.3f}")
    typer.echo("")
    typer.echo("gates:")
    for g in report.gates:
        mark = "PASS" if g.passed else "FAIL"
        obs = f"{g.observed:.3f}" if g.observed is not None else "n/a"
        typer.echo(f"  [{mark}] {g.name:32} threshold>={g.threshold:.3f} observed={obs}  {g.note}")
    typer.echo("")
    typer.echo(f"trust: observed={report.observed_trust}  ceiling={report.trust_ceiling}")
    typer.echo(f"  {report.trust_note}")
    typer.echo("")
    typer.echo(f"VERDICT: {report.verdict.value}")


@pipeline_app.command("build")
def pipeline_build(
    pipeline: str = typer.Option(
        "context-package-gen", "--pipeline", help="Pipeline to bake into the per-pipeline image."
    ),
    tag: str = typer.Option("dev", "--tag", help="Image tag (loom-pipeline-<name>:<tag>)."),
    runtime_image: str = typer.Option(
        "loom-runtime:dev", "--runtime-tag", help="Base runtime image tag."
    ),
    runtime_only: bool = typer.Option(
        False, "--runtime-only", help="Build only the base runtime image, not the per-pipeline one."
    ),
    skip_runtime: bool = typer.Option(
        False, "--skip-runtime", help="Skip the runtime build (reuse an existing runtime image)."
    ),
    context: str = typer.Option(
        ".", "--context", help="Build context dir (must hold pyproject.toml/uv.lock/src)."
    ),
) -> None:
    """Build the loom runtime image and a per-pipeline image (wraps ``podman build``).

    ``loom pipeline build`` → builds ``loom-runtime:dev`` then
    ``loom-pipeline-context-package-gen:dev``. Secrets are never baked; config is
    injected at run (see ``loom pipeline run-container`` / containers/README.md).
    Run from the repo root so the build context holds pyproject.toml/uv.lock/src.
    """
    from loom.container import podman_build_pipeline, podman_build_runtime

    if not skip_runtime:
        typer.echo(f"building runtime image {runtime_image} …", err=True)
        code = podman_build_runtime(image=runtime_image, context=context)
        if code != 0:
            raise typer.Exit(code=code)
    if runtime_only:
        return
    image = f"loom-pipeline-{pipeline}:{tag}"
    typer.echo(f"building pipeline image {image} …", err=True)
    code = podman_build_pipeline(
        pipeline=pipeline, tag=tag, runtime_image=runtime_image, context=context
    )
    if code != 0:
        raise typer.Exit(code=code)
    typer.echo(f"built {image}", err=True)


@pipeline_app.command("run-container")
def pipeline_run_container(
    pipeline: str = typer.Option(
        "context-package-gen", "--pipeline", help="Pipeline image to run (loom-pipeline-<name>)."
    ),
    tag: str = typer.Option("dev", "--tag", help="Image tag."),
    image: str = typer.Option("", "--image", help="Full image ref (overrides --pipeline/--tag)."),
    env_file: str = typer.Option(
        "containers/loom.env", "--env-file", help="Env file with the injected DSN/route/keys."
    ),
    volume: str = typer.Option(
        "", "--volume", "-v", help="Artifact bind mount (default ~/outputs/loom:/outputs:z)."
    ),
    network: str = typer.Option(
        "", "--network", help="podman --network (e.g. host for the loopback litellm path)."
    ),
    userns: str = typer.Option(
        "keep-id:uid=10001,gid=10001",
        "--userns",
        help="User-namespace map so the container writes the host bind mount.",
    ),
    stub: bool = typer.Option(
        False, "--stub", help="Pass --stub to the in-container pipeline (offline, no network)."
    ),
) -> None:
    """Run a per-pipeline container headless: host stdin → container → host stdout.

    Wraps ``podman run`` — injects the env file (never-baked config), bind-mounts
    ``~/outputs/loom`` onto ``/outputs`` so artifacts land on the host, and pipes
    this process's stdin/stdout straight through. The run connects to the HOST's
    Postgres+Valkey (per the env file), so it is watchable in ``loom dashboard``
    while it executes. Exit code is the pipeline taxonomy propagated through podman.
    """
    import sys
    from pathlib import Path

    from loom.container import CONTAINER_ARTIFACT_ROOT, podman_run_pipeline
    from loom.container import pipeline_image_tag as _tag

    ref = image or _tag(pipeline, tag)
    vol = volume or f"{Path('~/outputs/loom').expanduser()}:{CONTAINER_ARTIFACT_ROOT}:z"
    extra = ["--stub"] if stub else None
    code = podman_run_pipeline(
        ref,
        env_file=env_file or None,
        volume=vol,
        network=network or None,
        userns=userns or None,
        extra_args=extra,
        stdin=sys.stdin.buffer,
        stdout=sys.stdout.buffer,
    )
    if code != 0:
        raise typer.Exit(code=code)


if __name__ == "__main__":  # pragma: no cover
    app()
