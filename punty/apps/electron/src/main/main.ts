import {
  app,
  BrowserWindow,
  ipcMain,
  Menu,
  net,
  Notification,
  powerMonitor,
  protocol,
  session,
  type IpcMainInvokeEvent,
  type MenuItemConstructorOptions,
} from "electron";
import { readFile } from "node:fs/promises";
import { dirname, extname, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

import { assertSafeNotification } from "@punty/platform-electron";
import { HOST_CHANNELS } from "../channels.ts";
import {
  DESKTOP_APP_ORIGIN,
  authenticateDataPlane,
  authorizeDataPlaneRequest,
  normalizeControlPlaneUrl,
  readPrivateOperatorToken,
} from "./data-plane-security.ts";

const moduleDirectory = dirname(fileURLToPath(import.meta.url));
const rendererDirectory = resolve(moduleDirectory, "../renderer");
const controlPlaneUrl = normalizeControlPlaneUrl(process.env.PUNTY_API_BASE_URL);
const MEDIA_TYPES: Readonly<Record<string, string>> = Object.freeze({ ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".map": "application/json", ".png": "image/png", ".svg": "image/svg+xml", ".woff2": "font/woff2" });

protocol.registerSchemesAsPrivileged([{ scheme: "app", privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true, stream: true } }]);

let applicationWindow: BrowserWindow | undefined;
let ipcRegistered = false;
let validatedOperatorCredential: string | undefined;
let authenticationRetry: ReturnType<typeof setTimeout> | undefined;
let dataPlaneAuthentication: "authenticated" | "not-required" | "unavailable" = "unavailable";
let dataPlaneProblem = "Control-plane authentication has not completed.";

function createApplicationWindow(): BrowserWindow {
  const window = new BrowserWindow({
    width: 1600,
    height: 900,
    // Advisory only: tiling compositors ignore these. The workbench itself is
    // usable below them and scrolls its columns internally when it has to.
    minWidth: 1000,
    minHeight: 680,
    show: false,
    webPreferences: {
      preload: join(moduleDirectory, "preload.cjs"),
      contextIsolation: true,
      sandbox: true,
      nodeIntegration: false,
      webviewTag: false,
      webSecurity: true,
      allowRunningInsecureContent: false,
      spellcheck: true,
    },
  });
  window.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  window.webContents.on("will-navigate", (event) => event.preventDefault());
  window.webContents.on("will-redirect", (event) => event.preventDefault());
  window.once("ready-to-show", () => { if (process.env.AH_ELECTRON_SMOKE !== "1") window.show(); });
  window.on("focus", () => window.webContents.send(HOST_CHANNELS.lifecycle, { type: "window.focused" }));
  window.on("blur", () => window.webContents.send(HOST_CHANNELS.lifecycle, { type: "window.blurred" }));
  window.on("closed", () => {
    if (applicationWindow === window) applicationWindow = undefined;
  });
  const fixture = parseFixtureScenario(process.env.AH_WORKBENCH_FIXTURE);
  const agents = parseFixtureAgents(process.env.AH_WORKBENCH_AGENTS);
  const query = new URLSearchParams({ apiBaseUrl: controlPlaneUrl.origin, ...(fixture === undefined ? {} : { fixture, agents }) });
  void window.loadURL(`${DESKTOP_APP_ORIGIN}/index.html?${query.toString()}`);
  return window;
}

/**
 * Chromium's default menu ships Force Reload, Toggle Developer Tools and a View
 * zoom stack in an operator client that never runs untrusted code but also never
 * wants a devtools surface. Replace it with clipboard and window roles only:
 * no reload, no devtools, no navigation, and no new IPC.
 */
function configureApplicationMenu(): void {
  const template: MenuItemConstructorOptions[] = [
    ...(process.platform === "darwin"
      ? [{ role: "appMenu" as const }]
      : [{ label: "&File", submenu: [{ role: "quit" as const }] }]),
    { label: "&Edit", submenu: [{ role: "undo" as const }, { role: "redo" as const }, { type: "separator" as const }, { role: "cut" as const }, { role: "copy" as const }, { role: "paste" as const }, { role: "selectAll" as const }] },
    { label: "&Window", submenu: [{ role: "minimize" as const }, { role: "togglefullscreen" as const }, { role: "close" as const }] },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function configureSessionSecurity(): void {
  const strictCsp = contentSecurityPolicy(controlPlaneUrl.origin);
  session.defaultSession.setPermissionCheckHandler(() => false);
  session.defaultSession.setPermissionRequestHandler((_webContents, _permission, callback) => callback(false));
  session.defaultSession.on("will-download", (event) => event.preventDefault());
  session.defaultSession.webRequest.onHeadersReceived((details, callback) => {
    if (details.resourceType !== "mainFrame") {
      callback(details.responseHeaders === undefined ? {} : { responseHeaders: details.responseHeaders });
      return;
    }
    callback({
      responseHeaders: {
        ...details.responseHeaders,
        "Content-Security-Policy": [strictCsp],
      },
    });
  });
  // The WebSocket upgrade is a separate Chromium request path with its own URL
  // scheme, so the control plane's socket origin is filtered explicitly; without
  // it the PTY handshake would never reach `authorizeDataPlaneRequest` and would
  // be refused by the control plane as unauthenticated.
  session.defaultSession.webRequest.onBeforeSendHeaders({ urls: [`${controlPlaneUrl.origin}/*`, `${socketOrigin(controlPlaneUrl)}/*`] }, (details, callback) => {
    callback({
      requestHeaders: authorizeDataPlaneRequest({
        url: details.url,
        method: details.method,
        ...(details.webContentsId === undefined ? {} : { webContentsId: details.webContentsId }),
        requestHeaders: details.requestHeaders,
      }, {
        controlPlaneOrigin: controlPlaneUrl.origin,
        trustedWebContentsId: applicationWindow?.webContents.id,
        operatorToken: validatedOperatorCredential,
      }),
    });
  });
  app.on("web-contents-created", (_event, contents) => {
    contents.on("will-attach-webview", (event: { preventDefault(): void }) => event.preventDefault());
  });
}

function requireApplicationWindow(event: IpcMainInvokeEvent): BrowserWindow {
  const senderWindow = BrowserWindow.fromWebContents(event.sender);
  if (senderWindow === undefined || senderWindow !== applicationWindow) {
    throw new Error("Rejected IPC from an untrusted renderer");
  }
  return senderWindow;
}

function registerIpcHandlers(): void {
  if (ipcRegistered) return;
  ipcRegistered = true;
  ipcMain.handle(HOST_CHANNELS.appMetadata, (event) => {
    requireApplicationWindow(event);
    const platform = process.platform;
    if (platform !== "linux" && platform !== "darwin" && platform !== "win32") {
      throw new Error("Unsupported Electron platform");
    }
    return Object.freeze({
      name: app.getName(),
      version: app.getVersion(),
      platform,
      dataPlane: Object.freeze({
        controlPlaneOrigin: controlPlaneUrl.origin,
        authentication: dataPlaneAuthentication,
        ...(dataPlaneAuthentication === "unavailable" ? { problem: dataPlaneProblem } : {}),
      }),
    });
  });
  ipcMain.handle(HOST_CHANNELS.windowMinimize, (event) => requireApplicationWindow(event).minimize());
  ipcMain.handle(HOST_CHANNELS.windowToggleMaximize, (event) => {
    const window = requireApplicationWindow(event);
    if (window.isMaximized()) window.unmaximize();
    else window.maximize();
  });
  ipcMain.handle(HOST_CHANNELS.windowClose, (event) => requireApplicationWindow(event).close());
  ipcMain.handle(HOST_CHANNELS.notificationShow, (event, candidate: unknown) => {
    requireApplicationWindow(event);
    const request = assertSafeNotification(candidate);
    if (!Notification.isSupported()) return;
    new Notification(request).show();
  });
}

void app.whenReady().then(async () => {
  await registerRendererProtocol();
  let authenticated = true;
  validatedOperatorCredential = await validatedOperatorToken().catch((error: unknown) => {
    authenticated = false;
    dataPlaneAuthentication = "unavailable";
    dataPlaneProblem = error instanceof Error ? error.message : "Unknown authentication error";
    console.error(`Electron data-plane authentication unavailable: ${dataPlaneProblem}`);
    return undefined;
  });
  configureApplicationMenu();
  configureSessionSecurity();
  registerIpcHandlers();
  applicationWindow = createApplicationWindow();
  if (!authenticated) scheduleAuthenticationRetry();
  powerMonitor.on("suspend", () =>
    applicationWindow?.webContents.send(HOST_CHANNELS.lifecycle, { type: "system.suspended" }),
  );
  powerMonitor.on("resume", () =>
    applicationWindow?.webContents.send(HOST_CHANNELS.lifecycle, { type: "system.resumed" }),
  );
});

app.on("activate", () => {
  if (applicationWindow === undefined) applicationWindow = createApplicationWindow();
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});

app.on("before-quit", () => {
  if (authenticationRetry !== undefined) clearTimeout(authenticationRetry);
});

function parseFixtureScenario(value: string | undefined): string | undefined {
  return ["default", "skills", "hooks", "palette", "long", "empty", "stale", "approval", "git-conflict", "delegated", "disabled-provider", "skill-editor", "hook-editor"].includes(value ?? "") ? value : undefined;
}

function parseFixtureAgents(value: string | undefined): string {
  return value === "20" || value === "100" ? value : "8";
}

async function registerRendererProtocol(): Promise<void> {
  await protocol.handle("app", async (request) => {
    try {
      const url = new URL(request.url);
      if (url.protocol !== "app:" || url.hostname !== "punty") return new Response("Not found", { status: 404 });
      const requested = decodeURIComponent(url.pathname === "/" ? "/index.html" : url.pathname);
      const candidate = resolve(rendererDirectory, `.${requested}`);
      if (relative(rendererDirectory, candidate).startsWith(`..${sep}`) || candidate === rendererDirectory) return new Response("Not found", { status: 404 });
      const file = await readFile(candidate);
      const body = extname(candidate) === ".html"
        ? file.toString("utf8")
          .replaceAll("__PUNTY_CONTROL_PLANE_ORIGIN__", controlPlaneUrl.origin)
          .replaceAll("__PUNTY_CONTROL_PLANE_SOCKET_ORIGIN__", socketOrigin(controlPlaneUrl))
        : new Uint8Array(file);
      return new Response(body, { headers: { "Content-Type": mediaType(candidate), "Content-Security-Policy": contentSecurityPolicy(controlPlaneUrl.origin), "Cache-Control": "no-store" } });
    } catch {
      return new Response("Not found", { status: 404 });
    }
  });
}

async function validatedOperatorToken(): Promise<string | undefined> {
  const result = await authenticateDataPlane({
    controlPlaneUrl,
    fetchImpl: (input, init) => net.fetch(input, init),
    readOperatorToken: () => readPrivateOperatorToken(),
  });
  dataPlaneAuthentication = result.authentication;
  dataPlaneProblem = "";
  return result.operatorToken;
}

function scheduleAuthenticationRetry(): void {
  if (authenticationRetry !== undefined) return;
  authenticationRetry = setTimeout(() => {
    authenticationRetry = undefined;
    void validatedOperatorToken().then((token) => {
      validatedOperatorCredential = token;
      applicationWindow?.webContents.reload();
    }).catch(() => scheduleAuthenticationRetry());
  }, 2_000);
}

/** `ws://` for a loopback HTTP control plane, `wss://` for an HTTPS one. */
function socketOrigin(controlPlane: URL): string {
  return `${controlPlane.protocol === "https:" ? "wss:" : "ws:"}//${controlPlane.host}`;
}

function contentSecurityPolicy(controlPlaneOrigin: string): string {
  return [
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self'",
    "img-src 'self' data:",
    "font-src 'self'",
    // The WebSocket scheme is listed explicitly for the *same* control-plane
    // host and port. Chromium does not treat a `ws:` URL as matching an `http:`
    // source expression, so without this the one PTY socket is refused before
    // it is opened; nothing else becomes reachable, and no wildcard is used.
    `connect-src 'self' ${controlPlaneOrigin} ${socketOrigin(new URL(controlPlaneOrigin))}`,
    "frame-src 'none'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'none'",
    "frame-ancestors 'none'",
  ].join("; ");
}

function mediaType(path: string): string {
  return MEDIA_TYPES[extname(path)] ?? "application/octet-stream";
}
