import assert from "node:assert/strict";
import test from "node:test";

import type { InteractiveSessionEvent } from "../../app-contracts/src/index.ts";
import {
  createInteractiveSessionTransport,
  decodeBase64,
  encodeBase64,
  normalizeSocketBaseUrl,
  type InteractiveSessionSocket,
} from "../src/index.ts";

class FakeSocket implements InteractiveSessionSocket {
  readyState = 0;
  binaryType = "blob";
  onopen: ((event: unknown) => void) | null = null;
  onmessage: ((event: { readonly data: unknown }) => void) | null = null;
  onerror: ((event: unknown) => void) | null = null;
  onclose: ((event: { readonly code: number; readonly reason: string; readonly wasClean: boolean }) => void) | null = null;
  readonly sent: string[] = [];
  closed: { code: number | undefined; reason: string | undefined } | undefined;

  readonly url: string;
  readonly protocols: readonly string[];

  constructor(url: string, protocols: readonly string[]) {
    this.url = url;
    this.protocols = protocols;
  }

  send(data: string): void { this.sent.push(data); }
  close(code?: number, reason?: string): void { this.closed = { code, reason }; }

  accept(): void {
    this.readyState = 1;
    this.onopen?.({});
  }

  deliver(message: Readonly<Record<string, unknown>>): void {
    this.onmessage?.({ data: JSON.stringify(message) });
  }

  drop(code: number, reason: string): void {
    this.readyState = 3;
    this.onclose?.({ code, reason, wasClean: code === 1000 });
  }
}

function attach(request: Partial<Parameters<ReturnType<typeof createInteractiveSessionTransport>>[0]> = {}, csrf?: string) {
  let socket: FakeSocket | undefined;
  const events: InteractiveSessionEvent[] = [];
  const open = createInteractiveSessionTransport({
    apiBaseUrl: "http://127.0.0.1:8000",
    socketFactory: (url, protocols) => (socket = new FakeSocket(url, protocols)),
    ...(csrf === undefined ? {} : { csrfToken: () => csrf }),
  });
  const handle = open({ workspaceId: "workspace-1", shell: "bash", cols: 120, rows: 32, ...request }, (event) => events.push(event));
  if (socket === undefined) throw new Error("transport did not create a socket");
  return { socket, handle, events };
}

const OPENED = Object.freeze({
  type: "opened",
  session_id: "ptysession-1",
  execution_id: "exec-1",
  workspace_id: "workspace-1",
  container: "ah-pty-1",
  image: "localhost/punty-worker@sha256:abc",
  image_id: "sha256:abc",
  shell: "bash",
  access: "read_write",
  cols: 120,
  rows: 32,
  protocol: "harness.pty.v1",
  limits: { max_input_frame_bytes: 8, max_sessions: 4, shells: ["bash", "sh"], protocol: "harness.pty.v1" },
});

test("builds the exact PTY route, offers the protocol and carries only declared query", () => {
  const { socket } = attach({ runId: "run-1", agentInstanceId: "agent-1", readOnly: true });
  const url = new URL(socket.url);
  assert.equal(url.protocol, "ws:");
  assert.equal(url.host, "127.0.0.1:8000");
  assert.equal(url.pathname, "/api/v1/workspaces/workspace-1/pty");
  assert.deepEqual([...url.searchParams].sort(), [
    ["agent_instance_id", "agent-1"],
    ["cols", "120"],
    ["read_only", "true"],
    ["rows", "32"],
    ["run_id", "run-1"],
    ["shell", "bash"],
  ].sort());
  assert.deepEqual(socket.protocols, ["harness.pty.v1"]);
  assert.equal(normalizeSocketBaseUrl("https://harness.example/").toString(), "wss://harness.example/");
});

test("offers the session CSRF token as a subprotocol only when a cookie host supplies one", () => {
  assert.deepEqual(attach({}, "csrf-token-value").socket.protocols, ["harness.pty.v1", "harness.csrf.csrf-token-value"]);
  assert.deepEqual(attach({}).socket.protocols, ["harness.pty.v1"]);
});

test("decodes output frames to bytes and reports the opened session with its limits", () => {
  const { socket, events } = attach();
  socket.accept();
  socket.deliver(OPENED);
  socket.deliver({ type: "output", data: encodeBase64(new TextEncoder().encode("hello\r\n")) });
  socket.deliver({ type: "resized", cols: 100, rows: 30 });
  socket.deliver({ type: "pong" });

  const opened = events[0];
  assert.equal(opened?.type, "opened");
  if (opened?.type !== "opened") throw new Error("missing opened event");
  assert.equal(opened.session.sessionId, "ptysession-1");
  assert.equal(opened.session.imageId, "sha256:abc");
  assert.equal(opened.session.limits.maxInputFrameBytes, 8);

  const output = events[1];
  if (output?.type !== "output") throw new Error("missing output event");
  assert.equal(new TextDecoder().decode(output.data), "hello\r\n");
  // `pong` is protocol housekeeping and must not surface as an operator event.
  assert.deepEqual(events.map((event) => event.type), ["opened", "output", "resized"]);
});

test("splits input at the server's decoded frame ceiling instead of being refused", () => {
  const { socket, handle } = attach();
  socket.accept();
  socket.deliver(OPENED);
  handle.write(new TextEncoder().encode("0123456789012345678"));
  const frames = socket.sent.map((frame) => JSON.parse(frame) as { type: string; data: string });
  assert.deepEqual(frames.map((frame) => frame.type), ["input", "input", "input"]);
  assert.equal(frames.map((frame) => new TextDecoder().decode(decodeBase64(frame.data) ?? new Uint8Array())).join(""), "0123456789012345678");
  assert.ok(frames.every((frame) => (decodeBase64(frame.data)?.byteLength ?? 0) <= 8));
});

test("sends resize and close as protocol frames and never writes after the socket closes", () => {
  const { socket, handle } = attach();
  socket.accept();
  socket.deliver(OPENED);
  handle.resize(100, 30);
  handle.resize(0, -4);
  handle.close();
  assert.deepEqual(socket.sent.map((frame) => JSON.parse(frame)), [
    { type: "resize", cols: 100, rows: 30 },
    { type: "close" },
  ]);
  // The server answers `close` with `exit` and a 1000 close; the client does not
  // hang up first, so the operator still learns the reason.
  assert.equal(socket.closed, undefined);
  socket.drop(1000, "");
  handle.write(new TextEncoder().encode("ignored"));
  assert.equal(socket.sent.length, 2);
  assert.equal(handle.open, false);
});

test("surfaces the exit reason, its counters and the terminal close", () => {
  const { socket, events } = attach();
  socket.accept();
  socket.deliver(OPENED);
  socket.deliver({
    type: "exit",
    session_id: "ptysession-1",
    reason: "idle_timeout",
    exit_code: null,
    bytes_in: 12,
    bytes_out: 480,
    output_frames: 9,
    resizes: 2,
  });
  socket.drop(1000, "");
  const exit = events.find((event) => event.type === "exit");
  if (exit?.type !== "exit") throw new Error("missing exit event");
  assert.equal(exit.exit.reason, "idle_timeout");
  assert.equal(exit.exit.exitCode, undefined);
  assert.equal(exit.exit.bytesOut, 480);
  const closed = events.at(-1);
  if (closed?.type !== "closed") throw new Error("missing closed event");
  assert.equal(closed.refused, false);
});

test("reports a handshake the control plane refused before accepting as a refusal, not a hang", () => {
  const { socket, events } = attach();
  // Refusal happens before `accept`, so the client only ever sees an error and a
  // close on a socket that never opened.
  socket.onerror?.({});
  socket.drop(1008, "workspace_session_limit_reached");
  assert.deepEqual(events, [{ type: "closed", code: 1008, detail: "workspace_session_limit_reached", refused: true }]);
});

test("reports a control-plane error frame with its exact code and detail", () => {
  const { socket, events } = attach();
  socket.accept();
  socket.deliver(OPENED);
  socket.deliver({ type: "error", code: "input_limit_exceeded", detail: "the session hit its input cap" });
  socket.deliver({ type: "unknown_future_frame" });
  assert.deepEqual(events.at(-1), { type: "error", code: "input_limit_exceeded", detail: "the session hit its input cap" });
});

test("base64 round-trips arbitrary bytes and rejects a malformed frame", () => {
  const bytes = new Uint8Array(Array.from({ length: 259 }, (_, index) => index % 256));
  assert.deepEqual([...(decodeBase64(encodeBase64(bytes)) ?? [])], [...bytes]);
  assert.equal(encodeBase64(new Uint8Array([0])), "AA==");
  assert.equal(decodeBase64("not base64!"), undefined);
});

test("rejects a control-plane URL that is not a credential-free HTTP origin", () => {
  assert.throws(() => normalizeSocketBaseUrl("file:///tmp/api"), /HTTP or HTTPS/);
  assert.throws(() => normalizeSocketBaseUrl("http://user:secret@127.0.0.1:8000"), /credentials/);
});
