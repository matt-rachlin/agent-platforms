import { readFileSync, readdirSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { PROJECTION_KEYS, RUN_COMMAND_IDS, WORKSPACE_COMMAND_IDS, type RunSummary } from "@punty/app-contracts";
import { WorkbenchReactHost, createWorkbenchComposition, createWorkbenchFixture } from "../src/index.ts";

const widgetSourceRoot = resolve(dirname(fileURLToPath(import.meta.url)), "../src");

/**
 * The defect class this file exists to prevent: a control that is enabled,
 * looks authoritative, and does nothing. "Active workspace" shipped as an
 * enabled `<select>` with one hardcoded option and `onChange={() => undefined}`
 * while the API returned 36 workspaces.
 */
it("has no enabled control with a no-op handler anywhere in the widget sources", () => {
  const offenders: string[] = [];
  for (const file of widgetSources(widgetSourceRoot)) {
    const source = readFileSync(file, "utf8");
    for (const element of openingTags(source)) {
      if (!/\son(?:Change|Click|Input|Submit|KeyDown)=\{\s*\(\s*[A-Za-z_]*\s*\)?\s*=>\s*(?:undefined|void 0|\{\s*\})\s*\}/.test(element)) continue;
      if (/\sdisabled(?:=\{(?!false)|[\s>])/.test(element) || /\sreadOnly[\s=>]/.test(element)) continue;
      offenders.push(`${file}: ${element.slice(0, 160)}`);
    }
  }
  expect(offenders).toEqual([]);
});

/**
 * The same defect class one step further out: a control does nothing whether its
 * handler is a no-op *or* absent altogether. This is a ratchet — the decorative
 * controls that predate it are listed exactly, so no new one can appear, and any
 * of these that gains a purpose or a stated reason simply leaves the list.
 */
const KNOWN_DECORATIVE_CONTROLS: readonly string[] = Object.freeze([
  'aria-label="Application menu"',
  'aria-label="Fit topology"',
  'aria-label="Zoom out"',
  'aria-label="Zoom in"',
  ">+ Context<",
  ">@ Agent<",
  ">/ Command<",
  ">Attach<",
  "wb-tree-row",
]);

it("has no enabled button without any handler beyond the recorded decorative inventory", () => {
  const offenders: string[] = [];
  for (const file of widgetSources(widgetSourceRoot)) {
    const source = readFileSync(file, "utf8");
    for (const element of openingTags(source)) {
      if (!/^<button[\s>]/.test(element)) continue;
      if (/\son(?:Click|KeyDown|MouseDown|PointerDown|Change|Submit)=\{/.test(element)) continue;
      if (/\sdisabled(?:=\{(?!false)|[\s>])/.test(element)) continue;
      const context = source.slice(source.indexOf(element), source.indexOf(element) + 400);
      if (KNOWN_DECORATIVE_CONTROLS.some((known) => element.includes(known) || context.includes(known))) continue;
      offenders.push(`${file}: ${element.slice(0, 160)}`);
    }
  }
  expect(offenders).toEqual([]);
});

/**
 * The managed-shell surface specifically: it shipped as an "unavailable" panel
 * with a live-looking Focus button. Every control in both panels must now either
 * act on the authoritative session list or be disabled with a stated reason.
 */
it("wires or gates every managed-shell control, in both the attachable and the gated host", () => {
  for (const attachable of [true, false]) {
    const markup = shellSurfaceMarkup(attachable);
    for (const [panelName, panel] of [["Managed Running Shells", panelMarkup(markup, "wb-shells")], ["terminal", panelMarkup(markup, "wb-terminal")]] as const) {
      // Every gated control in these panels states a reason an operator can act
      // on; that is the difference between "gated" and "broken".
      for (const control of controls(panel)) {
        if (!/\sdisabled(?:=""|\s|>)/.test(control)) continue;
        expect.soft(control, `${panelName} gated control states no reason`).toMatch(/title="[^"]{20,}"/);
      }
    }
    const shells = panelMarkup(markup, "wb-shells");
    const terminal = panelMarkup(markup, "wb-terminal");
    // Filters always act on the authoritative list; they need no host at all.
    expect(labelledControl(shells, 'aria-label="Filter managed shells"')).not.toMatch(/\sdisabled/);
    expect(labelledControl(shells, 'aria-label="Filter shell state"')).not.toMatch(/\sdisabled/);
    // Kill is permanently gated: the API has one termination verb, and the
    // reason says which one and why there is no second authority.
    expect(button(shells, "Kill")).toMatch(/\sdisabled/);
    expect(button(shells, "Kill")).toMatch(/DELETE \.\.\.\/pty\/sessions/);
    for (const [panel, label] of [[shells, "New"], [shells, "Focus"], [terminal, "Open"]] as const) {
      const control = button(panel, label);
      if (attachable) {
        // Focus still needs a selected session; New and Open do not.
        if (label === "Focus") expect(control).toMatch(/title="Select a managed shell"/);
        else expect.soft(control, `${label} is gated on an attachable host`).not.toMatch(/\sdisabled/);
      } else {
        expect.soft(control, `${label} is live without a host that can attach a session`).toMatch(/\sdisabled/);
        expect.soft(control, `${label} does not name the missing host capability`).toMatch(/does not attach interactive sandbox sessions/);
      }
    }
  }
});

it("states the exact reason a finished managed shell ended, in the list and in the terminal", () => {
  const markup = shellSurfaceMarkup(true);
  // The fixture's failed shell carries the control plane's own terminal reason
  // rather than a generic "closed".
  expect(markup).toContain("output_limit_exceeded");
  expect(markup).toContain('title="Ended · output_limit_exceeded"');
});

it("never renders an enabled select that offers a single choice", () => {
  const markup = renderFixtureMarkup();
  for (const select of selects(markup)) {
    if (/\sdisabled(?:=""|\s|>)/.test(select.openingTag)) continue;
    expect.soft(select.optionCount, `enabled select is inert: ${select.openingTag.slice(0, 140)}`).toBeGreaterThan(1);
  }
});

it("lists every authoritative workspace in the active-workspace control and dispatches a real command", async () => {
  const fixture = createWorkbenchFixture();
  const selected: string[] = [];
  const composition = createWorkbenchComposition({
    projections: fixture.store,
    services: fixture.services,
    fixture: true,
    workspaceId: fixture.workspaceId,
    runId: fixture.runId,
    hostActions: { selectWorkspace: (workspaceId) => { selected.push(workspaceId); return fixture.selectWorkspace(workspaceId); } },
  });
  const markup = renderToStaticMarkup(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={fixture.store} scenario="default" />);
  const control = selects(markup).find((candidate) => candidate.openingTag.includes('aria-label="Active workspace"'));
  expect(control).toBeDefined();
  expect(control?.openingTag).not.toMatch(/disabled/);
  expect(control?.optionCount).toBe(2);
  expect(markup).toContain("verification-sandbox");

  const workspace = composition.runtime.mountWidget(widgetNode(composition, "workbench.workspace"));
  if (!("context" in workspace)) throw new Error("workspace widget did not mount");
  const outcome = await workspace.context.dispatch({ type: WORKSPACE_COMMAND_IDS.select, payload: { workspaceId: "workspace-verification-sandbox" } });
  expect(outcome).toMatchObject({ status: "accepted" });
  expect(selected).toEqual(["workspace-verification-sandbox"]);
});

it("reports the exact reason when a host cannot honour a workspace command", async () => {
  const fixture = createWorkbenchFixture();
  const composition = createWorkbenchComposition({ projections: fixture.store, services: fixture.services, fixture: true, workspaceId: fixture.workspaceId });
  const workspace = composition.runtime.mountWidget(widgetNode(composition, "workbench.workspace"));
  if (!("context" in workspace)) throw new Error("workspace widget did not mount");
  await expect(workspace.context.dispatch({ type: WORKSPACE_COMMAND_IDS.select, payload: { workspaceId: "workspace-verification-sandbox" } })).resolves.toMatchObject({
    status: "failed",
    code: "workspace.select.unavailable",
  });
  await expect(workspace.context.dispatch({ type: WORKSPACE_COMMAND_IDS.reload, payload: {} })).resolves.toMatchObject({
    status: "failed",
    code: "workspace.reload.unavailable",
  });
});

it("records Git activation through the authoritative trust decision", async () => {
  const fixture = createWorkbenchFixture();
  const composition = createWorkbenchComposition({ projections: fixture.store, services: fixture.services, fixture: true, workspaceId: fixture.workspaceId });
  const workspace = composition.runtime.mountWidget(widgetNode(composition, "workbench.workspace"));
  if (!("context" in workspace)) throw new Error("workspace widget did not mount");
  const outcome = await workspace.context.dispatch({
    type: WORKSPACE_COMMAND_IDS.confirmGitActivation,
    payload: { workspaceId: "workspace-verification-sandbox" },
  });
  expect(outcome).toMatchObject({ status: "accepted", value: { id: "workspace-verification-sandbox", gitActivationConfirmed: true } });
});

/**
 * The composer's route controls were the second instance of the defect this
 * file exists to prevent: `Inference`, `Model` and `Thinking` rendered as live
 * selects with `onChange={() => undefined}` while `PATCH /api/v1/runs/{id}` and
 * the per-message reasoning control both existed. These four tests pin each
 * half of the contract: enabled and real, correctly mapped, gated with a stated
 * reason where the backend genuinely offers nothing, and loud on refusal.
 */
it("renders the three route controls as live, multi-choice selects bound to the run's route", () => {
  const markup = renderFixtureMarkup();
  const controls = selects(markup);
  for (const label of ["Inference profile", "Model route", "Reasoning level"]) {
    const control = controls.find((candidate) => candidate.openingTag.includes(`aria-label="${label}"`));
    expect(control, `${label} select is missing`).toBeDefined();
    expect.soft(control?.openingTag, `${label} select is gated`).not.toMatch(/\sdisabled/);
    expect.soft(control?.optionCount ?? 0, `${label} select is inert`).toBeGreaterThan(1);
  }
  // The run's authoritative route is reflected, not a placeholder: the profile
  // is the logical one and the pin is the exact provider:model route.
  expect(markup).toContain('<option value="logical/reasoning-large" selected="">');
  expect(markup).toContain('<option value="ollama:qwen3:8b" selected="">');
  // Only routes that serve the selected profile are offered; a route that does
  // not serve it would be refused with a typed 422.
  expect(markup).toContain("ollama-cloud:qwen3.5:397b");
});

it("repoints the run through the authoritative run-route command, profile and selection in their own fields", async () => {
  const fixture = createWorkbenchFixture();
  const composition = createWorkbenchComposition({ projections: fixture.store, services: fixture.services, fixture: true, workspaceId: fixture.workspaceId, runId: fixture.runId });
  const controls = composition.runtime.mountWidget(widgetNode(composition, "workbench.inference-controls"));
  if (!("context" in controls)) throw new Error("inference controls did not mount");

  const cleared = await controls.context.dispatch({ type: RUN_COMMAND_IDS.setRoute, payload: { runId: fixture.runId, modelProfile: "logical/general" } });
  expect(cleared).toMatchObject({ status: "accepted" });
  expect(runRoute(fixture)).toEqual({ modelProfile: "logical/general", modelSelection: undefined });

  const pinned = await controls.context.dispatch({ type: RUN_COMMAND_IDS.setRoute, payload: { runId: fixture.runId, modelProfile: "logical/local-private", modelSelection: "ollama:qwen3:8b" } });
  expect(pinned).toMatchObject({ status: "accepted" });
  expect(runRoute(fixture)).toEqual({ modelProfile: "logical/local-private", modelSelection: "ollama:qwen3:8b" });
});

it("refuses the profile/selection inversion and surfaces the control plane's typed refusal", async () => {
  const fixture = createWorkbenchFixture();
  const composition = createWorkbenchComposition({ projections: fixture.store, services: fixture.services, fixture: true, workspaceId: fixture.workspaceId, runId: fixture.runId });
  const controls = composition.runtime.mountWidget(widgetNode(composition, "workbench.inference-controls"));
  if (!("context" in controls)) throw new Error("inference controls did not mount");

  await expect(controls.context.dispatch({ type: RUN_COMMAND_IDS.setRoute, payload: { runId: fixture.runId, modelProfile: "ollama:qwen3:8b" } })).resolves.toMatchObject({
    status: "failed",
    code: "run.route.invalid",
    message: expect.stringContaining("is an exact route, not a logical profile"),
  });
  // An exact route that does not serve the profile is a server refusal, and the
  // server's own message is what the operator must see.
  await expect(controls.context.dispatch({ type: RUN_COMMAND_IDS.setRoute, payload: { runId: fixture.runId, modelProfile: "logical/local-private", modelSelection: "ollama-cloud:qwen3.5:397b" } })).resolves.toMatchObject({
    status: "failed",
    code: "run.route.rejected",
    message: "Model ollama-cloud:qwen3.5:397b does not support profile logical/local-private",
  });
  expect(runRoute(fixture)).toEqual({ modelProfile: "logical/reasoning-large", modelSelection: "ollama:qwen3:8b" });
});

it("gates every route control with a stated reason when no route is selectable", () => {
  const fixture = createWorkbenchFixture({ scenario: "disabled-provider" });
  const composition = createWorkbenchComposition({ projections: fixture.store, services: fixture.services, fixture: true, workspaceId: fixture.workspaceId, runId: fixture.runId });
  const markup = renderToStaticMarkup(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={fixture.store} scenario="disabled-provider" />);
  for (const label of ["Inference profile", "Model route", "Reasoning level"]) {
    const control = selects(markup).find((candidate) => candidate.openingTag.includes(`aria-label="${label}"`));
    expect(control?.openingTag, `${label} select is not gated`).toMatch(/\sdisabled/);
    expect(control?.openingTag, `${label} select states no reason`).toMatch(/title="[^"]{20,}"/);
  }
  expect(markup).toContain("No enabled, healthy route is published by /api/v1/models");
});

it("offers only the native reasoning levels the pinned route advertises", () => {
  const fixture = createWorkbenchFixture();
  const composition = createWorkbenchComposition({ projections: fixture.store, services: fixture.services, fixture: true, workspaceId: fixture.workspaceId, runId: fixture.runId });
  const thinking = (markup: string) => selects(markup).find((candidate) => candidate.openingTag.includes('aria-label="Reasoning level"'));

  const advertised = renderToStaticMarkup(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={fixture.store} scenario="default" />);
  // `ollama_think` advertises exactly these two native values plus Automatic.
  expect(thinking(advertised)?.optionCount).toBe(3);
  expect(advertised).toContain(">enabled</option>");
  expect(advertised).not.toContain(">medium</option>");

  // Pinning a route with no native control must disable the level rather than
  // offer a list the control plane will refuse with a 422.
  fixture.store.publish({ key: PROJECTION_KEYS.runs, data: [{ id: fixture.runId, workspaceId: fixture.workspaceId, state: "running", modelProfile: "logical/general", modelSelection: "ollama-cloud:qwen3.5:397b" }], health: "ready" });
  const uncontrolled = renderToStaticMarkup(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={fixture.store} scenario="default" />);
  expect(thinking(uncontrolled)?.openingTag).toMatch(/\sdisabled/);
  expect(uncontrolled).toContain("advertises no native reasoning control");
});

it("names an unserved run profile and keeps Inference the way out of it", () => {
  const fixture = createWorkbenchFixture();
  const composition = createWorkbenchComposition({ projections: fixture.store, services: fixture.services, fixture: true, workspaceId: fixture.workspaceId, runId: fixture.runId });
  // The live control plane holds runs created before the profile was validated,
  // whose `model_profile` is an exact `provider/model` route no profile serves.
  fixture.store.publish({ key: PROJECTION_KEYS.runs, data: [{ id: fixture.runId, workspaceId: fixture.workspaceId, state: "running", modelProfile: "ollama/qwen3:8b" }], health: "ready" });
  const markup = renderToStaticMarkup(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={fixture.store} scenario="default" />);
  const control = (label: string) => selects(markup).find((candidate) => candidate.openingTag.includes(`aria-label="${label}"`));

  expect(markup).toContain("ollama/qwen3:8b · unserved");
  expect(markup).toContain("No enabled route serves this run&#x27;s profile ollama/qwen3:8b");
  // Pinning or reasoning against an unserved profile is refused by the control
  // plane, so both are gated; Inference stays live because it is the fix.
  expect(control("Model route")?.openingTag).toMatch(/\sdisabled/);
  expect(control("Reasoning level")?.openingTag).toMatch(/\sdisabled/);
  expect(control("Inference profile")?.openingTag).not.toMatch(/\sdisabled/);
});

it("states the turn-blocking Git precondition and offers the decision that clears it", () => {
  const fixture = createWorkbenchFixture();
  fixture.selectWorkspace("workspace-verification-sandbox");
  const composition = createWorkbenchComposition({
    projections: fixture.store,
    services: fixture.services,
    fixture: true,
    workspaceId: "workspace-verification-sandbox",
    runId: fixture.runId,
    hostActions: { selectWorkspace: (workspaceId) => fixture.selectWorkspace(workspaceId) },
  });
  const markup = renderToStaticMarkup(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={fixture.store} scenario="default" />);
  // The authoritative decision names the exact workspace it acts on.
  expect(markup).toContain("Turns will fail in verification-sandbox");
  expect(markup).toContain("Activate Git for verification-sandbox");
  // The composer refuses to accept a turn the runtime is guaranteed to kill.
  expect(markup).toMatch(/class="wb-send"[^>]*disabled/);
  expect(markup).toContain("Git activation unconfirmed");
});

function runRoute(fixture: ReturnType<typeof createWorkbenchFixture>) {
  const run = (fixture.store.read<readonly RunSummary[]>(PROJECTION_KEYS.runs)?.data ?? []).find((candidate) => candidate.id === fixture.runId);
  return { modelProfile: run?.modelProfile, modelSelection: run?.modelSelection };
}

function widgetNode(composition: ReturnType<typeof createWorkbenchComposition>, widgetId: string) {
  const registration = composition.registries.widgets.require(widgetId);
  return Object.freeze({
    type: "widget" as const,
    id: `test-${widgetId}`,
    source: Object.freeze({ type: "widget" as const, id: `test-${widgetId}`, widgetId, instanceId: `test.${widgetId}` }),
    status: "ready" as const,
    registration,
  });
}

function renderFixtureMarkup(): string {
  const fixture = createWorkbenchFixture();
  const composition = createWorkbenchComposition({
    projections: fixture.store,
    services: fixture.services,
    fixture: true,
    workspaceId: fixture.workspaceId,
    runId: fixture.runId,
    hostActions: { selectWorkspace: (workspaceId) => fixture.selectWorkspace(workspaceId), reloadWorkspace: () => fixture.reloadWorkspace() },
  });
  return renderToStaticMarkup(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={fixture.store} scenario="default" />);
}

function widgetSources(root: string): readonly string[] {
  const files: string[] = [];
  for (const entry of readdirSync(root, { withFileTypes: true })) {
    const path = join(root, entry.name);
    if (entry.isDirectory()) files.push(...widgetSources(path));
    else if (entry.name.endsWith(".tsx")) files.push(path);
  }
  return files;
}

/** Opening JSX/HTML tags, brace- and quote-aware so handler bodies stay intact. */
function openingTags(source: string): readonly string[] {
  const tags: string[] = [];
  for (let index = 0; index < source.length; index++) {
    if (source[index] !== "<" || !/[A-Za-z]/.test(source[index + 1] ?? "")) continue;
    let depth = 0;
    let quote: string | undefined;
    for (let cursor = index + 1; cursor < source.length; cursor++) {
      const character = source[cursor]!;
      if (quote !== undefined) {
        if (character === quote) quote = undefined;
        continue;
      }
      if (character === '"' || character === "'" || character === "`") { quote = character; continue; }
      if (character === "{") depth++;
      else if (character === "}") depth--;
      else if (character === ">" && depth === 0) { tags.push(source.slice(index, cursor + 1)); index = cursor; break; }
    }
  }
  return tags;
}

/** The workbench rendered with, or without, a host that can attach a terminal. */
function shellSurfaceMarkup(attachable: boolean): string {
  const fixture = createWorkbenchFixture();
  const composition = createWorkbenchComposition({
    projections: fixture.store,
    services: fixture.services,
    fixture: true,
    workspaceId: fixture.workspaceId,
    runId: fixture.runId,
    hostActions: attachable
      ? { openShellSession: () => ({ write: () => undefined, resize: () => undefined, close: () => undefined, open: false }) }
      : {},
  });
  return renderToStaticMarkup(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={fixture.store} scenario="default" />);
}

/** The opening tag of the button whose text content is exactly `label`. */
function button(fragment: string, label: string): string {
  const pattern = new RegExp(`<button\\b[^>]*>${label}</button>`);
  const match = pattern.exec(fragment);
  if (match === null) throw new Error(`no ${label} button in the rendered panel`);
  return match[0];
}

function labelledControl(fragment: string, attribute: string): string {
  const match = controls(fragment).find((control) => control.includes(attribute));
  if (match === undefined) throw new Error(`no control with ${attribute} in the rendered panel`);
  return match;
}

/** The rendered markup of one panel, by its root class. */
function panelMarkup(markup: string, className: string): string {
  const start = markup.indexOf(`class="wb-panel ${className}`) >= 0 ? markup.indexOf(`class="wb-panel ${className}`) : markup.indexOf(`class="${className}"`);
  if (start < 0) throw new Error(`panel ${className} is not rendered`);
  const end = markup.indexOf("</section>", start);
  return markup.slice(start, end < 0 ? markup.length : end);
}

/** Opening tags of every interactive control inside a rendered fragment. */
function controls(fragment: string): readonly string[] {
  return (fragment.match(/<(?:button|select|input|textarea)\b[^>]*>/g) ?? []);
}

function selects(markup: string): readonly { readonly openingTag: string; readonly optionCount: number }[] {
  const results: { openingTag: string; optionCount: number }[] = [];
  const pattern = /<select\b[^>]*>([\s\S]*?)<\/select>/g;
  let match: RegExpExecArray | null;
  while ((match = pattern.exec(markup)) !== null) {
    const whole = match[0];
    const openingTag = whole.slice(0, whole.indexOf(">") + 1);
    results.push({ openingTag, optionCount: (match[1]?.match(/<option\b/g) ?? []).length });
  }
  return results;
}
