import assert from "node:assert/strict";
import test from "node:test";
import { PROJECTION_KEYS, type ProcessSummary, type RunSummary, type WorkspaceSummary, type WorkspaceTreeProjection } from "@punty/app-contracts";
import type { EventSourceLike } from "@punty/platform-browser";
import { loadLiveWorkbenchData } from "../src/renderer/live-data.ts";

const REFRESH_DEBOUNCE_MS = 20;

/**
 * Deterministic stand-in for the live control plane. It records every request
 * path so duplicate reads are a measurable regression rather than something a
 * screenshot has to notice.
 */
class FakeControlPlane {
  readonly requests: string[] = [];
  readonly streams: FakeEventStream[] = [];
  runsByWorkspace = new Map<string, readonly Record<string, unknown>[]>();
  workspaces: readonly Record<string, unknown>[] = [];

  fetch: typeof fetch = async (input) => {
    const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : (input as Request).url);
    this.requests.push(url.pathname);
    return new Response(JSON.stringify(this.body(url.pathname, url)), {
      status: this.status(url.pathname),
      headers: { "Content-Type": "application/json" },
    });
  };

  eventSourceFactory = (url: string): EventSourceLike => {
    const stream = new FakeEventStream(url);
    this.streams.push(stream);
    return stream;
  };

  counts(): Map<string, number> {
    const counts = new Map<string, number>();
    for (const path of this.requests) counts.set(path, (counts.get(path) ?? 0) + 1);
    return counts;
  }

  duplicates(): readonly string[] {
    return [...this.counts().entries()].filter(([, count]) => count > 1).map(([path, count]) => `${path} x${count}`);
  }

  private status(pathname: string): number {
    return pathname.endsWith("/repository") ? 404 : 200;
  }

  private body(pathname: string, url: URL): unknown {
    if (pathname === "/api/v1/workspaces") return this.workspaces;
    if (/\/runs$/.test(pathname)) return this.runsByWorkspace.get(pathname.split("/")[4] ?? "") ?? [];
    if (/\/files$/.test(pathname)) return [{ path: `${pathname.split("/")[4]}.txt`, kind: "file", size_bytes: 1, modified_ns: 0 }];
    if (pathname === "/api/v1/skills" || pathname === "/api/v1/hooks" || pathname === "/api/v1/models" || pathname === "/api/v1/tools" || pathname === "/api/v1/approvals") return [];
    if (/\/hook-invocations$/.test(pathname) || /\/artifacts$/.test(pathname) || /\/tasks$/.test(pathname) || /\/agents$/.test(pathname)) return [];
    if (/\/events\/snapshot$/.test(pathname)) return [];
    if (/^\/api\/v1\/runs\/[^/]+$/.test(pathname)) {
      const runId = pathname.split("/")[4] ?? "";
      const workspaceId = [...this.runsByWorkspace.entries()].find(([, runs]) => runs.some((run) => run.id === runId))?.[0] ?? "ws-1";
      return { id: runId, workspace_id: workspaceId, state: "running", created_at: "2026-08-11T00:00:00Z", updated_at: "2026-08-11T00:00:00Z" };
    }
    if (/\/pty\/sessions$/.test(pathname)) {
      const workspaceId = pathname.split("/")[4] ?? "";
      return {
        sessions: [{
          session_id: `ptysession-${workspaceId}`, execution_id: `exec-${workspaceId}`, workspace_id: workspaceId, run_id: null,
          agent_instance_id: null, container: `ah-pty-${workspaceId}`, image: "worker@sha256:abc", image_id: null, shell: "bash",
          access: "read_write", cols: 80, rows: 24, state: "running", reason: null, exit_code: null, bytes_in: 0, bytes_out: 0,
          input_frames: 0, output_frames: 0, resizes: 0, opened_at: "2026-08-12T09:00:00Z", closed_at: null,
        }],
        limits: { max_sessions: 4, max_sessions_per_workspace: 2, max_input_frame_bytes: 4096, shells: ["bash", "sh"], protocol: "harness.pty.v1" },
      };
    }
    if (pathname === "/api/v1/repository") return {};
    return {};
  }
}

class FakeEventStream implements EventSourceLike {
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent<string>) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  closed = false;
  readonly url: string;
  constructor(url: string) { this.url = url; }
  close(): void { this.closed = true; }
  emit(event: Readonly<Record<string, unknown>>): void {
    this.onmessage?.({ data: JSON.stringify(event) } as MessageEvent<string>);
  }
}

function canonicalEvent(sequence: number, workspaceId: string, runId: string, kind = "run.started"): Readonly<Record<string, unknown>> {
  return {
    event_id: `evt-${sequence}`,
    event_kind: kind,
    occurred_at: "2026-08-11T00:00:10Z",
    global_sequence: sequence,
    correlation_id: `corr-${sequence}`,
    actor: { type: "system", id: "control_service" },
    workspace_id: workspaceId,
    run_id: runId,
    payload: {},
  };
}

function controlPlane(): FakeControlPlane {
  const backend = new FakeControlPlane();
  backend.workspaces = [
    { id: "ws-1", name: "first", trust_state: "trusted", trust_evidence: { git_activation_confirmed: true } },
    { id: "ws-2", name: "second", trust_state: "trusted", trust_evidence: {} },
  ];
  backend.runsByWorkspace.set("ws-1", [{ id: "run-1", workspace_id: "ws-1", state: "running", created_at: "2026-08-11T00:00:00Z", updated_at: "2026-08-11T00:00:00Z" }]);
  backend.runsByWorkspace.set("ws-2", [{ id: "run-2", workspace_id: "ws-2", state: "running", created_at: "2026-08-11T00:00:00Z", updated_at: "2026-08-11T00:00:00Z" }]);
  return backend;
}

async function settle(milliseconds = REFRESH_DEBOUNCE_MS * 4): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, milliseconds));
}

test("a page load reads every projection exactly once and opens one cursored stream", async () => {
  const backend = controlPlane();
  const live = await loadLiveWorkbenchData({ apiBaseUrl: "http://127.0.0.1:9", fetchImpl: backend.fetch, eventSourceFactory: backend.eventSourceFactory, refreshDebounceMs: REFRESH_DEBOUNCE_MS });
  try {
    assert.deepEqual(backend.duplicates(), []);
    assert.equal(backend.streams.length, 1);
    assert.match(backend.streams[0]!.url, /\/api\/v1\/workspaces\/ws-1\/events/);
    assert.equal(live.workspaceId, "ws-1");
    assert.equal(live.runId, "run-1");
    assert.equal(live.store.read<readonly WorkspaceSummary[]>(PROJECTION_KEYS.workspaces)?.data?.length, 2);
    // Interactive managed shells are workspace scoped and read exactly once.
    assert.equal(backend.counts().get("/api/v1/workspaces/ws-1/pty/sessions"), 1);
    assert.deepEqual(live.store.read<readonly ProcessSummary[]>(PROJECTION_KEYS.processes)?.data?.map((process) => [process.id, process.state, process.sandboxId]), [["ptysession-ws-1", "running", "ah-pty-ws-1"]]);
    assert.equal(typeof live.openShellSession, "function");
  } finally {
    live.disconnect();
  }
});

test("creating a run coalesces the selection rebind and the canonical echo into one refresh", async () => {
  const backend = controlPlane();
  const live = await loadLiveWorkbenchData({ apiBaseUrl: "http://127.0.0.1:9", fetchImpl: backend.fetch, eventSourceFactory: backend.eventSourceFactory, refreshDebounceMs: REFRESH_DEBOUNCE_MS });
  try {
    backend.requests.length = 0;
    backend.runsByWorkspace.set("ws-1", [
      { id: "run-1", workspace_id: "ws-1", state: "running", created_at: "2026-08-11T00:00:00Z", updated_at: "2026-08-11T00:00:00Z" },
      { id: "run-new", workspace_id: "ws-1", state: "running", created_at: "2026-08-11T00:01:00Z", updated_at: "2026-08-11T00:01:00Z" },
    ]);
    // Exactly what the Conversations widget does after `run.start` succeeds,
    // followed by the control plane echoing the same commands over SSE.
    live.selectRun("run-new");
    backend.streams[0]!.emit(canonicalEvent(10, "ws-1", "run-new", "run.created"));
    backend.streams[0]!.emit(canonicalEvent(11, "ws-1", "run-new", "run.started"));
    await settle();
    assert.deepEqual(backend.duplicates(), [], `duplicate reads after creating a run: ${backend.duplicates().join(", ")}`);
    assert.ok(backend.requests.includes("/api/v1/runs/run-new/tasks"));
    assert.ok(backend.requests.includes("/api/v1/workspaces/ws-1/events/snapshot"));
  } finally {
    live.disconnect();
  }
});

test("selecting a workspace rebinds every workspace-scoped read, the run and the stream", async () => {
  const backend = controlPlane();
  const live = await loadLiveWorkbenchData({ apiBaseUrl: "http://127.0.0.1:9", fetchImpl: backend.fetch, eventSourceFactory: backend.eventSourceFactory, refreshDebounceMs: REFRESH_DEBOUNCE_MS });
  try {
    backend.requests.length = 0;
    const runId = await live.selectWorkspace("ws-2");
    await settle();
    assert.equal(runId, "run-2");
    assert.deepEqual(backend.duplicates(), []);
    assert.deepEqual(live.store.read<readonly ProcessSummary[]>(PROJECTION_KEYS.processes)?.data?.map((process) => process.id), ["ptysession-ws-2"]);
    for (const path of ["/api/v1/workspaces/ws-2/runs", "/api/v1/workspaces/ws-2/files", "/api/v1/workspaces/ws-2/pty/sessions", "/api/v1/workspaces/ws-2/events/snapshot", "/api/v1/runs/run-2/tasks", "/api/v1/runs/run-2/agents"]) {
      assert.ok(backend.requests.includes(path), `missing rebound read ${path}`);
    }
    assert.ok(!backend.requests.some((path) => path.includes("/ws-1/")), "a rebound workspace must not keep reading the previous one");
    assert.equal(backend.streams.length, 2);
    assert.ok(backend.streams[0]!.closed, "the previous canonical stream must be closed");
    assert.match(backend.streams[1]!.url, /\/api\/v1\/workspaces\/ws-2\/events/);
    assert.equal(live.store.read<WorkspaceTreeProjection>(PROJECTION_KEYS.workspaceTree)?.data?.workspaceId, "ws-2");
    assert.deepEqual(live.store.read<readonly RunSummary[]>(PROJECTION_KEYS.runs)?.data?.map((run) => run.id), ["run-2"]);
  } finally {
    live.disconnect();
  }
});

test("a canonical event stream that replays history does not restart the refresh loop", async () => {
  const backend = controlPlane();
  const live = await loadLiveWorkbenchData({ apiBaseUrl: "http://127.0.0.1:9", fetchImpl: backend.fetch, eventSourceFactory: backend.eventSourceFactory, refreshDebounceMs: REFRESH_DEBOUNCE_MS });
  try {
    backend.requests.length = 0;
    for (let sequence = 1; sequence <= 6; sequence++) backend.streams[0]!.emit(canonicalEvent(sequence, "ws-1", "run-1"));
    await settle();
    assert.deepEqual(backend.duplicates(), [], `a burst of events must produce one refresh: ${backend.duplicates().join(", ")}`);
  } finally {
    live.disconnect();
  }
});
