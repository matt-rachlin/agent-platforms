import { constants } from "node:fs";
import { lstat, open } from "node:fs/promises";
import { homedir } from "node:os";
import { resolve } from "node:path";

export const DEFAULT_CONTROL_PLANE_URL = "http://127.0.0.1:8000";
export const DESKTOP_APP_ORIGIN = "app://punty";
export const DEFAULT_AUTH_REQUEST_TIMEOUT_MS = 3_000;
export const DEFAULT_AUTH_RESPONSE_MAX_BYTES = 64 * 1024;

const MIN_OPERATOR_TOKEN_LENGTH = 32;
const MAX_OPERATOR_TOKEN_LENGTH = 4096;
const SEGMENT = "[^/]+";
const DATA_PLANE_ROUTES: readonly Readonly<{ readonly method: string; readonly path: RegExp }>[] = Object.freeze([
  route("GET", /^\/api\/v1\/workspaces$/),
  route("GET", new RegExp(`^/api/v1/workspaces/${SEGMENT}$`)),
  route("GET", new RegExp(`^/api/v1/workspaces/${SEGMENT}/(?:runs|hook-invocations|artifacts|files|events|events/snapshot)$`)),
  route("GET", new RegExp(`^/api/v1/workspaces/${SEGMENT}/(?:git/status|repository)$`)),
  route("GET", new RegExp(`^/api/v1/runs/${SEGMENT}$`)),
  route("GET", new RegExp(`^/api/v1/runs/${SEGMENT}/(?:tasks|agents|events/snapshot)$`)),
  route("GET", /^\/api\/v1\/(?:skills|hooks|models|tools|approvals)$/),
  route("GET", new RegExp(`^/api/v1/(?:skills|hooks|worktrees)/${SEGMENT}$`)),
  route("GET", new RegExp(`^/api/v1/repositories/${SEGMENT}/(?:worktrees|remotes|integrations|status)$`)),
  // Interactive managed shells. The inventory and the health probe are reads,
  // and DELETE ends one named session inside one named workspace: it removes a
  // container the operator started and can create nothing.
  route("GET", new RegExp(`^/api/v1/workspaces/${SEGMENT}/pty/sessions$`)),
  route("DELETE", new RegExp(`^/api/v1/workspaces/${SEGMENT}/pty/sessions/${SEGMENT}$`)),
  route("GET", /^\/api\/v1\/system\/pty\/health$/),
  route("POST", new RegExp(`^/api/v1/workspaces/${SEGMENT}/(?:trust|runs)$`)),
  route("POST", new RegExp(`^/api/v1/runs/${SEGMENT}/(?:cancel|messages)$`)),
  route("POST", /^\/api\/v1\/skills$/),
  route("POST", /^\/api\/v1\/skills\/(?:resolve|invoke)$/),
  route("POST", new RegExp(`^/api/v1/skills/${SEGMENT}/(?:versions|enable|disable|deprecate|test)$`)),
  route("POST", /^\/api\/v1\/hooks$/),
  route("POST", /^\/api\/v1\/hooks\/simulate$/),
  route("POST", new RegExp(`^/api/v1/hooks/${SEGMENT}/(?:versions|enable|disable|test)$`)),
  route("POST", new RegExp(`^/api/v1/repositories/${SEGMENT}/agent-worktrees$`)),
  route("POST", new RegExp(`^/api/v1/approvals/${SEGMENT}/decision$`)),
  // Repoints one existing run's model route between turns. The body is a closed
  // `RunUpdate` (model_profile + optional model_selection) validated against the
  // enabled, healthy catalog, it creates nothing, deletes nothing, and cannot
  // widen authority: the worst an unexpected call achieves is moving a run
  // between routes the operator already enabled. Scoped to a single run ID
  // segment, so it cannot reach any collection or sibling resource.
  route("PATCH", new RegExp(`^/api/v1/runs/${SEGMENT}$`)),
  route("PATCH", new RegExp(`^/api/v1/tasks/${SEGMENT}$`)),
  route("PATCH", new RegExp(`^/api/v1/tools/${SEGMENT}$`)),
  route("DELETE", new RegExp(`^/api/v1/(?:skills|hooks)/${SEGMENT}$`)),
]);

export interface AuthenticatedRequestBoundary {
  readonly controlPlaneOrigin: string;
  readonly trustedWebContentsId: number | undefined;
  readonly operatorToken: string | undefined;
}

export interface DataPlaneRequest {
  readonly url: string;
  readonly method: string;
  readonly webContentsId?: number;
  readonly requestHeaders: Readonly<Record<string, string>>;
}

export type DataPlaneFetch = (input: string, init: RequestInit) => Promise<Response>;

export interface DataPlaneAuthenticationOptions {
  readonly controlPlaneUrl: URL;
  readonly fetchImpl: DataPlaneFetch;
  readonly readOperatorToken?: () => Promise<string>;
  readonly signal?: AbortSignal;
  readonly requestTimeoutMs?: number;
  readonly maxResponseBytes?: number;
}

export interface DataPlaneAuthenticationResult {
  readonly authentication: "authenticated" | "not-required";
  readonly operatorToken?: string;
}

export class DataPlaneAuthenticationError extends Error {
  readonly code: string;
  readonly status: number | undefined;

  constructor(code: string, message: string, status?: number) {
    super(message);
    this.name = "DataPlaneAuthenticationError";
    this.code = code;
    this.status = status;
  }
}

export function normalizeControlPlaneUrl(input: string | undefined): URL {
  const url = new URL(input?.trim() || DEFAULT_CONTROL_PLANE_URL);
  if (url.username || url.password || url.search || url.hash) throw new Error("PUNTY_API_BASE_URL cannot contain credentials, query, or fragment");
  if (url.protocol !== "http:" && url.protocol !== "https:") throw new Error("Control-plane URL must use loopback HTTP or HTTPS");
  if (url.pathname !== "/" && url.pathname !== "") throw new Error("PUNTY_API_BASE_URL must be an origin without a path");
  if (url.protocol === "http:" && !isLoopbackHostname(url.hostname)) throw new Error("Plain HTTP control-plane URLs must use a loopback host");
  return new URL(url.origin);
}

export function authorizeDataPlaneRequest(request: DataPlaneRequest, boundary: AuthenticatedRequestBoundary): Record<string, string> {
  const headers = stripAuthorization(request.requestHeaders);
  if (boundary.operatorToken === undefined || boundary.trustedWebContentsId === undefined || request.webContentsId !== boundary.trustedWebContentsId) return headers;
  const allowed = isWebSocketUrl(request.url)
    ? isAllowedDataPlaneSocket(request.url, request.method, boundary.controlPlaneOrigin)
    : isAllowedDataPlaneRequest(request.url, request.method, boundary.controlPlaneOrigin);
  if (!allowed) return headers;
  headers.Authorization = `Bearer ${boundary.operatorToken}`;
  return headers;
}

/**
 * The application's one WebSocket route, `GET /api/v1/workspaces/{id}/pty`.
 *
 * A WebSocket upgrade is a different Chromium path from `fetch`, so it needs its
 * own decision rather than falling through the REST allowlist. The property this
 * keeps is the one that matters: the renderer never receives the operator token.
 * It builds a URL and opens a socket; the main process decides whether that
 * exact URL may carry the credential, and injects it into the handshake only
 * for the trusted window, the exact control-plane host, this exact path, and a
 * closed set of query parameters. A renderer cannot reach any other route this
 * way, cannot read the header back off its own request, and gains no filesystem,
 * shell, process or credential authority: a terminal here is remote I/O over an
 * authenticated socket the host authorized, not local execution.
 */
export function isAllowedDataPlaneSocket(requestUrl: string, method: string, controlPlaneOrigin: string): boolean {
  if (method.toUpperCase() !== "GET") return false;
  let url: URL;
  try { url = new URL(requestUrl); } catch { return false; }
  if (url.protocol !== "ws:" && url.protocol !== "wss:") return false;
  const expected = new URL(controlPlaneOrigin);
  // ws matches an http control plane and wss an https one; never crossed, so a
  // plaintext socket cannot be opened against an HTTPS control plane.
  if (url.protocol !== (expected.protocol === "https:" ? "wss:" : "ws:")) return false;
  if (url.host !== expected.host) return false;
  const pathname = canonicalDataPlanePath(requestUrl, url);
  if (pathname === undefined || !PTY_SOCKET_PATH.test(pathname)) return false;
  return hasBoundedSocketQuery(url.searchParams);
}

const PTY_SOCKET_PATH = new RegExp(`^/api/v1/workspaces/${SEGMENT}/pty$`);

/**
 * Only the parameters the PTY route declares, each bounded here as well as by
 * the control plane. The host does not forward query it cannot characterize.
 */
function hasBoundedSocketQuery(query: URLSearchParams): boolean {
  const seen = new Set<string>();
  for (const [name, value] of query) {
    if (seen.has(name)) return false;
    seen.add(name);
    if (value.length > 200) return false;
    switch (name) {
      case "shell":
        if (value !== "bash" && value !== "sh") return false;
        break;
      case "cols":
      case "rows": {
        if (!/^\d{1,3}$/.test(value)) return false;
        const size = Number(value);
        if (size < 1 || size > (name === "cols" ? 500 : 200)) return false;
        break;
      }
      case "read_only":
        if (value !== "true" && value !== "false") return false;
        break;
      case "run_id":
      case "agent_instance_id":
        if (!/^[A-Za-z0-9._:-]{1,200}$/.test(value)) return false;
        break;
      default:
        return false;
    }
  }
  return true;
}

function isWebSocketUrl(requestUrl: string): boolean {
  return /^wss?:\/\//i.test(requestUrl);
}

export function isAllowedDataPlaneRequest(requestUrl: string, method: string, controlPlaneOrigin: string): boolean {
  let url: URL;
  try { url = new URL(requestUrl); } catch { return false; }
  const normalizedMethod = method.toUpperCase();
  const pathname = canonicalDataPlanePath(requestUrl, url);
  return pathname !== undefined
    && url.origin === controlPlaneOrigin
    && (
      DATA_PLANE_ROUTES.some((route) => route.method === normalizedMethod && route.path.test(pathname))
      || (normalizedMethod === "PATCH" && isCanonicalModelMutationPath(pathname))
    );
}

export async function readPrivateOperatorToken(environment: NodeJS.ProcessEnv = process.env, workingDirectory = process.cwd()): Promise<string> {
  const configured = environment.PUNTY_OPERATOR_TOKEN?.trim();
  if (configured !== undefined && configured.length > 0) return validateToken(configured, "PUNTY_OPERATOR_TOKEN");
  const dataDirectory = resolveHome(environment.PUNTY_DATA_DIR?.trim() || ".local/data", workingDirectory);
  const tokenPath = resolve(dataDirectory, "operator-token");
  const before = await lstat(tokenPath);
  if (before.isSymbolicLink() || !before.isFile()) throw new Error("Operator token path must be a regular file");
  const permissions = before.mode & 0o777;
  if (permissions !== 0o400 && permissions !== 0o600) throw new Error("Operator token file must be owner-readable only (mode 0400 or 0600)");
  const ownerUid = typeof process.getuid === "function" ? process.getuid() : undefined;
  if (ownerUid !== undefined && before.uid !== ownerUid) throw new Error("Operator token file must be owned by the current user");
  const noFollow = "O_NOFOLLOW" in constants ? constants.O_NOFOLLOW : 0;
  const handle = await open(tokenPath, constants.O_RDONLY | noFollow);
  try {
    const opened = await handle.stat();
    if (!opened.isFile() || opened.dev !== before.dev || opened.ino !== before.ino || (ownerUid !== undefined && opened.uid !== ownerUid)) throw new Error("Operator token file changed owner or identity while opening");
    const buffer = Buffer.alloc(MAX_OPERATOR_TOKEN_LENGTH + 2);
    const { bytesRead } = await handle.read(buffer, 0, buffer.length, 0);
    if (bytesRead > MAX_OPERATOR_TOKEN_LENGTH + 1) throw new Error("Operator token is too long");
    return validateToken(buffer.subarray(0, bytesRead).toString("utf8").trim(), "Operator token file");
  } finally {
    await handle.close();
  }
}

export async function authenticateDataPlane(options: DataPlaneAuthenticationOptions): Promise<DataPlaneAuthenticationResult> {
  const timeoutMs = boundedAuthenticationOption(
    options.requestTimeoutMs,
    DEFAULT_AUTH_REQUEST_TIMEOUT_MS,
    30_000,
    "requestTimeoutMs",
  );
  const maxBytes = boundedAuthenticationOption(
    options.maxResponseBytes,
    DEFAULT_AUTH_RESPONSE_MAX_BYTES,
    1024 * 1024,
    "maxResponseBytes",
  );
  const config = await boundedAuthenticationFetch(
    options.fetchImpl,
    new URL("/api/v1/auth/config", options.controlPlaneUrl).toString(),
    { method: "GET", redirect: "error" },
    options.signal,
    timeoutMs,
    maxBytes,
  );
  if (!config.response.ok) {
    throw new DataPlaneAuthenticationError(
      "auth.config.http",
      `Control-plane authentication configuration returned ${config.response.status}`,
      config.response.status,
    );
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(config.text) as unknown;
  } catch {
    throw new DataPlaneAuthenticationError("auth.config.invalid", "Control-plane authentication configuration was invalid");
  }
  if (!isRecord(parsed) || typeof parsed.auth_required !== "boolean") {
    throw new DataPlaneAuthenticationError("auth.config.invalid", "Control-plane authentication configuration was invalid");
  }
  if (!parsed.auth_required) return Object.freeze({ authentication: "not-required" as const });

  let candidate: string;
  try {
    candidate = await (options.readOperatorToken ?? (() => readPrivateOperatorToken()))();
  } catch {
    throw new DataPlaneAuthenticationError("auth.token.unavailable", "Private operator credential was unavailable");
  }
  const validation = await boundedAuthenticationFetch(
    options.fetchImpl,
    new URL("/api/v1/workspaces?limit=1", options.controlPlaneUrl).toString(),
    {
      method: "GET",
      redirect: "error",
      headers: { Authorization: `Bearer ${candidate}`, Accept: "application/json" },
    },
    options.signal,
    timeoutMs,
    maxBytes,
  );
  if (!validation.response.ok) {
    throw new DataPlaneAuthenticationError(
      validation.response.status === 401 ? "auth.token.rejected" : "auth.validation.http",
      validation.response.status === 401
        ? "Private operator credential was rejected"
        : `Control-plane credential validation returned ${validation.response.status}`,
      validation.response.status,
    );
  }
  return Object.freeze({ authentication: "authenticated" as const, operatorToken: candidate });
}

interface BoundedAuthenticationResponse {
  readonly response: Response;
  readonly text: string;
}

async function boundedAuthenticationFetch(
  fetchImpl: DataPlaneFetch,
  url: string,
  init: RequestInit,
  callerSignal: AbortSignal | undefined,
  timeoutMs: number,
  maxBytes: number,
): Promise<BoundedAuthenticationResponse> {
  if (callerSignal?.aborted) {
    throw new DataPlaneAuthenticationError("auth.request.aborted", "Control-plane authentication request was aborted");
  }
  const controller = new AbortController();
  let expired = false;
  const callerAbort = (): void => controller.abort();
  callerSignal?.addEventListener("abort", callerAbort, { once: true });
  const timeout = setTimeout(() => {
    expired = true;
    controller.abort();
  }, timeoutMs);
  try {
    const response = await raceAuthenticationAbort(
      fetchImpl(url, { ...init, signal: controller.signal }),
      controller.signal,
    );
    const declaredLength = response.headers.get("content-length");
    if (declaredLength !== null && /^\d+$/.test(declaredLength) && Number(declaredLength) > maxBytes) {
      void response.body?.cancel();
      throw new DataPlaneAuthenticationError("auth.response.too-large", "Control-plane authentication response exceeded the byte limit");
    }
    const text = await readBoundedAuthenticationText(response, maxBytes, controller.signal);
    return Object.freeze({ response, text });
  } catch (error) {
    if (error instanceof DataPlaneAuthenticationError) throw error;
    if (expired) {
      throw new DataPlaneAuthenticationError("auth.request.timeout", "Control-plane authentication request timed out");
    }
    if (callerSignal?.aborted) {
      throw new DataPlaneAuthenticationError("auth.request.aborted", "Control-plane authentication request was aborted");
    }
    throw new DataPlaneAuthenticationError("auth.request.unavailable", "Control-plane authentication request was unavailable");
  } finally {
    clearTimeout(timeout);
    callerSignal?.removeEventListener("abort", callerAbort);
  }
}

async function readBoundedAuthenticationText(response: Response, maxBytes: number, signal: AbortSignal): Promise<string> {
  if (response.body === null) return "";
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let total = 0;
  let text = "";
  let completed = false;
  try {
    while (true) {
      const result = await raceAuthenticationAbort(reader.read(), signal);
      if (result.done) {
        completed = true;
        break;
      }
      total += result.value.byteLength;
      if (total > maxBytes) {
        void reader.cancel();
        throw new DataPlaneAuthenticationError("auth.response.too-large", "Control-plane authentication response exceeded the byte limit");
      }
      text += decoder.decode(result.value, { stream: true });
    }
    return text + decoder.decode();
  } finally {
    if (!completed) void reader.cancel().catch(() => undefined);
    try { reader.releaseLock(); } catch { /* A pending net.fetch read owns the lock until cancellation settles. */ }
  }
}

function raceAuthenticationAbort<T>(operation: Promise<T>, signal: AbortSignal): Promise<T> {
  if (signal.aborted) return Promise.reject(new DOMException("Aborted", "AbortError"));
  return new Promise<T>((resolvePromise, rejectPromise) => {
    const aborted = (): void => rejectPromise(new DOMException("Aborted", "AbortError"));
    signal.addEventListener("abort", aborted, { once: true });
    operation.then(
      (value) => {
        signal.removeEventListener("abort", aborted);
        resolvePromise(value);
      },
      (error: unknown) => {
        signal.removeEventListener("abort", aborted);
        rejectPromise(error);
      },
    );
  });
}

function boundedAuthenticationOption(value: number | undefined, fallback: number, upperBound: number, name: string): number {
  const resolved = value ?? fallback;
  if (!Number.isSafeInteger(resolved) || resolved < 1 || resolved > upperBound) {
    throw new DataPlaneAuthenticationError("auth.config.invalid-bound", `${name} must be a positive integer no greater than ${upperBound}`);
  }
  return resolved;
}

function route(method: string, path: RegExp): Readonly<{ readonly method: string; readonly path: RegExp }> {
  return Object.freeze({ method, path });
}

function stripAuthorization(headers: Readonly<Record<string, string>>): Record<string, string> {
  return Object.fromEntries(Object.entries(headers).filter(([name]) => name.toLowerCase() !== "authorization"));
}

function canonicalDataPlanePath(requestUrl: string, url: URL): string | undefined {
  if (!["http:", "https:", "ws:", "wss:"].includes(url.protocol)) return undefined;
  if (url.username || url.password || url.hash || /[\u0000-\u0020\u007f-\u009f\\]/.test(requestUrl)) return undefined;
  const schemeSeparator = requestUrl.indexOf("://");
  if (schemeSeparator <= 0) return undefined;
  const authorityStart = schemeSeparator + 3;
  const pathStart = requestUrl.indexOf("/", authorityStart);
  const queryStart = requestUrl.indexOf("?", authorityStart);
  const fragmentStart = requestUrl.indexOf("#", authorityStart);
  const pathEnd = [queryStart, fragmentStart].filter((index) => index >= 0 && (pathStart < 0 || index > pathStart)).reduce((current, index) => Math.min(current, index), requestUrl.length);
  const rawPathname = pathStart < 0 || pathStart > pathEnd ? "" : requestUrl.slice(pathStart, pathEnd);
  if (rawPathname !== url.pathname || rawPathname.includes("%")) return undefined;
  return rawPathname;
}

function isCanonicalModelMutationPath(pathname: string): boolean {
  const prefix = "/api/v1/models/";
  if (!pathname.startsWith(prefix)) return false;
  const segments = pathname.slice(prefix.length).split("/");
  return segments.length >= 2 && segments.every(isCanonicalModelPathSegment);
}

function isCanonicalModelPathSegment(segment: string): boolean {
  return segment !== "."
    && segment !== ".."
    && /^[A-Za-z0-9._~!$&'()*+,;=:@-]+$/.test(segment);
}

function validateToken(token: string, source: string): string {
  if (token.length < MIN_OPERATOR_TOKEN_LENGTH || token.length > MAX_OPERATOR_TOKEN_LENGTH || /[\r\n]/.test(token)) throw new Error(`${source} must contain a ${MIN_OPERATOR_TOKEN_LENGTH}-${MAX_OPERATOR_TOKEN_LENGTH} character token`);
  return token;
}

function resolveHome(path: string, workingDirectory: string): string {
  if (path === "~") return homedir();
  if (path.startsWith("~/")) return resolve(homedir(), path.slice(2));
  return resolve(workingDirectory, path);
}

function isLoopbackHostname(hostname: string): boolean {
  const normalized = hostname.toLowerCase().replace(/^\[|\]$/g, "");
  return normalized === "localhost" || normalized === "127.0.0.1" || normalized === "::1";
}

function isRecord(value: unknown): value is Readonly<Record<string, unknown>> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
