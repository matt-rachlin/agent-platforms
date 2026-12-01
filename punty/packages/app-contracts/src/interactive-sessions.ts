import type { AgentId, RunId, WorkspaceId } from "./ids.ts";

/**
 * Contracts for the control plane's interactive managed shells: the REST
 * inventory (`/api/v1/workspaces/{id}/pty/sessions`, `/api/v1/system/pty/health`)
 * and the one WebSocket transport (`/api/v1/workspaces/{id}/pty`).
 *
 * The transport is deliberately *not* part of `ServiceCatalog`. A catalog
 * service answers with JSON and is safe to hand to a widget through the
 * read-only service facade; a terminal attachment is a live, bidirectional,
 * credentialed socket that only the embedding host may create. It is therefore
 * modelled as a host capability (`InteractiveSessionOpener`), which a host that
 * cannot provide one simply omits — and the terminal then gates itself with the
 * stated reason instead of offering a control that cannot work.
 */

/** Subprotocol the client offers and the server echoes on a successful upgrade. */
export const INTERACTIVE_SESSION_PROTOCOL = "harness.pty.v1";

/** Shells the control plane will start. The operator never supplies an argv. */
export const INTERACTIVE_SHELLS = Object.freeze(["bash", "sh"] as const);
export type InteractiveShell = (typeof INTERACTIVE_SHELLS)[number];

/**
 * Every terminal reason the control plane can end a session with. These are
 * distinct operator facts — an idle timeout is not an output cap — so the UI
 * must surface which one occurred rather than collapsing them into "closed".
 */
export const INTERACTIVE_SESSION_EXIT_REASONS = Object.freeze([
  "exited",
  "operator_closed",
  "client_disconnect",
  "idle_timeout",
  "session_timeout",
  "output_limit_exceeded",
  "input_limit_exceeded",
  "input_stalled",
  "disk_limit_exceeded",
  "server_shutdown",
  "start_failed",
] as const);
export type InteractiveSessionExitReason = (typeof INTERACTIVE_SESSION_EXIT_REASONS)[number];

export interface InteractiveSessionLimits {
  readonly maxSessions: number;
  readonly maxSessionsPerWorkspace: number;
  readonly idleTimeoutSeconds: number;
  readonly maxSessionSeconds: number;
  readonly maxOutputBytes: number;
  readonly maxInputBytes: number;
  /** Ceiling on one decoded input frame; the client splits writes to fit it. */
  readonly maxInputFrameBytes: number;
  readonly maxCols: number;
  readonly maxRows: number;
  readonly shells: readonly string[];
  readonly protocol: string;
}

export type InteractiveSessionAccess = "read_only" | "read_write";
export type InteractiveSessionState = "opening" | "running" | "closing" | "closed";

/** Structural session state. Carries no terminal content by construction. */
export interface InteractiveSessionSummary {
  readonly sessionId: string;
  readonly executionId: string;
  readonly workspaceId: WorkspaceId;
  readonly runId?: RunId;
  readonly agentInstanceId?: AgentId;
  readonly container: string;
  readonly image: string;
  readonly imageId?: string;
  readonly shell: string;
  readonly access: InteractiveSessionAccess;
  readonly cols: number;
  readonly rows: number;
  readonly state: InteractiveSessionState;
  readonly reason?: string;
  readonly exitCode?: number;
  readonly bytesIn: number;
  readonly bytesOut: number;
  readonly outputFrames: number;
  readonly resizes: number;
  readonly openedAt: string;
  readonly closedAt?: string;
}

export interface InteractiveSessionInventory {
  readonly sessions: readonly InteractiveSessionSummary[];
  readonly limits: InteractiveSessionLimits;
}

export interface InteractiveSessionHealth {
  readonly available: boolean;
  /** Exact blockers, e.g. `podman_backend_unavailable`, `pty_sessions_disabled`. */
  readonly blockers: readonly string[];
  readonly activeSessions: number;
  /** The control plane's own statement that no terminal byte is persisted. */
  readonly contentPersisted: boolean;
  readonly limits: InteractiveSessionLimits;
}

/** JSON half of the feature: inventory, operator close, and backend health. */
export interface InteractiveSessionService {
  list(workspaceId: WorkspaceId): Promise<InteractiveSessionInventory>;
  close(workspaceId: WorkspaceId, sessionId: string): Promise<void>;
  health(): Promise<InteractiveSessionHealth>;
}

export interface InteractiveSessionRequest {
  readonly workspaceId: WorkspaceId;
  readonly runId?: RunId;
  readonly agentInstanceId?: AgentId;
  readonly shell: InteractiveShell;
  readonly cols: number;
  readonly rows: number;
  readonly readOnly?: boolean;
}

export interface InteractiveSessionOpened {
  readonly sessionId: string;
  readonly executionId: string;
  readonly workspaceId: WorkspaceId;
  readonly container: string;
  readonly image: string;
  readonly imageId?: string;
  readonly shell: string;
  readonly access: InteractiveSessionAccess;
  readonly cols: number;
  readonly rows: number;
  readonly protocol: string;
  readonly limits: InteractiveSessionLimits;
}

export interface InteractiveSessionExit {
  readonly sessionId: string;
  readonly reason: string;
  readonly exitCode?: number;
  readonly bytesIn: number;
  readonly bytesOut: number;
  readonly outputFrames: number;
  readonly resizes: number;
}

/**
 * One transport event. `closed` always arrives last; `refused` distinguishes a
 * handshake the control plane rejected before accepting — which a browser only
 * ever sees as a failed upgrade — from a session that opened and then ended.
 */
export type InteractiveSessionEvent =
  | { readonly type: "opened"; readonly session: InteractiveSessionOpened }
  | { readonly type: "output"; readonly data: Uint8Array }
  | { readonly type: "resized"; readonly cols: number; readonly rows: number }
  | { readonly type: "error"; readonly code: string; readonly detail: string }
  | { readonly type: "exit"; readonly exit: InteractiveSessionExit }
  | {
    readonly type: "closed";
    readonly code: number;
    readonly detail: string;
    /** True when the socket never opened, i.e. the upgrade itself was refused. */
    readonly refused: boolean;
  };

export interface InteractiveSessionHandle {
  /** Sends operator keystrokes, split to the server's decoded frame ceiling. */
  write(data: Uint8Array): void;
  resize(cols: number, rows: number): void;
  /** Asks the control plane to end the session, then closes the socket. */
  close(): void;
  /** False once the socket has closed for any reason. */
  readonly open: boolean;
}

/**
 * Host capability. A host that cannot attach a sandbox terminal omits it, and
 * every control that would need it is disabled with that stated reason.
 */
export type InteractiveSessionOpener = (
  request: InteractiveSessionRequest,
  listener: (event: InteractiveSessionEvent) => void,
) => InteractiveSessionHandle;
