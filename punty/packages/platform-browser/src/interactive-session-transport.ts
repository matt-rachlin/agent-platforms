import {
  INTERACTIVE_SESSION_PROTOCOL,
  type InteractiveSessionEvent,
  type InteractiveSessionHandle,
  type InteractiveSessionLimits,
  type InteractiveSessionOpened,
  type InteractiveSessionOpener,
  type InteractiveSessionRequest,
} from "@punty/app-contracts";

/**
 * The client half of `GET /api/v1/workspaces/{workspace_id}/pty`, the
 * application's only WebSocket route.
 *
 * Credentials are deliberately absent from this module. In the desktop host the
 * operator token is injected into the upgrade request by the main process, and
 * in a cookie-authenticated browser the session cookie travels with the
 * handshake and the CSRF token is offered as an extra subprotocol. Either way
 * the renderer never holds a credential, so this transport takes none: it only
 * builds the URL, offers `harness.pty.v1`, and frames the protocol.
 */

/** The subset of `WebSocket` this transport uses, so tests can substitute one. */
export interface InteractiveSessionSocket {
  readonly readyState: number;
  binaryType: string;
  onopen: ((event: unknown) => void) | null;
  onmessage: ((event: { readonly data: unknown }) => void) | null;
  onerror: ((event: unknown) => void) | null;
  onclose: ((event: { readonly code: number; readonly reason: string; readonly wasClean: boolean }) => void) | null;
  send(data: string): void;
  close(code?: number, reason?: string): void;
}

export type InteractiveSessionSocketFactory = (
  url: string,
  protocols: readonly string[],
) => InteractiveSessionSocket;

export interface InteractiveSessionTransportOptions {
  readonly apiBaseUrl: string;
  readonly socketFactory?: InteractiveSessionSocketFactory;
  /**
   * CSRF token for a cookie-authenticated browser host, offered as the
   * `harness.csrf.<token>` subprotocol. The desktop host omits it: it
   * authenticates with a bearer token the renderer never sees.
   */
  readonly csrfToken?: () => string | undefined;
}

/** Mirrors the server's own ceilings until the `opened` frame states them. */
const FALLBACK_INPUT_FRAME_BYTES = 4096;
const CSRF_SUBPROTOCOL_PREFIX = "harness.csrf.";
const SOCKET_OPEN = 1;

export function createInteractiveSessionTransport(
  options: InteractiveSessionTransportOptions,
): InteractiveSessionOpener {
  const base = normalizeSocketBaseUrl(options.apiBaseUrl);
  const factory = options.socketFactory ?? nativeSocketFactory;
  return (request: InteractiveSessionRequest, listener: (event: InteractiveSessionEvent) => void): InteractiveSessionHandle => {
    const url = sessionUrl(base, request);
    const csrf = options.csrfToken?.();
    const protocols = csrf === undefined || csrf.length === 0
      ? [INTERACTIVE_SESSION_PROTOCOL]
      : [INTERACTIVE_SESSION_PROTOCOL, `${CSRF_SUBPROTOCOL_PREFIX}${csrf}`];
    return new InteractiveSession(factory(url, protocols), listener);
  };
}

class InteractiveSession implements InteractiveSessionHandle {
  readonly #socket: InteractiveSessionSocket;
  readonly #listener: (event: InteractiveSessionEvent) => void;
  #opened = false;
  #closed = false;
  #maxInputFrameBytes = FALLBACK_INPUT_FRAME_BYTES;

  constructor(socket: InteractiveSessionSocket, listener: (event: InteractiveSessionEvent) => void) {
    this.#socket = socket;
    this.#listener = listener;
    socket.binaryType = "arraybuffer";
    socket.onopen = () => {
      this.#opened = true;
    };
    socket.onmessage = (message) => this.#receive(message.data);
    // A refusal happens before `accept`, so the client sees a failed upgrade:
    // an error with no open socket and then a close. `error` is not reported on
    // its own, because the close event carries the code the operator needs.
    socket.onerror = () => undefined;
    socket.onclose = (event) => {
      if (this.#closed) return;
      this.#closed = true;
      this.#listener(Object.freeze({
        type: "closed" as const,
        code: event.code,
        detail: event.reason,
        refused: !this.#opened,
      }));
    };
  }

  get open(): boolean {
    return !this.#closed && this.#socket.readyState === SOCKET_OPEN;
  }

  write(data: Uint8Array): void {
    if (!this.open || data.byteLength === 0) return;
    // The server rejects a decoded frame above its ceiling and ends the session
    // for it, so a paste is split here rather than being sent and refused.
    for (let offset = 0; offset < data.byteLength; offset += this.#maxInputFrameBytes) {
      const chunk = data.subarray(offset, Math.min(offset + this.#maxInputFrameBytes, data.byteLength));
      this.#send({ type: "input", data: encodeBase64(chunk) });
    }
  }

  resize(cols: number, rows: number): void {
    if (!this.open) return;
    if (!Number.isSafeInteger(cols) || !Number.isSafeInteger(rows) || cols < 1 || rows < 1) return;
    this.#send({ type: "resize", cols, rows });
  }

  close(): void {
    if (this.open) this.#send({ type: "close" });
    // The server answers `close` with an `exit` frame and a 1000 close, which is
    // where the operator's reason comes from; the socket is only closed here if
    // it never opened at all.
    if (!this.#opened) this.#socket.close(1000, "client_closed");
  }

  #send(message: Readonly<Record<string, unknown>>): void {
    try {
      this.#socket.send(JSON.stringify(message));
    } catch {
      // A socket that died between the readyState check and the send is a close
      // this handle will observe through `onclose`; nothing further to do.
    }
  }

  #receive(raw: unknown): void {
    if (typeof raw !== "string") return;
    let parsed: unknown;
    try {
      parsed = JSON.parse(raw) as unknown;
    } catch {
      this.#listener(Object.freeze({ type: "error" as const, code: "invalid_frame", detail: "The control plane sent a frame that was not JSON." }));
      return;
    }
    if (!isRecord(parsed) || typeof parsed.type !== "string") return;
    switch (parsed.type) {
      case "opened": {
        const session = mapOpened(parsed);
        this.#maxInputFrameBytes = Math.max(1, Math.min(session.limits.maxInputFrameBytes, FALLBACK_INPUT_FRAME_BYTES * 16));
        this.#listener(Object.freeze({ type: "opened" as const, session }));
        return;
      }
      case "output": {
        if (typeof parsed.data !== "string") return;
        const data = decodeBase64(parsed.data);
        if (data === undefined) {
          this.#listener(Object.freeze({ type: "error" as const, code: "invalid_output", detail: "The control plane sent output that was not valid base64." }));
          return;
        }
        this.#listener(Object.freeze({ type: "output" as const, data }));
        return;
      }
      case "resized":
        this.#listener(Object.freeze({ type: "resized" as const, cols: numberField(parsed.cols, 0), rows: numberField(parsed.rows, 0) }));
        return;
      case "pong":
        return;
      case "error":
        this.#listener(Object.freeze({
          type: "error" as const,
          code: stringField(parsed.code, "error"),
          detail: stringField(parsed.detail, "The control plane refused a terminal frame."),
        }));
        return;
      case "exit":
        this.#listener(Object.freeze({
          type: "exit" as const,
          exit: Object.freeze({
            sessionId: stringField(parsed.session_id, ""),
            reason: stringField(parsed.reason, "exited"),
            ...(typeof parsed.exit_code === "number" ? { exitCode: parsed.exit_code } : {}),
            bytesIn: numberField(parsed.bytes_in, 0),
            bytesOut: numberField(parsed.bytes_out, 0),
            outputFrames: numberField(parsed.output_frames, 0),
            resizes: numberField(parsed.resizes, 0),
          }),
        }));
        return;
      default:
        return;
    }
  }
}

export function normalizeSocketBaseUrl(apiBaseUrl: string): URL {
  const url = new URL(apiBaseUrl);
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new Error("Interactive session base URL must use HTTP or HTTPS");
  }
  if (url.username || url.password) {
    throw new Error("Interactive session base URL cannot contain credentials");
  }
  const socketUrl = new URL(url.origin);
  socketUrl.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  return socketUrl;
}

function sessionUrl(base: URL, request: InteractiveSessionRequest): string {
  const url = new URL(`/api/v1/workspaces/${encodeURIComponent(request.workspaceId)}/pty`, base);
  url.searchParams.set("shell", request.shell);
  url.searchParams.set("cols", String(request.cols));
  url.searchParams.set("rows", String(request.rows));
  if (request.runId !== undefined) url.searchParams.set("run_id", request.runId);
  if (request.agentInstanceId !== undefined) url.searchParams.set("agent_instance_id", request.agentInstanceId);
  if (request.readOnly === true) url.searchParams.set("read_only", "true");
  return url.toString();
}

export function mapInteractiveSessionLimits(value: unknown): InteractiveSessionLimits {
  const raw = isRecord(value) ? value : {};
  return Object.freeze({
    maxSessions: numberField(raw.max_sessions, 0),
    maxSessionsPerWorkspace: numberField(raw.max_sessions_per_workspace, 0),
    idleTimeoutSeconds: numberField(raw.idle_timeout_seconds, 0),
    maxSessionSeconds: numberField(raw.max_session_seconds, 0),
    maxOutputBytes: numberField(raw.max_output_bytes, 0),
    maxInputBytes: numberField(raw.max_input_bytes, 0),
    maxInputFrameBytes: numberField(raw.max_input_frame_bytes, FALLBACK_INPUT_FRAME_BYTES),
    maxCols: numberField(raw.max_cols, 500),
    maxRows: numberField(raw.max_rows, 200),
    shells: Object.freeze(Array.isArray(raw.shells) ? raw.shells.filter((shell): shell is string => typeof shell === "string") : []),
    protocol: stringField(raw.protocol, INTERACTIVE_SESSION_PROTOCOL),
  });
}

function mapOpened(raw: Readonly<Record<string, unknown>>): InteractiveSessionOpened {
  const imageId = typeof raw.image_id === "string" ? raw.image_id : undefined;
  return Object.freeze({
    sessionId: stringField(raw.session_id, ""),
    executionId: stringField(raw.execution_id, ""),
    workspaceId: stringField(raw.workspace_id, ""),
    container: stringField(raw.container, ""),
    image: stringField(raw.image, ""),
    ...(imageId === undefined ? {} : { imageId }),
    shell: stringField(raw.shell, ""),
    access: raw.access === "read_only" ? "read_only" as const : "read_write" as const,
    cols: numberField(raw.cols, 80),
    rows: numberField(raw.rows, 24),
    protocol: stringField(raw.protocol, INTERACTIVE_SESSION_PROTOCOL),
    limits: mapInteractiveSessionLimits(raw.limits),
  });
}

const BASE64_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

/** Byte-exact base64 without a DOM dependency, so this runs under node:test too. */
export function encodeBase64(data: Uint8Array): string {
  let output = "";
  for (let index = 0; index < data.length; index += 3) {
    const first = data[index] ?? 0;
    const second = data[index + 1];
    const third = data[index + 2];
    const triple = (first << 16) | ((second ?? 0) << 8) | (third ?? 0);
    output += BASE64_ALPHABET[(triple >> 18) & 63];
    output += BASE64_ALPHABET[(triple >> 12) & 63];
    output += second === undefined ? "=" : BASE64_ALPHABET[(triple >> 6) & 63];
    output += third === undefined ? "=" : BASE64_ALPHABET[triple & 63];
  }
  return output;
}

export function decodeBase64(value: string): Uint8Array | undefined {
  const normalized = value.replace(/=+$/, "");
  if (!/^[A-Za-z0-9+/]*$/.test(normalized)) return undefined;
  const bytes = new Uint8Array(Math.floor((normalized.length * 6) / 8));
  let accumulator = 0;
  let bits = 0;
  let offset = 0;
  for (const character of normalized) {
    const index = BASE64_ALPHABET.indexOf(character);
    if (index < 0) return undefined;
    accumulator = (accumulator << 6) | index;
    bits += 6;
    if (bits >= 8) {
      bits -= 8;
      bytes[offset++] = (accumulator >> bits) & 0xff;
    }
  }
  return bytes.subarray(0, offset);
}

function nativeSocketFactory(url: string, protocols: readonly string[]): InteractiveSessionSocket {
  return new WebSocket(url, [...protocols]) as unknown as InteractiveSessionSocket;
}

function stringField(value: unknown, fallback: string): string {
  return typeof value === "string" ? value : fallback;
}

function numberField(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

function isRecord(value: unknown): value is Readonly<Record<string, unknown>> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
