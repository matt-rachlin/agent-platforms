import { createRoot } from "react-dom/client";
import { createElectronHostPlatform } from "@punty/platform-electron";
import {
  WorkbenchReactHost,
  createWorkbenchComposition,
  createWorkbenchFixture,
  type WorkbenchScenarioName,
} from "@punty/workbench-widgets";
import { loadLiveWorkbenchData, type LiveWorkbenchData } from "./live-data.ts";

const rootElement = requireRendererRoot();

const root = createRoot(rootElement);
const parameters = new URLSearchParams(window.location.search);
const scenario = parseScenario(parameters.get("fixture"));
if (parameters.get("textScale") === "200") document.documentElement.dataset.textScale = "200";
let disconnect = (): void => undefined;

if (scenario !== undefined) {
  renderFixture(scenario);
} else {
  await renderLive();
}
await waitForFrames(4);

window.addEventListener("beforeunload", () => disconnect(), { once: true });

function renderFixture(fixtureScenario: WorkbenchScenarioName): void {
  const fixture = createWorkbenchFixture({ scenario: fixtureScenario, agentCount: parseAgentCount(parameters.get("agents")) });
  const composition = createWorkbenchComposition({
    projections: fixture.store,
    services: fixture.services,
    fixture: true,
    workspaceId: fixture.workspaceId,
    runId: fixture.runId,
    viewport: viewport(),
    initialConfigurationPage: initialPage(fixtureScenario),
    hostActions: { selectWorkspace: (workspaceId) => fixture.selectWorkspace(workspaceId), reloadWorkspace: () => fixture.reloadWorkspace() },
  });
  if (fixtureScenario === "skill-editor") composition.selection.select("lifecycleEditor", "skill:new");
  if (fixtureScenario === "hook-editor") composition.selection.select("lifecycleEditor", "hook:simulate");
  if (fixtureScenario === "delegated") composition.selection.select("agentId", "agent-1");
  document.documentElement.dataset.host = "browser-fixture";
  document.documentElement.dataset.fixture = fixtureScenario;
  // QA instrumentation is bound to the fixture host only. The packaged live
  // workbench must not ship measurement output or a self-graded QA verdict.
  renderWorkbench(composition, fixture.store, fixtureScenario, true);
}

async function renderLive(): Promise<void> {
  root.render(<div className="wb-bootstrap-state" role="status">Connecting to the authoritative Punty workspace…</div>);
  try {
    const host = createElectronHostPlatform(window.puntyHost);
    const metadata = await host.bridge.app.getMetadata();
    document.documentElement.dataset.host = host.kind;
    document.documentElement.dataset.hostVersion = metadata.version;
    if (metadata.dataPlane.authentication === "unavailable") throw new Error(`Control-plane authentication unavailable. ${metadata.dataPlane.problem ?? "Verify the operator token and backend."}`);
    const live = await loadLiveWorkbenchData(metadata.dataPlane.controlPlaneOrigin);
    const composition = createWorkbenchComposition({
      projections: live.store,
      services: live.services,
      events: live.events,
      ...(live.workspaceId === undefined ? {} : { workspaceId: live.workspaceId }),
      ...(live.runId === undefined ? {} : { runId: live.runId }),
      viewport: viewport(),
      // `workspace.select` and `workspace.reload` rebind projections, which only
      // this host can do. Wiring them here is what makes the Active workspace
      // control a real switcher instead of a decorative single-option select.
      hostActions: {
        selectWorkspace: (workspaceId) => live.selectWorkspace(workspaceId),
        reloadWorkspace: () => live.reloadWorkspace(),
        // The one WebSocket route in the application. The renderer opens it and
        // holds no credential: the trusted window's upgrade request is
        // authorized in the main process.
        openShellSession: live.openShellSession,
      },
    });
    // Selecting a conversation must rebind the run-scoped reads and the
    // transcript, not just the breadcrumb.
    let boundRunId = live.runId;
    const unbindSelection = composition.selection.subscribe((selection) => {
      if (selection.runId === boundRunId) return;
      boundRunId = selection.runId;
      live.selectRun(selection.runId);
    });
    disconnect = () => { unbindSelection(); live.disconnect(); };
    renderWorkbench(composition, live.store, "live");
  } catch (error) {
    renderHostFailure(error);
  }
}

function renderWorkbench(
  composition: ReturnType<typeof createWorkbenchComposition>,
  projections: LiveWorkbenchData["store"],
  workbenchScenario: string,
  qaInstrumentation = false,
): void {
  root.render(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={projections} scenario={workbenchScenario} qaInstrumentation={qaInstrumentation} />);
  rootElement.dataset.hostReady = "true";
  window.dispatchEvent(new CustomEvent("punty:workbench-ready"));
}

function renderHostFailure(error: unknown): void {
  rootElement.dataset.hostReady = "false";
  const detail = error instanceof Error ? error.message : "Unknown host error";
  root.render(<div className="wb-bootstrap-state" role="alert">The secure desktop host could not be initialized. {detail}</div>);
}

function parseScenario(value: string | null): WorkbenchScenarioName | undefined {
  const scenarios: readonly WorkbenchScenarioName[] = ["default", "skills", "hooks", "palette", "long", "empty", "stale", "approval", "git-conflict", "delegated", "disabled-provider", "skill-editor", "hook-editor"];
  return scenarios.find((candidate) => candidate === value);
}

function parseAgentCount(value: string | null): 8 | 20 | 100 {
  return value === "20" ? 20 : value === "100" ? 100 : 8;
}

function initialPage(scenarioValue: WorkbenchScenarioName) {
  if (scenarioValue === "hooks" || scenarioValue === "hook-editor") return "hooks" as const;
  if (scenarioValue === "skills" || scenarioValue === "palette" || scenarioValue === "skill-editor") return "skills" as const;
  return "tools" as const;
}

function viewport(): { readonly width: number; readonly height: number } {
  return Object.freeze({ width: window.innerWidth, height: window.innerHeight });
}

function requireRendererRoot(): HTMLElement {
  const candidate = document.querySelector<HTMLElement>("#punty-root");
  if (candidate === null) throw new Error("Missing Punty renderer root");
  return candidate;
}

function waitForFrames(count: number): Promise<void> {
  return new Promise((resolve) => {
    const advance = (remaining: number): void => {
      if (remaining <= 0) { resolve(); return; }
      requestAnimationFrame(() => advance(remaining - 1));
    };
    advance(count);
  });
}
