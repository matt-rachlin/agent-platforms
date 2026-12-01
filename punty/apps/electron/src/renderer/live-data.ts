import {
  PROJECTION_KEYS,
  type ApprovalSummary,
  type CanonicalEvent,
  type ConversationSummary,
  type EventSubscription,
  type GitWorkspacesProjection,
  type HooksProjection,
  type InteractiveSessionOpener,
  type InteractiveSessionSummary,
  type JsonValue,
  type ProcessSummary,
  type ProjectionKey,
  type RunSummary,
  type ServiceCatalog,
  type SkillsProjection,
  type TranscriptEntry,
  type TranscriptProjection,
  type WorkspaceSummary,
  type WorkspaceTreeProjection,
} from "@punty/app-contracts";
import {
  BrowserHttpError,
  ServiceCapabilityUnavailableError,
  createPuntyServiceClientFactory,
  createBrowserPlatform,
  createInteractiveSessionTransport,
  type EventSourceFactory,
  type InteractiveSessionSocketFactory,
} from "@punty/platform-browser";
import { InMemoryProjectionStore } from "@punty/projection-store";

export interface LiveWorkbenchData {
  readonly store: InMemoryProjectionStore;
  readonly services: ServiceCatalog;
  /**
   * Attaches an interactive sandbox terminal over the control plane's one
   * WebSocket route. The renderer holds no credential: in the desktop host the
   * main process injects the operator token into the upgrade request for this
   * exact path, and it never crosses the preload bridge.
   */
  readonly openShellSession: InteractiveSessionOpener;
  /** Stable across workspace switches; forwards the currently bound stream. */
  readonly events: EventSubscription;
  readonly workspaceId?: string;
  readonly runId?: string;
  /**
   * Rebinds every workspace-scoped projection — files, runs/conversations,
   * Skills, Hooks, Git, models, tools — plus the run selection, the transcript
   * and the canonical event stream to another authoritative workspace. The
   * "Active workspace" control listed one hardcoded workspace and changed
   * nothing; this is what makes it a real switcher.
   */
  readonly selectWorkspace: (workspaceId: string) => Promise<string | undefined>;
  /**
   * Rebinds every run-scoped projection, including the transcript, to another
   * authoritative run. Selecting a conversation previously moved the breadcrumb
   * only: the run-scoped reads stayed pinned to the run resolved at load.
   */
  readonly selectRun: (runId: string | undefined) => void;
  /** Re-reads the workspace-scoped projections on explicit operator request. */
  readonly reloadWorkspace: () => Promise<void>;
  readonly disconnect: () => void;
}

export interface LiveWorkbenchOptions {
  readonly apiBaseUrl?: string;
  /** Injectable transports; the renderer uses the platform defaults. */
  readonly fetchImpl?: typeof fetch;
  readonly eventSourceFactory?: EventSourceFactory;
  /** Injectable PTY socket transport; the renderer uses the platform default. */
  readonly socketFactory?: InteractiveSessionSocketFactory;
  /** Coalescing window for event-driven refreshes and selection rebinds. */
  readonly refreshDebounceMs?: number;
}

/** Projections whose contents belong to one run and must follow the selection. */
const RUN_SCOPED_KEYS = Object.freeze([
  PROJECTION_KEYS.tasks,
  PROJECTION_KEYS.agents,
  PROJECTION_KEYS.artifacts,
  PROJECTION_KEYS.transcript,
  PROJECTION_KEYS.approvals,
] as const);

/** Projections that belong to one workspace and must follow that selection. */
const WORKSPACE_SCOPED_KEYS = Object.freeze([
  PROJECTION_KEYS.runs,
  PROJECTION_KEYS.conversations,
  PROJECTION_KEYS.skills,
  PROJECTION_KEYS.hooks,
  PROJECTION_KEYS.gitWorkspaces,
  PROJECTION_KEYS.workspaceTree,
  PROJECTION_KEYS.models,
  PROJECTION_KEYS.tools,
  // Interactive managed shells are bound to a workspace, not to a run: a
  // session may be opened without one, and it outlives any single turn.
  PROJECTION_KEYS.processes,
] as const);

const API_BASE_URL = "http://127.0.0.1:8000";
const DEFAULT_REFRESH_DEBOUNCE_MS = 120;
const LIVE_KEYS = Object.freeze([
  PROJECTION_KEYS.workspaces,
  PROJECTION_KEYS.runs,
  PROJECTION_KEYS.tasks,
  PROJECTION_KEYS.agents,
  PROJECTION_KEYS.skills,
  PROJECTION_KEYS.hooks,
  PROJECTION_KEYS.gitWorkspaces,
  PROJECTION_KEYS.models,
  PROJECTION_KEYS.tools,
  PROJECTION_KEYS.processes,
  PROJECTION_KEYS.artifacts,
  PROJECTION_KEYS.transcript,
  PROJECTION_KEYS.approvals,
  PROJECTION_KEYS.workspaceTree,
  PROJECTION_KEYS.conversations,
] as const);

export async function loadLiveWorkbenchData(input: string | LiveWorkbenchOptions = {}): Promise<LiveWorkbenchData> {
  const options: LiveWorkbenchOptions = typeof input === "string" ? { apiBaseUrl: input } : input;
  const apiBaseUrl = options.apiBaseUrl ?? API_BASE_URL;
  const debounceMs = options.refreshDebounceMs ?? DEFAULT_REFRESH_DEBOUNCE_MS;
  const transport = Object.freeze({
    ...(options.fetchImpl === undefined ? {} : { fetchImpl: options.fetchImpl }),
    ...(options.eventSourceFactory === undefined ? {} : { eventSourceFactory: options.eventSourceFactory }),
  });
  const store = new InMemoryProjectionStore();
  for (const key of LIVE_KEYS) store.setHealth(key, "loading");
  // Backend-gated, not broken: no telemetry or quota route exists in the v1 API,
  // so there is nothing to read and nothing is invented in its place.
  store.setHealth(PROJECTION_KEYS.telemetry, "unavailable", problem("telemetry.unavailable", "Backend-gated: the v1 API exposes no telemetry or quota route, so quota windows and aggregate context usage cannot be read.", false));
  // One HTTP client for every workspace: only the canonical event stream is
  // workspace-scoped, so switching rebinds the stream, not the service catalog.
  const httpPlatform = createBrowserPlatform({
    apiBaseUrl,
    eventsPath: "/api/v1/workspaces/unresolved/events",
    serviceClientFactory: createPuntyServiceClientFactory(),
    eventCursor: "workspace-global-sequence",
    ...transport,
  });
  const services = httpPlatform.services;
  const openShellSession = createInteractiveSessionTransport({
    apiBaseUrl,
    ...(options.socketFactory === undefined ? {} : { socketFactory: options.socketFactory }),
  });
  const fanout = new WorkspaceEventFanout();

  const loadWorkspaces = async (): Promise<readonly WorkspaceSummary[]> => {
    try {
      const workspaces = (await services.workspaces.list()).items;
      store.publish({ key: PROJECTION_KEYS.workspaces, data: workspaces, health: "ready", updatedAt: now(), problem: undefined });
      return workspaces;
    } catch (error) {
      store.setHealth(PROJECTION_KEYS.workspaces, "unavailable", errorProblem("workspaces", error));
      return store.read<readonly WorkspaceSummary[]>(PROJECTION_KEYS.workspaces)?.data ?? [];
    }
  };

  const workspaces = await loadWorkspaces();
  /**
   * Highest canonical global sequence this client has already incorporated.
   * The workspace event stream replays its whole history when it is opened
   * without a cursor, which re-triggered the debounced refresh and made every
   * endpoint load exactly twice per page load. Seeding the stream from the
   * snapshot cursor removes the replay instead of papering over it.
   */
  let appliedGlobalSequence = 0;
  let activeWorkspaceId: string | undefined;
  let activeRunId: string | undefined;
  let workspaceGeneration = 0;
  let runGeneration = 0;
  // A workspace without a Git repository answers 404 forever. Publishing the
  // authoritative empty result once stops the UI re-polling a known-absent
  // resource three times per page load. Reset on every workspace rebind.
  let gitRepositoryAbsent = false;
  let disconnectStream = (): void => undefined;
  let refreshTimer: ReturnType<typeof setTimeout> | undefined;
  let pendingWorkspaceRefresh = false;
  let pendingRunRefresh = false;

  const refreshWorkspaceScoped = async (includeWorkspaceList = true): Promise<void> => {
    const workspaceId = activeWorkspaceId;
    const generation = workspaceGeneration;
    const current = (): boolean => generation === workspaceGeneration;
    if (workspaceId === undefined) return;
    await Promise.all([
      ...(includeWorkspaceList ? [loadWorkspaces()] : []),
      publishFrom(store, PROJECTION_KEYS.runs, async () => {
        const runs = (await services.runs.list(workspaceId)).items;
        if (current()) store.publish({ key: PROJECTION_KEYS.conversations, data: runs.map(mapConversation), health: "ready", updatedAt: now(), problem: undefined });
        return runs;
      }, current),
      publishFrom(store, PROJECTION_KEYS.skills, async () => {
        const skills = await services.skills.list(workspaceId);
        return Object.freeze({ skills, resolvedCommands: Object.freeze(Object.fromEntries(skills.filter((skill) => skill.eligible && !skill.collision).map((skill) => [skill.command, skill.id]))) }) satisfies SkillsProjection;
      }, current),
      publishFrom(store, PROJECTION_KEYS.hooks, async () => Object.freeze({ hooks: await services.hooks.list(workspaceId), recentInvocations: (await services.hooks.recentInvocations(workspaceId, { limit: 30 })).items }) satisfies HooksProjection, current),
      loadGitWorkspaces(workspaceId, current),
      publishFrom(store, PROJECTION_KEYS.workspaceTree, async () => Object.freeze({ workspaceId, entries: await services.workspaceFiles.list(workspaceId) }) satisfies WorkspaceTreeProjection, current),
      publishFrom(store, PROJECTION_KEYS.models, () => services.models.list(workspaceId), current),
      publishFrom(store, PROJECTION_KEYS.tools, () => services.tools.list(workspaceId), current),
      publishFrom(store, PROJECTION_KEYS.processes, async () => {
        const inventory = await services.interactiveSessions.list(workspaceId);
        return Object.freeze(inventory.sessions.map(mapInteractiveSession));
      }, current),
    ]);
  };

  const loadGitWorkspaces = async (workspaceId: string, current: () => boolean): Promise<void> => {
    if (gitRepositoryAbsent) return;
    try {
      const repositories = await services.gitWorkspaces.listRepositories(workspaceId);
      if (!current()) return;
      store.publish({ key: PROJECTION_KEYS.gitWorkspaces, data: Object.freeze({ repositories }) satisfies GitWorkspacesProjection, health: "ready", updatedAt: now(), problem: undefined });
    } catch (error) {
      if (!current()) return;
      if (error instanceof BrowserHttpError && error.status === 404) {
        gitRepositoryAbsent = true;
        store.publish({ key: PROJECTION_KEYS.gitWorkspaces, data: Object.freeze({ repositories: [] }) satisfies GitWorkspacesProjection, health: "ready", updatedAt: now(), problem: undefined });
        return;
      }
      store.setHealth(PROJECTION_KEYS.gitWorkspaces, error instanceof ServiceCapabilityUnavailableError ? "unavailable" : "degraded", errorProblem("gitWorkspaces", error));
    }
  };

  const refreshRunScoped = async (): Promise<void> => {
    const generation = ++runGeneration;
    const workspaceId = activeWorkspaceId;
    const runId = activeRunId;
    const current = (): boolean => generation === runGeneration;
    if (runId === undefined || workspaceId === undefined) {
      for (const key of RUN_SCOPED_KEYS) store.setHealth(key, "unavailable", problem("run.unselected", "Select or create a run to load this projection.", false));
      return;
    }
    await Promise.all([
      publishFrom(store, PROJECTION_KEYS.tasks, async () => (await services.tasks.list(runId)).items, current),
      publishFrom(store, PROJECTION_KEYS.agents, async () => (await services.agents.list(runId)).items, current),
      publishFrom(store, PROJECTION_KEYS.artifacts, async () => (await services.artifacts.list(runId)).items, current),
      publishFrom(store, PROJECTION_KEYS.approvals, async () => (await services.approvals.list(runId)).map(mapApproval), current),
      publishFrom(store, PROJECTION_KEYS.transcript, async () => {
        // One authoritative workspace snapshot, scoped to the selected run by
        // the canonical `run_id` on each event. It also carries the global
        // sequence the live stream must resume from.
        const events = await services.transcript.workspaceSnapshot(workspaceId);
        appliedGlobalSequence = Math.max(appliedGlobalSequence, highestGlobalSequence(events));
        const scoped = events.filter((event) => event.runId === runId);
        return Object.freeze({ entries: Object.freeze(scoped.map(eventToTranscriptEntry)), scope: "primary" }) satisfies TranscriptProjection;
      }, current),
    ]);
  };

  /**
   * Every rebind and every canonical event lands in one coalescing window.
   * Creating a run used to fire the run-scoped set twice — once from the
   * selection rebind and once from the SSE echo of the same command — plus a
   * redundant full workspace reload.
   */
  const scheduleRefresh = (scope: { readonly workspace?: boolean; readonly run?: boolean }): void => {
    pendingWorkspaceRefresh ||= scope.workspace === true;
    pendingRunRefresh ||= scope.run === true;
    if (refreshTimer !== undefined) return;
    refreshTimer = setTimeout(() => {
      refreshTimer = undefined;
      const workspace = pendingWorkspaceRefresh;
      const run = pendingRunRefresh;
      pendingWorkspaceRefresh = false;
      pendingRunRefresh = false;
      if (workspace) void refreshWorkspaceScoped();
      if (run) void refreshRunScoped();
    }, debounceMs);
  };

  const connectStream = (workspaceId: string): void => {
    const platform = createBrowserPlatform({
      apiBaseUrl,
      eventsPath: `/api/v1/workspaces/${workspaceId}/events`,
      serviceClientFactory: createPuntyServiceClientFactory(),
      eventCursor: "workspace-global-sequence",
      initialCursor: () => appliedGlobalSequence > 0 ? String(appliedGlobalSequence) : undefined,
      ...transport,
    });
    const disconnectEvents = platform.connect(store, LIVE_KEYS);
    const unsubscribeFanout = platform.events.subscribe([], (event) => fanout.emit(event));
    const unsubscribeRefresh = platform.events.subscribe([], (event) => {
      const sequence = Number(event.cursor);
      // Defensive: a reconnect without an accepted cursor must not replay the
      // history into a refresh storm.
      if (Number.isFinite(sequence) && sequence <= appliedGlobalSequence) return;
      if (Number.isFinite(sequence)) appliedGlobalSequence = Math.max(appliedGlobalSequence, sequence);
      scheduleRefresh({ workspace: true, run: true });
    });
    disconnectStream = () => {
      unsubscribeRefresh();
      unsubscribeFanout();
      disconnectEvents();
      disconnectStream = () => undefined;
    };
  };

  const defaultRunId = (): string | undefined => {
    const runs = store.read<readonly RunSummary[]>(PROJECTION_KEYS.runs)?.data ?? [];
    return runs.find((run) => run.state === "running" || run.state === "waiting")?.id ?? runs[0]?.id;
  };

  const bindWorkspace = async (workspaceId: string): Promise<string | undefined> => {
    disconnectStream();
    if (refreshTimer !== undefined) clearTimeout(refreshTimer);
    refreshTimer = undefined;
    pendingWorkspaceRefresh = false;
    pendingRunRefresh = false;
    workspaceGeneration++;
    activeWorkspaceId = workspaceId;
    activeRunId = undefined;
    gitRepositoryAbsent = false;
    appliedGlobalSequence = 0;
    const generation = workspaceGeneration;
    for (const key of WORKSPACE_SCOPED_KEYS) store.setHealth(key, "loading");
    for (const key of RUN_SCOPED_KEYS) store.setHealth(key, "loading");
    await refreshWorkspaceScoped(false);
    if (generation !== workspaceGeneration) return undefined;
    activeRunId = defaultRunId();
    await refreshRunScoped();
    if (generation !== workspaceGeneration) return undefined;
    // The stream opens only once the snapshot cursor is known, so the control
    // plane does not replay history the snapshot already carried.
    connectStream(workspaceId);
    return activeRunId;
  };

  const initialWorkspaceId = workspaces[0]?.id;
  if (initialWorkspaceId === undefined) {
    for (const key of LIVE_KEYS.filter((key) => key !== PROJECTION_KEYS.workspaces)) store.setHealth(key, "unavailable", problem("workspace.unselected", "No authoritative workspace could be selected.", true));
  } else {
    await bindWorkspace(initialWorkspaceId);
  }

  return Object.freeze({
    store,
    services,
    openShellSession,
    events: fanout,
    ...(activeWorkspaceId === undefined ? {} : { workspaceId: activeWorkspaceId }),
    ...(activeRunId === undefined ? {} : { runId: activeRunId }),
    selectWorkspace: async (nextWorkspaceId: string) => {
      if (nextWorkspaceId === activeWorkspaceId) return activeRunId;
      return bindWorkspace(nextWorkspaceId);
    },
    selectRun: (nextRunId: string | undefined) => {
      if (nextRunId === activeRunId) return;
      activeRunId = nextRunId;
      for (const key of RUN_SCOPED_KEYS) store.setHealth(key, "loading");
      scheduleRefresh({ run: true });
    },
    reloadWorkspace: () => refreshWorkspaceScoped(),
    disconnect: () => {
      if (refreshTimer !== undefined) clearTimeout(refreshTimer);
      refreshTimer = undefined;
      workspaceGeneration++;
      runGeneration++;
      disconnectStream();
    },
  });
}

/**
 * A stable `EventSubscription` for the composition: the underlying stream is
 * replaced on every workspace switch, but widgets subscribe once.
 */
class WorkspaceEventFanout implements EventSubscription {
  readonly #listeners = new Set<{ readonly types: ReadonlySet<string>; readonly listener: (event: CanonicalEvent) => void }>();

  subscribe(eventTypes: readonly string[], listener: (event: CanonicalEvent) => void): () => void {
    const subscription = Object.freeze({ types: new Set(eventTypes), listener });
    this.#listeners.add(subscription);
    return () => this.#listeners.delete(subscription);
  }

  emit(event: CanonicalEvent): void {
    for (const subscription of [...this.#listeners]) {
      if (subscription.types.size === 0 || subscription.types.has(event.eventType)) subscription.listener(event);
    }
  }
}

function highestGlobalSequence(events: readonly CanonicalEvent[]): number {
  let highest = 0;
  for (const event of events) {
    const sequence = Number(event.cursor);
    if (Number.isFinite(sequence) && sequence > highest) highest = sequence;
  }
  return highest;
}

async function publishFrom<T>(store: InMemoryProjectionStore, key: ProjectionKey, load: () => Promise<T>, current: () => boolean = () => true): Promise<void> {
  try {
    const data = await load();
    if (!current()) return;
    store.publish({ key, data, health: "ready", updatedAt: now(), problem: undefined });
  } catch (error) {
    if (!current()) return;
    store.setHealth(key, error instanceof ServiceCapabilityUnavailableError ? "unavailable" : "degraded", errorProblem(key, error));
  }
}

/**
 * An interactive managed shell as the operator's managed-process projection.
 * Fields the control plane genuinely does not publish — the container's host
 * pid, its CPU and memory — stay absent rather than being invented; the panel
 * shows the container instead.
 */
export function mapInteractiveSession(session: InteractiveSessionSummary): ProcessSummary {
  const failed = session.state === "closed" && FAILED_SESSION_REASONS.has(session.reason ?? "");
  return Object.freeze({
    id: session.sessionId,
    ...(session.runId === undefined ? {} : { runId: session.runId }),
    ...(session.agentInstanceId === undefined ? {} : { agentId: session.agentInstanceId }),
    kind: "shell" as const,
    state: session.state === "opening" ? "starting" as const
      : session.state === "closing" ? "stopping" as const
        : session.state === "closed" ? (failed ? "failed" as const : "exited" as const)
          : "running" as const,
    startedAt: session.openedAt,
    command: `${session.shell} · ${session.access === "read_only" ? "read-only" : "read-write"} · ${session.cols}×${session.rows}`,
    sandboxId: session.container,
    ...(session.exitCode === undefined ? {} : { exitCode: session.exitCode }),
    ...(session.reason === undefined ? {} : { reason: session.reason }),
  });
}

/** Reasons that end a session abnormally; anything else is an ordinary exit. */
const FAILED_SESSION_REASONS = new Set([
  "output_limit_exceeded",
  "input_limit_exceeded",
  "input_stalled",
  "disk_limit_exceeded",
  "start_failed",
]);

function mapConversation(run: RunSummary): ConversationSummary {
  return Object.freeze({ id: run.id, title: `Run ${run.id}`, description: "Authoritative run conversation; transcript is derived from canonical events.", state: run.state, updatedAt: run.finishedAt ?? run.startedAt ?? "unknown", agentCount: 0 });
}

function mapApproval(value: Readonly<Record<string, unknown>>): ApprovalSummary {
  const workspaceId = String(value.workspace_id ?? "");
  const runId = typeof value.run_id === "string" ? value.run_id : undefined;
  return Object.freeze({ id: String(value.id ?? ""), workspaceId, ...(runId === undefined ? {} : { runId }), state: approvalState(String(value.state ?? "pending")), kind: String(value.kind ?? "approval"), title: String(value.title ?? "Approval required"), summary: String(value.summary ?? "Review this request before continuing."), createdAt: String(value.created_at ?? now()) });
}

/**
 * Canonical failure events. The runtime dies with these after the composer's
 * message has already been accepted with 202, so they are the only place the
 * operator can learn that a turn ended. They used to render as
 * "run.failed · canonical event evt_…" with no error text at all.
 */
const FAILURE_EVENT_TYPES = Object.freeze(new Set([
  "run.failed",
  "turn.failed",
  "agent.failed",
  "task.failed",
  "tool.failed",
  "execution.failed",
  "hook.failed",
  "skill.failed",
  "message.failed",
]));

export function eventToTranscriptEntry(event: CanonicalEvent): TranscriptEntry {
  const payload = isRecord(event.payload) ? event.payload : {};
  const content = payload.content ?? payload.message ?? payload.summary ?? payload.detail;
  const approval = event.eventType === "approval.requested";
  const failure = FAILURE_EVENT_TYPES.has(event.eventType);
  if (failure) {
    return Object.freeze({
      id: event.eventId,
      kind: "failure",
      author: "Runtime failure",
      role: "system",
      occurredAt: event.occurredAt,
      data: Object.freeze({
        eventKind: event.eventType,
        error: boundedDisplayString(payload.error ?? payload.detail ?? payload.message, 500) ?? "The control plane reported a failure without a message.",
        ...(boundedEvidenceString(payload.error_type ?? payload.errorType, 120) === undefined ? {} : { errorType: boundedEvidenceString(payload.error_type ?? payload.errorType, 120)! }),
        actor: `${event.actor.type}:${event.actor.id}`,
        eventId: event.eventId,
        correlation: event.correlationId,
        ...(event.runId === undefined ? {} : { runId: event.runId }),
      }),
    });
  }
  const tool = event.eventType.startsWith("tool.") || event.eventType.startsWith("execution.");
  // Tool and execution events belong to the Tool role regardless of which actor
  // emitted them; keying off actor.type filed `tool.requested` under the agent
  // that asked for it and hid it behind the Delegated Agent filter.
  const role: TranscriptEntry["role"] = approval ? "system"
    : tool ? "tool"
      : event.actor.type === "operator" ? "user"
        : event.actor.type === "agent" ? (event.actor.id.includes("root") || event.actor.id.includes("primary") ? "primary-agent" : "delegated-agent")
          : "system";
  const kind = approval ? "approval"
    : tool ? (event.eventType.startsWith("tool.") ? "tool.call" : "tool.result")
      : role === "user" ? "text.user" : role === "primary-agent" || role === "delegated-agent" ? "text.agent" : "text.system";
  const toolName = tool ? boundedEvidenceString(payload.tool ?? payload.tool_name ?? payload.name, 160) : undefined;
  const data = approval ? approvalTranscriptData(payload, event.actor)
    : tool ? toolTranscriptData(event, jsonRecord(event.payload), toolName)
      : content === undefined ? `${event.eventType} · canonical event ${event.eventId}` : typeof content === "string" ? content : JSON.stringify(content);
  const author = role === "user" ? "You"
    : role === "primary-agent" ? `Primary Agent · ${event.actor.id}`
      : role === "delegated-agent" ? `Delegated Agent · ${event.actor.id}`
        : role === "tool" ? `Tool · ${toolName ?? event.actor.id}`
          : "System event";
  return Object.freeze({ id: event.eventId, kind, author, role, occurredAt: event.occurredAt, ...(role === "delegated-agent" ? { agentId: event.actor.id } : {}), data });
}

/**
 * Projects a canonical tool/execution event as itself: the event kind, the tool
 * it names, the emitting actor, and the real payload. The previous shape was a
 * plain string, so the tool renderer fell back to the demo fixture's
 * `files / tests / coverage` tiles and printed three em dashes for every event.
 */
function toolTranscriptData(
  event: CanonicalEvent,
  payload: Readonly<Record<string, JsonValue>>,
  toolName: string | undefined,
): Readonly<Record<string, JsonValue>> {
  return Object.freeze({
    eventKind: event.eventType,
    ...(toolName === undefined ? {} : { toolName }),
    eventId: event.eventId,
    actor: `${event.actor.type}:${event.actor.id}`,
    correlation: event.correlationId,
    ...Object.fromEntries(Object.entries(payload).filter(([name]) => name !== "tool" && name !== "tool_name")),
  });
}

function jsonRecord(value: JsonValue): Readonly<Record<string, JsonValue>> {
  return isJsonRecord(value) ? value : {};
}

function isJsonRecord(value: JsonValue): value is Readonly<Record<string, JsonValue>> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function approvalState(value: string): ApprovalSummary["state"] {
  return value === "approved" || value === "denied" || value === "expired" ? value : "pending";
}

function errorProblem(domain: string, error: unknown) {
  return problem(`${domain}.unavailable`, error instanceof Error ? error.message : "Authoritative service is unavailable.", true);
}

function problem(code: string, message: string, retryable: boolean) {
  return Object.freeze({ code, message, retryable, observedAt: now() });
}

const APPROVAL_EVIDENCE_LABELS = Object.freeze({
  approvalId: "approval ID",
  title: "bounded title",
  summary: "bounded summary",
  producer: "producer",
  approvalKind: "approval kind",
  action: "action",
  resource: "resource",
  actor: "actor",
  workspace: "workspace",
  requestedScope: "one-shot decision scope",
  duration: "duration",
  requestSha256: "request fingerprint",
  continuation: "continuation",
  resumable: "resumable continuation",
} as const);

interface NormalizedApprovalResource {
  readonly summary: string;
  readonly type: string;
  readonly id: string;
  readonly name?: string;
  readonly version?: string;
  readonly operation?: string;
  readonly sideEffect?: string;
  readonly authorityClass?: string;
  readonly destination?: string;
  readonly invocationId?: string;
  readonly argumentsSha256?: string;
  readonly affectedTarget?: NormalizedApprovalTarget;
  readonly authority?: NormalizedApprovalAuthority;
}

interface NormalizedApprovalTarget {
  readonly summary: string;
  readonly type: string;
  readonly id: string;
  readonly label?: string;
  readonly operation?: string;
  readonly selectorSha256: string;
}

interface NormalizedApprovalAuthority {
  readonly tools: string;
  readonly maxSideEffect: string;
  readonly allowNetwork: boolean;
  readonly readableScopes: string;
  readonly writableScopes: string;
  readonly connectionRefs: string;
  readonly networkScope: string;
}

function approvalTranscriptData(
  payload: Readonly<Record<string, unknown>>,
  eventActor: Readonly<{ type: string; id: string }>,
): Readonly<Record<string, string | boolean | readonly string[]>> {
  const details = isRecord(payload.details) ? payload.details : {};
  const title = boundedDisplayString(payload.title, 160);
  const summary = boundedDisplayString(payload.summary, 500);
  const approvalId = evidenceString(payload, details, ["approval_id", "id"], 160);
  const continuationKind = evidenceString(payload, details, ["continuation_kind"], 80);
  const commandType = evidenceString(payload, details, ["command_type"], 160);
  const commandId = evidenceString(payload, details, ["command_id"], 200);
  const workspaceId = evidenceString(payload, details, ["workspace_id"], 200);
  const action = evidenceString(payload, details, ["action", "command_type"], 160);
  const emittedProducerSupplied = hasEvidence(payload, details, ["producer"]);
  const emittedProducer = evidenceString(payload, details, ["producer"], 80);
  const hookEnvelope = continuationKind === "hook" && eventActor.type === "system" && eventActor.id === "hook_service";
  const producer = emittedProducerSupplied ? emittedProducer : hookEnvelope ? "hook_service" : undefined;
  const approvalKind = evidenceString(payload, details, ["kind"], 80);
  const resourceSupplied = payload.resource !== undefined && payload.resource !== null || details.resource !== undefined && details.resource !== null;
  const explicitResource = evidenceResource(payload, details);
  const resource: NormalizedApprovalResource | undefined = resourceSupplied ? explicitResource : hookEnvelope && workspaceId !== undefined ? Object.freeze({ summary: `workspace:${workspaceId}`, type: "workspace", id: workspaceId }) : undefined;
  const actorType = evidenceActorString(payload, details, "actor_type", "type", 80);
  const actorId = evidenceActorString(payload, details, "actor_id", "id", 200);
  const requestedScope = evidenceString(payload, details, ["requested_scope", "approval_scope"], 120);
  const duration = evidenceString(payload, details, ["duration", "approval_duration"], 160);
  const requestSha256 = evidenceSha256(payload, details);
  const resumableSupplied = hasEvidence(payload, details, ["resumable"]);
  const emittedResumable = evidenceBoolean(payload, details, ["resumable"]);
  const resumable = resumableSupplied ? emittedResumable : hookEnvelope ? true : undefined;
  const containsRawContent = hasForbiddenApprovalContent(payload) || hasForbiddenApprovalContent(details);
  const continuationIdSupplied = payload.continuation_id !== undefined && payload.continuation_id !== null || details.continuation_id !== undefined && details.continuation_id !== null;
  const explicitContinuationId = evidenceString(payload, details, ["continuation_id"], 200);
  const continuationId = continuationIdSupplied ? explicitContinuationId : continuationKind === "hook" ? commandId : undefined;
  const missingEvidence = Object.freeze(uniqueStrings([
    ...(approvalId === undefined ? [APPROVAL_EVIDENCE_LABELS.approvalId] : []),
    ...(title === undefined ? [APPROVAL_EVIDENCE_LABELS.title] : []),
    ...(summary === undefined ? [APPROVAL_EVIDENCE_LABELS.summary] : []),
    ...(producer === undefined ? [APPROVAL_EVIDENCE_LABELS.producer] : []),
    ...(approvalKind === undefined ? [APPROVAL_EVIDENCE_LABELS.approvalKind] : []),
    ...(action === undefined ? [APPROVAL_EVIDENCE_LABELS.action] : []),
    ...(resource === undefined ? [APPROVAL_EVIDENCE_LABELS.resource] : []),
    ...(actorType === undefined || actorId === undefined ? [APPROVAL_EVIDENCE_LABELS.actor] : []),
    ...(workspaceId === undefined ? [APPROVAL_EVIDENCE_LABELS.workspace] : []),
    ...(requestedScope !== "once" ? [APPROVAL_EVIDENCE_LABELS.requestedScope] : []),
    ...(duration === undefined ? [APPROVAL_EVIDENCE_LABELS.duration] : []),
    ...(requestSha256 === undefined ? [APPROVAL_EVIDENCE_LABELS.requestSha256] : []),
    ...(continuationKind === undefined || continuationId === undefined ? [APPROVAL_EVIDENCE_LABELS.continuation] : []),
    ...(resumable !== true ? [APPROVAL_EVIDENCE_LABELS.resumable] : []),
    ...(containsRawContent ? ["raw request content excluded"] : []),
    ...producerContractProblems({ producer, approvalKind, action, continuationKind, continuationId, duration, commandId, workspaceId, resource }),
  ]));
  return Object.freeze({
    consentReady: missingEvidence.length === 0,
    missingEvidence,
    ...(title === undefined ? {} : { title }),
    ...(summary === undefined ? {} : { summary }),
    ...(approvalId === undefined ? {} : { approvalId }),
    ...(producer === undefined ? {} : { producer }),
    ...(approvalKind === undefined ? {} : { approvalKind }),
    ...(action === undefined ? {} : { action }),
    ...(resource === undefined ? {} : {
      resource: resource.summary,
      resourceType: resource.type,
      resourceId: resource.id,
      ...(resource.name === undefined ? {} : { resourceName: resource.name }),
      ...(resource.version === undefined ? {} : { resourceVersion: resource.version }),
      ...(resource.operation === undefined ? {} : { resourceOperation: resource.operation }),
      ...(resource.sideEffect === undefined ? {} : { sideEffect: resource.sideEffect }),
      ...(resource.authorityClass === undefined ? {} : { authorityClass: resource.authorityClass }),
      ...(resource.destination === undefined ? {} : { destination: resource.destination }),
      ...(resource.invocationId === undefined ? {} : { resourceInvocationId: resource.invocationId }),
      ...(resource.argumentsSha256 === undefined ? {} : { argumentsSha256: resource.argumentsSha256 }),
      ...(resource.affectedTarget === undefined ? {} : {
        affectedTarget: resource.affectedTarget.summary,
        affectedTargetType: resource.affectedTarget.type,
        affectedTargetId: resource.affectedTarget.id,
        ...(resource.affectedTarget.label === undefined ? {} : { affectedTargetLabel: resource.affectedTarget.label }),
        ...(resource.affectedTarget.operation === undefined ? {} : { affectedTargetOperation: resource.affectedTarget.operation }),
        affectedTargetSelectorSha256: resource.affectedTarget.selectorSha256,
      }),
      ...(resource.authority === undefined ? {} : {
        authorityTools: resource.authority.tools,
        authorityMaxSideEffect: resource.authority.maxSideEffect,
        authorityAllowNetwork: resource.authority.allowNetwork,
        authorityReadableScopes: resource.authority.readableScopes,
        authorityWritableScopes: resource.authority.writableScopes,
        authorityConnectionRefs: resource.authority.connectionRefs,
        authorityNetworkScope: resource.authority.networkScope,
      }),
    }),
    ...(actorType === undefined ? {} : { actorType }),
    ...(actorId === undefined ? {} : { actorId }),
    ...(requestedScope === undefined ? {} : { requestedScope }),
    ...(duration === undefined ? {} : { duration }),
    ...(requestSha256 === undefined ? {} : { requestSha256 }),
    ...(continuationKind === undefined ? {} : { continuationKind }),
    ...(continuationId === undefined ? {} : { continuationId }),
    ...(commandId === undefined ? {} : { commandId }),
    ...(workspaceId === undefined ? {} : { workspaceId }),
    ...(resumable === undefined ? {} : { resumable }),
  });
}

function producerContractProblems(value: Readonly<{
  producer: string | undefined;
  approvalKind: string | undefined;
  action: string | undefined;
  continuationKind: string | undefined;
  continuationId: string | undefined;
  duration: string | undefined;
  commandId: string | undefined;
  workspaceId: string | undefined;
  resource: NormalizedApprovalResource | undefined;
}>): readonly string[] {
  const resource = value.resource;
  if (value.producer === "hook_service") {
    return [
      ...(value.approvalKind !== "hook_execution" ? ["Hook approval kind"] : []),
      ...(value.continuationKind !== "hook" || value.commandId === undefined ? ["exact Hook command continuation"] : []),
      ...(value.duration !== "single_command_execution" ? ["single-command duration"] : []),
      ...(resource?.type !== "workspace" || resource.id !== value.workspaceId ? ["Hook workspace resource"] : []),
    ];
  }
  if (value.duration !== "single_execution") return ["single-execution duration"];
  if (value.producer === "tool_broker") {
    return [
      ...(value.approvalKind !== "tool_execution" || value.continuationKind !== "tool" || value.action !== "tool.execute" ? ["Tool producer contract"] : []),
      ...(resource?.type !== "tool" ? ["Tool resource identity"] : []),
      ...(resource?.name === undefined || resource.version === undefined ? ["Tool name and version"] : []),
      ...(resource?.operation !== "tool.execute" ? ["Tool operation"] : []),
      ...(resource?.sideEffect === undefined ? ["Tool side-effect risk"] : []),
      ...(resource?.authorityClass === undefined ? ["Tool authority class"] : []),
      ...(resource?.affectedTarget === undefined ? ["Tool affected target"] : []),
      ...(resource?.affectedTarget?.label === undefined ? ["Tool affected-target label"] : []),
      ...(resource?.authority === undefined ? ["Tool effective authority"] : []),
    ];
  }
  if (value.producer === "skill_platform") {
    return [
      ...(value.approvalKind !== "skill_invocation" || value.continuationKind !== "skill" || value.action !== "skill.invoke" ? ["Skill producer contract"] : []),
      ...(resource?.type !== "skill_version" ? ["Skill version identity"] : []),
      ...(resource?.name === undefined || resource.version === undefined ? ["Skill command and version"] : []),
      ...(resource?.operation !== "skill.invoke" ? ["Skill operation"] : []),
      ...(resource?.sideEffect === undefined ? ["Skill side-effect risk"] : []),
      ...(resource?.authorityClass === undefined ? ["Skill authority class"] : []),
      ...(resource?.invocationId === undefined || resource.invocationId !== value.continuationId ? ["Skill invocation identity"] : []),
      ...(resource?.argumentsSha256 === undefined ? ["Skill arguments fingerprint"] : []),
      ...(resource?.authority === undefined ? ["Skill effective authority"] : []),
      ...(resource?.sideEffect !== undefined && resource.sideEffect !== "read_only" && (resource.affectedTarget === undefined || resource.affectedTarget.label === undefined) ? ["Skill affected target"] : []),
    ];
  }
  if (value.producer === "demo_runtime" || value.producer === "graph_runtime") {
    return [
      ...(value.approvalKind !== "runtime_review" || value.continuationKind !== "runtime" || value.action !== "runtime.continue" ? ["Runtime producer contract"] : []),
      ...(resource?.type !== "run" || resource.name === undefined ? ["Runtime review identity"] : []),
      ...(resource?.operation !== "runtime.continue" ? ["Runtime operation"] : []),
      ...(resource?.sideEffect !== "runtime_state_transition" ? ["Runtime side-effect risk"] : []),
      ...(resource?.authorityClass !== "single_runtime_continuation" ? ["Runtime authority class"] : []),
    ];
  }
  return ["recognized approval producer"];
}

function evidenceString(
  payload: Readonly<Record<string, unknown>>,
  details: Readonly<Record<string, unknown>>,
  names: readonly string[],
  maxLength: number,
): string | undefined {
  const supplied = names.flatMap((name) => [payload[name], details[name]]).filter((value) => value !== undefined && value !== null);
  return uniqueEvidenceString(supplied, maxLength);
}

function hasEvidence(payload: Readonly<Record<string, unknown>>, details: Readonly<Record<string, unknown>>, names: readonly string[]): boolean {
  return names.some((name) => payload[name] !== undefined && payload[name] !== null || details[name] !== undefined && details[name] !== null);
}

function hasForbiddenApprovalContent(value: Readonly<Record<string, unknown>>): boolean {
  const forbidden = new Set(["arguments", "arguments_text", "argumentsText", "request", "request_content", "requestContent", "content", "effective_capabilities", "effectiveCapabilities", "results", "final_message", "finalMessage", "secret_refs", "secretRefs", "credentials", "token"]);
  return Object.keys(value).some((name) => forbidden.has(name));
}

function evidenceBoolean(
  payload: Readonly<Record<string, unknown>>,
  details: Readonly<Record<string, unknown>>,
  names: readonly string[],
): boolean | undefined {
  const supplied = names.flatMap((name) => [payload[name], details[name]]).filter((value) => value !== undefined && value !== null);
  const booleans = supplied.filter((value): value is boolean => typeof value === "boolean");
  if (supplied.length === 0 || booleans.length !== supplied.length) return undefined;
  const values = new Set(booleans);
  return values.size === 1 ? booleans[0] : undefined;
}

function evidenceActorString(
  payload: Readonly<Record<string, unknown>>,
  details: Readonly<Record<string, unknown>>,
  flatName: string,
  nestedName: string,
  maxLength: number,
): string | undefined {
  const nestedActors = [payload.actor, details.actor].filter(isRecord);
  const supplied = [payload[flatName], details[flatName], ...nestedActors.map((actor) => actor[nestedName])].filter((value) => value !== undefined && value !== null);
  return uniqueEvidenceString(supplied, maxLength);
}

function uniqueEvidenceString(supplied: readonly unknown[], maxLength: number): string | undefined {
  if (supplied.length === 0) return undefined;
  const normalized = supplied.map((value) => boundedEvidenceString(value, maxLength));
  if (normalized.some((value) => value === undefined)) return undefined;
  const values = new Set(normalized as readonly string[]);
  return values.size === 1 ? normalized[0] : undefined;
}

function evidenceSha256(payload: Readonly<Record<string, unknown>>, details: Readonly<Record<string, unknown>>): string | undefined {
  const value = evidenceString(payload, details, ["request_sha256"], 64);
  return value !== undefined && /^[a-f0-9]{64}$/.test(value) ? value : undefined;
}

function evidenceResource(payload: Readonly<Record<string, unknown>>, details: Readonly<Record<string, unknown>>): NormalizedApprovalResource | undefined {
  const supplied = [payload.resource, details.resource].filter((value) => value !== undefined && value !== null);
  if (supplied.length === 0) return undefined;
  const normalized = supplied.map(normalizeResource);
  if (normalized.some((value) => value === undefined)) return undefined;
  const resources = normalized as readonly NormalizedApprovalResource[];
  const values = new Set(resources.map((value) => JSON.stringify(value)));
  return values.size === 1 ? resources[0] : undefined;
}

function normalizeResource(value: unknown): NormalizedApprovalResource | undefined {
  if (!isRecord(value)) return undefined;
  const allowedFields = new Set(["type", "id", "name", "version", "operation", "side_effect", "authority_class", "destination", "invocation_id", "arguments_sha256", "affected_target", "authority"]);
  if (Object.keys(value).some((name) => !allowedFields.has(name))) return undefined;
  const type = boundedEvidenceString(value.type, 80);
  const id = boundedEvidenceString(value.id, 300);
  if (type === undefined || !["tool", "skill_version", "network_destination", "run"].includes(type) || id === undefined) return undefined;
  const optionalFields = [
    ["name", 160],
    ["version", 80],
    ["operation", 120],
    ["side_effect", 80],
    ["authority_class", 120],
    ["destination", 300],
    ["invocation_id", 200],
    ["arguments_sha256", 64],
  ] as const;
  const optional = optionalFields.map(([name, maxLength]) => [name, boundedEvidenceString(value[name], maxLength), value[name] !== undefined && value[name] !== null] as const);
  if (optional.some(([, field, supplied]) => supplied && field === undefined)) return undefined;
  const fields = Object.fromEntries(optional.map(([name, field]) => [name, field])) as Readonly<Record<string, string | undefined>>;
  if (fields.operation !== undefined && !/^[a-z][a-z0-9_.-]*$/.test(fields.operation)) return undefined;
  if (fields.side_effect !== undefined && !/^[a-z][a-z0-9_]*$/.test(fields.side_effect)) return undefined;
  if (fields.authority_class !== undefined && !/^[A-Za-z0-9][A-Za-z0-9_.:-]*$/.test(fields.authority_class)) return undefined;
  if (fields.arguments_sha256 !== undefined && !/^[a-f0-9]{64}$/.test(fields.arguments_sha256)) return undefined;
  const affectedTarget = value.affected_target === undefined || value.affected_target === null ? undefined : normalizeAffectedTarget(value.affected_target);
  if (value.affected_target !== undefined && value.affected_target !== null && affectedTarget === undefined) return undefined;
  const authority = value.authority === undefined || value.authority === null ? undefined : normalizeApprovalAuthority(value.authority);
  if (value.authority !== undefined && value.authority !== null && authority === undefined) return undefined;
  return Object.freeze({
    summary: `${type}:${id}`,
    type,
    id,
    ...(fields.name === undefined ? {} : { name: fields.name }),
    ...(fields.version === undefined ? {} : { version: fields.version }),
    ...(fields.operation === undefined ? {} : { operation: fields.operation }),
    ...(fields.side_effect === undefined ? {} : { sideEffect: fields.side_effect }),
    ...(fields.authority_class === undefined ? {} : { authorityClass: fields.authority_class }),
    ...(fields.destination === undefined ? {} : { destination: fields.destination }),
    ...(fields.invocation_id === undefined ? {} : { invocationId: fields.invocation_id }),
    ...(fields.arguments_sha256 === undefined ? {} : { argumentsSha256: fields.arguments_sha256 }),
    ...(affectedTarget === undefined ? {} : { affectedTarget }),
    ...(authority === undefined ? {} : { authority }),
  });
}

function normalizeAffectedTarget(value: unknown): NormalizedApprovalTarget | undefined {
  if (!isRecord(value)) return undefined;
  const allowedFields = new Set(["type", "id", "label", "operation", "selector_sha256"]);
  if (Object.keys(value).some((name) => !allowedFields.has(name))) return undefined;
  const type = boundedEvidenceString(value.type, 80);
  const id = boundedEvidenceString(value.id, 500);
  const label = value.label === undefined || value.label === null ? undefined : boundedEvidenceString(value.label, 160);
  const operation = value.operation === undefined || value.operation === null ? undefined : boundedEvidenceString(value.operation, 120);
  const selectorSha256 = boundedEvidenceString(value.selector_sha256, 64);
  const allowedTypes = ["workspace_path", "workspace", "run", "agent", "task", "schedule", "process", "command", "external_destination", "external_account", "external_entity", "ref"];
  if (type === undefined || !allowedTypes.includes(type) || id === undefined || selectorSha256 === undefined || !/^[a-f0-9]{64}$/.test(selectorSha256)) return undefined;
  if (value.label !== undefined && value.label !== null && label === undefined) return undefined;
  if (value.operation !== undefined && value.operation !== null && (operation === undefined || !/^[A-Za-z0-9][A-Za-z0-9_.:/-]*$/.test(operation))) return undefined;
  return Object.freeze({ summary: `${type}:${id}`, type, id, ...(label === undefined ? {} : { label }), ...(operation === undefined ? {} : { operation }), selectorSha256 });
}

function normalizeApprovalAuthority(value: unknown): NormalizedApprovalAuthority | undefined {
  if (!isRecord(value)) return undefined;
  const allowedFields = new Set(["tools", "max_side_effect", "allow_network", "readable_scopes", "writable_scopes", "connection_refs", "network_scope"]);
  if (Object.keys(value).some((name) => !allowedFields.has(name))) return undefined;
  const tools = boundedEvidenceList(value.tools);
  const maxSideEffect = boundedEvidenceString(value.max_side_effect, 80);
  const readableScopes = boundedEvidenceList(value.readable_scopes);
  const writableScopes = boundedEvidenceList(value.writable_scopes);
  const connectionRefs = boundedEvidenceList(value.connection_refs);
  const networkScope = boundedEvidenceString(value.network_scope, 120);
  const allowedSideEffects = ["read_only", "workspace_write", "external_read", "external_write", "host_control", "credentialed_action", "destructive"];
  if (tools === undefined || maxSideEffect === undefined || !allowedSideEffects.includes(maxSideEffect) || typeof value.allow_network !== "boolean" || readableScopes === undefined || writableScopes === undefined || connectionRefs === undefined || networkScope === undefined || !/^[A-Za-z0-9][A-Za-z0-9_.:-]*$/.test(networkScope)) return undefined;
  return Object.freeze({ tools, maxSideEffect, allowNetwork: value.allow_network, readableScopes, writableScopes, connectionRefs, networkScope });
}

function boundedEvidenceList(value: unknown): string | undefined {
  if (!Array.isArray(value) || value.length > 64) return undefined;
  const fields = value.map((item) => boundedEvidenceString(item, 300));
  if (fields.some((item) => item === undefined)) return undefined;
  const strings = fields as readonly string[];
  if (new Set(strings).size !== strings.length) return undefined;
  const rendered = strings.length === 0 ? "(none)" : strings.join(", ");
  return rendered.length <= 20_000 ? rendered : undefined;
}

function uniqueStrings(values: readonly string[]): readonly string[] { return [...new Set(values)]; }

function boundedEvidenceString(value: unknown, maxLength: number): string | undefined {
  if (typeof value !== "string") return undefined;
  const normalized = value.trim();
  return normalized.length > 0 && normalized.length <= maxLength && !/[\u0000-\u001f\u007f-\u009f]/.test(normalized) ? normalized : undefined;
}

function boundedDisplayString(value: unknown, maxLength: number): string | undefined {
  if (typeof value !== "string") return undefined;
  const normalized = value.trim();
  return normalized.length > 0 && normalized.length <= maxLength && !/[\u0000\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f]/.test(normalized) ? normalized : undefined;
}

function now(): string { return new Date().toISOString(); }
function isRecord(value: unknown): value is Readonly<Record<string, unknown>> { return value !== null && typeof value === "object" && !Array.isArray(value); }
