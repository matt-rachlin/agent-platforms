import { Component, useEffect, useLayoutEffect, useMemo, useState, type KeyboardEvent, type ReactElement, type ReactNode } from "react";
import type { ProjectionReader } from "@punty/app-contracts";
import type {
  ResolvedLayout,
  ResolvedLayoutNode,
  WorkbenchRuntime,
} from "@punty/widget-runtime";

export interface WorkbenchReactHostProps {
  readonly runtime: WorkbenchRuntime<ReactNode, ReactElement>;
  readonly layout: ResolvedLayout<ReactNode>;
  readonly projections: ProjectionReader;
  readonly scenario?: string;
  /**
   * Opt-in QA instrumentation. It publishes a multi-kilobyte measurement blob
   * into the DOM, including a self-reported accessibility result, so it is off
   * unless a harness asks for it: shipped operator builds must not carry a
   * self-graded pass claim, and the fixture host is the only caller that reads
   * it. Default `false` keeps production silent by construction.
   */
  readonly qaInstrumentation?: boolean;
}

export function WorkbenchReactHost({ runtime, layout, projections, scenario = "live", qaInstrumentation = false }: WorkbenchReactHostProps): ReactElement {
  useEffect(() => {
    document.documentElement.dataset.ahTheme = "lumen-slate";
    document.documentElement.dataset.scenario = scenario;
  }, [scenario]);
  return (
    <main className="wb-app" aria-label="Punty workbench" data-workbench-ready="true" data-layout-version={layout.manifest.schemaVersion} data-layout-id={layout.manifest.layoutId}>
      <RecursiveLayoutNode node={layout.root} runtime={runtime} />
      <div id="workbench-announcer" className="wb-visually-hidden" aria-live="polite" aria-atomic="true" />
      {qaInstrumentation ? <QualityMetrics scenario={scenario} projections={projections} diagnostics={layout.diagnostics.length} /> : null}
    </main>
  );
}

function RecursiveLayoutNode({ node, runtime }: { readonly node: ResolvedLayoutNode<ReactNode>; readonly runtime: WorkbenchRuntime<ReactNode, ReactElement> }): ReactElement | null {
  switch (node.type) {
    case "widget":
      return <WidgetNode node={node} runtime={runtime} />;
    case "split":
      return <div className={`wb-layout wb-layout-split is-${node.source.direction}`} data-layout-node={node.id}>{node.children.map((child) => <RecursiveLayoutNode key={child.id} node={child} runtime={runtime} />)}</div>;
    case "stack":
      return <div className={`wb-layout wb-layout-stack is-${node.source.direction ?? "vertical"}`} data-layout-node={node.id}>{node.children.map((child) => <RecursiveLayoutNode key={child.id} node={child} runtime={runtime} />)}</div>;
    case "tabs":
      return <TabsNode node={node} runtime={runtime} />;
    case "overlay-slot":
      return <div className="wb-layout wb-layout-overlay-slot" data-layout-node={node.id} data-overlay-slot={node.source.slotId}><RecursiveLayoutNode node={node.base} runtime={runtime} /><div className="wb-overlay-layer">{node.overlays.map((overlay) => <RecursiveLayoutNode key={overlay.id} node={overlay} runtime={runtime} />)}</div></div>;
    case "conditional":
      return node.active === undefined ? null : <div className="wb-layout wb-layout-conditional wb-layout-widget" data-layout-node={node.id} data-condition-matched={node.matched}><RecursiveLayoutNode node={node.active} runtime={runtime} /></div>;
  }
}

function WidgetNode({ node, runtime }: { readonly node: Extract<ResolvedLayoutNode<ReactNode>, { readonly type: "widget" }>; readonly runtime: WorkbenchRuntime<ReactNode, ReactElement> }): ReactElement {
  return (
    <WidgetRenderBoundary
      key={`${node.source.widgetId}:${node.source.instanceId}`}
      widgetId={node.source.widgetId}
      instanceId={node.source.instanceId}
      layoutNodeId={node.id}
    >
      <MountedWidgetNode node={node} runtime={runtime} />
    </WidgetRenderBoundary>
  );
}

function MountedWidgetNode({ node, runtime }: { readonly node: Extract<ResolvedLayoutNode<ReactNode>, { readonly type: "widget" }>; readonly runtime: WorkbenchRuntime<ReactNode, ReactElement> }): ReactElement {
  const mount = useMemo(() => runtime.mountWidget(node), [runtime, node]);
  if (!("context" in mount)) {
    return <WidgetRecoveryDiagnostic layoutNodeId={node.id} title={mount.title} message={mount.message} widgetId={mount.widgetId} />;
  }
  return <div className="wb-layout-widget" data-layout-node={node.id} data-widget-id={mount.registration.id} data-widget-instance={mount.context.instanceId}>{mount.output}</div>;
}

interface WidgetRenderBoundaryProps {
  readonly widgetId: string;
  readonly instanceId: string;
  readonly layoutNodeId: string;
  readonly children: ReactNode;
}

interface WidgetRenderBoundaryState { readonly failed: boolean }

class WidgetRenderBoundary extends Component<WidgetRenderBoundaryProps, WidgetRenderBoundaryState> {
  override state: WidgetRenderBoundaryState = Object.freeze({ failed: false });

  static getDerivedStateFromError(): WidgetRenderBoundaryState {
    return Object.freeze({ failed: true });
  }

  override componentDidUpdate(previous: WidgetRenderBoundaryProps): void {
    if (
      this.state.failed
      && (previous.widgetId !== this.props.widgetId || previous.instanceId !== this.props.instanceId)
    ) {
      this.setState(Object.freeze({ failed: false }));
    }
  }

  override render(): ReactNode {
    if (!this.state.failed) return this.props.children;
    return (
      <WidgetRecoveryDiagnostic
        layoutNodeId={this.props.layoutNodeId}
        title="Widget recovery required"
        message="This widget stopped rendering. Other widgets remain available; reload after repairing its local state or configuration."
        widgetId={this.props.widgetId}
      />
    );
  }
}

function WidgetRecoveryDiagnostic({ layoutNodeId, title, message, widgetId }: { readonly layoutNodeId: string; readonly title: string; readonly message: string; readonly widgetId: string }): ReactElement {
  return <section className="wb-missing-widget" role="alert" data-layout-node={layoutNodeId} data-widget-recovery="true"><b>{title}</b><span>{message}</span><code>{widgetId}</code></section>;
}

function TabsNode({ node, runtime }: { readonly node: Extract<ResolvedLayoutNode<ReactNode>, { readonly type: "tabs" }>; readonly runtime: WorkbenchRuntime<ReactNode, ReactElement> }): ReactElement {
  const [activeId, setActiveId] = useState(node.source.defaultActiveTabId ?? node.tabs[0]?.id ?? "");
  const active = node.tabs.find((tab) => tab.id === activeId) ?? node.tabs[0];
  const configuration = node.id.includes("configuration");
  /**
   * Roving tabindex needs an arrow-key handler to be reachable at all: only the
   * selected tab is in the Tab sequence, so without this the inactive
   * configuration pages were mouse-only. Follows the WAI-ARIA tabs pattern
   * (automatic activation, Home/End, wrapping Left/Right).
   */
  function moveFocus(event: KeyboardEvent<HTMLButtonElement>, index: number): void {
    const count = node.tabs.length;
    if (count === 0) return;
    const next = event.key === "ArrowRight" ? (index + 1) % count
      : event.key === "ArrowLeft" ? (index - 1 + count) % count
      : event.key === "Home" ? 0
      : event.key === "End" ? count - 1
      : undefined;
    if (next === undefined) return;
    const target = node.tabs[next];
    if (target === undefined) return;
    event.preventDefault();
    setActiveId(target.id);
    event.currentTarget.parentElement?.querySelector<HTMLButtonElement>(`#${cssIdSelector(`${node.id}-${target.id}-tab`)}`)?.focus();
  }
  return (
    <section className={`wb-layout wb-layout-tabs ${configuration ? "is-configuration" : ""}`} data-layout-node={node.id}>
      {configuration ? <header className="wb-panel-title"><span className="wb-panel-heading"><i aria-hidden="true" />Configuration</span><small>workspace scoped</small></header> : null}
      <div role="tablist" aria-label={configuration ? "Configuration notebook" : "Workspace views"} className="wb-tab-list">
        {node.tabs.map((tab, index) => <button type="button" role="tab" aria-selected={tab.id === active?.id} aria-controls={tab.id === active?.id ? `${node.id}-${tab.id}` : undefined} id={`${node.id}-${tab.id}-tab`} tabIndex={tab.id === active?.id ? 0 : -1} key={tab.id} title={tab.title} onKeyDown={(event) => moveFocus(event, index)} onClick={() => setActiveId(tab.id)}>{tab.title}</button>)}
      </div>
      <div role="tabpanel" id={`${node.id}-${active?.id ?? "empty"}`} aria-labelledby={`${node.id}-${active?.id ?? "empty"}-tab`} className="wb-tab-panel">{active === undefined ? <div className="wb-empty-state">No registered pages</div> : <RecursiveLayoutNode node={active.node} runtime={runtime} />}</div>
    </section>
  );
}

/** Layout node and tab ids are authored identifiers, but escape defensively. */
function cssIdSelector(id: string): string {
  return typeof CSS !== "undefined" && typeof CSS.escape === "function" ? CSS.escape(id) : id.replaceAll(/[^A-Za-z0-9_-]/g, "\\$&");
}

function QualityMetrics({ scenario, projections, diagnostics }: { readonly scenario: string; readonly projections: ProjectionReader; readonly diagnostics: number }): ReactElement {
  useLayoutEffect(() => {
    let frame = 0;
    const measure = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
      // Matches the workbench sizing contract in workbench.css, not the old
      // 1380px window hint: narrow viewports are supported and must be
      // measured. Below the three-column minimum the workbench reflows to one
      // column rather than becoming unsupported, so the floor is the smallest
      // viewport the sweep exercises.
      if (window.innerWidth < 538 || window.innerHeight < 600) return;
      const app = document.querySelector<HTMLElement>(".wb-app");
      const left = document.querySelector<HTMLElement>("[data-layout-node='left-operations']");
      const center = document.querySelector<HTMLElement>("[data-layout-node='center-workspace']");
      const right = document.querySelector<HTMLElement>("[data-layout-node='right-resources']");
      const agents = document.querySelector<HTMLElement>("[data-qa-scroll='agents']");
      const agentRows = [...document.querySelectorAll<HTMLElement>(".wb-agent-chip")];
      const agentBox = agents?.getBoundingClientRect();
      const visibleAgents = agentBox === undefined ? 0 : agentRows.filter((row) => { const box = row.getBoundingClientRect(); return box.bottom <= agentBox.bottom + 1 && box.top >= agentBox.top - 1; }).length;
      const rect = (element: HTMLElement | null) => element === null ? null : roundedRect(element.getBoundingClientRect());
      const scrollContainers = [...document.querySelectorAll<HTMLElement>("[data-qa-scroll]")].map((element) => ({ name: element.dataset.qaScroll, clientHeight: element.clientHeight, scrollHeight: element.scrollHeight, usable: element.clientHeight > 0 }));
      const accessibility = auditAccessibility();
      const requiredControls = {
        shellStateFilter: measureControl("[aria-label='Filter shell state']", ".wb-panel"),
        workspaceLoad: measureControl("[aria-label='Load workspace']", ".wb-panel"),
        approvalDeny: measureControl(".wb-approval-card button:not(.is-primary)", ".wb-approval-card"),
        approvalApprove: measureControl(".wb-approval-card button.is-primary", ".wb-approval-card"),
        composerSend: measureControl(".wb-composer .wb-send", "[data-layout-node='composer']"),
        composerSkill: measureControl(".wb-composer-tools button:last-child", "[data-layout-node='composer']"),
        configurationLastTab: measureControl("[aria-label='Configuration notebook'] [role='tab']:last-child", ".wb-layout-tabs"),
      };
      const requiredRegions = {
        approvalEvidence: measureScrollRegion(".wb-approval-card dl"),
        approvalCard: measureScrollRegion(".wb-approval-card"),
        // The composer clips its own overflow, so its content must fit its box
        // at every viewport height, not only the ones the matrix screenshots.
        composer: measureScrollRegion(".wb-composer"),
      };
      const metrics = {
        scenario,
        viewport: { width: window.innerWidth, height: window.innerHeight },
        body: { width: document.body.offsetWidth, height: document.body.offsetHeight, scrollWidth: document.body.scrollWidth, scrollHeight: document.body.scrollHeight },
        app: rect(app), left: rect(left), center: rect(center), right: rect(right),
        tabs: [...document.querySelectorAll<HTMLElement>("[aria-label='Configuration notebook'] [role='tab']")].map((tab) => tab.textContent?.trim()),
        widgets: document.querySelectorAll("[data-widget-id]").length,
        agents: { total: agentRows.length, visible: visibleAgents, clientHeight: agents?.clientHeight ?? 0, scrollHeight: agents?.scrollHeight ?? 0 },
        content: {
          taskRows: document.querySelectorAll(".wb-task-row").length,
          shellRows: document.querySelectorAll(".wb-shell-row").length,
          transcriptRows: document.querySelectorAll(".wb-message").length,
          workspaceTreeRows: document.querySelectorAll(".wb-tree-row").length,
          skillCards: document.querySelectorAll(".wb-skill-card").length,
          hookRows: document.querySelectorAll(".wb-hook-row").length,
          approvals: document.querySelectorAll(".wb-approval-card").length,
          conflicts: document.querySelectorAll(".is-conflicted").length,
          paletteOpen: document.querySelector("[aria-label='Skill command palette']") !== null,
          projectionNotices: document.querySelectorAll(".wb-projection-notice:not(.is-ready)").length,
          lifecycleEditors: document.querySelectorAll(".wb-resource-editor").length,
          emptyStates: document.querySelectorAll(".wb-empty-state").length,
          transcriptEmpty: document.querySelector(".wb-message-list > .wb-empty-state") !== null,
          delegatedScope: document.querySelector(".wb-scope-chip")?.textContent?.includes("Delegated Agent") ?? false,
          providerUnavailable: document.querySelectorAll(".wb-inference select:disabled").length >= 2,
        },
        display: {
          deviceScaleFactor: window.devicePixelRatio,
          pageScaleFactor: window.visualViewport?.scale ?? 1,
          textScaleFactor: app === null ? 1 : Number.parseFloat(getComputedStyle(app).fontSize) / 12,
          messageFontSize: Number.parseFloat(getComputedStyle(document.querySelector<HTMLElement>(".wb-message-body") ?? document.documentElement).fontSize),
          reducedMotion: matchMedia("(prefers-reduced-motion: reduce)").matches,
          reducedTransparency: matchMedia("(prefers-reduced-transparency: reduce)").matches,
          forcedColors: matchMedia("(forced-colors: active)").matches,
          paletteBackdropFilter: getComputedStyle(document.querySelector<HTMLElement>(".wb-skill-palette") ?? document.documentElement).backdropFilter,
        },
        accessibility,
        requiredControls,
        requiredRegions,
        scrollContainers,
        diagnostics,
        noBodyOverflow: document.body.scrollWidth <= window.innerWidth && document.body.scrollHeight <= window.innerHeight,
        noPageOverflow: document.documentElement.scrollWidth <= window.innerWidth && document.documentElement.scrollHeight <= window.innerHeight,
      };
      const output = document.querySelector<HTMLOutputElement>("#workbench-qa-metrics");
      const serialized = JSON.stringify(metrics);
      if (output !== null && output.textContent !== serialized) output.textContent = serialized;
      document.documentElement.dataset.qaReady = "true";
      });
    };
    const observer = new MutationObserver(measure);
    observer.observe(document.body, { attributes: true, childList: true, subtree: true });
    window.addEventListener("resize", measure);
    measure();
    return () => { observer.disconnect(); window.removeEventListener("resize", measure); cancelAnimationFrame(frame); };
  }, [scenario, projections, diagnostics]);
  return <output id="workbench-qa-metrics" className="wb-visually-hidden" aria-hidden="true" />;
}

function auditAccessibility() {
  const violations: string[] = [];
  const checks: Record<string, { checked: number; violations: number }> = {};
  const check = (name: string, elements: readonly Element[], invalid: (element: Element) => boolean): void => {
    const before = violations.length;
    for (const element of elements) if (invalid(element)) violations.push(`${name}: ${describeElement(element)}`);
    checks[name] = { checked: elements.length, violations: violations.length - before };
  };
  const formControls = [...document.querySelectorAll("input:not([type='hidden']), select, textarea")];
  const buttons = uniqueElements("button, [role='button']");
  const links = uniqueElements("a[href], [role='link']");
  const dialogs = uniqueElements("dialog, [role='dialog'], [role='alertdialog']");
  const landmarks = uniqueElements("main, nav, aside, [role='main'], [role='navigation'], [role='complementary'], [role='banner'], [role='contentinfo'], [role='search'], [role='form'], [role='region']");
  const images = [...document.querySelectorAll("img")];
  check("form-control-name", formControls, (element) => !accessibleName(element));
  check("button-name", buttons, (element) => !accessibleName(element, true));
  check("link-name", links, (element) => !accessibleName(element, true));
  check("dialog-name", dialogs, (element) => !accessibleName(element));
  check("landmark-name", landmarks, (element) => !accessibleName(element));
  check("image-alt", images, (element) => !element.hasAttribute("alt"));

  const ids = [...document.querySelectorAll<HTMLElement>("[id]")];
  const counts = new Map<string, number>();
  for (const element of ids) counts.set(element.id, (counts.get(element.id) ?? 0) + 1);
  const duplicateIds = [...counts.entries()].filter(([, count]) => count > 1).map(([id, count]) => `${id} (${count})`);
  checks["duplicate-id"] = { checked: ids.length, violations: duplicateIds.length };
  for (const duplicate of duplicateIds) violations.push(`duplicate-id: #${duplicate}`);

  const tablists = [...document.querySelectorAll<HTMLElement>("[role='tablist']")];
  const tabViolationStart = violations.length;
  for (const tablist of tablists) {
    const tabs = [...tablist.querySelectorAll<HTMLElement>("[role='tab']")].filter((tab) => tab.closest("[role='tablist']") === tablist);
    if (tabs.length === 0) violations.push(`aria-tabs: ${describeElement(tablist)} has no owned tabs`);
    if (tabs.filter((tab) => tab.getAttribute("aria-selected") === "true").length !== 1) violations.push(`aria-tabs: ${describeElement(tablist)} must have exactly one selected tab`);
    for (const tab of tabs) {
      const controls = tab.getAttribute("aria-controls");
      const panel = controls === null ? null : document.getElementById(controls);
      if (!tab.id) violations.push(`aria-tabs: ${describeElement(tab)} has no id`);
      if (tab.getAttribute("aria-selected") !== "true" && tab.getAttribute("aria-selected") !== "false") violations.push(`aria-tabs: ${describeElement(tab)} has invalid aria-selected`);
      if (tab.getAttribute("aria-selected") === "true" && panel?.getAttribute("role") !== "tabpanel") violations.push(`aria-tabs: ${describeElement(tab)} does not control a tabpanel`);
      if (controls !== null && panel?.getAttribute("role") !== "tabpanel") violations.push(`aria-tabs: ${describeElement(tab)} has a dangling aria-controls reference`);
      if (panel !== null && panel.getAttribute("aria-labelledby") !== tab.id) violations.push(`aria-tabs: ${describeElement(panel)} is not labelled by ${tab.id || "its tab"}`);
    }
  }
  const tabpanels = [...document.querySelectorAll<HTMLElement>("[role='tabpanel']")];
  for (const panel of tabpanels) {
    const labelledBy = panel.getAttribute("aria-labelledby");
    const tab = labelledBy === null ? null : document.getElementById(labelledBy);
    if (!panel.id || tab?.getAttribute("role") !== "tab" || tab.getAttribute("aria-controls") !== panel.id) violations.push(`aria-tabs: ${describeElement(panel)} has an invalid tab relationship`);
  }
  checks["aria-tabs"] = { checked: tablists.length + tabpanels.length, violations: violations.length - tabViolationStart };

  return Object.freeze({
    engine: "deterministic-dom-contract-v1",
    checks: Object.freeze(checks),
    violationCount: violations.length,
    violations: Object.freeze(violations),
    buttons: buttons.length,
    unlabeledButtons: checks["button-name"]?.violations ?? 0,
  });
}

function uniqueElements(selector: string): readonly Element[] {
  return [...new Set(document.querySelectorAll(selector))];
}

function accessibleName(element: Element, allowContents = false): string {
  const ariaLabel = element.getAttribute("aria-label")?.trim();
  if (ariaLabel) return ariaLabel;
  const labelledBy = element.getAttribute("aria-labelledby")?.trim();
  if (labelledBy) {
    const label = labelledBy.split(/\s+/).map((id) => document.getElementById(id)?.textContent?.trim() ?? "").filter(Boolean).join(" ");
    if (label) return label;
  }
  if (element instanceof HTMLInputElement || element instanceof HTMLSelectElement || element instanceof HTMLTextAreaElement) {
    const label = [...(element.labels ?? [])].map((candidate) => candidate.textContent?.trim() ?? "").filter(Boolean).join(" ");
    if (label) return label;
  }
  const text = allowContents ? element.textContent?.trim() : undefined;
  if (text) return text;
  return element.getAttribute("title")?.trim() ?? "";
}

function describeElement(element: Element): string {
  const id = element.id ? `#${element.id}` : "";
  const role = element.getAttribute("role");
  const label = element.getAttribute("aria-label");
  return `${element.tagName.toLowerCase()}${id}${role === null ? "" : `[role=${role}]`}${label === null ? "" : `[aria-label=${JSON.stringify(label)}]`}`;
}

function roundedRect(rect: DOMRect): { readonly x: number; readonly y: number; readonly width: number; readonly height: number } {
  return { x: Math.round(rect.x), y: Math.round(rect.y), width: Math.round(rect.width), height: Math.round(rect.height) };
}

function measureControl(selector: string, containerSelector: string) {
  const element = document.querySelector<HTMLElement>(selector);
  if (element === null) return Object.freeze({ present: false, visible: false, contained: false, containedInContainer: false, contrastRatio: null, box: null, container: null, scrollport: null });
  const box = element.getBoundingClientRect();
  const container = element.closest<HTMLElement>(containerSelector)?.getBoundingClientRect();
  const scrollport = element.closest<HTMLElement>(".wb-scroll")?.getBoundingClientRect();
  const parent = element.parentElement;
  const parentBox = parent?.getBoundingClientRect();
  const parentStyle = parent === null ? undefined : getComputedStyle(parent);
  const style = getComputedStyle(element);
  const visible = box.width > 0 && box.height > 0 && style.display !== "none" && style.visibility !== "hidden" && Number.parseFloat(style.opacity) > 0;
  const leftBoundary = Math.max(0, container?.left ?? 0, scrollport?.left ?? 0);
  const topBoundary = Math.max(0, container?.top ?? 0, scrollport?.top ?? 0);
  const rightBoundary = Math.min(window.innerWidth, container?.right ?? window.innerWidth, scrollport?.right ?? window.innerWidth);
  const bottomBoundary = Math.min(window.innerHeight, container?.bottom ?? window.innerHeight, scrollport?.bottom ?? window.innerHeight);
  const contained = container !== undefined && box.left >= leftBoundary - 1 && box.top >= topBoundary - 1 && box.right <= rightBoundary + 1 && box.bottom <= bottomBoundary + 1;
  // Containment in the owning container alone. For a control inside a long
  // scrolling list the scrollport bound says only "not scrolled into view yet",
  // which is not a clipping defect.
  const containedInContainer = container !== undefined && box.left >= container.left - 1 && box.top >= container.top - 1 && box.right <= container.right + 1 && box.bottom <= container.bottom + 1;
  return Object.freeze({ present: true, visible, contained, containedInContainer, contrastRatio: contrastRatio(style.color, style.backgroundColor), box: roundedRect(box), container: container === undefined ? null : roundedRect(container), scrollport: scrollport === undefined ? null : roundedRect(scrollport), parent: parentBox === undefined || parentStyle === undefined ? null : Object.freeze({ box: roundedRect(parentBox), display: parentStyle.display, width: parentStyle.width, gridTemplateColumns: parentStyle.gridTemplateColumns, overflowX: parentStyle.overflowX }) });
}

function measureScrollRegion(selector: string) {
  const element = document.querySelector<HTMLElement>(selector);
  if (element === null) return Object.freeze({ present: false, usable: false, scrollable: false, fullyReachable: false, clientHeight: 0, scrollHeight: 0, box: null });
  const style = getComputedStyle(element);
  const box = element.getBoundingClientRect();
  const overflows = element.scrollHeight > element.clientHeight;
  return Object.freeze({
    present: true,
    usable: box.width > 0 && element.clientHeight > 0 && style.display !== "none" && style.visibility !== "hidden",
    scrollable: overflows && ["auto", "scroll"].includes(style.overflowY),
    /** Every row is readable: either the region fits its content or it scrolls. */
    fullyReachable: !overflows || ["auto", "scroll"].includes(style.overflowY),
    clientHeight: element.clientHeight,
    scrollHeight: element.scrollHeight,
    box: roundedRect(box),
  });
}

function contrastRatio(foreground: string, background: string): number | null {
  const foregroundRgb = parseRgb(foreground);
  const backgroundRgb = parseRgb(background);
  if (foregroundRgb === null || backgroundRgb === null) return null;
  const linearChannel = (channel: number) => { const normalized = channel / 255; return normalized <= 0.04045 ? normalized / 12.92 : ((normalized + 0.055) / 1.055) ** 2.4; };
  const luminance = ([red, green, blue]: readonly [number, number, number]) => linearChannel(red) * 0.2126 + linearChannel(green) * 0.7152 + linearChannel(blue) * 0.0722;
  const lighter = Math.max(luminance(foregroundRgb), luminance(backgroundRgb));
  const darker = Math.min(luminance(foregroundRgb), luminance(backgroundRgb));
  return Math.round(((lighter + 0.05) / (darker + 0.05)) * 100) / 100;
}

function parseRgb(value: string): readonly [number, number, number] | null {
  const match = value.match(/^rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)/);
  return match === null ? null : Object.freeze([Number(match[1]), Number(match[2]), Number(match[3])]);
}
