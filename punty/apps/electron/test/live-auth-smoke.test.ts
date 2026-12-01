import assert from "node:assert/strict";
import { spawn, type ChildProcess } from "node:child_process";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import test from "node:test";

import { DESKTOP_APP_ORIGIN } from "../src/main/data-plane-security.ts";

const require = createRequire(import.meta.url);
const electronBinary = require("electron") as string;
const electronRoot = resolve(import.meta.dirname, "..");
const operatorToken = `electron-smoke-${"s".repeat(48)}`;

test("app:// live renderer reaches the loopback data plane with host-owned bearer authentication", { timeout: 20_000 }, async () => {
  let resolveAuthenticatedRequest: ((headers: { readonly origin: string | undefined; readonly authorization: string | undefined }) => void) | undefined;
  const authenticatedRequest = new Promise<{ readonly origin: string | undefined; readonly authorization: string | undefined }>((resolveRequest) => { resolveAuthenticatedRequest = resolveRequest; });
  let resolveEventStreamRequest: ((headers: { readonly origin: string | undefined; readonly authorization: string | undefined }) => void) | undefined;
  const eventStreamRequest = new Promise<{ readonly origin: string | undefined; readonly authorization: string | undefined }>((resolveRequest) => { resolveEventStreamRequest = resolveRequest; });
  const server = createServer((request, response) => {
    response.setHeader("Access-Control-Allow-Origin", DESKTOP_APP_ORIGIN);
    response.setHeader("Access-Control-Allow-Credentials", "true");
    response.setHeader("Access-Control-Allow-Headers", "authorization, content-type, idempotency-key");
    response.setHeader("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS");
    response.setHeader("Content-Type", "application/json");
    if (request.method === "OPTIONS") { response.writeHead(204); response.end(); return; }
    const url = new URL(request.url ?? "/", "http://127.0.0.1");
    if (url.pathname === "/api/v1/auth/config") {
      response.end(JSON.stringify({ auth_required: true, token_source: "environment", token_hint: null }));
      return;
    }
    if (url.pathname === "/api/v1/workspaces") {
      if (request.headers.origin !== undefined) resolveAuthenticatedRequest?.({ origin: request.headers.origin, authorization: request.headers.authorization });
      response.end(JSON.stringify([{ id: "workspace-smoke", name: "Smoke workspace", trust: "trusted", active_run_ids: [] }]));
      return;
    }
    if (url.pathname === "/api/v1/workspaces/workspace-smoke/runs") {
      response.end("[]");
      return;
    }
    if (url.pathname === "/api/v1/workspaces/workspace-smoke/events") {
      resolveEventStreamRequest?.({ origin: request.headers.origin, authorization: request.headers.authorization });
      response.setHeader("Content-Type", "text/event-stream");
      response.setHeader("Cache-Control", "no-store");
      response.flushHeaders();
      return;
    }
    response.writeHead(404);
    response.end(JSON.stringify({ detail: "Not found" }));
  });

  let child: ChildProcess | undefined;
  let stdout = "";
  let stderr = "";
  try {
    await new Promise<void>((resolveListen, reject) => { server.once("error", reject); server.listen(0, "127.0.0.1", () => resolveListen()); });
    const address = server.address();
    if (address === null || typeof address === "string") throw new Error("Smoke server did not bind an IP port");
    const environment: NodeJS.ProcessEnv = { ...process.env, PUNTY_API_BASE_URL: `http://127.0.0.1:${address.port}`, PUNTY_OPERATOR_TOKEN: operatorToken, AH_WORKBENCH_FIXTURE: "", AH_ELECTRON_SMOKE: "1", ELECTRON_DISABLE_SECURITY_WARNINGS: "true", ELECTRON_DISABLE_SANDBOX: "1" };
    delete environment.ELECTRON_RUN_AS_NODE;
    child = spawn(electronBinary, ["--no-sandbox", "--disable-setuid-sandbox", "--disable-gpu", electronRoot], { env: environment, stdio: ["ignore", "pipe", "pipe"] });
    child.stdout?.setEncoding("utf8");
    child.stderr?.setEncoding("utf8");
    child.stdout?.on("data", (chunk: string) => { stdout = bounded(stdout + chunk); });
    child.stderr?.on("data", (chunk: string) => { stderr = bounded(stderr + chunk); });
    const [request, events] = await waitForAuthenticatedRequest(Promise.all([authenticatedRequest, eventStreamRequest]), child, () => redact(stderr || stdout));
    assert.equal(request.origin, DESKTOP_APP_ORIGIN);
    assert.equal(request.authorization, `Bearer ${operatorToken}`);
    assert.equal(events.origin, DESKTOP_APP_ORIGIN);
    assert.equal(events.authorization, `Bearer ${operatorToken}`);
    assert.equal(`${stdout}\n${stderr}`.includes(operatorToken), false);
  } finally {
    if (child !== undefined && child.exitCode === null) child.kill("SIGTERM");
    await waitForExit(child);
    await new Promise<void>((resolveClose) => server.close(() => resolveClose()));
    assert.equal(`${stdout}\n${stderr}`.includes(operatorToken), false);
  }
});

function bounded(value: string): string { return value.slice(-65_536); }
function redact(value: string): string { return value.replaceAll(operatorToken, "[redacted]").trim(); }

async function waitForAuthenticatedRequest<T>(request: Promise<T>, child: ChildProcess, diagnostics: () => string): Promise<T> {
  let timeout: ReturnType<typeof setTimeout> | undefined;
  const onExit = (code: number | null, signal: NodeJS.Signals | null): void => rejectExit?.(new Error(`Electron exited before live auth (${code ?? signal}): ${diagnostics()}`));
  let rejectExit: ((error: Error) => void) | undefined;
  const exit = new Promise<never>((_resolve, reject) => { rejectExit = reject; child.once("exit", onExit); });
  const expired = new Promise<never>((_resolve, reject) => { timeout = setTimeout(() => reject(new Error(`Electron live-auth request timed out: ${diagnostics()}`)), 15_000); });
  try { return await Promise.race([request, exit, expired]); }
  finally { if (timeout !== undefined) clearTimeout(timeout); child.off("exit", onExit); }
}

async function waitForExit(child: ChildProcess | undefined): Promise<void> {
  if (child === undefined || child.exitCode !== null) return;
  await Promise.race([
    new Promise<void>((resolveExit) => child.once("exit", () => resolveExit())),
    new Promise<void>((resolveTimeout) => setTimeout(resolveTimeout, 2_000)),
  ]);
  if (child.exitCode === null) {
    child.kill("SIGKILL");
    await new Promise<void>((resolveExit) => child.once("exit", () => resolveExit()));
  }
}
