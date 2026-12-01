import type {
  CanonicalEvent,
  EventSubscription,
  EventUnsubscribe,
  JsonValue,
  ProjectionHealth,
  ProjectionKey,
  ProjectionProblem,
  ServiceCatalog,
} from "@punty/app-contracts";

export interface BrowserHttpRequest {
  readonly method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  readonly path: `/${string}`;
  readonly query?: Readonly<Record<string, string | number | boolean | undefined>>;
  readonly body?: JsonValue;
  readonly signal?: AbortSignal;
  readonly idempotencyKey?: string;
}

export interface BrowserHttpClient {
  request<T>(request: BrowserHttpRequest): Promise<T>;
}

export interface GeneratedServiceClientFactory {
  create(client: BrowserHttpClient): ServiceCatalog;
}

export interface EventSourceLike {
  onopen: ((event: Event) => void) | null;
  onmessage: ((event: MessageEvent<string>) => void) | null;
  onerror: ((event: Event) => void) | null;
  close(): void;
}

export type EventSourceFactory = (
  url: string,
  init: { readonly withCredentials: boolean },
) => EventSourceLike;

export interface BrowserPlatformOptions {
  readonly apiBaseUrl: string;
  readonly eventsPath?: `/${string}`;
  readonly fetchImpl?: typeof fetch;
  readonly eventSourceFactory?: EventSourceFactory;
  readonly accessToken?: () => string | undefined;
  readonly withCredentials?: boolean;
  readonly serviceClientFactory: GeneratedServiceClientFactory;
  readonly eventCursor?: "run-sequence" | "workspace-global-sequence";
  /**
   * Cursor the stream resumes from when it has not yet observed an event.
   * Without it a control plane that replays its history on connect delivers
   * every past event again, which the caller has already loaded through its
   * snapshot read. Consulted at connect time, so a caller can publish the
   * cursor after its initial load.
   */
  readonly initialCursor?: () => string | undefined;
  /** Per-request deadline, including bounded response-body consumption. */
  readonly requestTimeoutMs?: number;
  /** Maximum encoded response bytes accepted from the control plane. */
  readonly maxResponseBytes?: number;
}

export interface ProjectionEventTarget {
  apply(event: CanonicalEvent): boolean;
  setHealth(key: ProjectionKey, health: ProjectionHealth, problem?: ProjectionProblem): void;
}

export interface BrowserApplicationPlatform {
  readonly kind: "browser";
  readonly services: ServiceCatalog;
  readonly events: EventSubscription;
  connect(target?: ProjectionEventTarget, affectedProjections?: readonly ProjectionKey[]): () => void;
}

export class BrowserHttpError extends Error {
  readonly status: number;
  readonly code: string;
  readonly body: unknown;

  constructor(status: number, code: string, message: string, body: unknown) {
    super(message);
    this.name = "BrowserHttpError";
    this.status = status;
    this.code = code;
    this.body = body;
  }
}

const DEFAULT_REQUEST_TIMEOUT_MS = 15_000;
const MAX_REQUEST_TIMEOUT_MS = 120_000;
const DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024;
const MAX_CONFIGURABLE_RESPONSE_BYTES = 16 * 1024 * 1024;

export function createBrowserPlatform(options: BrowserPlatformOptions): BrowserApplicationPlatform {
  const baseUrl = normalizeBaseUrl(options.apiBaseUrl);
  const httpClient = createHttpClient(baseUrl, options);
  const eventHub = new BrowserEventHub(
    new URL(options.eventsPath ?? "/api/events", baseUrl).toString(),
    options.eventSourceFactory ?? nativeEventSourceFactory,
    options.withCredentials ?? true,
    options.eventCursor ?? (options.eventsPath?.includes("/workspaces/") ? "workspace-global-sequence" : "run-sequence"),
    options.initialCursor,
  );

  return Object.freeze({
    kind: "browser" as const,
    services: options.serviceClientFactory.create(httpClient),
    events: eventHub,
    connect(target?: ProjectionEventTarget, affectedProjections: readonly ProjectionKey[] = []) {
      const unsubscribeEvent =
        target === undefined ? () => undefined : eventHub.subscribe([], (event) => target.apply(event));
      const unsubscribeStatus =
        target === undefined
          ? () => undefined
          : eventHub.subscribeStatus((health, problem) => {
              for (const key of affectedProjections) {
                target.setHealth(key, health, problem);
              }
            });
      if (target !== undefined) {
        for (const key of affectedProjections) target.setHealth(key, "loading");
      }
      const disconnect = eventHub.connect();
      return () => {
        unsubscribeStatus();
        unsubscribeEvent();
        disconnect();
      };
    },
  });
}

function createHttpClient(baseUrl: URL, options: BrowserPlatformOptions): BrowserHttpClient {
  const fetchImpl = options.fetchImpl ?? globalThis.fetch.bind(globalThis);
  const requestTimeoutMs = boundedOption(
    options.requestTimeoutMs,
    DEFAULT_REQUEST_TIMEOUT_MS,
    MAX_REQUEST_TIMEOUT_MS,
    "requestTimeoutMs",
  );
  const maxResponseBytes = boundedOption(
    options.maxResponseBytes,
    DEFAULT_MAX_RESPONSE_BYTES,
    MAX_CONFIGURABLE_RESPONSE_BYTES,
    "maxResponseBytes",
  );
  return Object.freeze({
    async request<T>(request: BrowserHttpRequest): Promise<T> {
      const url = new URL(request.path, baseUrl);
      for (const [key, value] of Object.entries(request.query ?? {})) {
        if (value !== undefined) url.searchParams.set(key, String(value));
      }
      const accessToken = options.accessToken?.();
      const headers = new Headers({ Accept: "application/json" });
      if (request.body !== undefined) headers.set("Content-Type", "application/json");
      if (accessToken !== undefined) headers.set("Authorization", `Bearer ${accessToken}`);
      if (request.idempotencyKey !== undefined) headers.set("Idempotency-Key", request.idempotencyKey);
      if (request.signal?.aborted) throw transportError("http.request.aborted", "Control-plane request was aborted");
      const boundary = createRequestBoundary(request.signal, requestTimeoutMs);
      try {
        const response = await raceWithAbort(fetchImpl(url, {
          method: request.method,
          headers,
          credentials: options.withCredentials === false ? "same-origin" : "include",
          ...(request.body === undefined ? {} : { body: JSON.stringify(request.body) }),
          signal: boundary.signal,
        }), boundary.signal);
        const body = await parseResponseBody(response, maxResponseBytes, boundary.signal);
        if (!response.ok) {
          const problem = isRecord(body) ? body : {};
          throw new BrowserHttpError(
            response.status,
            typeof problem.code === "string" ? problem.code : "http.request.failed",
            typeof problem.detail === "string"
              ? problem.detail
              : typeof problem.message === "string"
                ? problem.message
                : `Request failed with ${response.status}`,
            body,
          );
        }
        return body as T;
      } catch (error) {
        if (error instanceof BrowserHttpError) throw error;
        if (boundary.deadlineExpired()) {
          throw transportError("http.request.timeout", "Control-plane request timed out");
        }
        if (request.signal?.aborted) {
          throw transportError("http.request.aborted", "Control-plane request was aborted");
        }
        throw transportError("http.request.unavailable", "Control-plane request is unavailable");
      } finally {
        boundary.close();
      }
    },
  });
}

class BrowserEventHub implements EventSubscription {
  readonly #url: string;
  readonly #factory: EventSourceFactory;
  readonly #withCredentials: boolean;
  readonly #eventCursor: "run-sequence" | "workspace-global-sequence";
  readonly #subscriptions = new Set<{
    readonly eventTypes: ReadonlySet<string>;
    readonly listener: (event: CanonicalEvent) => void;
  }>();
  readonly #statusListeners = new Set<
    (health: ProjectionHealth, problem?: ProjectionProblem) => void
  >();
  readonly #initialCursor: (() => string | undefined) | undefined;
  #source: EventSourceLike | undefined;
  #referenceCount = 0;
  #lastCursor: string | undefined;
  #reconnectTimer: ReturnType<typeof setTimeout> | undefined;

  constructor(url: string, factory: EventSourceFactory, withCredentials: boolean, eventCursor: "run-sequence" | "workspace-global-sequence", initialCursor?: () => string | undefined) {
    this.#url = url;
    this.#factory = factory;
    this.#withCredentials = withCredentials;
    this.#eventCursor = eventCursor;
    this.#initialCursor = initialCursor;
  }

  subscribe(eventTypes: readonly string[], listener: (event: CanonicalEvent) => void): EventUnsubscribe {
    const subscription = { eventTypes: new Set(eventTypes), listener };
    this.#subscriptions.add(subscription);
    return () => this.#subscriptions.delete(subscription);
  }

  subscribeStatus(
    listener: (health: ProjectionHealth, problem?: ProjectionProblem) => void,
  ): EventUnsubscribe {
    this.#statusListeners.add(listener);
    return () => this.#statusListeners.delete(listener);
  }

  connect(): () => void {
    this.#referenceCount++;
    this.#open();
    return () => {
      this.#referenceCount = Math.max(0, this.#referenceCount - 1);
      if (this.#referenceCount === 0) {
        if (this.#reconnectTimer !== undefined) clearTimeout(this.#reconnectTimer);
        this.#reconnectTimer = undefined;
        this.#source?.close();
        this.#source = undefined;
      }
    };
  }

  #open(): void {
    if (this.#source !== undefined || this.#referenceCount === 0) return;
    const url = new URL(this.#url);
    const cursor = this.#lastCursor ?? this.#initialCursor?.();
    if (cursor !== undefined) {
      url.searchParams.set(
        this.#eventCursor === "workspace-global-sequence" ? "after_global_sequence" : "after_sequence",
        cursor,
      );
    }
    const source = this.#factory(url.toString(), { withCredentials: this.#withCredentials });
    source.onopen = () => this.#emitStatus("ready");
    source.onerror = () => {
      if (this.#source !== source) return;
      this.#emitStatus("stale", {
        code: "events.disconnected",
        message: "Canonical event stream is reconnecting from its last confirmed cursor",
        retryable: true,
        observedAt: new Date().toISOString(),
      });
      source.close();
      this.#source = undefined;
      if (this.#referenceCount > 0) {
        this.#reconnectTimer = setTimeout(() => {
          this.#reconnectTimer = undefined;
          this.#open();
        }, 750);
      }
    };
    source.onmessage = (message) => {
      let event: CanonicalEvent;
      try {
        event = decodeCanonicalEvent(message.data, this.#eventCursor);
      } catch {
        this.#emitStatus("degraded", {
          code: "events.invalid-envelope",
          message: "An invalid canonical event was rejected",
          retryable: false,
          observedAt: new Date().toISOString(),
        });
        return;
      }
      this.#lastCursor = event.cursor;
      for (const subscription of [...this.#subscriptions]) {
        if (subscription.eventTypes.size === 0 || subscription.eventTypes.has(event.eventType)) {
          subscription.listener(event);
        }
      }
    };
    this.#source = source;
  }

  #emitStatus(health: ProjectionHealth, problem?: ProjectionProblem): void {
    for (const listener of [...this.#statusListeners]) {
      listener(health, problem);
    }
  }
}

function nativeEventSourceFactory(url: string, init: { readonly withCredentials: boolean }): EventSourceLike {
  return new EventSource(url, init);
}

function normalizeBaseUrl(input: string): URL {
  const url = new URL(input);
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new Error("Browser API base URL must use HTTP or HTTPS");
  }
  if (url.username || url.password) {
    throw new Error("Browser API base URL cannot contain credentials");
  }
  return url;
}

export function decodeCanonicalEvent(input: string, cursorKind: "run-sequence" | "workspace-global-sequence" = "run-sequence"): CanonicalEvent {
  const parsed: unknown = JSON.parse(input);
  if (!isRecord(parsed)) throw new Error("Canonical event must be an object");
  const eventId = stringField(parsed, "eventId", "event_id");
  const eventType = stringField(parsed, "eventType", "event_kind");
  const occurredAt = stringField(parsed, "occurredAt", "occurred_at");
  const correlationId = stringField(parsed, "correlationId", "correlation_id");
  const rawCursor = parsed.cursor ?? (cursorKind === "workspace-global-sequence" ? parsed.global_sequence : parsed.sequence);
  if (typeof rawCursor !== "string" && typeof rawCursor !== "number") {
    throw new Error("Canonical event cursor/sequence must be a string or number");
  }
  if (!isRecord(parsed.actor) || typeof parsed.actor.type !== "string" || typeof parsed.actor.id !== "string") {
    throw new Error("Canonical event actor is invalid");
  }
  if (!("payload" in parsed)) throw new Error("Canonical event payload is required");
  const actorType = normalizeActorType(parsed.actor.type);
  const aggregate = isRecord(parsed.aggregate) ? parsed.aggregate : undefined;
  const camelResource = isRecord(parsed.resource) ? parsed.resource : undefined;
  const projection =
    typeof camelResource?.projection === "string"
      ? camelResource.projection
      : typeof aggregate?.type === "string"
        ? projectionForAggregate(aggregate.type)
        : undefined;
  const resourceId =
    typeof camelResource?.id === "string"
      ? camelResource.id
      : typeof aggregate?.id === "string"
        ? aggregate.id
        : undefined;
  const causationId = optionalString(parsed, "causationId", "causation_id");
  const workspaceId = optionalString(parsed, "workspaceId", "workspace_id");
  const runId = optionalString(parsed, "runId", "run_id");
  const metadata = isRecord(parsed.metadata) ? parsed.metadata as JsonValue : undefined;
  return Object.freeze({
    eventId,
    eventType,
    occurredAt,
    cursor: String(rawCursor),
    correlationId,
    ...(causationId === undefined ? {} : { causationId }),
    actor: Object.freeze({ type: actorType, id: parsed.actor.id }),
    ...(workspaceId === undefined ? {} : { workspaceId }),
    ...(runId === undefined ? {} : { runId }),
    ...(projection === undefined
      ? {}
      : { resource: Object.freeze({ projection, ...(resourceId === undefined ? {} : { id: resourceId }) }) }),
    ...(metadata === undefined ? {} : { evidence: Object.freeze({ metadata }) }),
    payload: parsed.payload as JsonValue,
  });
}

function stringField(value: Record<string, unknown>, camel: string, snake: string): string {
  const candidate = value[camel] ?? value[snake];
  if (typeof candidate !== "string") throw new Error(`Canonical event ${camel}/${snake} must be a string`);
  return candidate;
}

function optionalString(value: Record<string, unknown>, camel: string, snake: string): string | undefined {
  const candidate = value[camel] ?? value[snake];
  return typeof candidate === "string" ? candidate : undefined;
}

function normalizeActorType(value: string): CanonicalEvent["actor"]["type"] {
  if (value === "operator" || value === "agent" || value === "system" || value === "service") return value;
  if (value === "worker") return "agent";
  if (value === "tool" || value === "provider") return "service";
  throw new Error(`Canonical event actor type ${value} is invalid`);
}

function projectionForAggregate(type: string): ProjectionKey {
  if (type === "workspace") return "workspaces";
  if (type === "run") return "runs";
  if (type === "task") return "tasks";
  if (type.includes("agent")) return "agents";
  if (type.startsWith("skill")) return "skills.catalog";
  if (type.startsWith("hook")) return "hooks.registry";
  if (type.startsWith("git") || type.includes("worktree") || type.includes("repository")) return "git.workspaces";
  if (type.startsWith("artifact")) return "artifacts";
  if (type.startsWith("approval")) return "approvals";
  if (type.includes("process") || type.includes("execution")) return "processes";
  return type;
}

async function parseResponseBody(response: Response, maxBytes: number, signal: AbortSignal): Promise<unknown> {
  if (response.status === 204) return null;
  const declaredLength = response.headers.get("content-length");
  if (declaredLength !== null && /^\d+$/.test(declaredLength) && Number(declaredLength) > maxBytes) {
    void response.body?.cancel();
    throw transportError("http.response.too-large", "Control-plane response exceeded the configured byte limit");
  }
  const text = await readBoundedResponseText(response, maxBytes, signal);
  if (!isJsonMediaType(response.headers.get("content-type") ?? "")) return text;
  try {
    return JSON.parse(text) as unknown;
  } catch {
    throw transportError("http.response.invalid-json", "Control-plane response was not valid JSON");
  }
}

/**
 * RFC 6839 structured suffix. `application/problem+json` (RFC 9457) is what the
 * control plane returns for errors; a plain `includes("application/json")` test
 * dropped every problem body and left the UI showing "Request failed with 404"
 * instead of the server's `detail`.
 */
function isJsonMediaType(contentType: string): boolean {
  const essence = (contentType.split(";", 1)[0] ?? "").trim().toLowerCase();
  return essence === "application/json" || essence === "text/json" || essence.endsWith("+json");
}

async function readBoundedResponseText(response: Response, maxBytes: number, signal: AbortSignal): Promise<string> {
  if (response.body === null) return "";
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let total = 0;
  let text = "";
  let completed = false;
  try {
    while (true) {
      const result = await raceWithAbort(reader.read(), signal);
      if (result.done) {
        completed = true;
        break;
      }
      total += result.value.byteLength;
      if (total > maxBytes) {
        void reader.cancel();
        throw transportError("http.response.too-large", "Control-plane response exceeded the configured byte limit");
      }
      text += decoder.decode(result.value, { stream: true });
    }
    return text + decoder.decode();
  } finally {
    if (!completed) void reader.cancel().catch(() => undefined);
    try { reader.releaseLock(); } catch { /* A pending platform read owns the lock until cancellation settles. */ }
  }
}

interface RequestBoundary {
  readonly signal: AbortSignal;
  deadlineExpired(): boolean;
  close(): void;
}

function createRequestBoundary(callerSignal: AbortSignal | undefined, timeoutMs: number): RequestBoundary {
  const controller = new AbortController();
  let expired = false;
  const callerAbort = (): void => controller.abort();
  callerSignal?.addEventListener("abort", callerAbort, { once: true });
  const timeout = setTimeout(() => {
    expired = true;
    controller.abort();
  }, timeoutMs);
  return Object.freeze({
    signal: controller.signal,
    deadlineExpired: () => expired,
    close() {
      clearTimeout(timeout);
      callerSignal?.removeEventListener("abort", callerAbort);
    },
  });
}

function raceWithAbort<T>(operation: Promise<T>, signal: AbortSignal): Promise<T> {
  if (signal.aborted) return Promise.reject(new DOMException("Aborted", "AbortError"));
  return new Promise<T>((resolve, reject) => {
    const aborted = (): void => reject(new DOMException("Aborted", "AbortError"));
    signal.addEventListener("abort", aborted, { once: true });
    operation.then(
      (value) => {
        signal.removeEventListener("abort", aborted);
        resolve(value);
      },
      (error: unknown) => {
        signal.removeEventListener("abort", aborted);
        reject(error);
      },
    );
  });
}

function transportError(code: string, message: string): BrowserHttpError {
  return new BrowserHttpError(0, code, message, null);
}

function boundedOption(value: number | undefined, fallback: number, upperBound: number, name: string): number {
  const resolved = value ?? fallback;
  if (!Number.isSafeInteger(resolved) || resolved < 1 || resolved > upperBound) {
    throw new Error(`${name} must be a positive integer no greater than ${upperBound}`);
  }
  return resolved;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
