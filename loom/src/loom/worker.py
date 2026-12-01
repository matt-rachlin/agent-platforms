"""One event-sourced agent worker — the Slice-1 vertical slice.

:func:`run_worker` runs the iterate-until-no-tool-calls chat loop from the
context package (§7) with **every step appended to the event log** (store →
commit → bus), so the whole run is watchable live and replayable after. This is
the ADR-063 callable-agent spec in its minimal form: an :class:`AgentSpec`
(name + system prompt + tool names + model id) turned into a run.

Event sequence per run::

    RunStarted
    ├─ turn: LLMRequested → (call model) → LLMResponded
    │        ├─ tool calls?  for each:
    │        │     ActionProposed → ToolRequested → (dispatch)
    │        │       → ToolResponded → ActionExecuted → ObservationReceived
    │        └─ no tool calls: MessageEmitted → RunFinished
    └─ (max_turns hit) → RunErrored

``LLMRequested``/``ToolRequested`` are content-addressed (``request_hash`` from
the payload); the matching ``LLMResponded``/``ToolResponded`` carry that same
hash back, so a replay can serve cached responses without re-spending tokens.

Content-addressed cache-serve (opt-in ``use_cache=True``): when a turn's
``LLMRequested`` hash matches a prior ``LLMResponded`` in the store
(:meth:`~loom.store.EventStore.find_cached_response`), the model call is skipped
and the prior response is served — reconstructed in FULL via
:func:`llm_result_from_payload` (content **and** ``tool_calls``, see the
``tool_calls``-enrichment note below) and re-emitted as an ``LLMResponded``
marked ``cached: True`` with its ``cache_source_run``, so the log stays the
complete source of truth. Default is off — behavior is byte-for-byte unchanged.

SAFETY BOUNDARY — cache-serve is for ``LLMResponded`` ONLY. Tool responses and
observations (``ToolResponded``/``ObservationReceived``) are NEVER served from
cache: a tool has side effects / non-deterministic output (``shell_exec`` of
``date``, reading a mutable file), so on a cache hit the LLM turn is served but
the reconstructed tool calls STILL dispatch for real — the tool re-executes and
its fresh observation is recorded. There is deliberately no tool caching.

``LLMResponded`` payloads carry ``tool_calls`` (serialized ``{id, name,
arguments}``) additively, because a turn's tool calls otherwise live only on the
assistant-message append + the later ``ToolRequested`` events — so caching
``{model, text}`` alone could not reconstruct a tool-call turn and a cache hit
would silently drop it. Missing ``tool_calls`` (old events) replays as ``()``.

The LLM client is pluggable: :class:`LiteLLMClient` hits the lab litellm proxy;
:class:`StubLLM` returns a scripted tool-call-then-final sequence so tests and
offline ``loom run --stub`` need no network. Tools are dispatched through a
direct ``name → Tool`` registry (:data:`TOOLS`); a real MCP client slots into
the same seam in a later slice.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from ulid import ULID

from loom.compaction import (
    CompactionConfig,
    Summarizer,
    compact_context,
    context_tokens,
    effective_history,
)
from loom.events import Event, EventType, worker_source
from loom.hooks import (
    Block,
    HookEvent,
    post_tool_use_payload,
    pre_tool_use_payload,
    session_start_payload,
    stop_payload,
    user_prompt_submit_payload,
)
from loom.skills import inject_skill_metadata
from loom.store import RunState, RunStatus, RunSummary, project, summarize_run

if TYPE_CHECKING:
    from loom.commands import FactStore, Steering
    from loom.hooks import HookRegistry
    from loom.mcp_host import McpHost
    from loom.skills import Skill

# --------------------------------------------------------------------------- #
# Agent spec (ADR-063, minimal form)
# --------------------------------------------------------------------------- #

#: Sentinel ``model_id`` selecting the offline scripted :class:`StubLLM`.
STUB_MODEL = "stub"

DEFAULT_MODEL = "qwen3-4b"


@dataclass(frozen=True)
class AgentSpec:
    """A callable agent: name, system prompt, tool names, model id.

    ``tools`` are names into the :data:`TOOLS` registry (a stand-in for the MCP
    tool namespace). ``model_id == "stub"`` runs the deterministic scripted LLM.
    Frozen + hashable so specs can live in a registry and be cheaply compared.
    """

    name: str
    system_prompt: str
    tools: tuple[str, ...] = ()
    model_id: str = DEFAULT_MODEL
    #: Tool names this spec forces through the confirmation gate on top of any
    #: tool whose :attr:`Tool.requires_confirmation` is set. Empty by default.
    confirm_tools: tuple[str, ...] = ()

    def tool_schemas(self) -> list[dict[str, Any]]:
        """OpenAI ``tools`` array for this spec's declared tools."""
        return [TOOLS[name].schema() for name in self.tools if name in TOOLS]

    def requires_confirmation(self, name: str) -> bool:
        """Whether tool ``name`` is confirmation-gated for this agent (ADR-064).

        A tool is gated if the spec names it in :attr:`confirm_tools` or the
        registered :class:`Tool` sets :attr:`Tool.requires_confirmation`
        (``shell_exec`` is gated by default in this slice).
        """
        if name in self.confirm_tools:
            return True
        tool = TOOLS.get(name)
        return bool(tool and tool.requires_confirmation)


# --------------------------------------------------------------------------- #
# Tools — direct dispatch registry (MCP client slots in here later)
# --------------------------------------------------------------------------- #

#: Hard caps so a tool call can never wedge or flood the run.
SHELL_TIMEOUT_S = 10.0
TOOL_OUTPUT_CAP = 4000


@dataclass(frozen=True)
class Tool:
    """A directly-dispatchable tool: JSON-schema params + a ``dict -> str`` fn.

    ``requires_confirmation`` marks a tool as human-in-the-loop: a steered run
    emits ``ConfirmationRequested`` and blocks for an explicit ``approve`` before
    dispatch (ADR-064 §6). The authz check in :func:`dispatch_tool` still runs
    *after* an approval — confirmation gates, it does not authorize.
    """

    name: str
    description: str
    parameters: dict[str, Any]
    func: Any  # Callable[[dict[str, Any]], str]; kept Any for the frozen dataclass
    requires_confirmation: bool = False

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def _cap(text: str) -> str:
    if len(text) <= TOOL_OUTPUT_CAP:
        return text
    return text[:TOOL_OUTPUT_CAP] + f"\n…[truncated {len(text) - TOOL_OUTPUT_CAP} chars]"


def _shell_exec(args: dict[str, Any]) -> str:
    """Run a bounded shell command; return combined stdout+stderr (capped).

    Deliberately an agent shell tool — bounded by a timeout and an output cap.
    (ADR-013 side-effect gating lands in Slice 2; Slice 1 is observe-only.)
    """
    command = str(args.get("command", "")).strip()
    if not command:
        return "[shell_exec error: empty command]"
    try:
        proc = subprocess.run(  # noqa: S602 - intentional agent shell tool, bounded
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=SHELL_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"[shell_exec timeout after {SHELL_TIMEOUT_S}s]"
    out = proc.stdout + (("\n" + proc.stderr) if proc.stderr else "")
    return _cap(out.strip()) or f"[exit {proc.returncode}, no output]"


def _read_file(args: dict[str, Any]) -> str:
    """Read a UTF-8 text file (capped). Deterministic, no side effects."""
    path = str(args.get("path", "")).strip()
    if not path:
        return "[read_file error: empty path]"
    try:
        return _cap(Path(path).read_text(encoding="utf-8", errors="replace"))
    except OSError as exc:
        return f"[read_file error: {exc}]"


TOOLS: dict[str, Tool] = {
    "shell_exec": Tool(
        name="shell_exec",
        description="Run a shell command and return its combined stdout/stderr.",
        parameters={
            "type": "object",
            "properties": {"command": {"type": "string", "description": "shell command"}},
            "required": ["command"],
        },
        func=_shell_exec,
        requires_confirmation=True,  # human-in-the-loop by default this slice (ADR-064)
    ),
    "read_file": Tool(
        name="read_file",
        description="Read a text file from disk and return its contents.",
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string", "description": "absolute file path"}},
            "required": ["path"],
        },
        func=_read_file,
    ),
}


def dispatch_tool(name: str, args: dict[str, Any], allowed: Sequence[str]) -> str:
    """Dispatch a tool by name, honoring the spec's declared toolset.

    An undeclared or unknown tool returns an error string fed back to the model
    rather than raising — the loop stays alive and observable.
    """
    if name not in allowed:
        return f"[tool '{name}' not permitted for this agent]"
    tool = TOOLS.get(name)
    if tool is None:
        return f"[unknown tool '{name}']"
    try:
        return str(tool.func(args))
    except Exception as exc:  # pragma: no cover - defensive; tool bugs shouldn't kill the run
        return f"[tool '{name}' raised: {exc}]"


# --------------------------------------------------------------------------- #
# LLM clients
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class LLMResult:
    content: str
    tool_calls: tuple[ToolCall, ...] = ()


def serialize_tool_calls(tool_calls: tuple[ToolCall, ...]) -> list[dict[str, Any]]:
    """Serialize a turn's tool calls for the ``LLMResponded`` payload.

    ``tuple[ToolCall, …] → [{id, name, arguments}, …]`` — the additive field that
    lets the content-addressed cache reconstruct a tool-call turn in full.
    """
    return [{"id": tc.id, "name": tc.name, "arguments": tc.arguments} for tc in tool_calls]


def llm_result_from_payload(payload: dict[str, Any]) -> LLMResult:
    """Reconstruct an :class:`LLMResult` from a stored ``LLMResponded`` payload.

    Replay-safe: a payload with no ``tool_calls`` key (an event predating the
    enrichment) reconstructs to an empty tuple, never raising. This is what a
    cache hit uses to serve the FULL prior turn (content + tool calls).
    """
    raw = payload.get("tool_calls") or ()
    calls = tuple(
        ToolCall(id=str(tc["id"]), name=str(tc["name"]), arguments=dict(tc.get("arguments") or {}))
        for tc in raw
    )
    return LLMResult(content=str(payload.get("text", "")), tool_calls=calls)


@runtime_checkable
class LLMClient(Protocol):
    """A synchronous OpenAI-shaped chat completion."""

    def complete(
        self, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResult: ...


@dataclass
class StubLLM:
    """Deterministic scripted client — returns ``script`` responses in order.

    After the script is exhausted it repeats the last entry (which should be a
    tool-free final message) so a loop can always terminate.
    """

    script: list[LLMResult]
    calls: int = 0

    def complete(
        self, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResult:
        idx = min(self.calls, len(self.script) - 1)
        self.calls += 1
        return self.script[idx]


LITELLM_BASE_URL = os.environ.get("LOOM_LITELLM_URL", "http://127.0.0.1:4000")
LITELLM_KEY_FILE = "/data/lab/services/litellm-master-key"


def litellm_key() -> str | None:
    """litellm master key from ``LITELLM_MASTER_KEY`` or the lab key file."""
    key = os.environ.get("LITELLM_MASTER_KEY")
    if key:
        return key.strip() or None
    try:
        return Path(LITELLM_KEY_FILE).read_text().strip() or None
    except OSError:
        return None


@dataclass
class LiteLLMClient:
    """OpenAI-compatible client for the lab litellm proxy (:4000)."""

    base_url: str = LITELLM_BASE_URL
    api_key: str | None = None
    timeout: float = 120.0

    def _headers(self) -> dict[str, str]:
        key = self.api_key or litellm_key()
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def complete(
        self, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResult:
        import httpx

        payload: dict[str, Any] = {"model": model, "messages": messages}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        resp = httpx.post(
            f"{self.base_url}/v1/chat/completions",
            json=payload,
            headers=self._headers(),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        msg = resp.json()["choices"][0]["message"]
        calls: list[ToolCall] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc["function"]
            try:
                parsed = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                parsed = {"_raw": fn.get("arguments")}
            calls.append(ToolCall(id=tc.get("id", str(ULID())), name=fn["name"], arguments=parsed))
        return LLMResult(content=msg.get("content") or "", tool_calls=tuple(calls))


def make_llm(spec: AgentSpec) -> LLMClient:
    """Build the client for ``spec`` — scripted stub or the live litellm proxy."""
    if spec.model_id == STUB_MODEL:
        return StubLLM(default_stub_script(spec))
    return LiteLLMClient()


def default_stub_script(spec: AgentSpec) -> list[LLMResult]:
    """A canned tool-call-then-final script for offline demos of ``spec``.

    If the spec has a tool, step 1 calls it with a deterministic demo arg and
    step 2 emits a final message; a tool-free spec just emits a final message.
    """
    if spec.tools:
        tool = spec.tools[0]
        demo_args = {
            "shell_exec": {"command": "echo hello from loom"},
            "read_file": {"path": __file__},
        }
        args = demo_args.get(tool, {})
        return [
            LLMResult(content="", tool_calls=(ToolCall(id="call-1", name=tool, arguments=args),)),
            LLMResult(content=f"Done — I ran {tool} and observed its output."),
        ]
    return [LLMResult(content=f"Hello from {spec.name} (stub, no tools).")]


# --------------------------------------------------------------------------- #
# Sink protocol — the store, or an in-memory list for offline tests
# --------------------------------------------------------------------------- #


@runtime_checkable
class RunSink(Protocol):
    """Anything the worker can append events to. :class:`EventStore` satisfies it."""

    def append_event(self, event: Event) -> Event: ...


@runtime_checkable
class ResponseCache(Protocol):
    """Optional cache-serve capability a sink may add on top of :class:`RunSink`.

    :class:`~loom.store.EventStore` implements it (content-addressed lookup over
    the ``request_hash`` index). A sink without it — e.g. :class:`ListSink` —
    degrades cleanly to no cache: the worker's ``isinstance(store, ResponseCache)``
    guard simply falls through to the normal model call.
    """

    def find_cached_response(self, request_hash: str) -> Event | None: ...


@dataclass
class ListSink:
    """In-memory sink assigning gap-free seqs — no Postgres, for unit tests.

    Also implements ``replay`` so it satisfies :class:`loom.commands.FactStore`:
    the command handler's confirmation policy runs the identical code path
    offline that it runs against Postgres.
    """

    events: list[Event] = field(default_factory=list)

    def append_event(self, event: Event) -> Event:
        stored = event.with_seq(len(self.events))
        self.events.append(stored)
        return stored

    def replay(self, run_id: str) -> list[Event]:
        return [e for e in self.events if e.run_id == run_id]

    def list_runs(self, limit: int = 20) -> list[RunSummary]:
        """Recent runs as summaries — the offline twin of ``EventStore.list_runs``.

        Lets the Slice-3 control surface (:mod:`loom.control_server`) run against
        a ``ListSink`` in tests the exact way it runs against Postgres.
        """
        seen: dict[str, None] = {}
        for e in self.events:
            seen[e.run_id] = None  # preserves first-seen order; dedup run ids
        run_ids = list(seen)
        summaries = [summarize_run(rid, self.replay(rid)) for rid in run_ids]
        summaries.sort(key=lambda s: s.updated_at or datetime.min.replace(tzinfo=UTC), reverse=True)
        return summaries[:limit]


# --------------------------------------------------------------------------- #
# The worker
# --------------------------------------------------------------------------- #

DEFAULT_MAX_TURNS = 8


#: Signature of the per-event emit closure shared by run/resume.
_Emit = Any  # Callable[..., Event]; kept loose to avoid a heavy Protocol here


def run_worker(
    spec: AgentSpec,
    input: str,
    store: RunSink,
    *,
    emit_via_store: bool = True,
    llm: LLMClient | None = None,
    run_id: str | None = None,
    worker_id: str | None = None,
    max_turns: int = DEFAULT_MAX_TURNS,
    steering: Steering | None = None,
    unattended_confirm: Literal["deny", "allow"] = "deny",
    hooks: HookRegistry | None = None,
    skills: list[Skill] | None = None,
    mcp_host: McpHost | None = None,
    use_cache: bool = False,
    compaction: CompactionConfig | None = None,
) -> RunState:
    """Run ``spec`` on ``input``, appending every step to ``store``.

    Returns the projected :class:`RunState`. With ``emit_via_store=True`` (the
    default) each event is persisted + published via ``store.append_event``;
    with ``emit_via_store=False`` events are folded in-process only (no
    persistence, no bus) — a dry run for tests that assert the sequence without
    a live store.

    Pass ``steering`` (a :class:`loom.commands.Steering` bound to the *same*
    store) to make the run controllable: pause/resume/inject/interrupt are
    drained at each turn and tool-call boundary, and confirmation-gated tools
    block for an explicit approve. With ``steering=None`` the loop is exactly the
    Slice-1 loop (no yield points, no confirmation gate) — the callable-agent
    contract the earlier tests pin.

    The three platform primitives thread through the same loop (context-package
    §7 — *skills inject text, MCP injects tools, hooks intercept transitions*):

    - ``skills`` — discovered :class:`~loom.skills.Skill` list; their L1 metadata
      is injected into the system prompt (the model reads L2/L3 on demand).
    - ``hooks`` — a :class:`~loom.hooks.HookRegistry`. ``SessionStart`` fires at
      run start (its ``additionalContext`` merges into the system prompt);
      ``UserPromptSubmit`` fires on ``input``; ``PreToolUse``/``PostToolUse`` fire
      around every tool dispatch; ``Stop`` fires at finish.
    - ``mcp_host`` — an :class:`~loom.mcp_host.McpHost`; its aggregated tools join
      the tool list handed to the model and route through the same hooks.

    ``compaction`` (Slice 6, default ``None`` = off) makes long runs survive the
    model window: before each model call the loop checks the live context
    against ``compaction.ceiling()`` and, when over it, swaps the live prompt
    for the ``1 summary + recent tail`` view from
    :func:`loom.compaction.compact_context`, emitting a ``Compacted`` fact. The
    log is never mutated — the full history stays on disk.
    """
    run_id = run_id or f"run-{ULID()}"
    worker_id = worker_id or spec.name
    source = worker_source(worker_id)
    client = llm if llm is not None else make_llm(spec)
    emitted: list[Event] = []
    emit = _make_emit(run_id, source, store, emitted, emit_via_store=emit_via_store)
    if steering is not None:
        steering.on_fact = emitted.append

    started = emit(EventType.RUN_STARTED, {"agent": spec.name, "goal": input})

    # Skills inject L1 metadata; the SessionStart hook may inject more context.
    system_prompt = spec.system_prompt
    if skills:
        system_prompt = inject_skill_metadata(system_prompt, skills)
    prompt_context: list[str] = []
    if hooks is not None:
        try:
            ss = hooks.fire(
                HookEvent.SESSION_START, session_start_payload(spec.name, run_id=run_id)
            )
            if ss.additional_context:
                system_prompt = f"{system_prompt}\n\n{ss.additional_context}"
            up = hooks.fire(
                HookEvent.USER_PROMPT_SUBMIT, user_prompt_submit_payload(input, run_id=run_id)
            )
            if up.additional_context:
                prompt_context.append(up.additional_context)
        except Block as blk:
            emit(
                EventType.RUN_ERRORED,
                {"error": f"blocked at {blk.event.value} by hook {blk.hook}: {blk.reason}"},
                caused_by=started.id,
            )
            return project(emitted)

    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    for ctx in prompt_context:
        messages.append({"role": "system", "content": f"[hook context] {ctx}"})
    messages.append({"role": "user", "content": input})

    state = _chat_loop(
        spec,
        messages,
        client,
        emit,
        emitted,
        started,
        store=store,
        max_turns=max_turns,
        steering=steering,
        unattended_confirm=unattended_confirm,
        hooks=hooks,
        mcp_host=mcp_host,
        run_id=run_id,
        worker_id=worker_id,
        use_cache=use_cache,
        compaction=compaction,
    )
    _fire_stop(hooks, run_id, state)
    return state


def _fire_stop(hooks: HookRegistry | None, run_id: str, state: RunState) -> None:
    """Fire the ``Stop`` hook at finish; a block on Stop can't un-finish a run."""
    if hooks is None:
        return
    with contextlib.suppress(Block):
        hooks.fire(HookEvent.STOP, stop_payload(run_id=run_id, status=state.status.value))


def resume_run(
    run_id: str,
    store: FactStore,
    *,
    spec: AgentSpec,
    llm: LLMClient | None = None,
    worker_id: str | None = None,
    max_turns: int = DEFAULT_MAX_TURNS,
    steering: Steering | None = None,
    unattended_confirm: Literal["deny", "allow"] = "deny",
    hooks: HookRegistry | None = None,
    skills: list[Skill] | None = None,
    mcp_host: McpHost | None = None,
    use_cache: bool = False,
    compaction: CompactionConfig | None = None,
) -> RunState:
    """Rebuild a run's state from its log and continue the loop.

    The event log **is** the checkpoint (context-package §3): there is no
    separate checkpoint table in Slice 2. :meth:`FactStore.replay` gives the full
    ordered history; :func:`project` folds it; :func:`rebuild_messages`
    reconstructs the conversation the model continues from. A run already
    ``finished``/``errored`` returns its terminal state untouched; a ``paused``
    run first appends a ``RunResumed`` fact, then resumes. A **compacted** run
    resumes coherently: ``rebuild_messages`` honors the latest ``Compacted``
    fact, so the continuation starts from the summary + recent tail, exactly
    the view the worker was running on.
    """
    events = store.replay(run_id)
    state = project(events)
    if state.status in {RunStatus.FINISHED, RunStatus.ERRORED}:
        return state
    worker_id = worker_id or spec.name
    source = worker_source(worker_id)
    client = llm if llm is not None else make_llm(spec)
    emitted: list[Event] = list(events)
    emit = _make_emit(run_id, source, store, emitted, emit_via_store=True)
    if steering is not None:
        steering.on_fact = emitted.append

    if state.status is RunStatus.PAUSED:
        emit(EventType.RUN_RESUMED, {})
    messages = rebuild_messages(spec, events)
    if skills and messages:
        messages[0]["content"] = inject_skill_metadata(messages[0]["content"], skills)
    last = emitted[-1]
    resumed = _chat_loop(
        spec,
        messages,
        client,
        emit,
        emitted,
        last,
        store=store,
        max_turns=max_turns,
        steering=steering,
        unattended_confirm=unattended_confirm,
        hooks=hooks,
        mcp_host=mcp_host,
        run_id=run_id,
        worker_id=worker_id,
        use_cache=use_cache,
        compaction=compaction,
    )
    _fire_stop(hooks, run_id, resumed)
    return resumed


def rebuild_messages(spec: AgentSpec, events: list[Event]) -> list[dict[str, Any]]:
    """Reconstruct a continuation conversation from a run's event log.

    A pragmatic Slice-2 reconstruction: the system prompt, the original goal, and
    a coherent transcript of assistant turns, injected steering, and tool
    observations. It is intentionally lossy about OpenAI ``tool_call`` framing
    (the log records the action, not the wire-level id) — enough context for the
    model to continue, not a byte-exact replay.

    The event→message mapping lives in :func:`loom.compaction.effective_history`
    (shared with the Slice-6 compacted live view). A log containing a
    ``Compacted`` fact rebuilds to its **compacted** view — summary + recent
    tail — so a compacted run resumes on the same context it was running on; a
    log without one rebuilds exactly as before.
    """
    messages: list[dict[str, Any]] = [{"role": "system", "content": spec.system_prompt}]
    messages.extend(m for _, m in effective_history(events))
    return messages


def _make_emit(
    run_id: str,
    source: str,
    store: RunSink,
    emitted: list[Event],
    *,
    emit_via_store: bool,
) -> _Emit:
    """Build the per-event emit closure (persist-or-fold + local mirror)."""

    def emit(
        etype: EventType,
        payload: dict[str, Any],
        *,
        caused_by: str | None = None,
        request_hash: str | None = None,
    ) -> Event:
        ev = Event.new(
            run_id, etype, source, payload, caused_by=caused_by, request_hash=request_hash
        )
        stored = store.append_event(ev) if emit_via_store else ev.with_seq(len(emitted))
        emitted.append(stored)
        return stored

    return emit


#: System prompt for the LLM-backed compaction summarizer.
COMPACTION_SUMMARY_PROMPT = (
    "Summarize the following agent conversation so the agent can continue the "
    "task from your summary alone. Preserve the goal, key decisions, tool "
    "results that still matter, open questions, and current progress. Be "
    "concise and factual."
)


def _llm_summarizer(client: LLMClient, model: str) -> Summarizer:
    """An LLM-backed :data:`~loom.compaction.Summarizer` over ``client``.

    The production default when :class:`~loom.compaction.CompactionConfig`
    leaves ``summarize`` unset. Deliberately NOT logged as
    ``LLMRequested/Responded``: the summary rides inside the ``Compacted`` fact,
    and a logged assistant turn here would leak into the rebuilt conversation
    on resume (it is metadata about the history, not part of it).
    """

    def summarize(messages: list[dict[str, Any]]) -> str:
        transcript = "\n".join(f"{m.get('role', '?')}: {m.get('content', '')}" for m in messages)
        result = client.complete(
            model,
            [
                {"role": "system", "content": COMPACTION_SUMMARY_PROMPT},
                {"role": "user", "content": transcript},
            ],
            [],
        )
        return result.content

    return summarize


def _maybe_compact(
    config: CompactionConfig,
    messages: list[dict[str, Any]],
    emitted: list[Event],
    emit: _Emit,
    client: LLMClient,
    model_id: str,
    last: Event,
) -> tuple[list[dict[str, Any]], Event]:
    """The Slice-6 turn-boundary check: compact the live prompt if over budget.

    Fires when the live conversation exceeds ``config.ceiling()``
    (``threshold * model_window``). The compacted view is derived from the
    **event log** (`compact_context` is the pure projection; the log is never
    mutated); the leading system message(s) — spec prompt + hook context, which
    are not log facts — are preserved verbatim and counted as ``extra_tokens``.
    Emits the ``Compacted`` fact and returns the new live prompt.
    """
    if context_tokens(messages) <= config.ceiling():
        return messages, last
    system_head = list(itertools.takewhile(lambda m: m.get("role") == "system", messages))
    summarize = config.summarize or _llm_summarizer(client, model_id)
    view = compact_context(
        emitted,
        model_window=config.model_window,
        summarize=summarize,
        threshold=config.threshold,
        recent_tokens=config.recent_tokens,
        tool_output_tokens=config.tool_output_tokens,
        extra_tokens=context_tokens(system_head),
        force=True,  # the live prompt is over budget; the capped event view may not be
    )
    if not view.compacted:
        return messages, last
    compacted_ev = emit(EventType.COMPACTED, view.event_payload(), caused_by=last.id)
    return system_head + view.messages, compacted_ev


def _chat_loop(
    spec: AgentSpec,
    messages: list[dict[str, Any]],
    client: LLMClient,
    emit: _Emit,
    emitted: list[Event],
    last: Event,
    *,
    store: RunSink,
    max_turns: int,
    steering: Steering | None,
    unattended_confirm: Literal["deny", "allow"] = "deny",
    hooks: HookRegistry | None = None,
    mcp_host: McpHost | None = None,
    run_id: str = "",
    worker_id: str = "",
    use_cache: bool = False,
    compaction: CompactionConfig | None = None,
) -> RunState:
    """The iterate-until-no-tool-calls loop, with steering yield points + hooks.

    Two yield points drain the command channel (ADR-064 §4): the **turn
    boundary** (top of the loop — pause/interrupt honored, queued injections
    flushed into the conversation before the model call) and each **tool-call
    boundary** (before dispatch — where the confirmation gate blocks). The
    confirmation gate is the load-bearing rule: for a gated tool the loop emits
    ``ConfirmationRequested`` and blocks until an explicit ``approve``/``deny``;
    an inject drained meanwhile can never approve it, and the authz check in
    :func:`dispatch_tool` still runs after approval.

    Three steering intents take effect at those same yield points (Slice 6):

    - ``set_model`` → :attr:`Steering.model_override` is read at each turn top;
      the LIVE turn (``LLMRequested`` payload, the ``client.complete`` call, and
      the compaction summarizer) uses the override. ``spec`` is never mutated —
      the override lives in a loop-local ``current_model``.
    - ``edit`` → pending :meth:`Steering.take_edits` are applied at the
      tool-call boundary to the about-to-run action, overriding its name/args
      before ``ToolRequested``/``ActionExecuted``. An edit is untrusted input:
      the PreToolUse hook, the confirmation gate, and the ``dispatch_tool``
      authz check all run AFTER the edit, against the edited action.
    - ``kill_subtree`` → if :meth:`Steering.is_subtree_killed` covers this
      ``worker_id``, the loop aborts like an interrupt: it emits a terminal
      ``RunErrored(error="subtree-killed")`` and returns the partial state.

    Hook ordering at each tool call is fixed (context-package §7): **PreToolUse
    fires FIRST, THEN the confirmation gate, THEN authz dispatch.** A PreToolUse
    block returns the reason to the model as the tool result (never a dropped
    call — that hangs the model); ``updatedInput`` rewrites the executed args;
    ``permissionDecision: ask`` forces the confirmation gate. A hook can rewrite
    or veto, but it can never *bypass* the confirmation gate or the authz check.

    MCP tools (namespaced ``mcp__<server>__<tool>``) join the tool list from
    ``mcp_host`` and dispatch through it — flowing through the identical hooks.
    """
    tool_schemas = spec.tool_schemas()
    if mcp_host is not None and mcp_host.enabled:
        tool_schemas = tool_schemas + mcp_host.aggregated_tools()

    def _dispatch(name: str, args: dict[str, Any]) -> str:
        if mcp_host is not None and mcp_host.is_mcp_tool(name):
            return mcp_host.call_tool(name, args)
        return dispatch_tool(name, args, spec.tools)

    def _subtree_killed() -> bool:
        return steering is not None and steering.is_subtree_killed(worker_id)

    def _abort_subtree_killed(cause: Event) -> RunState:
        # kill_subtree aborts like an interrupt: the SubtreeKilled fact is
        # already on the log (handler-appended); the worker adds the terminal
        # RunErrored and returns the partial state. The killed worker's id is
        # carried by the event's source (``worker:<id>``).
        emit(EventType.RUN_ERRORED, {"error": "subtree-killed"}, caused_by=cause.id)
        return project(emitted)

    # set_model steers the LIVE turn without mutating the frozen spec: the
    # override (last set_model wins) is folded into this loop-local at each
    # turn boundary and used for the model call + its request/response facts.
    current_model = spec.model_id

    for _turn in range(max_turns):
        # --- turn-boundary yield point ---
        if steering is not None:
            steering.drain()
            if steering.interrupted:
                return project(emitted)
            if _subtree_killed():
                return _abort_subtree_killed(last)
            steering.wait_if_paused()
            if steering.interrupted:
                return project(emitted)
            if _subtree_killed():
                return _abort_subtree_killed(last)
            if steering.model_override:
                current_model = steering.model_override
            for src, text in steering.take_injections():
                messages.append({"role": "user", "content": f"[steering:{src}] {text}"})

        # --- Slice-6 compaction check (before every model call) ------------- #
        # Over the ceiling → swap the live prompt for summary + recent tail and
        # emit a Compacted fact. The log is untouched; this is projection only.
        if compaction is not None:
            messages, last = _maybe_compact(
                compaction, messages, emitted, emit, client, current_model, last
            )

        req = emit(
            EventType.LLM_REQUESTED,
            # Snapshot the conversation: the payload must record what was sent
            # to the model AT THIS TURN. Storing the live list would let later
            # in-place appends retroactively mutate the fact (visible with an
            # in-memory sink), silently divorcing it from its request_hash.
            {"model": current_model, "messages": [dict(m) for m in messages]},
            caused_by=last.id,
        )
        # --- content-addressed cache-serve (opt-in) --------------------------- #
        # On a hit, skip client.complete entirely and reconstruct the FULL prior
        # turn (content + tool_calls) from the stored LLMResponded payload; the
        # served turn is re-emitted marked `cached` so the log records what ran.
        # Cache-serve is LLMResponded ONLY — reconstructed tool calls still
        # dispatch for real below (the safety boundary; see the module docstring).
        cached_ev: Event | None = None
        if use_cache and req.request_hash is not None and isinstance(store, ResponseCache):
            cached_ev = store.find_cached_response(req.request_hash)
        if cached_ev is not None:
            result = llm_result_from_payload(cached_ev.payload)
            resp = emit(
                EventType.LLM_RESPONDED,
                {
                    "model": current_model,
                    "text": result.content,
                    "tool_calls": serialize_tool_calls(result.tool_calls),
                    "cached": True,
                    "cache_source_run": cached_ev.run_id,
                },
                caused_by=req.id,
                request_hash=req.request_hash,
            )
        else:
            result = client.complete(current_model, messages, tool_schemas)
            resp = emit(
                EventType.LLM_RESPONDED,
                {
                    "model": current_model,
                    "text": result.content,
                    "tool_calls": serialize_tool_calls(result.tool_calls),
                },
                caused_by=req.id,
                request_hash=req.request_hash,
            )
        last = resp

        if not result.tool_calls:
            emit(
                EventType.MESSAGE_EMITTED,
                {"role": "assistant", "text": result.content},
                caused_by=resp.id,
            )
            emit(EventType.RUN_FINISHED, {"result": result.content}, caused_by=resp.id)
            return project(emitted)

        # Assistant turn carried tool calls — record it so the follow-up model
        # call has the full context, then run the triad per call.
        messages.append(
            {
                "role": "assistant",
                "content": result.content,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
                    }
                    for tc in result.tool_calls
                ],
            }
        )
        for tc in result.tool_calls:
            # --- tool-call-boundary yield point ---
            if steering is not None:
                steering.drain()
                if steering.interrupted:
                    return project(emitted)
                if _subtree_killed():
                    return _abort_subtree_killed(resp)
                steering.wait_if_paused()
                if steering.interrupted:
                    return project(emitted)
                if _subtree_killed():
                    return _abort_subtree_killed(resp)

            proposed = emit(
                EventType.ACTION_PROPOSED,
                {"action": tc.name, "args": tc.arguments},
                caused_by=resp.id,
            )

            # --- steering edit (applies to the about-to-run action) ---------- #
            # Pending edits replace the next proposed action's name/args (the
            # ActionEdited fact is already on the log; ACTION_PROPOSED above
            # keeps the model's original proposal). Mirrors model_override: the
            # last pending edit wins. An edit is UNTRUSTED input — everything
            # below (PreToolUse hook, confirmation gate, dispatch authz) runs
            # against the *edited* action, never bypassed by it.
            name, args = tc.name, tc.arguments
            if steering is not None:
                for _src, edited_name, edited_args in steering.take_edits():
                    name, args = edited_name, dict(edited_args)

            # --- PreToolUse hook (fires BEFORE the confirmation gate) --------- #
            # A Block returns the reason to the model as the tool result (never a
            # dropped call). `updatedInput` rewrites the executed args (ACTION_PROPOSED
            # keeps the model's original proposal; the rewrite lands on
            # TOOL_REQUESTED/ACTION_EXECUTED — the *actually executed* args).
            # `permissionDecision: ask` forces the confirmation gate below.
            hook_asks = False
            if hooks is not None:
                try:
                    outcome = hooks.fire(
                        HookEvent.PRE_TOOL_USE,
                        pre_tool_use_payload(name, args, run_id=run_id),
                    )
                except Block as blk:
                    blocked = f"[blocked by hook {blk.hook}: {blk.reason}]"
                    last = emit(
                        EventType.OBSERVATION_RECEIVED,
                        {"observation": blocked},
                        caused_by=proposed.id,
                    )
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": blocked})
                    continue
                rewritten = outcome.payload.get("tool_input")
                if isinstance(rewritten, dict):
                    args = rewritten
                hook_asks = outcome.permission_decision == "ask"

            # Confirmation gate (ADR-064 §6). A gated tool needs an explicit
            # approval. With a controller (steered run) that approval comes via
            # an approve/deny command. With NO controller the gate is
            # FAIL-CLOSED by default (`unattended_confirm="deny"`): the gated
            # tool is denied and the run continues — a `requires_confirmation`
            # tool is never silently run just because no human was watching.
            # `unattended_confirm="allow"` is the opt-in (e.g. a human launching
            # `loom run` at the CLI). The dispatch_tool authz gate below is
            # unconditional and independent of all of this.
            # The gate fires for a `requires_confirmation` tool OR when a
            # PreToolUse hook returned `permissionDecision: ask` — a hook can
            # ADD a gate but never bypass one.
            if spec.requires_confirmation(name) or hook_asks:
                # A steered run ASKS (emit request, await an approve/deny fact).
                # An unattended run has no approver: policy "deny" is FAIL-CLOSED
                # (record the ask + a policy denial, skip the tool); policy
                # "allow" is the explicit trusted-autonomous opt-in (no
                # ceremony, just run). A `requires_confirmation` tool is NEVER
                # silently run — only via an approver or an explicit opt-in.
                approved: bool | None
                if steering is not None:
                    emit(
                        EventType.CONFIRMATION_REQUESTED,
                        {"prompt": f"Approve {name}({json.dumps(args, default=str)})?"},
                        caused_by=proposed.id,
                    )
                    approved = steering.await_confirmation()
                    # A kill drained while awaiting approval aborts the run
                    # (interrupt keeps precedence via the `approved is None`
                    # check below — its terminal RunErrored is already logged).
                    if approved is not None and _subtree_killed():
                        return _abort_subtree_killed(proposed)
                elif unattended_confirm == "allow":
                    approved = True
                else:  # fail-closed
                    emit(
                        EventType.CONFIRMATION_REQUESTED,
                        {"prompt": f"Approve {name}({json.dumps(args, default=str)})?"},
                        caused_by=proposed.id,
                    )
                    emit(
                        EventType.CONFIRMATION_RESOLVED,
                        {"approved": False, "note": "policy:unattended-deny"},
                        caused_by=proposed.id,
                    )
                    approved = False
                if approved is None:  # interrupted mid-confirmation; RunErrored logged
                    return project(emitted)
                if not approved:  # deny (operator or policy) — abort this tool, keep the run alive
                    denial = f"[tool '{name}' denied]"
                    last = emit(
                        EventType.OBSERVATION_RECEIVED,
                        {"observation": denial},
                        caused_by=proposed.id,
                    )
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": denial})
                    continue

            requested = emit(
                EventType.TOOL_REQUESTED,
                {"tool": name, "args": args},
                caused_by=proposed.id,
            )
            output = _dispatch(name, args)
            responded = emit(
                EventType.TOOL_RESPONDED,
                {"tool": name, "result": output},
                caused_by=requested.id,
                request_hash=requested.request_hash,
            )
            executed = emit(
                EventType.ACTION_EXECUTED,
                {"action": name, "args": args},
                caused_by=responded.id,
            )
            observed = emit(
                EventType.OBSERVATION_RECEIVED,
                {"observation": output},
                caused_by=executed.id,
            )
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": output})
            last = observed

            # --- PostToolUse hook (after the observation is recorded) -------- #
            # Informational: it can feed context back to the model but cannot
            # un-run a tool. A block surfaces as feedback, not a rollback.
            if hooks is not None:
                try:
                    post = hooks.fire(
                        HookEvent.POST_TOOL_USE,
                        post_tool_use_payload(name, args, output, run_id=run_id),
                    )
                    if post.additional_context:
                        messages.append(
                            {"role": "user", "content": f"[hook] {post.additional_context}"}
                        )
                except Block as blk:
                    messages.append({"role": "user", "content": f"[hook feedback] {blk.reason}"})

    emit(
        EventType.RUN_ERRORED,
        {"error": f"max turns ({max_turns}) reached without a final message"},
        caused_by=last.id,
    )
    return project(emitted)
