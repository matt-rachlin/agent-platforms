import { useLayoutEffect, useMemo, useRef, useState, type ReactElement } from "react";
import {
  PROJECTION_KEYS,
  SHELL_COMMAND_IDS,
  type AgentSummary,
  type ProcessSummary,
  type TaskSummary,
  type TelemetryProjection,
} from "@punty/app-contracts";
import type { WidgetContext } from "@punty/widget-runtime";
import { Panel, ProjectionNotice, agentInitials, formatBytes, useProjection, useSelection } from "../common.tsx";
import { SELECTION_TERMINAL_FOCUS, SELECTION_TERMINAL_OPEN, nextSelectionToken } from "../terminal/selection.ts";

export function BrandWidget(): ReactElement {
  return (
    <header className="wb-brand" aria-label="Punty application">
      <div className="wb-brand-mark" aria-hidden="true">P</div>
      <div className="wb-brand-copy"><b>Punty</b><span>Extensible workspace operator</span></div>
      <button className="wb-icon-button" type="button" aria-label="Application menu">≡</button>
    </header>
  );
}

const TASK_CREATE_NOTE_ID = "wb-task-create-unavailable";
const TASK_CREATE_UNAVAILABLE = "the desktop TaskService exposes list, get and update only";
const TASK_CREATE_DETAIL = "Task creation has no capability in the shared desktop TaskService contract, and the host data-plane allowlist does not carry POST /api/v1/runs/{run_id}/tasks.";

export function TasksWidget({ context }: { readonly context: WidgetContext }): ReactElement {
  const record = useProjection<readonly TaskSummary[]>(context, PROJECTION_KEYS.tasks);
  return (
    /* Gated like Settings rather than shipped as a live-looking no-op: task
       creation has no capability in the shared desktop ServiceCatalog. */
    <Panel title="Tasks" accent="var(--punty-color-info)" className="wb-tasks" action={<button className="wb-mini-button" type="button" aria-describedby={TASK_CREATE_NOTE_ID} disabled title={TASK_CREATE_DETAIL}>New</button>}>
      <div className="wb-panel-inset">
        <p id={TASK_CREATE_NOTE_ID} className="wb-unavailable-inline" role="status" title={TASK_CREATE_DETAIL}>Task creation unavailable · {TASK_CREATE_UNAVAILABLE}</p>
        <ProjectionNotice record={record} label="Tasks" />
      </div>
      <div className="wb-scroll wb-task-list" data-qa-scroll="tasks">
        {(record?.data ?? []).map((task, index) => <TaskRow key={task.id} task={task} context={context} index={index} />)}
      </div>
    </Panel>
  );
}

export function CompactTasksWidget({ context }: { readonly context: WidgetContext }): ReactElement {
  const record = useProjection<readonly TaskSummary[]>(context, PROJECTION_KEYS.tasks);
  return (
    <Panel title="Task queue" accent="var(--punty-color-info)" className="wb-tasks wb-tasks-compact">
      <ProjectionNotice record={record} label="Tasks" />
      <ol className="wb-compact-list">{(record?.data ?? []).map((task) => <li key={task.id}>{task.title}<span>{task.state}</span></li>)}</ol>
    </Panel>
  );
}

function TaskRow({ task, context, index }: { readonly task: TaskSummary; readonly context: WidgetContext; readonly index: number }): ReactElement {
  const selected = useSelection(context).taskId === task.id;
  return (
    <button className={`wb-task-row wb-accent-${(index % 8) + 1} ${selected ? "is-selected" : ""}`} type="button" onClick={() => context.selection.select("taskId", task.id)} title={task.title}>
      <i className={`wb-task-check is-${task.state}`} aria-hidden="true">{task.state === "completed" ? "✓" : ""}</i>
      <span className="wb-row-copy"><b>{task.title}</b><span>{task.assigneeId ?? "Unassigned"} · revision {task.revision}</span></span>
      <small className={`wb-state is-${task.state}`}>{task.state}</small>
    </button>
  );
}

export function DelegatedAgentsWidget({ context }: { readonly context: WidgetContext }): ReactElement {
  const record = useProjection<readonly AgentSummary[]>(context, PROJECTION_KEYS.agents);
  const agents = record?.data ?? [];
  return (
    <Panel title="Delegated Agents" accent="var(--punty-color-planning)" detail={`${agents.length} delegated · ${agents.length > 8 ? "internal scroll" : "viewport scroll"}`} className="wb-agents">
      <ProjectionNotice record={record} label="Delegated Agents" />
      <div className="wb-scroll wb-agent-grid" data-qa-scroll="agents" data-agent-total={agents.length}>
        {agents.map((agent, index) => <AgentChip key={agent.id} agent={agent} context={context} index={index} />)}
      </div>
    </Panel>
  );
}

function AgentChip({ agent, context, index }: { readonly agent: AgentSummary; readonly context: WidgetContext; readonly index: number }): ReactElement {
  const selected = useSelection(context).agentId === agent.id;
  return (
    /* The role line spans the whole chip instead of sharing the name's column:
       beside the avatar it had ~105px and truncated "Root Archi…" even at 1920. */
    <button type="button" className={`wb-agent-chip wb-accent-${(index % 8) + 1} is-state-${agent.state} ${selected ? "is-selected" : ""}`} onClick={() => context.selection.select("agentId", selected ? undefined : agent.id)} title={`${agent.name} · ${agent.role} · ${agent.state}`}>
      <span className="wb-avatar">{agentInitials(agent.name)}</span>
      <b className="wb-agent-name">{agent.name}</b>
      {/* Canonical state verbatim; "Run"/"Wait" disagreed with the Agents page and the API. */}
      <span className="wb-agent-meta">{agent.state} · {agent.role}</span>
    </button>
  );
}

/**
 * Geometry constants in CSS pixels. The SVG viewBox is the measured pixel box,
 * so one user unit is one CSS pixel and label type never scales with the panel.
 */
const TOPOLOGY_PADDING = 5;
const TOPOLOGY_NODE_RADIUS = 6;
const TOPOLOGY_PRIMARY_RADIUS = 11;
const TOPOLOGY_LABEL_BAND = 12;
interface TopologySize { readonly width: number; readonly height: number }
/** Used before the first measurement and in non-DOM rendering. */
const TOPOLOGY_FALLBACK_SIZE: TopologySize = Object.freeze({ width: 270, height: 104 });

interface TopologyGeometry {
  readonly width: number;
  readonly height: number;
  readonly centerX: number;
  readonly centerY: number;
  readonly primaryLabelY: number;
  readonly nodes: readonly { readonly agent: AgentSummary; readonly index: number; readonly x: number; readonly y: number; readonly labelY: number }[];
}

/**
 * Delegated agents sit on a horizontal rail either side of the Primary Agent,
 * staggered by rank. The topology slot is a short, wide panel, so a ring packed
 * label boxes on top of each other once labels stopped shrinking with the panel.
 */
function topologyGeometry(agents: readonly AgentSummary[], width: number, height: number): TopologyGeometry {
  const centerX = width / 2;
  const usable = Math.max(height - TOPOLOGY_PADDING * 2 - TOPOLOGY_LABEL_BAND, TOPOLOGY_PRIMARY_RADIUS * 2);
  const centerY = TOPOLOGY_PADDING + usable / 2;
  const innerGap = TOPOLOGY_PRIMARY_RADIUS + 23;
  const outer = Math.max(innerGap + 10, centerX - TOPOLOGY_PADDING - 13);
  const perSide = Math.max(1, Math.ceil(agents.length / 2));
  const spacing = perSide === 1 ? 0 : (outer - innerGap) / (perSide - 1);
  const stagger = Math.min(9, Math.max(0, usable / 2 - TOPOLOGY_NODE_RADIUS));
  const clamp = (value: number): number => Math.min(Math.max(value, TOPOLOGY_PADDING + TOPOLOGY_LABEL_BAND), height - TOPOLOGY_PADDING);
  return Object.freeze({
    width,
    height,
    centerX,
    centerY,
    primaryLabelY: clamp(centerY + TOPOLOGY_PRIMARY_RADIUS + TOPOLOGY_LABEL_BAND - 2),
    nodes: Object.freeze(agents.map((agent, index) => {
      const rank = Math.floor(index / 2);
      const x = centerX + (index % 2 === 0 ? -1 : 1) * (innerGap + rank * spacing);
      const y = centerY + (rank % 2 === 0 ? -stagger : stagger);
      return Object.freeze({ agent, index, x, y, labelY: clamp(y + TOPOLOGY_NODE_RADIUS + TOPOLOGY_LABEL_BAND - 2) });
    })),
  });
}

/**
 * Measures the canvas so the drawing is authored in CSS pixels. The previous
 * fixed `viewBox="0 0 270 104"` was scaled uniformly by the panel, so the same
 * labels measured 18px at 1920x1200 and 5px in the default 1260x657 window.
 */
function useTopologySize(target: { current: HTMLDivElement | null }): TopologySize {
  const [size, setSize] = useState<TopologySize>(TOPOLOGY_FALLBACK_SIZE);
  useLayoutEffect(() => {
    const element = target.current;
    if (element === null || typeof ResizeObserver === "undefined") return;
    const apply = (): void => {
      const box = element.getBoundingClientRect();
      if (box.width < 1 || box.height < 1) return;
      const next = Object.freeze({ width: Math.round(box.width), height: Math.round(box.height) });
      setSize((previous) => previous.width === next.width && previous.height === next.height ? previous : next);
    };
    const observer = new ResizeObserver(apply);
    observer.observe(element);
    apply();
    return () => observer.disconnect();
  }, [target]);
  return size;
}

export function TopologyWidget({ context }: { readonly context: WidgetContext }): ReactElement {
  const record = useProjection<readonly AgentSummary[]>(context, PROJECTION_KEYS.agents);
  const agents = record?.data ?? [];
  const visible = agents.slice(0, 8);
  const canvas = useRef<HTMLDivElement>(null);
  const size = useTopologySize(canvas);
  const geometry = useMemo(() => topologyGeometry(visible, size.width, size.height), [visible, size]);
  return (
    <Panel title="Topology" accent="var(--punty-color-success)" detail={`Primary Agent + ${agents.length}`} className="wb-topology" action={<span className="wb-panel-buttons"><button type="button" aria-label="Fit topology">⌗</button><button type="button" aria-label="Zoom out">−</button><button type="button" aria-label="Zoom in">+</button></span>}>
      <div className="wb-topology-canvas" ref={canvas}>
        <svg role="img" aria-label={`Live topology with one Primary Agent and ${agents.length} Delegated Agents: ${visible.map((agent) => agent.name).join(", ") || "none"}`} viewBox={`0 0 ${geometry.width} ${geometry.height}`} preserveAspectRatio="xMidYMid meet">
          {geometry.nodes.map((node) => <line key={`line-${node.agent.id}`} x1={geometry.centerX} y1={geometry.centerY} x2={node.x} y2={node.y} className="wb-graph-line" />)}
          <circle cx={geometry.centerX} cy={geometry.centerY} r={TOPOLOGY_PRIMARY_RADIUS} className="wb-graph-ring" /><circle cx={geometry.centerX} cy={geometry.centerY} r={TOPOLOGY_PRIMARY_RADIUS - 4} className="wb-graph-primary" />
          <text x={geometry.centerX} y={geometry.primaryLabelY} className="wb-graph-label is-primary">PRIMARY</text>
          {/* `name.slice(0, 7)` labelled every delegated agent "LITERAL". */}
          {geometry.nodes.map((node) => <g key={node.agent.id} className={`wb-graph-agent wb-accent-${(node.index % 8) + 1}`}><title>{node.agent.name} · {node.agent.role}</title><circle cx={node.x} cy={node.y} r={TOPOLOGY_NODE_RADIUS} /><text x={node.x} y={node.labelY} className="wb-graph-label">{agentInitials(node.agent.name)}</text></g>)}
        </svg>
      </div>
    </Panel>
  );
}

const SHELL_KILL_DETAIL = "The interactive sandbox exposes one termination verb: DELETE .../pty/sessions/{id} stops the shell and removes its container. There is no separate kill authority to offer.";
const SHELL_ATTACH_UNAVAILABLE = "This host does not attach interactive sandbox sessions, so there is no terminal to open or focus.";

/**
 * The live inventory of interactive managed shells. Every control acts on the
 * authoritative session list: the filters narrow it, New and Focus drive the
 * terminal that owns the socket, Stop is the control plane's own close, and
 * Kill stays gated because the API has no second termination authority.
 */
export function RunningShellsWidget({ context, attachable = false }: { readonly context: WidgetContext; readonly attachable?: boolean }): ReactElement {
  const record = useProjection<readonly ProcessSummary[]>(context, PROJECTION_KEYS.processes);
  const agents = useProjection<readonly AgentSummary[]>(context, PROJECTION_KEYS.agents)?.data ?? [];
  const selection = useSelection(context);
  const [filter, setFilter] = useState("");
  const [state, setState] = useState("all");
  const [action, setAction] = useState("Select a managed shell to focus or stop it.");
  const all = record?.data ?? [];
  const processes = all.filter((shell) => (state === "all" || shell.state === state) && `${shell.id} ${shell.command ?? ""} ${shell.sandboxId ?? ""} ${shell.pid ?? ""} ${agents.find((agent) => agent.id === shell.agentId)?.name ?? ""}`.toLowerCase().includes(filter.toLowerCase()));
  const selected = all.find((shell) => shell.id === selection.processId);
  const stoppable = selected !== undefined && (selected.state === "running" || selected.state === "starting");
  const workspaceId = selection.workspaceId;
  return (
    <Panel
      title="Managed Running Shells"
      accent="var(--punty-color-warning)"
      detail={`${all.length} · ${all.filter((process) => process.state === "running").length} active`}
      className="wb-shells"
      action={<button className="wb-mini-button" type="button" disabled={!attachable} title={attachable ? "Open a new interactive sandbox shell in the terminal" : SHELL_ATTACH_UNAVAILABLE} onClick={() => { context.selection.select(SELECTION_TERMINAL_OPEN, nextSelectionToken("open")); setAction("Opening a new interactive sandbox shell…"); }}>New</button>}
    >
      <div className="wb-toolbar"><input aria-label="Filter managed shells" value={filter} onChange={(event) => setFilter(event.target.value)} placeholder="Filter agent, command, PID…" /><select aria-label="Filter shell state" value={state} onChange={(event) => setState(event.target.value)}><option value="all">All states</option><option value="running">Running</option><option value="starting">Starting</option><option value="failed">Failed</option><option value="exited">Exited</option></select></div>
      <ProjectionNotice record={record} label="Managed shells" />
      <div className="wb-scroll wb-shell-list" data-qa-scroll="shells">
        {processes.map((shell, index) => {
          const agent = agents.find((item) => item.id === shell.agentId);
          return <button key={shell.id} type="button" className={`wb-shell-row wb-accent-${(index % 8) + 1} ${selection.processId === shell.id ? "is-selected" : ""}`} title={shell.reason === undefined ? undefined : `Ended · ${shell.reason}`} onClick={() => context.selection.select("processId", shell.id)}><i aria-hidden="true" /><span className="wb-row-copy"><b>{agent?.name ?? "Platform"} · {shell.id}</b><span>{shell.command ?? "Managed execution"} · {shell.pid === undefined ? shell.sandboxId ?? "no container" : `pid ${shell.pid}`}</span></span><span className="wb-shell-metrics"><strong>{shell.state}</strong><small>{shell.reason ?? (shell.cpuPercent === undefined && shell.memoryBytes === undefined ? "live" : `${shell.cpuPercent ?? "—"}% · ${formatBytes(shell.memoryBytes)}`)}</small></span></button>;
        })}
        {processes.length === 0 && record?.health === "ready" ? <div className="wb-empty-state is-compact"><b>No managed shell matches</b><span>{all.length === 0 ? "Open one with New to attach an interactive sandbox shell." : "Clear the filter or choose another state."}</span></div> : null}
      </div>
      <footer className="wb-shell-footer">
        <span>{action}</span>
        <button type="button" disabled={!attachable || selection.processId === undefined} title={!attachable ? SHELL_ATTACH_UNAVAILABLE : selection.processId === undefined ? "Select a managed shell" : "Move keyboard focus into the terminal"} onClick={() => { context.selection.select(SELECTION_TERMINAL_FOCUS, nextSelectionToken("focus")); setAction(`Focused the terminal on ${selection.processId ?? ""}`); }}>Focus</button>
        <button type="button" disabled={!stoppable || workspaceId === undefined} title={workspaceId === undefined ? "Select an authoritative workspace" : selected === undefined ? "Select a managed shell" : stoppable ? "End this session and remove its container" : `${selected.id} is already ${selected.state}`} onClick={() => { if (selected === undefined || workspaceId === undefined) return; const processId = selected.id; setAction(`Stopping ${processId}…`); void context.dispatch({ type: SHELL_COMMAND_IDS.close, payload: { processId, workspaceId } }).then((outcome) => setAction("message" in outcome ? `Stop unavailable · ${outcome.message}` : `Stopped ${processId}`)); }}>Stop</button>
        <button className="is-danger" type="button" disabled title={SHELL_KILL_DETAIL}>Kill</button>
      </footer>
    </Panel>
  );
}

export function TelemetryWidget({ context }: { readonly context: WidgetContext }): ReactElement {
  const record = useProjection<TelemetryProjection>(context, PROJECTION_KEYS.telemetry);
  const value = record?.data;
  return (
    <Panel title="Telemetry" accent="var(--punty-color-success)" className="wb-telemetry">
      <ProjectionNotice record={record} label="Telemetry" />
      <div className="wb-meter-list">{value === undefined ? null : <><Meter label="5-hour window" value={value.fiveHourPercent} text={`${value.fiveHourPercent}%`} /><Meter label="Weekly window" value={value.weeklyPercent} text={`${value.weeklyPercent}%`} warning /><Meter label="Context" value={Math.min(100, value.contextTokens / 1000)} text={`${Math.round(value.contextTokens / 1000)}k`} /></>}</div>
      <footer className="wb-activity"><span>{value?.activity ?? "Telemetry unavailable"}</span><i aria-hidden="true" /></footer>
    </Panel>
  );
}

function Meter({ label, value, text, warning = false }: { readonly label: string; readonly value: number; readonly text: string; readonly warning?: boolean }): ReactElement {
  return <div className="wb-meter"><b>{label}</b><progress className={warning ? "is-warning" : ""} max="100" value={Math.max(0, Math.min(100, value))} aria-label={label} /><small>{text}</small></div>;
}
