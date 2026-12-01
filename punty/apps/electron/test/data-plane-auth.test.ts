import assert from "node:assert/strict";
import { chmod, chown, lstat, mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import {
  DataPlaneAuthenticationError,
  authenticateDataPlane,
  authorizeDataPlaneRequest,
  isAllowedDataPlaneRequest,
  isAllowedDataPlaneSocket,
  normalizeControlPlaneUrl,
  readPrivateOperatorToken,
} from "../src/main/data-plane-security.ts";

const token = `operator-${"x".repeat(40)}`;
const boundary = Object.freeze({ controlPlaneOrigin: "http://127.0.0.1:8000", trustedWebContentsId: 42, operatorToken: token });

test("accepts only loopback HTTP or credential-free HTTPS control-plane origins", () => {
  assert.equal(normalizeControlPlaneUrl(undefined).origin, "http://127.0.0.1:8000");
  assert.equal(normalizeControlPlaneUrl("http://localhost:9100/").origin, "http://localhost:9100");
  assert.equal(normalizeControlPlaneUrl("https://harness.example/").origin, "https://harness.example");
  assert.throws(() => normalizeControlPlaneUrl("http://192.0.2.5:8000"), /loopback/);
  assert.throws(() => normalizeControlPlaneUrl("file:///tmp/api"), /loopback HTTP or HTTPS/);
  assert.throws(() => normalizeControlPlaneUrl("https://user:secret@harness.example"), /credentials/);
  assert.throws(() => normalizeControlPlaneUrl("https://harness.example/control"), /without a path/);
});

test("injects bearer auth only for the trusted window, exact origin, method, and canonical route allowlist", () => {
  const accepted = authorizeDataPlaneRequest({ url: "http://127.0.0.1:8000/api/v1/skills/skill-1/test", method: "POST", webContentsId: 42, requestHeaders: { Accept: "application/json", authorization: "Bearer renderer-forgery" } }, boundary);
  assert.equal(accepted.Authorization, `Bearer ${token}`);
  assert.equal("authorization" in accepted, false);

  for (const [method, path] of [
    ["GET", "/api/v1/workspaces"],
    ["GET", "/api/v1/workspaces/workspace-1"],
    ["GET", "/api/v1/workspaces/workspace-1/runs"],
    ["GET", "/api/v1/workspaces/workspace-1/hook-invocations"],
    ["GET", "/api/v1/workspaces/workspace-1/git/status"],
    ["GET", "/api/v1/workspaces/workspace-1/repository"],
    ["GET", "/api/v1/workspaces/workspace-1/artifacts"],
    ["GET", "/api/v1/workspaces/workspace-1/files"],
    ["GET", "/api/v1/workspaces/workspace-1/files?path=src%2Fmain.ts"],
    ["GET", "/api/v1/workspaces/workspace-1/events"],
    ["GET", "/api/v1/workspaces/workspace-1/events/snapshot"],
    ["GET", "/api/v1/runs/run-1"],
    ["GET", "/api/v1/runs/run-1/tasks"],
    ["GET", "/api/v1/runs/run-1/agents"],
    ["GET", "/api/v1/runs/run-1/events/snapshot"],
    ["GET", "/api/v1/skills"],
    ["GET", "/api/v1/skills/skill-1"],
    ["GET", "/api/v1/hooks"],
    ["GET", "/api/v1/hooks/hook-1"],
    ["GET", "/api/v1/repositories/repository-1/worktrees"],
    ["GET", "/api/v1/repositories/repository-1/remotes"],
    ["GET", "/api/v1/repositories/repository-1/integrations"],
    ["GET", "/api/v1/repositories/repository-1/status"],
    ["GET", "/api/v1/worktrees/worktree-1"],
    ["GET", "/api/v1/models"],
    ["GET", "/api/v1/tools"],
    ["GET", "/api/v1/approvals"],
    ["GET", "/api/v1/workspaces/workspace-1/pty/sessions"],
    ["DELETE", "/api/v1/workspaces/workspace-1/pty/sessions/ptysession-1"],
    ["GET", "/api/v1/system/pty/health"],
    ["POST", "/api/v1/workspaces/workspace-1/trust"],
    ["POST", "/api/v1/workspaces/workspace-1/runs"],
    ["POST", "/api/v1/runs/run-1/cancel"],
    ["POST", "/api/v1/runs/run-1/messages"],
    ["POST", "/api/v1/skills"],
    ["POST", "/api/v1/skills/resolve"],
    ["POST", "/api/v1/skills/invoke"],
    ["POST", "/api/v1/skills/skill-1/versions"],
    ["POST", "/api/v1/skills/skill-1/enable"],
    ["POST", "/api/v1/skills/skill-1/disable"],
    ["POST", "/api/v1/skills/skill-1/deprecate"],
    ["POST", "/api/v1/skills/skill-1/test"],
    ["DELETE", "/api/v1/skills/skill-1"],
    ["POST", "/api/v1/hooks"],
    ["POST", "/api/v1/hooks/simulate"],
    ["POST", "/api/v1/hooks/hook-1/versions"],
    ["POST", "/api/v1/hooks/hook-1/enable"],
    ["POST", "/api/v1/hooks/hook-1/disable"],
    ["POST", "/api/v1/hooks/hook-1/test"],
    ["DELETE", "/api/v1/hooks/hook-1"],
    ["POST", "/api/v1/repositories/repository-1/agent-worktrees"],
    ["POST", "/api/v1/approvals/approval-1/decision"],
    ["PATCH", "/api/v1/runs/run-1"],
    ["PATCH", "/api/v1/tasks/task-1"],
    ["PATCH", "/api/v1/models/provider/model"],
    ["PATCH", "/api/v1/models/openai/vendor/gpt-5"],
    ["PATCH", "/api/v1/tools/tool-1"],
  ] as const) assert.equal(isAllowedDataPlaneRequest(`http://127.0.0.1:8000${path}`, method, boundary.controlPlaneOrigin), true, `${method} ${path}`);

  for (const request of [
    { url: "http://127.0.0.1:8000/api/v1/skills", method: "GET", webContentsId: 7 },
    { url: "http://127.0.0.1:8000/api/v1/auth/session", method: "POST", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/docs", method: "GET", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/skills", method: "OPTIONS", webContentsId: 42 },
    { url: "http://127.0.0.1:8000.evil.example/api/v1/skills", method: "GET", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/workspaces/workspace-1/git/push", method: "POST", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/workspaces/workspace-1", method: "DELETE", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/repositories/repository-1/integrations", method: "POST", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/system", method: "GET", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/workspaces/workspace-1%2fruns", method: "GET", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/workspaces/workspace-1%2Fruns", method: "GET", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/workspaces/workspace-1%5cruns", method: "GET", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/workspaces/ws%2Ffiles%2Fdownload?path=.git%2Fconfig", method: "GET", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/workspaces/workspace-1%00", method: "GET", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/skills/%2e%2e/tools", method: "GET", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/skills/../tools", method: "GET", webContentsId: 42 },
    // The run route mutation is allowed for one exact run and nothing near it:
    // not the collection, not a sub-resource, and not another verb.
    { url: "http://127.0.0.1:8000/api/v1/runs", method: "PATCH", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/runs/run-1/messages", method: "PATCH", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/runs/run-1/tasks", method: "PATCH", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/runs/run-1", method: "PUT", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/runs/run-1", method: "DELETE", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/runs/run%2f..%2fworkspaces", method: "PATCH", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/models//model", method: "PATCH", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/models/provider/", method: "PATCH", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/models/provider/./model", method: "PATCH", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/models/provider/../model", method: "PATCH", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/models/provider/model%2fvariant", method: "PATCH", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/models/provider/model%5cvariant", method: "PATCH", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/models/provider/model\\variant", method: "PATCH", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/models/provider/model%00variant", method: "PATCH", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/models/provider/model\u0000variant", method: "PATCH", webContentsId: 42 },
    // The PTY socket route is not reachable through the REST path, and the REST
    // session routes are not reachable with another verb or a deeper segment.
    { url: "http://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty", method: "GET", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty/sessions", method: "DELETE", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty/sessions/session-1/attach", method: "GET", webContentsId: 42 },
    { url: "http://127.0.0.1:8000/api/v1/system/pty", method: "GET", webContentsId: 42 },
  ]) {
    const rejected = authorizeDataPlaneRequest({ ...request, requestHeaders: { Authorization: "Bearer renderer-forgery" } }, boundary);
    assert.equal(Object.keys(rejected).some((name) => name.toLowerCase() === "authorization"), false);
  }
});

/**
 * The WebSocket upgrade is a separate Chromium path with its own scheme, so it
 * gets its own decision. The property under test is the one that keeps the
 * renderer credential-free: the token is injected into the handshake by the main
 * process, and only for the trusted window, the control-plane host, this exact
 * path and a closed set of bounded query parameters.
 */
test("injects bearer auth into the one PTY WebSocket upgrade and nothing else", () => {
  const socket = "ws://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty?shell=bash&cols=120&rows=32";
  const authorized = authorizeDataPlaneRequest({ url: socket, method: "GET", webContentsId: 42, requestHeaders: { Origin: "app://punty" } }, boundary);
  assert.equal(authorized.Authorization, `Bearer ${token}`);

  for (const allowed of [
    "ws://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty",
    "ws://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty?shell=sh&cols=1&rows=1&read_only=true",
    "ws://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty?run_id=run-1&agent_instance_id=agent-1",
  ]) assert.equal(isAllowedDataPlaneSocket(allowed, "GET", boundary.controlPlaneOrigin), true, allowed);

  for (const denied of [
    // Another host, another scheme, another path, another verb.
    ["ws://127.0.0.1:9000/api/v1/workspaces/workspace-1/pty", "GET"],
    ["ws://127.0.0.1:8000.evil.example/api/v1/workspaces/workspace-1/pty", "GET"],
    ["wss://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty", "GET"],
    ["http://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty", "GET"],
    ["ws://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty/sessions", "GET"],
    ["ws://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty/", "GET"],
    ["ws://127.0.0.1:8000/api/v1/workspaces/workspace-1%2fpty", "GET"],
    ["ws://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty", "POST"],
    // Query the route does not declare, or values outside its bounds.
    ["ws://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty?shell=zsh", "GET"],
    ["ws://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty?shell=bash%20-c%20id", "GET"],
    ["ws://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty?cols=0", "GET"],
    ["ws://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty?rows=900", "GET"],
    ["ws://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty?read_only=maybe", "GET"],
    ["ws://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty?run_id=run%2f..%2fother", "GET"],
    ["ws://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty?token=stolen", "GET"],
    ["ws://127.0.0.1:8000/api/v1/workspaces/workspace-1/pty?cols=80&cols=81", "GET"],
  ] as const) {
    assert.equal(isAllowedDataPlaneSocket(denied[0], denied[1], boundary.controlPlaneOrigin), false, denied[0]);
    const rejected = authorizeDataPlaneRequest({ url: denied[0], method: denied[1], webContentsId: 42, requestHeaders: { Authorization: "Bearer renderer-forgery" } }, boundary);
    assert.equal(Object.keys(rejected).some((name) => name.toLowerCase() === "authorization"), false, denied[0]);
  }

  // An untrusted renderer gets nothing, and a plaintext socket may not be opened
  // against an HTTPS control plane.
  const untrusted = authorizeDataPlaneRequest({ url: socket, method: "GET", webContentsId: 7, requestHeaders: {} }, boundary);
  assert.equal("Authorization" in untrusted, false);
  assert.equal(isAllowedDataPlaneSocket("ws://harness.example/api/v1/workspaces/workspace-1/pty", "GET", "https://harness.example"), false);
  assert.equal(isAllowedDataPlaneSocket("wss://harness.example/api/v1/workspaces/workspace-1/pty", "GET", "https://harness.example"), true);
});

test("reads only a bounded current-owner mode-0400/0600 operator token and prefers the configured environment", async () => {
  const root = await mkdtemp(join(tmpdir(), "punty-electron-auth-"));
  try {
    const data = join(root, "data");
    await mkdir(data);
    const tokenPath = join(data, "operator-token");
    await writeFile(tokenPath, `${token}\n`, { mode: 0o600 });
    if (typeof process.getuid === "function") assert.equal((await lstat(tokenPath)).uid, process.getuid());
    assert.equal(await readPrivateOperatorToken({ PUNTY_DATA_DIR: data }, root), token);
    assert.equal(await readPrivateOperatorToken({ PUNTY_DATA_DIR: data, PUNTY_OPERATOR_TOKEN: `${token}-environment` }, root), `${token}-environment`);
    await chmod(tokenPath, 0o400);
    assert.equal(await readPrivateOperatorToken({ PUNTY_DATA_DIR: data }, root), token);
    await chmod(tokenPath, 0o644);
    await assert.rejects(() => readPrivateOperatorToken({ PUNTY_DATA_DIR: data }, root), /mode 0400 or 0600/);
    if (typeof process.getuid === "function" && typeof process.getgid === "function" && process.getuid() === 0) {
      await chmod(tokenPath, 0o600);
      await chown(tokenPath, 1, process.getgid());
      await assert.rejects(() => readPrivateOperatorToken({ PUNTY_DATA_DIR: data }, root), /owned by the current user/);
    }
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("authentication discovery has a hard deadline even when net.fetch ignores AbortSignal", async () => {
  await assert.rejects(
    () => authenticateDataPlane({
      controlPlaneUrl: new URL("http://127.0.0.1:8000"),
      fetchImpl: () => new Promise<Response>(() => undefined),
      requestTimeoutMs: 10,
    }),
    (error: unknown) => error instanceof DataPlaneAuthenticationError
      && error.code === "auth.request.timeout"
      && error.message === "Control-plane authentication request timed out",
  );
});

test("authentication deadline includes a response body that never completes", async () => {
  await assert.rejects(
    () => authenticateDataPlane({
      controlPlaneUrl: new URL("http://127.0.0.1:8000"),
      fetchImpl: async () => new Response(new ReadableStream<Uint8Array>({ start: () => undefined })),
      requestTimeoutMs: 10,
    }),
    (error: unknown) => error instanceof DataPlaneAuthenticationError
      && error.code === "auth.request.timeout",
  );
});

test("authentication composes caller abort without exposing its reason", async () => {
  const controller = new AbortController();
  const authentication = authenticateDataPlane({
    controlPlaneUrl: new URL("http://127.0.0.1:8000"),
    fetchImpl: () => new Promise<Response>(() => undefined),
    signal: controller.signal,
    requestTimeoutMs: 1_000,
  });
  controller.abort("private-caller-reason");
  await assert.rejects(
    () => authentication,
    (error: unknown) => error instanceof DataPlaneAuthenticationError
      && error.code === "auth.request.aborted"
      && error.message === "Control-plane authentication request was aborted"
      && !error.message.includes("private-caller-reason"),
  );
});

test("authentication rejects declared and streamed response bodies above its byte cap", async () => {
  await assert.rejects(
    () => authenticateDataPlane({
      controlPlaneUrl: new URL("http://127.0.0.1:8000"),
      fetchImpl: async () => new Response("{}", {
        headers: { "content-length": "4096", "content-type": "application/json" },
      }),
      maxResponseBytes: 32,
    }),
    (error: unknown) => error instanceof DataPlaneAuthenticationError
      && error.code === "auth.response.too-large",
  );

  let request = 0;
  await assert.rejects(
    () => authenticateDataPlane({
      controlPlaneUrl: new URL("http://127.0.0.1:8000"),
      fetchImpl: async (_input, init) => {
        request++;
        if (request === 1) return new Response(JSON.stringify({ auth_required: true }), { headers: { "content-type": "application/json" } });
        assert.equal(new Headers(init.headers).get("authorization"), `Bearer ${token}`);
        return new Response(new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(new TextEncoder().encode("12345678901234567890123456789012"));
            controller.enqueue(new TextEncoder().encode("x"));
            controller.close();
          },
        }), { headers: { "content-type": "application/json" } });
      },
      readOperatorToken: async () => token,
      maxResponseBytes: 32,
    }),
    (error: unknown) => error instanceof DataPlaneAuthenticationError
      && error.code === "auth.response.too-large"
      && error.message === "Control-plane authentication response exceeded the byte limit",
  );
});
