import { useCallback, useEffect, useMemo, useRef, useState, type ReactElement } from "react";
import {
  INTERACTIVE_SHELLS,
  PROJECTION_KEYS,
  WORKSPACE_COMMAND_IDS,
  type InteractiveSessionEvent,
  type InteractiveSessionHandle,
  type InteractiveSessionHealth,
  type InteractiveSessionOpened,
  type InteractiveSessionOpener,
  type InteractiveShell,
  type ProcessSummary,
} from "@punty/app-contracts";
import type { WidgetContext } from "@punty/widget-runtime";
import { useProjection, useSelection } from "../common.tsx";
import {
  TERMINAL_DEFAULT_COLUMNS,
  TERMINAL_DEFAULT_ROWS,
  TerminalEmulator,
  type TerminalSnapshot,
} from "../terminal/emulator.ts";
import { encodeTerminalKey, encodeTerminalPaste } from "../terminal/keyboard.ts";
import { SELECTION_TERMINAL_FOCUS, SELECTION_TERMINAL_OPEN } from "../terminal/selection.ts";

/**
 * The interactive managed shell. One widget owns one attachment: it is the only
 * place a `harness.pty.v1` socket is created, so a session cannot be orphaned by
 * two owners disagreeing about who closes it.
 *
 * Nothing here is persisted. The screen lives in a component-scoped emulator for
 * the life of the mount; no terminal byte reaches widget-local state,
 * `localStorage`, an event payload or a log line, and the emulator is reset
 * before another session is attached.
 */

export const TERMINAL_INPUT_ID = "wb-terminal-input";

/** Operator-facing meaning of every reason the control plane can end a session with. */
const EXIT_REASONS: Readonly<Record<string, string>> = Object.freeze({
  exited: "The shell exited.",
  operator_closed: "You closed this session.",
  client_disconnect: "The client detached, so the control plane killed the container. A session cannot be reattached; open a new one.",
  idle_timeout: "The session hit its idle timeout with no input.",
  session_timeout: "The session hit its maximum wall-clock lifetime.",
  output_limit_exceeded: "The sandbox hit its total output cap.",
  input_limit_exceeded: "The session hit its total input cap.",
  input_stalled: "The sandbox stopped reading input and the write stalled.",
  disk_limit_exceeded: "The sandbox hit its workspace growth limit.",
  server_shutdown: "The control plane shut down.",
  start_failed: "The sandbox failed to start.",
});

export function describeExitReason(reason: string | undefined): string {
  if (reason === undefined || reason.length === 0) return "The session ended without a stated reason.";
  return EXIT_REASONS[reason] ?? `The control plane ended the session: ${reason}.`;
}

type Attachment =
  | { readonly status: "idle" }
  | { readonly status: "opening" }
  | { readonly status: "live"; readonly session: InteractiveSessionOpened }
  | { readonly status: "ended"; readonly reason: string; readonly detail: string; readonly exitCode?: number }
  | { readonly status: "refused"; readonly detail: string };

const RESIZE_DEBOUNCE_MS = 160;
const PROBE_CHARACTERS = 10;
const MIN_COLUMNS = 20;
const MIN_ROWS = 4;

export function TerminalWidget({ context, openSession }: {
  readonly context: WidgetContext;
  /** Absent when the host cannot attach a sandbox terminal; every control then states why. */
  readonly openSession?: InteractiveSessionOpener;
}): ReactElement {
  const selection = useSelection(context);
  const record = useProjection<readonly ProcessSummary[]>(context, PROJECTION_KEYS.processes);
  const sessions = record?.data ?? [];
  const selected = sessions.find((session) => session.id === selection.processId);
  const workspaceId = selection.workspaceId;

  const handleRef = useRef<InteractiveSessionHandle | undefined>(undefined);
  const frameRef = useRef<number | undefined>(undefined);
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const probeRef = useRef<HTMLSpanElement | null>(null);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  const sizeRef = useRef<{ columns: number; rows: number }>({ columns: TERMINAL_DEFAULT_COLUMNS, rows: TERMINAL_DEFAULT_ROWS });
  const encoder = useMemo(() => new TextEncoder(), []);

  const writeToSession = useCallback((text: string) => {
    const handle = handleRef.current;
    if (handle === undefined || !handle.open || text.length === 0) return;
    handle.write(encoder.encode(text));
  }, [encoder]);

  const emulator = useMemo(() => new TerminalEmulator({
    columns: TERMINAL_DEFAULT_COLUMNS,
    rows: TERMINAL_DEFAULT_ROWS,
    // A shell that asks for the cursor position and is never answered can stall,
    // so the reply goes back over the same session.
    onReply: (reply) => writeToSession(reply),
  }), [writeToSession]);

  const [snapshot, setSnapshot] = useState<TerminalSnapshot>(() => emulator.snapshot());
  const [attachment, setAttachment] = useState<Attachment>({ status: "idle" });
  const [shell, setShell] = useState<InteractiveShell>("bash");
  const [health, setHealth] = useState<InteractiveSessionHealth | undefined>(undefined);
  const [healthProblem, setHealthProblem] = useState<string | undefined>(undefined);
  const [notice, setNotice] = useState<string | undefined>(undefined);

  const publish = useCallback(() => {
    if (frameRef.current !== undefined) return;
    const schedule = typeof requestAnimationFrame === "function"
      ? requestAnimationFrame
      : (callback: FrameRequestCallback) => setTimeout(() => callback(0), 16) as unknown as number;
    frameRef.current = schedule(() => {
      frameRef.current = undefined;
      setSnapshot(emulator.snapshot());
    });
  }, [emulator]);

  // The backend states its own availability, including the exact blockers, so a
  // sandbox that cannot start says why instead of failing at the handshake.
  useEffect(() => {
    let current = true;
    void context.services.get("interactiveSessions").health().then((value) => {
      if (current) { setHealth(value); setHealthProblem(undefined); }
    }).catch((error: unknown) => {
      if (current) setHealthProblem(error instanceof Error ? error.message : "The interactive sandbox health route is unavailable.");
    });
    return () => { current = false; };
  }, [context, workspaceId]);

  useEffect(() => () => {
    // A dropped client kills the session by design, so leaving the panel closes
    // the socket explicitly rather than letting a container outlive the view.
    handleRef.current?.close();
    handleRef.current = undefined;
    if (frameRef.current !== undefined && typeof cancelAnimationFrame === "function") cancelAnimationFrame(frameRef.current);
  }, []);

  // A session belongs to the workspace it was opened in. Switching workspaces
  // ends it rather than leaving a live socket whose Stop control now names a
  // workspace the control plane will answer 404 for.
  useEffect(() => {
    if (attachment.status !== "live") return;
    if (workspaceId === undefined || attachment.session.workspaceId === workspaceId) return;
    handleRef.current?.close();
  }, [workspaceId, attachment]);

  const open = useCallback(() => {
    if (openSession === undefined || workspaceId === undefined || handleRef.current !== undefined) return;
    emulator.reset();
    setNotice(undefined);
    setAttachment({ status: "opening" });
    const size = sizeRef.current;
    const handle = openSession({
      workspaceId,
      ...(selection.runId === undefined ? {} : { runId: selection.runId }),
      shell,
      cols: size.columns,
      rows: size.rows,
    }, (event: InteractiveSessionEvent) => {
      switch (event.type) {
        case "opened":
          setAttachment({ status: "live", session: event.session });
          context.selection.select("processId", event.session.sessionId);
          emulator.resize(event.session.cols, event.session.rows);
          void context.dispatch({ type: WORKSPACE_COMMAND_IDS.reload, payload: {} });
          publish();
          return;
        case "output":
          emulator.write(event.data);
          publish();
          return;
        case "resized":
          emulator.resize(event.cols, event.rows);
          publish();
          return;
        case "error":
          setNotice(`${event.code} · ${event.detail}`);
          return;
        case "exit":
          handleRef.current = undefined;
          setAttachment({
            status: "ended",
            reason: event.exit.reason,
            detail: describeExitReason(event.exit.reason),
            ...(event.exit.exitCode === undefined ? {} : { exitCode: event.exit.exitCode }),
          });
          void context.dispatch({ type: WORKSPACE_COMMAND_IDS.reload, payload: {} });
          return;
        case "closed":
          handleRef.current = undefined;
          // Refusal is decided before the upgrade is accepted, so the client
          // sees a failed handshake and never an open socket. That is a
          // different operator fact from a session that ran and then ended.
          setAttachment((current) => current.status === "ended" ? current : event.refused
            ? { status: "refused", detail: refusalDetail(event.code, event.detail) }
            : { status: "ended", reason: "client_disconnect", detail: describeExitReason("client_disconnect") });
          void context.dispatch({ type: WORKSPACE_COMMAND_IDS.reload, payload: {} });
          return;
      }
    });
    handleRef.current = handle;
    if (typeof window !== "undefined") window.setTimeout(() => inputRef.current?.focus(), 0);
  }, [openSession, workspaceId, selection.runId, shell, emulator, publish, context]);

  // "New shell" in the Managed Shells panel and its "Focus" control both signal
  // through the selection service, so neither panel owns a second socket.
  const openToken = selection[SELECTION_TERMINAL_OPEN];
  const previousOpenToken = useRef(openToken);
  useEffect(() => {
    if (openToken === previousOpenToken.current) return;
    previousOpenToken.current = openToken;
    if (openToken !== undefined) open();
  }, [openToken, open]);

  const focusToken = selection[SELECTION_TERMINAL_FOCUS];
  const previousFocusToken = useRef(focusToken);
  useEffect(() => {
    if (focusToken === previousFocusToken.current) return;
    previousFocusToken.current = focusToken;
    if (focusToken !== undefined) inputRef.current?.focus();
  }, [focusToken]);

  // Resize follows the panel: the cell box is measured from a rendered probe, so
  // the geometry is the browser's rather than a hardcoded font metric.
  useEffect(() => {
    const viewport = viewportRef.current;
    const probe = probeRef.current;
    if (viewport === null || probe === null || typeof ResizeObserver === "undefined") return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const apply = (): void => {
      const cell = probe.getBoundingClientRect();
      const cellWidth = cell.width / PROBE_CHARACTERS;
      // `clientWidth` excludes the vertical scrollbar; the bounding box does
      // not, and one column too many put a horizontal scrollbar under the
      // screen at every size where the scrollback overflowed.
      const style = getComputedStyle(viewport);
      const width = viewport.clientWidth - numeric(style.paddingLeft) - numeric(style.paddingRight);
      const height = viewport.clientHeight - numeric(style.paddingTop) - numeric(style.paddingBottom);
      if (cellWidth < 1 || cell.height < 1 || width < 1 || height < 1) return;
      const columns = Math.max(MIN_COLUMNS, Math.min(500, Math.floor(width / cellWidth)));
      const rows = Math.max(MIN_ROWS, Math.min(200, Math.floor(height / cell.height)));
      if (columns === sizeRef.current.columns && rows === sizeRef.current.rows) return;
      sizeRef.current = { columns, rows };
      emulator.resize(columns, rows);
      handleRef.current?.resize(columns, rows);
      publish();
    };
    const observer = new ResizeObserver(() => {
      if (timer !== undefined) clearTimeout(timer);
      timer = setTimeout(apply, RESIZE_DEBOUNCE_MS);
    });
    observer.observe(viewport);
    apply();
    return () => {
      observer.disconnect();
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [emulator, publish]);

  // Stick to the bottom while output arrives, exactly like a terminal.
  useEffect(() => {
    const viewport = viewportRef.current;
    if (viewport === null) return;
    if (viewport.scrollHeight - viewport.scrollTop - viewport.clientHeight < 120) viewport.scrollTop = viewport.scrollHeight;
  }, [snapshot]);

  const live = attachment.status === "live";
  const attachable = openSession !== undefined;
  const gateReason = !attachable
    ? "This host does not attach interactive sandbox sessions, so no terminal can be opened here."
    : workspaceId === undefined
      ? "Select an authoritative workspace before opening a sandbox shell."
      : healthProblem !== undefined
        ? `Interactive sandbox health is unavailable · ${healthProblem}`
        : health !== undefined && !health.available
          ? `The control plane reports interactive sandbox sessions unavailable · ${health.blockers.join(", ") || "no reason stated"}`
          : undefined;
  const canOpen = gateReason === undefined && attachment.status !== "live" && attachment.status !== "opening";
  const status = live
    ? `${attachment.session.sessionId} · ${attachment.session.shell} · ${attachment.session.access.replaceAll("_", " ")} · ${snapshot.columns}×${snapshot.rows}`
    : attachment.status === "opening"
      ? "Opening an interactive sandbox session…"
      : attachment.status === "ended"
        ? `Session ended · ${attachment.reason}${attachment.exitCode === undefined ? "" : ` · exit ${attachment.exitCode}`}`
        : attachment.status === "refused"
          ? "The control plane refused the session"
          : selected === undefined
            ? "No session attached"
            : `${selected.id} · ${selected.state}${selected.reason === undefined ? "" : ` · ${selected.reason}`}`;

  return (
    <section className="wb-terminal" aria-label="Managed shell terminal">
      <header>
        <span className="wb-terminal-status" role="status">{live && snapshot.title !== undefined ? `${status} · ${snapshot.title}` : status}</span>
        <span className="wb-terminal-controls">
          <select
            aria-label="Sandbox shell"
            value={shell}
            disabled={gateReason !== undefined || live}
            title={gateReason ?? (live ? "The shell is fixed for the life of a session" : "Shell started inside the sandbox")}
            onChange={(event) => setShell(event.target.value === "sh" ? "sh" : "bash")}
          >
            {INTERACTIVE_SHELLS.map((option) => <option key={option} value={option}>{option}</option>)}
          </select>
          <button type="button" disabled={!canOpen} title={gateReason ?? (live ? "A session is already attached" : "Open an interactive sandbox shell for this workspace")} onClick={open}>Open</button>
          <button type="button" className="is-danger" disabled={!live} title={live ? "End this session and its container" : "No session is attached"} onClick={() => handleRef.current?.close()}>Close</button>
        </span>
      </header>
      {gateReason === undefined ? null : <p className="wb-terminal-gate" role="status">{gateReason}</p>}
      {notice === undefined ? null : <p className="wb-terminal-gate is-error" role="alert">{notice}</p>}
      {attachment.status === "refused" ? <p className="wb-terminal-gate is-error" role="alert">{attachment.detail}</p> : null}
      {attachment.status === "ended" ? <p className="wb-terminal-gate" role="status">{attachment.detail}</p> : null}
      <div className="wb-terminal-viewport" ref={viewportRef} data-qa-scroll="terminal">
        <span className="wb-terminal-probe" ref={probeRef} aria-hidden="true">MMMMMMMMMM</span>
        <div className="wb-terminal-screen" role="log" aria-live="off" aria-label="Terminal output">
          {snapshot.lines.map((line) => (
            <div className="wb-terminal-line" key={line.key}>
              {line.runs.length === 0 ? " " : line.runs.map((run, index) => <span key={index} className={run.className}>{run.text}</span>)}
            </div>
          ))}
        </div>
        <textarea
          id={TERMINAL_INPUT_ID}
          ref={inputRef}
          className="wb-terminal-input"
          aria-label={live ? `Terminal input for session ${attachment.session.sessionId}` : "Terminal input"}
          disabled={!live}
          spellCheck={false}
          autoComplete="off"
          title={live ? "Keystrokes are sent to the sandbox shell" : "Open a session to type into the sandbox"}
          onKeyDown={(event) => {
            const encoded = encodeTerminalKey(event, snapshot.applicationCursorKeys);
            if (encoded === undefined) return;
            event.preventDefault();
            writeToSession(encoded);
          }}
          // Composed text (IME, dead keys) arrives as input rather than as a
          // keydown the encoder understands. The field is emptied immediately,
          // so no operator keystroke is ever held in the DOM.
          onInput={(event) => {
            const typed = event.currentTarget.value;
            if (typed.length === 0) return;
            event.currentTarget.value = "";
            writeToSession(typed);
          }}
          onPaste={(event) => {
            event.preventDefault();
            const text = event.clipboardData.getData("text");
            if (text.length > 0) writeToSession(encodeTerminalPaste(text, snapshot.bracketedPaste));
          }}
        />
      </div>
    </section>
  );
}

function numeric(value: string): number {
  const parsed = Number.parseFloat(value);
  return Number.isFinite(parsed) ? parsed : 0;
}

function refusalDetail(code: number, reason: string): string {
  const stated = reason.trim();
  // The refusal happens before the upgrade is accepted, so a browser only ever
  // sees a failed handshake: the server's stated code is the one fact available,
  // and when even that is absent the operator is told exactly that.
  return stated.length > 0
    ? `The control plane refused the session before opening it · ${stated}`
    : `The control plane refused the session before opening it · the handshake failed with close code ${code}. Check workspace trust, the session limits and the sandbox backend.`;
}
