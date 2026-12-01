import { useMemo, useState, type CSSProperties, type ReactElement, type ReactNode } from "react";
import {
  HOOK_LIFECYCLE_COMMAND_IDS,
  PROJECTION_KEYS,
  SKILL_LIFECYCLE_COMMAND_IDS,
  WORKSPACE_COMMAND_IDS,
  type AgentSummary,
  type ConversationSummary,
  type GitWorkspacesProjection,
  type HookInvocationSummary,
  type HookSummary,
  type HooksProjection,
  type JsonValue,
  type ModelSummary,
  type SkillDefinitionDetail,
  type SkillSummary,
  type SkillsProjection,
  type ToolSummary,
  type WorkspaceSummary,
  type WorkspaceTreeProjection,
} from "@punty/app-contracts";
import type { WidgetContext } from "@punty/widget-runtime";
import { Panel, ProjectionNotice, shortId, titleCase, useProjection, useSelection } from "../common.tsx";
import { HOOK_SYSTEM_AUTHORITY_UNAVAILABLE, openHookEditor, openSkillEditor } from "./lifecycle-editors.tsx";

const WORKSPACE_MUTATION_NOTE_ID = "wb-workspace-mutation-unavailable";
const WORKSPACE_MUTATION_UNAVAILABLE = "the desktop ServiceCatalog exposes no workspace create or file write capability";
const WORKSPACE_MUTATION_DETAIL = "Workspace create and file create have no capability in the shared desktop ServiceCatalog, and the host data-plane allowlist does not carry POST /api/v1/workspaces or PUT /api/v1/workspaces/{workspace_id}/file.";

/**
 * The exact precondition the agent factory enforces
 * (`src/punty/agents/factory.py`): a workspace with no repository and
 * no durable Git-activation confirmation cannot instantiate an agent, so every
 * execute turn in it dies with a raw ValueError after the message was accepted.
 */
export function gitActivationBlocked(workspace: WorkspaceSummary | undefined, git: { readonly health?: string; readonly data?: GitWorkspacesProjection } | undefined): boolean {
  if (workspace === undefined) return false;
  // Trust is refused outright: content, Git state and every turn are rejected.
  if (workspace.trust !== "trusted") return true;
  if (workspace.gitActivationConfirmed) return false;
  // An existing repository satisfies the factory without the confirmation. Any
  // other Git projection state leaves the precondition unmet.
  const repositories = git?.health === "ready" ? git.data?.repositories.length ?? 0 : 0;
  return repositories === 0;
}

export const GIT_ACTIVATION_BLOCKED_REASON = "This workspace has no Git repository and no durable Git-activation confirmation, so the runtime cannot create an agent for a turn here.";
const WORKSPACE_UNTRUSTED_REASON = "The control plane has no operator trust decision for this workspace, so it refuses its content, its Git state and every turn in it.";

export function WorkspaceWidget({ context }: { readonly context: WidgetContext }): ReactElement {
  const workspaces = useProjection<readonly WorkspaceSummary[]>(context, PROJECTION_KEYS.workspaces);
  const tree = useProjection<WorkspaceTreeProjection>(context, PROJECTION_KEYS.workspaceTree);
  const git = useProjection<GitWorkspacesProjection>(context, PROJECTION_KEYS.gitWorkspaces);
  const selection = useSelection(context);
  const [filter, setFilter] = useState("");
  const [collapsed, setCollapsed] = useState(false);
  const [action, setAction] = useState<{ readonly message: string; readonly failed: boolean }>({ message: "", failed: false });
  const entries = (tree?.data?.entries ?? []).filter((entry) => entry.name.toLowerCase().includes(filter.toLowerCase()));
  const repository = git?.data?.repositories[0];
  /** `ready` with no repository is an authoritative answer, not a failure. */
  const gitAuthoritative = git?.health === "ready";
  const fixtureMainWorktree = repository?.worktrees.find((worktree) => worktree.purpose === "main");
  const linkedWorktrees = repository?.worktrees.filter((worktree) => worktree.purpose !== "main") ?? [];
  const operatorBranch = repository?.operatorWorktree?.branch ?? fixtureMainWorktree?.branch;
  const operatorWorkingTree = repository?.operatorWorktree?.workingTree ?? fixtureMainWorktree?.workingTree ?? "unknown";
  const available = workspaces?.data ?? [];
  /**
   * Strictly the selected workspace. Falling back to `available[0]` when the
   * projection has not caught up with the selection would point the panel — and
   * the trust decision behind its activation button — at a different workspace
   * than the breadcrumb names.
   */
  const workspace = selection.workspaceId === undefined ? available[0] : available.find((candidate) => candidate.id === selection.workspaceId);
  const conflict = repository?.state === "conflicted" || operatorWorkingTree === "conflicted" || linkedWorktrees.some((worktree) => worktree.workingTree === "conflicted");
  const blocked = gitActivationBlocked(workspace, git);
  async function run(type: string, payload: Readonly<Record<string, JsonValue>>, pending: string, done: (value: unknown) => string): Promise<void> {
    setAction({ message: pending, failed: false });
    try {
      const value = await dispatchValue<unknown>(context, type, payload);
      const message = done(value);
      setAction({ message, failed: false });
      context.accessibility.announce(message);
    } catch (error) {
      setAction({ message: `${error instanceof Error ? error.message : "Action failed"}`, failed: true });
    }
  }
  function switchWorkspace(nextId: string): void {
    if (nextId === workspace?.id) return;
    const next = available.find((candidate) => candidate.id === nextId);
    // Selection first so every workspace-scoped widget follows immediately; the
    // command rebinds the authoritative projections behind it and answers with
    // the run the new workspace resolved to.
    context.selection.select("workspaceId", nextId);
    void run(WORKSPACE_COMMAND_IDS.select, { workspaceId: nextId }, `Loading ${next?.name ?? nextId}…`, (value) => {
      const runId = isRecord(value) && typeof value.runId === "string" ? value.runId : undefined;
      context.selection.select("runId", runId);
      context.selection.select("agentId", undefined);
      return `Active workspace is ${next?.name ?? nextId}${runId === undefined ? " · no run yet" : ""}`;
    });
  }
  return (
    <Panel title="Workspace" accent="var(--punty-color-info)" className={`wb-workspace ${collapsed ? "is-collapsed" : ""}`} action={<span className="wb-workspace-actions"><select aria-label="Active workspace" value={workspace?.id ?? ""} disabled={available.length < 2} title={available.length < 2 ? "The control plane reports a single workspace" : "Switch every workspace-scoped view to another authoritative workspace"} onChange={(event) => switchWorkspace(event.target.value)}>{available.length === 0 ? <option value="">Unavailable</option> : available.map((candidate) => <option key={candidate.id} value={candidate.id}>{candidate.name}</option>)}</select><button type="button" aria-label="Add workspace" aria-describedby={WORKSPACE_MUTATION_NOTE_ID} disabled title={WORKSPACE_MUTATION_DETAIL}>+</button><button type="button" aria-label="Load workspace" aria-describedby={WORKSPACE_MUTATION_NOTE_ID} disabled title={WORKSPACE_MUTATION_DETAIL}>Load</button></span>}>
      <div className="wb-toolbar"><input aria-label="Filter workspace files" value={filter} onChange={(event) => setFilter(event.target.value)} placeholder="Filter workspace files…" /><button type="button" aria-label="New file" aria-describedby={WORKSPACE_MUTATION_NOTE_ID} disabled title={WORKSPACE_MUTATION_DETAIL}>+</button><button type="button" aria-label="Refresh workspace" title="Re-read the workspace-scoped projections from the control plane" onClick={() => void run(WORKSPACE_COMMAND_IDS.reload, {}, "Reloading…", () => "Workspace projections reloaded")}>↻</button><button type="button" aria-label={collapsed ? "Expand workspace" : "Collapse workspace"} aria-expanded={!collapsed} aria-controls="wb-workspace-tree" title={collapsed ? "Show the workspace file tree" : "Hide the workspace file tree"} onClick={() => setCollapsed(!collapsed)}>{collapsed ? "⌄" : "⌃"}</button></div>
      {/* Gated exactly like Settings: the shared desktop ServiceCatalog has no
          workspace-create or file-write capability, so those two controls are
          disabled and say so instead of looking live and doing nothing. */}
      <div className="wb-panel-inset">
        <p id={WORKSPACE_MUTATION_NOTE_ID} className="wb-unavailable-inline" role="status" title={WORKSPACE_MUTATION_DETAIL}>Workspace and file creation unavailable · {WORKSPACE_MUTATION_UNAVAILABLE}</p>
        {action.message === "" ? null : <p className={`wb-inline-action ${action.failed ? "is-failed" : ""}`} role={action.failed ? "alert" : "status"}>{action.message}</p>}
        {blocked && workspace !== undefined ? <GitActivationNotice workspace={workspace} context={context} /> : null}
        <ProjectionNotice record={tree} label="Workspace tree" />
      </div>
      <div id="wb-workspace-tree" className={`wb-scroll wb-file-tree ${collapsed ? "is-collapsed" : ""}`} data-qa-scroll="workspace-tree" hidden={collapsed}>
        {entries.length === 0
          ? <WorkspaceTreeEmptyState health={tree?.health} filtered={filter.trim().length > 0} total={tree?.data?.entries.length ?? 0} />
          : entries.map((entry) => <button key={entry.path} type="button" className={`wb-tree-row is-${entry.kind} is-depth-${Math.min(4, entry.depth)}`} title={entry.path}><span aria-hidden="true">{entry.kind === "directory" ? "⌄ ▱" : "▧"}</span><b>{entry.name}</b>{entry.gitState === undefined ? null : <small className={`is-${entry.gitState}`}>{entry.gitState[0]!.toUpperCase()}</small>}</button>)}
      </div>
      <div className={`wb-git-summary ${conflict ? "is-conflicted" : ""}`}>
        <div><b>{repository === undefined ? (gitAuthoritative ? "No Git repository for this workspace" : "Repository metadata unavailable") : repository.integrationBranch ?? "Integration branch unavailable"}</b><span>{repository === undefined ? (gitAuthoritative ? "The control plane reports no repository here. Branch, worktree and remote posture appear once one exists." : "Rich repository discovery is not exposed by v1.") : `main · operator · ${repository.operatorWorktree?.protection ?? (repository.mainWorktreeProtected ? "protected" : "unknown protection")} · ${operatorBranch ?? "branch unknown"} · ${operatorWorkingTree} · remote ${repository.remoteVisibility}`}</span></div><span>{conflict ? "conflict" : `${linkedWorktrees.filter((worktree) => worktree.workingTree === "dirty").length + (operatorWorkingTree === "dirty" ? 1 : 0)} dirty`}</span>
      </div>
      <ProjectionNotice record={git} label="Git workspace" />
      {repository === undefined ? <div className="wb-unavailable-inline">{gitAuthoritative ? "No linked agent worktrees: this workspace has no Git repository." : "Worktree posture unavailable until the backend supplies a repository identifier."}</div> : <div className="wb-worktree-strip"><header><b>Linked Agent Worktrees</b><span className={`is-${repository.remoteVisibility}`}>● {repository.remoteVisibility === "absent" ? "remote absent · local only" : `${repository.remoteVisibility} remote · ${repository.remoteName ?? "unnamed"}`}</span></header><div className="wb-scroll wb-worktree-chips">{linkedWorktrees.length === 0 ? <span className="wb-unavailable-inline">No linked worktrees reported.</span> : linkedWorktrees.map((worktree) => <span key={worktree.id} className={`wb-worktree-chip is-${worktree.workingTree}`} title={`${worktree.branch} · ${worktree.state} · ${worktree.writable ? "writable" : "read-only"}`}><strong>{worktree.purpose}</strong> {worktree.branch} · {worktree.workingTree}</span>)}</div></div>}
    </Panel>
  );
}

/**
 * The turn-blocking precondition, stated where the operator can act on it. The
 * decision is a real control-plane trust decision (POST
 * /api/v1/workspaces/{id}/trust), which is what records
 * `trust_evidence.git_activation_confirmed`.
 */
export function GitActivationNotice({ workspace, context, compact = false }: { readonly workspace: WorkspaceSummary; readonly context: WidgetContext; readonly compact?: boolean }): ReactElement {
  const [state, setState] = useState<{ readonly message: string; readonly failed: boolean; readonly pending: boolean }>({ message: "", failed: false, pending: false });
  async function confirm(): Promise<void> {
    setState({ message: "Recording the Git activation decision…", failed: false, pending: true });
    try {
      await dispatchValue<unknown>(context, WORKSPACE_COMMAND_IDS.confirmGitActivation, { workspaceId: workspace.id });
      setState({ message: `Git activation confirmed for ${workspace.name}. Runs in this workspace can now create agents.`, failed: false, pending: false });
      context.accessibility.announce(`Git activation confirmed for ${workspace.name}`);
      await dispatchValue<unknown>(context, WORKSPACE_COMMAND_IDS.reload, {}).catch(() => undefined);
    } catch (error) {
      setState({ message: `Git activation was not recorded · ${error instanceof Error ? error.message : "unknown error"}`, failed: true, pending: false });
    }
  }
  return (
    <div className={`wb-activation-notice ${compact ? "is-compact" : ""}`} role="alert">
      {/* The decision is authoritative, so the control names the exact
          workspace it will be recorded against. */}
      <b>Turns will fail in {workspace.name}</b>
      <span>{workspace.trust === "trusted" ? GIT_ACTIVATION_BLOCKED_REASON : WORKSPACE_UNTRUSTED_REASON} One operator trust decision records both the trust and the durable Git-activation confirmation the control plane requires.</span>
      <button type="button" disabled={state.pending} onClick={() => void confirm()}>{state.pending ? "Confirming…" : `${workspace.trust === "trusted" ? "Activate Git for" : "Trust and activate Git for"} ${workspace.name}`}</button>
      {state.message === "" ? null : <small className={state.failed ? "is-failed" : ""} role="status">{state.message}</small>}
    </div>
  );
}

/** A blank pane reads as breakage; say which of the three empty cases this is. */
function WorkspaceTreeEmptyState({ health, filtered, total }: { readonly health: string | undefined; readonly filtered: boolean; readonly total: number }): ReactElement {
  if (health !== undefined && health !== "ready") {
    return <div className="wb-empty-state is-compact" role="status"><b>Workspace files unavailable</b><span>The authoritative file projection is {health}. The notice above carries the reason.</span></div>;
  }
  if (filtered && total > 0) {
    return <div className="wb-empty-state is-compact" role="status"><b>No files match this filter</b><span>Clear the filter to see all {total} tracked entries.</span></div>;
  }
  return <div className="wb-empty-state is-compact" role="status"><b>No files in this workspace</b><span>The control plane reports an empty workspace tree. Files appear as agents create them.</span></div>;
}

/**
 * `New` starts a real run through `RunService.start` (POST
 * /api/v1/workspaces/{id}/runs). The title is collected inline because the
 * control plane requires one; the previous button dispatched nothing at all.
 */
export function ConversationsWidget({ context }: { readonly context: WidgetContext }): ReactElement {
  const record = useProjection<readonly ConversationSummary[]>(context, PROJECTION_KEYS.conversations);
  const selection = useSelection(context);
  const workspaceId = selection.workspaceId;
  const [composing, setComposing] = useState(false);
  const [title, setTitle] = useState("");
  const [pending, setPending] = useState(false);
  const [notice, setNotice] = useState<{ readonly message: string; readonly failed: boolean }>({ message: "", failed: false });
  const trimmed = title.trim();
  async function start(): Promise<void> {
    if (workspaceId === undefined || trimmed.length === 0 || pending) return;
    setPending(true);
    setNotice({ message: `Starting “${trimmed}”…`, failed: false });
    try {
      const run = await dispatchValue<{ readonly id: string }>(context, "run.start", { workspaceId, title: trimmed });
      setPending(false);
      setComposing(false);
      setTitle("");
      setNotice({ message: `Started ${run.id}`, failed: false });
      context.selection.select("runId", run.id);
      context.accessibility.announce(`Conversation ${run.id} started`);
    } catch (error) {
      setPending(false);
      setNotice({ message: `Run not started · ${error instanceof Error ? error.message : "unknown error"}`, failed: true });
    }
  }
  return (
    <Panel title="Conversations" accent="var(--punty-worker-8)" className="wb-conversations" action={<button className="wb-mini-button" type="button" aria-expanded={composing} disabled={workspaceId === undefined} title={workspaceId === undefined ? "Select an authoritative workspace before starting a run" : "Start a new authoritative run"} onClick={() => { setComposing(!composing); setNotice({ message: "", failed: false }); }}>New</button>}>
      <div className="wb-panel-inset">
        {composing ? (
          <form className="wb-inline-form" onSubmit={(event) => { event.preventDefault(); void start(); }}>
            <input aria-label="New conversation title" placeholder="Run title…" maxLength={200} autoFocus value={title} onChange={(event) => setTitle(event.target.value)} onKeyDown={(event) => { if (event.key === "Escape") { setComposing(false); setTitle(""); } }} />
            <button type="submit" className="wb-mini-button" disabled={trimmed.length === 0 || pending} title={trimmed.length === 0 ? "A run title is required by the control plane" : "Create the run"}>{pending ? "Starting…" : "Start"}</button>
            <button type="button" className="wb-mini-button" onClick={() => { setComposing(false); setTitle(""); }}>Cancel</button>
          </form>
        ) : null}
        {notice.message === "" ? null : <p className={`wb-inline-action ${notice.failed ? "is-failed" : ""}`} role={notice.failed ? "alert" : "status"}>{notice.message}</p>}
        <ProjectionNotice record={record} label="Conversations" />
      </div>
      <div className="wb-scroll wb-conversation-list" data-qa-scroll="conversations">
        {(record?.data ?? []).map((conversation, index) => <button type="button" key={conversation.id} className={`wb-accent-${(index % 8) + 1} ${selection.runId === conversation.id ? "is-selected" : ""}`} aria-pressed={selection.runId === conversation.id} onClick={() => context.selection.select("runId", conversation.id)}><span><b>{conversation.title}</b><time>{conversation.updatedAt}</time></span><p>{conversation.description}</p><footer><small>{conversation.id}</small><small>{conversation.agentCount} agents</small><small>{conversation.state}</small></footer></button>)}
      </div>
    </Panel>
  );
}

export function ToolsPage({ context }: { readonly context: WidgetContext }): ReactElement {
  const tools = useProjection<readonly ToolSummary[]>(context, PROJECTION_KEYS.tools);
  const models = useProjection<readonly ModelSummary[]>(context, PROJECTION_KEYS.models);
  const [query, setQuery] = useState("");
  const matches = (value: string): boolean => value.toLowerCase().includes(query.trim().toLowerCase());
  const visibleTools = (tools?.data ?? []).filter((tool) => matches(`${tool.displayName} ${tool.id} ${tool.requiredCapabilities.join(" ")}`));
  const visibleModels = (models?.data ?? []).filter((model) => matches(`${model.displayName} ${model.provider}`));
  return <ConfigPage title="Workspace Tools" queryLabel="Search tools" query={query} onQuery={setQuery}><ProjectionNotice record={tools} label="Tools" />{visibleTools.map((tool, index) => <ConfigItem key={tool.id} title={tool.displayName} description={`${tool.requiredCapabilities.join(", ") || "No additional capabilities"} · backend authoritative`} accent={`var(--punty-worker-${(index % 8) + 1})`} enabled={tool.enabled} />)}{tools?.data !== undefined && visibleTools.length === 0 ? <div className="wb-empty-state is-compact"><b>No matching tools</b><span>Change the search term.</span></div> : null}<h3>MCP Servers</h3>{models?.data === undefined ? <div className="wb-unavailable-inline">Provider and connection health is unavailable.</div> : visibleModels.map((model) => <ConfigItem key={model.id} title={model.displayName} description={`${model.provider} · ${model.enabled ? "available" : "disabled"}`} accent="var(--punty-color-planning)" enabled={model.enabled} />)}</ConfigPage>;
}

export function KnowledgePage(): ReactElement {
  return <ConfigPage title="Knowledge Bases" queryLabel="Search knowledge"><div className="wb-config-callout"><b>Backend projection unavailable</b><span>The core exposes knowledge-base records, but the shared desktop ServiceCatalog does not yet claim that capability. No mock result is shown as live.</span></div><ConfigItem title="Workspace memory" description="Candidate writes · retrieval limit 20 · authority unavailable" accent="var(--punty-color-planning)" enabled={false} /></ConfigPage>;
}

export function SkillsPage({ context }: { readonly context: WidgetContext }): ReactElement {
  const record = useProjection<SkillsProjection>(context, PROJECTION_KEYS.skills);
  const workspaceId = useSelection(context).workspaceId;
  const [query, setQuery] = useState("");
  const [scope, setScope] = useState("all");
  const skills = useMemo(() => (record?.data?.skills ?? []).filter((skill) => (scope === "all" || skill.scope === scope) && `${skill.command} ${skill.title} ${skill.description} ${JSON.stringify(skill.provenance)}`.toLowerCase().includes(query.toLowerCase())), [record?.data, query, scope]);
  return (
    <ConfigPage title="Skill Registry" queryLabel="Search Skills" query={query} onQuery={setQuery} extra={<span className="wb-config-actions"><select aria-label="Filter Skill scope" value={scope} onChange={(event) => setScope(event.target.value)}><option value="all">All scopes</option><option>system</option><option>user</option><option>workspace</option><option>run</option></select><button type="button" onClick={() => openSkillEditor(context)}>New / import</button></span>}>
      <div className="wb-config-callout is-skill"><code>/ Skill</code><span>Type <kbd>/</kbd> anywhere or use the composer button. Preview uses <b>/api/v1/skills/resolve</b>; invoke dispatches an exact Skill ID.</span></div>
      {workspaceId === undefined ? <div className="wb-unavailable-inline" role="status">Select an authoritative workspace before changing Skill lifecycle status.</div> : null}
      <ProjectionNotice record={record} label="Skills" />
      <div className="wb-skill-list">{skills.map((skill) => <SkillCard key={skill.id} skill={skill} context={context} workspaceId={workspaceId} />)}</div>
      {skills.length === 0 && record?.data !== undefined ? <div className="wb-empty-state"><b>No matching Skills</b><span>Change the search or scope filter.</span></div> : null}
    </ConfigPage>
  );
}

function SkillCard({ skill, context, workspaceId }: { readonly skill: SkillSummary; readonly context: WidgetContext; readonly workspaceId: string | undefined }): ReactElement {
  const provenance = Object.entries(skill.provenance).map(([key, value]) => `${key}:${String(value)}`).join(" · ");
  const exactCommand = skill.collision ? `/skill:${skill.scope}/${skill.command.slice(1)}` : skill.command;
  const [action, setAction] = useState<{ readonly message: string; readonly retry?: () => void }>({ message: "" });
  const toggle = (key = `desktop-skill-${skill.enabled ? "disable" : "enable"}-${crypto.randomUUID()}`): void => {
    if (workspaceId === undefined) { setAction({ message: "Select a workspace before changing Skill status." }); return; }
    const retry = () => toggle(key);
    setAction({ message: `${skill.enabled ? "Disabling" : "Enabling"}…` });
    void dispatchValue<SkillDefinitionDetail>(context, SKILL_LIFECYCLE_COMMAND_IDS.setStatus, { skillId: skill.id, status: skill.enabled ? "disabled" : "enabled", input: { workspaceId, expectedRevision: skill.revision }, idempotencyKey: key }).then((updated) => { const message = `${updated.title} is ${updated.status}`; setAction({ message }); context.accessibility.announce(message); }).catch((error) => setAction({ message: `Action failed · ${error instanceof Error ? error.message : "unknown error"}`, retry }));
  };
  return <article className={`wb-skill-card ${skill.eligible ? "" : "is-unavailable"}`}><code title={exactCommand}><span>{skill.command}</span></code><div><header><b>{skill.title}</b><span className={`wb-status-pill is-${skill.status}`}>{skill.status}</span></header><p>{skill.description}</p><div className="wb-meta"><span>{skill.scope}</span><span>v{skill.version}</span><span>{skill.executionMode}</span><span title={provenance}>{provenance || "provenance unavailable"}</span>{skill.collision ? <span className="is-warning">collision</span> : null}</div><footer><button type="button" onClick={() => openSkillEditor(context, skill.id)}>Details / edit</button><button type="button" onClick={() => { context.selection.select("composerDraft", `${exactCommand} `); context.palette.close(); }}>Insert exact</button><button type="button" onClick={() => context.palette.open(skill.command.slice(1))}>Preview</button>{action.retry === undefined ? null : <button type="button" onClick={action.retry}>Retry</button>}</footer>{action.message ? <small className="wb-inline-action" role={action.retry === undefined ? "status" : "alert"}>{action.message}</small> : null}</div><button className={`wb-toggle ${skill.enabled ? "is-on" : ""}`} type="button" role="switch" aria-checked={skill.enabled} aria-label={`${skill.enabled ? "Disable" : "Enable"} ${skill.title}`} disabled={workspaceId === undefined} onClick={() => toggle()} title={workspaceId === undefined ? "Select an authoritative workspace" : skill.unavailableReason ?? `${skill.enabled ? "Disable" : "Enable"} through a scoped lifecycle command`}><i /></button></article>;
}

export function AgentsPage({ context }: { readonly context: WidgetContext }): ReactElement {
  const record = useProjection<readonly AgentSummary[]>(context, PROJECTION_KEYS.agents);
  const [query, setQuery] = useState("");
  const agents = (record?.data ?? []).filter((agent) => `${agent.name} ${agent.role} ${agent.state}`.toLowerCase().includes(query.trim().toLowerCase()));
  return <ConfigPage title="Agent Definitions" queryLabel="Search agents" query={query} onQuery={setQuery}><ProjectionNotice record={record} label="Agents" />{agents.slice(0, 8).map((agent, index) => <ConfigItem key={agent.id} title={agent.name} description={`${agent.role} · ${agent.state} · ${agent.parentAgentId === undefined ? "Primary" : "Delegated"}`} accent={agent.workerColor ?? `var(--punty-worker-${(index % 8) + 1})`} enabled={agent.state === "active"} />)}{record?.data !== undefined && agents.length === 0 ? <div className="wb-empty-state is-compact"><b>No matching agents</b><span>Change the search term.</span></div> : null}</ConfigPage>;
}

export function HooksPage({ context }: { readonly context: WidgetContext }): ReactElement {
  const record = useProjection<HooksProjection>(context, PROJECTION_KEYS.hooks);
  const [query, setQuery] = useState("");
  const [message, setMessage] = useState("Ordering is deterministic and compiler-owned.");
  const [retry, setRetry] = useState<(() => void) | undefined>();
  const hooks = (record?.data?.hooks ?? []).filter((hook) => `${hook.title} ${hook.lifecyclePoint} ${hook.kind} ${hook.trust}`.toLowerCase().includes(query.toLowerCase()));
  const invocations = record?.data?.recentInvocations ?? [];
  async function toggle(hook: HookSummary, commandKey = `desktop-hook-${hook.enabled ? "disable" : "enable"}-${crypto.randomUUID()}`): Promise<void> {
    setRetry(undefined);
    if (hook.scope !== "workspace") { setMessage(`Action unavailable · ${HOOK_SYSTEM_AUTHORITY_UNAVAILABLE}`); return; }
    try { await dispatchValue<HookSummary>(context, HOOK_LIFECYCLE_COMMAND_IDS.setEnabled, { hookId: hook.id, enabled: !hook.enabled, expectedRevision: hook.revision, idempotencyKey: commandKey }); context.accessibility.announce(`${hook.title} ${hook.enabled ? "disabled" : "enabled"}`); }
    catch (error) { setMessage(`Action unavailable · ${error instanceof Error ? error.message : "unknown error"}`); setRetry(() => () => void toggle(hook, commandKey)); }
  }
  return <ConfigPage title="Harness Hooks" queryLabel="Search Hooks" query={query} onQuery={setQuery} extra={<span className="wb-config-actions"><button type="button" onClick={() => openHookEditor(context)}>New</button><button type="button" onClick={() => openHookEditor(context, undefined, true)}>Simulate</button></span>}><div className="wb-config-callout is-hook"><code>lifecycle</code><span>{message}</span>{retry === undefined ? null : <button type="button" onClick={retry}>Retry same action</button>}</div><div className="wb-unavailable-inline" role="status">Non-workspace Hook create, version, and status actions are read-only: {HOOK_SYSTEM_AUTHORITY_UNAVAILABLE}. Test and simulation require a user-provided context workspace.</div><ProjectionNotice record={record} label="Hooks" /><div className="wb-hook-list">{hooks.map((hook) => { const mutationUnavailable = hook.scope === "workspace" ? undefined : HOOK_SYSTEM_AUTHORITY_UNAVAILABLE; return <article className="wb-hook-row" key={hook.id}><i aria-hidden="true" /><div><header><b>{hook.title}</b><span>{hook.executionMode}</span></header><p>{hook.lifecyclePoint} · {hook.kind} · {hook.scope}</p><div className="wb-meta"><span>{hook.trust}</span><span>{hook.orderingClass}:{hook.order}</span><span>{hook.timeoutMs}ms</span><span>{hook.failurePolicy}</span><span>v{hook.version} · r{hook.revision}</span></div><footer><button type="button" onClick={() => openHookEditor(context, hook.id)}>Edit / test with context</button><button type="button" onClick={() => void toggle(hook)} disabled={mutationUnavailable !== undefined} title={mutationUnavailable}>{hook.enabled ? "Disable" : "Enable"}</button></footer></div><span className={`wb-status-pill is-${hook.status}`}>{hook.status}</span></article>; })}</div><h3>Recent invocations</h3>{invocations.length === 0 ? <div className="wb-unavailable-inline">No authoritative Hook invocation history was returned.</div> : <div className="wb-hook-invocations">{invocations.map((invocation) => <HookInvocationRow invocation={invocation} hook={record?.data?.hooks.find((hook) => hook.id === invocation.hookId)} key={invocation.id} />)}</div>}</ConfigPage>;
}

function HookInvocationRow({ invocation, hook }: { readonly invocation: HookInvocationSummary; readonly hook: HookSummary | undefined }): ReactElement {
  return <article className="wb-hook-invocation"><header><b>{hook?.title ?? invocation.hookId}</b><span className={`wb-state is-${invocation.status}`}>{invocation.status}</span></header><p>{invocation.lifecyclePoint || "lifecycle unavailable"} · {invocation.hookVersionId || "version unavailable"}</p><small>{invocation.decision ?? invocation.error ?? `correlation ${shortId(invocation.correlationId)}`}</small></article>;
}

export function CronPage(): ReactElement {
  return <ConfigPage title="Schedules" queryLabel="Search schedules"><div className="wb-config-callout"><b>Schedule projection unavailable</b><span>Schedule routes are not yet represented by the shared desktop ServiceCatalog. No fixture schedule is shown as authoritative.</span></div><div className="wb-empty-state"><b>No authoritative schedules loaded</b><span>Add a typed schedule service before enabling desktop schedule actions.</span></div></ConfigPage>;
}

/**
 * Every control here is gated off. There is no settings service in the shared
 * ServiceCatalog and no persistence seam, so live-looking selects would be a
 * mock presented as authoritative. The shape stays visible (and disabled) so the
 * intended surface is legible, and the callout names what is missing.
 */
export function SettingsPage(): ReactElement {
  return (
    <ConfigPage title="Settings" queryLabel="Search settings">
      <div className="wb-config-callout"><b>Settings service unavailable</b><span>No authoritative settings capability is exposed by the desktop ServiceCatalog, so none of these preferences can be read or written. The controls below are disabled rather than shown as live.</span></div>
      <h3>Application</h3>
      <div className="wb-form-grid" aria-describedby="wb-settings-unavailable">
        <SettingsField label="Theme" value="Lumen Slate" />
        <SettingsField label="Density" value="Comfortable" />
        <SettingsField label="UI scale" value="110%" />
        <SettingsField label="Autosave" value="On" />
      </div>
      <h3>Runtime defaults</h3>
      <div className="wb-form-grid">
        <SettingsField label="Provider" value="Ollama Cloud" />
        <SettingsField label="Sandbox" value="Rootless Podman" />
        <SettingsField label="Network" value="Deny by default" />
      </div>
      <p id="wb-settings-unavailable" className="wb-unavailable-inline" role="status">Values shown are the deployed defaults reported by the packaged workbench, not editable state.</p>
    </ConfigPage>
  );
}

function SettingsField({ label, value }: { readonly label: string; readonly value: string }): ReactElement {
  return <label>{label}<select aria-label={`${label} (unavailable)`} value={value} disabled title="Editing requires an authoritative settings service" onChange={() => undefined}><option>{value}</option></select></label>;
}

function ConfigPage({ title, queryLabel, query = "", onQuery, extra, children }: { readonly title: string; readonly queryLabel: string; readonly query?: string; readonly onQuery?: (value: string) => void; readonly extra?: ReactElement; readonly children: ReactNode }): ReactElement {
  // A search box with no handler is disabled, not readOnly: readOnly still looks editable.
  const searchable = onQuery !== undefined;
  return <section className="wb-config-page" aria-label={title}><div className="wb-config-toolbar"><input aria-label={queryLabel} placeholder={searchable ? `${queryLabel}…` : `${queryLabel} · unavailable`} value={query} onChange={(event) => onQuery?.(event.target.value)} disabled={!searchable} title={searchable ? undefined : "Search needs an authoritative projection for this page"} />{extra ?? <select aria-label={`${title} source`} value="all" disabled title="Source filtering needs an authoritative projection for this page" onChange={() => undefined}><option value="all">All sources</option></select>}</div><div className="wb-scroll wb-config-scroll" data-qa-scroll="configuration"><h2 className="wb-visually-hidden">{title}</h2>{children}</div></section>;
}

function ConfigItem({ title, description, accent, enabled }: { readonly title: string; readonly description: string; readonly accent: string; readonly enabled: boolean }): ReactElement {
  // `accent` was accepted and dropped, so every row rendered the neutral colour.
  // The cast is sound: CSSProperties has no index signature for custom properties,
  // and React passes unknown style keys straight to CSSStyleDeclaration.setProperty.
  const rowAccent = { "--row-accent": accent } as CSSProperties;
  return <article className="wb-config-item" style={rowAccent}><i className="wb-config-icon" aria-hidden="true">◇</i><div><b>{title}</b><span>{description}</span></div><button type="button" className={`wb-toggle ${enabled ? "is-on" : ""}`} role="switch" aria-checked={enabled} aria-label={`${enabled ? "Disable" : "Enable"} ${title}`} disabled><i /></button></article>;
}

function isRecord(value: unknown): value is Readonly<Record<string, unknown>> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

async function dispatchValue<T>(context: WidgetContext, type: string, payload: Readonly<Record<string, JsonValue>>): Promise<T> {
  const outcome = await context.dispatch({ type, payload });
  if ("message" in outcome) throw new Error(outcome.message);
  if (outcome.value === undefined) throw new Error(`${type} completed without a result`);
  return outcome.value as unknown as T;
}
