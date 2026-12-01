import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";

test("BrowserWindow is sandboxed with isolation and no Node integration", async () => {
  const main = await source("../src/main/main.ts");
  assert.match(main, /contextIsolation:\s*true/);
  assert.match(main, /sandbox:\s*true/);
  assert.match(main, /nodeIntegration:\s*false/);
  assert.match(main, /webviewTag:\s*false/);
  assert.match(main, /webSecurity:\s*true/);
  assert.match(main, /allowRunningInsecureContent:\s*false/);
  assert.match(main, /setPermissionRequestHandler[\s\S]*callback\(false\)/);
  assert.match(main, /setWindowOpenHandler\(\(\) => \(\{ action: "deny" \}\)\)/);
});

test("preload exposes fixed methods and no generic or privileged authority", async () => {
  const preload = await source("../src/main/preload.ts");
  assert.match(preload, /exposeInMainWorld\("puntyHost", bridge\)/);
  assert.doesNotMatch(preload, /\b(?:shell|child_process|node:fs|simple-git|isomorphic-git)\b/);
  assert.doesNotMatch(preload, /invoke\([^H]/);
  assert.doesNotMatch(preload, /send\s*\(/);
});

test("renderer document has strict CSP without unsafe script or style", async () => {
  const document = await source("../src/renderer/index.html");
  assert.match(document, /default-src 'none'/);
  assert.match(document, /frame-src 'none'/);
  assert.match(document, /object-src 'none'/);
  assert.doesNotMatch(document, /unsafe-inline|unsafe-eval/);
  // connect-src names the control plane twice — once per scheme — because
  // Chromium does not match a `ws:` URL against an `http:` source expression.
  // Both are the same host; neither is a wildcard.
  assert.match(document, /connect-src 'self' __PUNTY_CONTROL_PLANE_ORIGIN__ __PUNTY_CONTROL_PLANE_SOCKET_ORIGIN__;/);
  const main = await source("../src/main/main.ts");
  assert.match(main, /connect-src 'self' \$\{controlPlaneOrigin\} \$\{socketOrigin\(new URL\(controlPlaneOrigin\)\)\}/);
  assert.doesNotMatch(main, /connect-src[^`]*\*/);
});

test("main frame uses a privileged app origin and receives a strict origin-bound CSP", async () => {
  const main = await source("../src/main/main.ts");
  assert.match(main, /registerSchemesAsPrivileged/);
  assert.match(main, /loadURL\(`\$\{DESKTOP_APP_ORIGIN\}/);
  assert.doesNotMatch(main, /loadFile\(/);
  assert.match(main, /frame-ancestors 'none'/);
  assert.match(main, /onHeadersReceived[\s\S]*Content-Security-Policy/);
});

test("operator credential remains in main and is injected only at the bounded data-plane hook", async () => {
  const main = await source("../src/main/main.ts");
  const preload = await source("../src/main/preload.ts");
  const renderer = await source("../src/renderer/live-data.ts");
  assert.match(main, /readPrivateOperatorToken/);
  assert.match(main, /onBeforeSendHeaders/);
  assert.match(main, /authorizeDataPlaneRequest/);
  assert.doesNotMatch(preload, /operatorToken|accessToken|Authorization/);
  assert.doesNotMatch(renderer, /PUNTY_OPERATOR_TOKEN|operator-token|Authorization/);
});

test("the terminal is remote I/O over an authorized socket, never local execution", async () => {
  const main = await source("../src/main/main.ts");
  const preload = await source("../src/main/preload.ts");
  const renderer = await source("../src/renderer/live-data.ts");
  const terminal = await source("../../../packages/widgets/workbench/src/widgets/terminal.tsx");
  // The socket origin is filtered so the upgrade reaches the same authorization
  // hook every data-plane request does, and no new IPC channel is introduced.
  assert.match(main, /socketOrigin\(controlPlaneUrl\)/);
  assert.match(main, /onBeforeSendHeaders\(\{ urls: \[`\$\{controlPlaneUrl\.origin\}\/\*`, `\$\{socketOrigin\(controlPlaneUrl\)\}\/\*`\]/);
  assert.doesNotMatch(preload, /pty|terminal|shell|WebSocket/i);
  // No shell, process or filesystem authority anywhere on the renderer path.
  for (const module of [renderer, terminal]) {
    assert.doesNotMatch(module, /\b(?:child_process|node:fs|node:child_process|execSync|spawn\(|process\.env)\b/);
    assert.doesNotMatch(module, /Authorization|operator-token|PUNTY_OPERATOR_TOKEN/);
  }
  // Terminal content is never persisted: no storage, no logging, no widget state.
  // Comments are stripped first, because the module documents that property in
  // prose and the check is about code.
  const terminalCode = terminal.replaceAll(/\/\*[\s\S]*?\*\/|(^|[^:])\/\/.*$/gm, "$1");
  assert.doesNotMatch(terminalCode, /localStorage|sessionStorage|indexedDB|localState|console\.(?:log|info|warn|error)/);
});

async function source(relative: string): Promise<string> {
  return readFile(new URL(relative, import.meta.url), "utf8");
}
