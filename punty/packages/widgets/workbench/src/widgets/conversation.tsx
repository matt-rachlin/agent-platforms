import { useEffect, useMemo, useRef, useState, type ReactElement } from "react";
import {
  PROJECTION_KEYS,
  RUN_COMMAND_IDS,
  type GitWorkspacesProjection,
  type JsonValue,
  type ModelSummary,
  type ReasoningEffort,
  type RunSummary,
  type SkillSummary,
  type TranscriptEntry,
  type TranscriptProjection,
  type WorkspaceSummary,
} from "@punty/app-contracts";
import {
  type SkillCommandRegistry,
  type TranscriptBlock,
  type TranscriptRendererRegistry,
  type WidgetContext,
} from "@punty/widget-runtime";
import { ProjectionNotice, titleCase, usePaletteState, useProjection, useSelection } from "../common.tsx";
import { GIT_ACTIVATION_BLOCKED_REASON, GitActivationNotice, gitActivationBlocked } from "./resources.tsx";

const FILTERS = ["all", "user", "primary-agent", "delegated-agent", "tool", "system", "approval"] as const;

export function TranscriptWidget({ context, renderers }: { readonly context: WidgetContext; readonly renderers: TranscriptRendererRegistry<ReactElement> }): ReactElement {
  const record = useProjection<TranscriptProjection>(context, PROJECTION_KEYS.transcript);
  const workspaces = useProjection<readonly WorkspaceSummary[]>(context, PROJECTION_KEYS.workspaces)?.data ?? [];
  const runs = useProjection<readonly RunSummary[]>(context, PROJECTION_KEYS.runs)?.data ?? [];
  const [filters, setFilters] = useState<ReadonlySet<string>>(() => new Set(["all"]));
  const selection = useSelection(context);
  const entries = record?.data?.entries ?? [];
  const filtered = entries.filter((entry) => {
    if (filters.has("all")) return selection.agentId === undefined || entry.agentId === selection.agentId || entry.role !== "delegated-agent";
    if (entry.kind === "approval" && filters.has("approval")) return true;
    return filters.has(entry.role) && (selection.agentId === undefined || entry.agentId === selection.agentId || entry.role !== "delegated-agent");
  });
  const scope = selection.agentId === undefined ? "Primary conversation" : `Delegated Agent · ${selection.agentId}`;
  const streamHealth = record?.health ?? "loading";
  const workspaceLabel = workspaces.find((workspace) => workspace.id === selection.workspaceId)?.name ?? selection.workspaceId ?? "unselected";
  const runLabel = runs.find((run) => run.id === selection.runId)?.id ?? selection.runId ?? "unselected";
  function toggleFilter(filter: string): void {
    if (filter === "all") { setFilters(new Set(["all"])); return; }
    const next = new Set(filters);
    next.delete("all");
    if (next.has(filter)) next.delete(filter); else next.add(filter);
    if (next.size === 0) next.add("all");
    setFilters(next);
  }
  return (
    <section className="wb-transcript" aria-label="Conversation transcript">
      <header className="wb-chat-header"><div className="wb-breadcrumbs">workspace <b>{workspaceLabel}</b><span>/</span> run <b>{runLabel}</b><span>/</span> authoritative transcript</div><div className="wb-primary-control"><label htmlFor="primary-agent">Primary Agent</label><select id="primary-agent" defaultValue="Architect"><option>Architect</option><option>Analyst</option><option>Curator</option><option>Operator</option></select><span className={`wb-live ${streamHealth === "ready" ? "" : "is-degraded"}`}><i />{streamHealth === "ready" ? "live" : streamHealth}</span></div></header>
      <nav className="wb-filter-bar" aria-label="Transcript filters"><span className="wb-scope-chip">{scope}</span><span className="wb-filter-spacer" />{FILTERS.map((filter) => <button key={filter} type="button" aria-pressed={filters.has(filter)} className={filters.has(filter) ? "is-active" : ""} onClick={() => toggleFilter(filter)}>{filter === "delegated-agent" ? "Delegated Agent" : filter === "primary-agent" ? "Primary Agent" : titleCase(filter)}</button>)}</nav>
      <ProjectionNotice record={record} label="Transcript" />
      <div className="wb-scroll wb-message-list" data-qa-scroll="transcript">
        {filtered.length === 0 ? <div className="wb-empty-state"><b>No messages in this view</b><span>{entries.length === 0 ? "The transcript will appear when the run emits canonical events." : "Change filters or return to the Primary conversation."}</span></div> : filtered.map((entry) => <TranscriptRow key={entry.id} entry={entry} context={context} renderers={renderers} />)}
      </div>
    </section>
  );
}

function TranscriptRow({ entry, context, renderers }: { readonly entry: TranscriptEntry; readonly context: WidgetContext; readonly renderers: TranscriptRendererRegistry<ReactElement> }): ReactElement {
  const block: TranscriptBlock = Object.freeze({ id: entry.id, kind: entry.kind, data: entry.data, ...(entry.mediaType === undefined ? {} : { mediaType: entry.mediaType }) });
  const renderer = renderers.rendererFor(block);
  return (
    <article className={`wb-message is-${entry.role} ${entry.kind === "approval" ? "is-approval" : ""}`} data-message-kind={entry.kind}>
      <header><span>{entry.author}</span><time>{entry.occurredAt}</time></header>
      <div className="wb-message-body">{renderer === undefined ? <UnknownTranscriptBlock block={block} /> : renderer.render(block, context)}</div>
      {entry.tags === undefined ? null : <footer>{entry.tags.map((tag) => <span key={tag}>{tag}</span>)}</footer>}
    </article>
  );
}

export function TextTranscriptBlock({ block }: { readonly block: TranscriptBlock }): ReactElement {
  return <>{String(block.data).split("\n").map((paragraph, index) => paragraph ? <p key={index}>{paragraph}</p> : null)}</>;
}

export function CompactTextTranscriptBlock({ block }: { readonly block: TranscriptBlock }): ReactElement {
  return <p className="wb-compact-transcript">{String(block.data)}</p>;
}

/** Fields consumed by the block chrome; everything else is rendered as payload. */
const TOOL_BLOCK_CHROME_KEYS = Object.freeze(["eventKind", "eventType", "toolName", "title"]);
const TOOL_BLOCK_MAX_SCALARS = 12;
const TOOL_BLOCK_MAX_JSON_CHARS = 8_000;

/**
 * Renders a canonical tool or execution event: the event kind is the heading,
 * the tool name is named, and the real payload is shown. There is no fixture
 * shape here — the previous `files / tests / coverage` tiles came from the demo
 * transcript fixture and rendered three em dashes for every live event.
 */
export function ToolTranscriptBlock({ block }: { readonly block: TranscriptBlock }): ReactElement {
  const data = isRecord(block.data) ? block.data : { detail: block.data };
  const heading = toolBlockString(data.eventKind) ?? toolBlockString(data.eventType) ?? block.kind;
  const toolName = toolBlockString(data.toolName);
  const title = toolBlockString(data.title);
  const payload = Object.entries(data).filter(([key]) => !TOOL_BLOCK_CHROME_KEYS.includes(key));
  const scalars = payload.filter(([, value]) => isToolScalar(value)).slice(0, TOOL_BLOCK_MAX_SCALARS);
  const structured = payload.filter(([, value]) => !isToolScalar(value));
  return (
    <div className="wb-tool-result">
      <header><b>{heading}</b>{toolName === undefined ? null : <code title={toolName}>{toolName}</code>}</header>
      {title === undefined ? null : <p>{title}</p>}
      {scalars.length === 0 ? null : <dl>{scalars.map(([key, value]) => <div key={key}><dt>{titleCase(key)}</dt><dd>{formatToolScalar(value)}</dd></div>)}</dl>}
      {structured.map(([key, value]) => <details key={key}><summary>{titleCase(key)}</summary><pre>{boundedJson(value)}</pre></details>)}
      {payload.length === 0 ? <p className="wb-tool-empty">This canonical event carries no payload.</p> : null}
    </div>
  );
}

function toolBlockString(value: JsonValue | undefined): string | undefined {
  if (typeof value !== "string") return undefined;
  const normalized = value.trim();
  return normalized.length > 0 && normalized.length <= 200 ? normalized : undefined;
}

function isToolScalar(value: JsonValue): boolean {
  return value === null || typeof value === "string" || typeof value === "number" || typeof value === "boolean";
}

function formatToolScalar(value: JsonValue): string {
  if (value === null) return "null";
  const text = String(value);
  return text.length === 0 ? "(empty)" : text.length > 400 ? `${text.slice(0, 400)}…` : text;
}

function boundedJson(value: JsonValue): string {
  const text = JSON.stringify(value, null, 2) ?? "undefined";
  return text.length > TOOL_BLOCK_MAX_JSON_CHARS ? `${text.slice(0, TOOL_BLOCK_MAX_JSON_CHARS)}\n… truncated` : text;
}

export function ApprovalTranscriptBlock({ block, context }: { readonly block: TranscriptBlock; readonly context: WidgetContext }): ReactElement {
  const data = isRecord(block.data) ? block.data : {};
  const evidence = approvalCardEvidence(data);
  function deny(): void {
    if (evidence.approvalId === undefined) {
      context.accessibility.announce("The approval request has no authoritative identifier and cannot be decided.", "assertive");
      return;
    }
    void context.dispatch({ type: "approval.decide", payload: { approvalId: evidence.approvalId, decision: "deny" } });
  }
  const typedProducer = evidence.producer !== "hook_service";
  return (
    <div className="wb-approval-card">
      <b>{evidence.title ?? "Approval required"}</b>
      <p>{evidence.summary ?? "An operation is waiting for operator review."}</p>
      <dl aria-label="Approval consent evidence">
        <EvidenceRow label="Producer" value={joinEvidence(evidence.producer, evidence.approvalKind)} />
        <EvidenceRow label="Action" value={evidence.action} />
        <EvidenceRow label="Resource" value={evidence.resource} />
        {typedProducer || evidence.resourceName !== undefined ? <EvidenceRow label="Name" value={evidence.resourceName} /> : null}
        {evidence.producer === "tool_broker" || evidence.producer === "skill_platform" || evidence.resourceVersion !== undefined ? <EvidenceRow label="Version" value={evidence.resourceVersion} /> : null}
        {typedProducer || evidence.resourceOperation !== undefined ? <EvidenceRow label="Operation" value={evidence.resourceOperation} /> : null}
        {evidence.producer === "tool_broker" || evidence.sideEffect !== undefined ? <EvidenceRow label="Side effect" value={evidence.sideEffect} /> : null}
        {evidence.producer === "skill_platform" || evidence.authorityClass !== undefined ? <EvidenceRow label="Authority / resource scope" value={evidence.authorityClass} /> : null}
        {evidence.destination === undefined ? null : <EvidenceRow label="Destination" value={evidence.destination} />}
        {evidence.producer === "tool_broker" || evidence.affectedTarget !== undefined ? <EvidenceRow label="Affected target" value={evidence.affectedTarget} /> : null}
        {evidence.affectedTargetLabel === undefined ? null : <EvidenceRow label="Target label" value={evidence.affectedTargetLabel} />}
        {evidence.affectedTargetOperation === undefined ? null : <EvidenceRow label="Target operation" value={evidence.affectedTargetOperation} />}
        {evidence.producer === "tool_broker" || evidence.affectedTargetSelectorSha256 !== undefined ? <EvidenceRow label="Target selector fingerprint" value={evidence.affectedTargetSelectorSha256} code /> : null}
        {evidence.producer === "skill_platform" || evidence.resourceInvocationId !== undefined ? <EvidenceRow label="Resource invocation" value={evidence.resourceInvocationId} /> : null}
        {evidence.producer === "skill_platform" || evidence.argumentsSha256 !== undefined ? <EvidenceRow label="Arguments fingerprint" value={evidence.argumentsSha256} code /> : null}
        {evidence.producer === "tool_broker" || evidence.producer === "skill_platform" ? <EvidenceRow label="Effective max side effect" value={evidence.authorityMaxSideEffect} /> : null}
        {evidence.producer === "tool_broker" || evidence.producer === "skill_platform" ? <EvidenceRow label="Effective tools" value={evidence.authorityTools} /> : null}
        {evidence.producer === "tool_broker" || evidence.producer === "skill_platform" ? <EvidenceRow label="Readable scopes" value={evidence.authorityReadableScopes} /> : null}
        {evidence.producer === "tool_broker" || evidence.producer === "skill_platform" ? <EvidenceRow label="Writable scopes" value={evidence.authorityWritableScopes} /> : null}
        {evidence.producer === "tool_broker" || evidence.producer === "skill_platform" ? <EvidenceRow label="Connections" value={evidence.authorityConnectionRefs} /> : null}
        {evidence.producer === "tool_broker" || evidence.producer === "skill_platform" ? <EvidenceRow label="Network authority" value={joinEvidence(evidence.authorityAllowNetwork === undefined ? undefined : evidence.authorityAllowNetwork ? "allowed" : "denied", evidence.authorityNetworkScope)} /> : null}
        <EvidenceRow label="Actor" value={joinEvidence(evidence.actorType, evidence.actorId)} />
        <EvidenceRow label="Workspace" value={evidence.workspaceId} />
        <EvidenceRow label="Decision scope" value={evidence.requestedScope} />
        <EvidenceRow label="Duration" value={evidence.duration} />
        <EvidenceRow label="Request fingerprint" value={evidence.requestSha256} code />
        <EvidenceRow label="Continuation" value={joinEvidence(evidence.continuationKind, evidence.continuationId)} />
        {evidence.producer === "hook_service" || evidence.commandId !== undefined ? <EvidenceRow label="Command" value={evidence.commandId} /> : null}
        {typedProducer ? <EvidenceRow label="Resumable" value={evidence.resumable === true ? "yes" : undefined} /> : null}
      </dl>
      {evidence.consentReady ? null : <p className="wb-approval-warning" role="alert">Approval is disabled because authoritative consent evidence is incomplete: {evidence.missing.join(", ")}. Deny remains available.</p>}
      <div className="wb-approval-actions">
        <button type="button" aria-label="Deny approval request" onClick={deny}>Deny</button>
        <button className="is-primary" type="button" disabled={!evidence.consentReady} title={evidence.consentReady ? `Approve once · ${evidence.duration}` : "Authoritative approval consent evidence is incomplete"} onClick={() => void context.dispatch({ type: "approval.decide", payload: { approvalId: evidence.approvalId ?? "", decision: "approve" } })}>Approve once</button>
      </div>
    </div>
  );
}

interface ApprovalCardEvidence {
  readonly approvalId?: string;
  readonly title?: string;
  readonly summary?: string;
  readonly producer?: string;
  readonly approvalKind?: string;
  readonly action?: string;
  readonly resource?: string;
  readonly resourceType?: string;
  readonly resourceId?: string;
  readonly resourceName?: string;
  readonly resourceVersion?: string;
  readonly resourceOperation?: string;
  readonly sideEffect?: string;
  readonly authorityClass?: string;
  readonly destination?: string;
  readonly resourceInvocationId?: string;
  readonly argumentsSha256?: string;
  readonly affectedTarget?: string;
  readonly affectedTargetType?: string;
  readonly affectedTargetId?: string;
  readonly affectedTargetLabel?: string;
  readonly affectedTargetOperation?: string;
  readonly affectedTargetSelectorSha256?: string;
  readonly authorityTools?: string;
  readonly authorityMaxSideEffect?: string;
  readonly authorityAllowNetwork?: boolean;
  readonly authorityReadableScopes?: string;
  readonly authorityWritableScopes?: string;
  readonly authorityConnectionRefs?: string;
  readonly authorityNetworkScope?: string;
  readonly actorType?: string;
  readonly actorId?: string;
  readonly workspaceId?: string;
  readonly requestedScope?: string;
  readonly duration?: string;
  readonly requestSha256?: string;
  readonly continuationKind?: string;
  readonly continuationId?: string;
  readonly commandId?: string;
  readonly resumable?: boolean;
  readonly missing: readonly string[];
  readonly consentReady: boolean;
}

function approvalCardEvidence(data: Record<string, JsonValue>): ApprovalCardEvidence {
  const approvalId = cardEvidenceString(data.approvalId, 160);
  const title = cardDisplayString(data.title, 160);
  const summary = cardDisplayString(data.summary, 500);
  const producer = cardEvidenceString(data.producer, 80);
  const approvalKind = cardEvidenceString(data.approvalKind, 80);
  const action = cardEvidenceString(data.action, 160);
  const resource = cardEvidenceString(data.resource, 700);
  const resourceType = cardEvidenceString(data.resourceType, 80);
  const resourceId = cardEvidenceString(data.resourceId, 300);
  const resourceName = cardEvidenceString(data.resourceName, 160);
  const resourceVersion = cardEvidenceString(data.resourceVersion, 80);
  const resourceOperation = cardEvidenceString(data.resourceOperation, 120);
  const sideEffect = cardEvidenceString(data.sideEffect, 80);
  const authorityClass = cardEvidenceString(data.authorityClass, 120);
  const destination = cardEvidenceString(data.destination, 300);
  const resourceInvocationId = cardEvidenceString(data.resourceInvocationId, 200);
  const candidateArgumentsSha256 = cardEvidenceString(data.argumentsSha256, 64);
  const argumentsSha256 = candidateArgumentsSha256 !== undefined && /^[a-f0-9]{64}$/.test(candidateArgumentsSha256) ? candidateArgumentsSha256 : undefined;
  const affectedTarget = cardEvidenceString(data.affectedTarget, 700);
  const affectedTargetType = cardEvidenceString(data.affectedTargetType, 80);
  const affectedTargetId = cardEvidenceString(data.affectedTargetId, 500);
  const affectedTargetLabel = cardEvidenceString(data.affectedTargetLabel, 160);
  const affectedTargetOperation = cardEvidenceString(data.affectedTargetOperation, 120);
  const candidateTargetSelectorSha256 = cardEvidenceString(data.affectedTargetSelectorSha256, 64);
  const affectedTargetSelectorSha256 = candidateTargetSelectorSha256 !== undefined && /^[a-f0-9]{64}$/.test(candidateTargetSelectorSha256) ? candidateTargetSelectorSha256 : undefined;
  const authorityTools = cardEvidenceString(data.authorityTools, 20_000);
  const authorityMaxSideEffect = cardEvidenceString(data.authorityMaxSideEffect, 80);
  const authorityAllowNetwork = typeof data.authorityAllowNetwork === "boolean" ? data.authorityAllowNetwork : undefined;
  const authorityReadableScopes = cardEvidenceString(data.authorityReadableScopes, 20_000);
  const authorityWritableScopes = cardEvidenceString(data.authorityWritableScopes, 20_000);
  const authorityConnectionRefs = cardEvidenceString(data.authorityConnectionRefs, 20_000);
  const authorityNetworkScope = cardEvidenceString(data.authorityNetworkScope, 120);
  const actorType = cardEvidenceString(data.actorType, 80);
  const actorId = cardEvidenceString(data.actorId, 200);
  const workspaceId = cardEvidenceString(data.workspaceId, 200);
  const requestedScope = cardEvidenceString(data.requestedScope, 120);
  const duration = cardEvidenceString(data.duration, 160);
  const candidateSha256 = cardEvidenceString(data.requestSha256, 64);
  const requestSha256 = candidateSha256 !== undefined && /^[a-f0-9]{64}$/.test(candidateSha256) ? candidateSha256 : undefined;
  const continuationKind = cardEvidenceString(data.continuationKind, 80);
  const continuationId = cardEvidenceString(data.continuationId, 200);
  const commandId = cardEvidenceString(data.commandId, 200);
  const resumable = data.resumable === true ? true : undefined;
  const containsRawContent = ["arguments", "argumentsText", "request", "requestContent", "content", "effectiveCapabilities", "results", "finalMessage", "secretRefs", "credentials", "token"].some((name) => Object.hasOwn(data, name));
  const missing = Object.freeze(uniqueEvidenceLabels([
    ...(approvalId === undefined ? ["approval ID"] : []),
    ...(title === undefined ? ["bounded title"] : []),
    ...(summary === undefined ? ["bounded summary"] : []),
    ...(producer === undefined ? ["producer"] : []),
    ...(approvalKind === undefined ? ["approval kind"] : []),
    ...(action === undefined ? ["action"] : []),
    ...(resource === undefined || resourceType === undefined || resourceId === undefined ? ["resource"] : []),
    ...(resource !== undefined && resourceType !== undefined && resourceId !== undefined && resource !== `${resourceType}:${resourceId}` ? ["exact resource identity"] : []),
    ...(actorType === undefined || actorId === undefined ? ["actor"] : []),
    ...(workspaceId === undefined ? ["workspace"] : []),
    ...(requestedScope !== "once" ? ["one-shot scope"] : []),
    ...(duration === undefined ? ["duration"] : []),
    ...(requestSha256 === undefined ? ["request fingerprint"] : []),
    ...(continuationKind === undefined || continuationId === undefined ? ["continuation"] : []),
    ...(resumable !== true ? ["resumable continuation"] : []),
    ...(containsRawContent ? ["raw request content excluded"] : []),
    ...cardProducerContractProblems({ producer, approvalKind, action, resourceType, resourceId, resourceName, resourceVersion, resourceOperation, sideEffect, authorityClass, resourceInvocationId, argumentsSha256, affectedTarget, affectedTargetType, affectedTargetId, affectedTargetLabel, affectedTargetSelectorSha256, authorityTools, authorityMaxSideEffect, authorityAllowNetwork, authorityReadableScopes, authorityWritableScopes, authorityConnectionRefs, authorityNetworkScope, continuationKind, continuationId, commandId, workspaceId, duration }),
    ...(data.consentReady !== true ? ["validated consent envelope"] : []),
  ]));
  return Object.freeze({
    ...(approvalId === undefined ? {} : { approvalId }),
    ...(title === undefined ? {} : { title }),
    ...(summary === undefined ? {} : { summary }),
    ...(producer === undefined ? {} : { producer }),
    ...(approvalKind === undefined ? {} : { approvalKind }),
    ...(action === undefined ? {} : { action }),
    ...(resource === undefined ? {} : { resource }),
    ...(resourceType === undefined ? {} : { resourceType }),
    ...(resourceId === undefined ? {} : { resourceId }),
    ...(resourceName === undefined ? {} : { resourceName }),
    ...(resourceVersion === undefined ? {} : { resourceVersion }),
    ...(resourceOperation === undefined ? {} : { resourceOperation }),
    ...(sideEffect === undefined ? {} : { sideEffect }),
    ...(authorityClass === undefined ? {} : { authorityClass }),
    ...(destination === undefined ? {} : { destination }),
    ...(resourceInvocationId === undefined ? {} : { resourceInvocationId }),
    ...(argumentsSha256 === undefined ? {} : { argumentsSha256 }),
    ...(affectedTarget === undefined ? {} : { affectedTarget }),
    ...(affectedTargetType === undefined ? {} : { affectedTargetType }),
    ...(affectedTargetId === undefined ? {} : { affectedTargetId }),
    ...(affectedTargetLabel === undefined ? {} : { affectedTargetLabel }),
    ...(affectedTargetOperation === undefined ? {} : { affectedTargetOperation }),
    ...(affectedTargetSelectorSha256 === undefined ? {} : { affectedTargetSelectorSha256 }),
    ...(authorityTools === undefined ? {} : { authorityTools }),
    ...(authorityMaxSideEffect === undefined ? {} : { authorityMaxSideEffect }),
    ...(authorityAllowNetwork === undefined ? {} : { authorityAllowNetwork }),
    ...(authorityReadableScopes === undefined ? {} : { authorityReadableScopes }),
    ...(authorityWritableScopes === undefined ? {} : { authorityWritableScopes }),
    ...(authorityConnectionRefs === undefined ? {} : { authorityConnectionRefs }),
    ...(authorityNetworkScope === undefined ? {} : { authorityNetworkScope }),
    ...(actorType === undefined ? {} : { actorType }),
    ...(actorId === undefined ? {} : { actorId }),
    ...(workspaceId === undefined ? {} : { workspaceId }),
    ...(requestedScope === undefined ? {} : { requestedScope }),
    ...(duration === undefined ? {} : { duration }),
    ...(requestSha256 === undefined ? {} : { requestSha256 }),
    ...(continuationKind === undefined ? {} : { continuationKind }),
    ...(continuationId === undefined ? {} : { continuationId }),
    ...(commandId === undefined ? {} : { commandId }),
    ...(resumable === undefined ? {} : { resumable }),
    missing,
    consentReady: missing.length === 0,
  });
}

function cardProducerContractProblems(value: Readonly<{
  producer: string | undefined;
  approvalKind: string | undefined;
  action: string | undefined;
  resourceType: string | undefined;
  resourceId: string | undefined;
  resourceName: string | undefined;
  resourceVersion: string | undefined;
  resourceOperation: string | undefined;
  sideEffect: string | undefined;
  authorityClass: string | undefined;
  resourceInvocationId: string | undefined;
  argumentsSha256: string | undefined;
  affectedTarget: string | undefined;
  affectedTargetType: string | undefined;
  affectedTargetId: string | undefined;
  affectedTargetLabel: string | undefined;
  affectedTargetSelectorSha256: string | undefined;
  authorityTools: string | undefined;
  authorityMaxSideEffect: string | undefined;
  authorityAllowNetwork: boolean | undefined;
  authorityReadableScopes: string | undefined;
  authorityWritableScopes: string | undefined;
  authorityConnectionRefs: string | undefined;
  authorityNetworkScope: string | undefined;
  continuationKind: string | undefined;
  continuationId: string | undefined;
  commandId: string | undefined;
  workspaceId: string | undefined;
  duration: string | undefined;
}>): readonly string[] {
  if (value.producer === "hook_service") return [
    ...(value.approvalKind !== "hook_execution" ? ["Hook approval kind"] : []),
    ...(value.resourceType !== "workspace" || value.resourceId !== value.workspaceId ? ["Hook workspace resource"] : []),
    ...(value.continuationKind !== "hook" || value.commandId === undefined ? ["exact Hook command continuation"] : []),
    ...(value.duration !== "single_command_execution" ? ["single-command duration"] : []),
  ];
  if (value.duration !== "single_execution") return ["single-execution duration"];
  if (value.producer === "tool_broker") return [
    ...(value.approvalKind !== "tool_execution" || value.continuationKind !== "tool" || value.action !== "tool.execute" ? ["Tool producer contract"] : []),
    ...(value.resourceType !== "tool" ? ["Tool resource identity"] : []),
    ...(value.resourceName === undefined || value.resourceVersion === undefined ? ["Tool name and version"] : []),
    ...(value.resourceOperation !== "tool.execute" ? ["Tool operation"] : []),
    ...(value.sideEffect === undefined ? ["Tool side-effect risk"] : []),
    ...(value.authorityClass === undefined ? ["Tool authority class"] : []),
    ...cardTargetProblems(value),
    ...cardAuthorityProblems(value),
  ];
  if (value.producer === "skill_platform") return [
    ...(value.approvalKind !== "skill_invocation" || value.continuationKind !== "skill" || value.action !== "skill.invoke" ? ["Skill producer contract"] : []),
    ...(value.resourceType !== "skill_version" ? ["Skill version identity"] : []),
    ...(value.resourceName === undefined || value.resourceVersion === undefined ? ["Skill command and version"] : []),
    ...(value.resourceOperation !== "skill.invoke" ? ["Skill operation"] : []),
    ...(value.sideEffect === undefined ? ["Skill side-effect risk"] : []),
    ...(value.authorityClass === undefined ? ["Skill authority class"] : []),
    ...(value.resourceInvocationId === undefined || value.resourceInvocationId !== value.continuationId ? ["Skill invocation identity"] : []),
    ...(value.argumentsSha256 === undefined ? ["Skill arguments fingerprint"] : []),
    ...cardAuthorityProblems(value),
    ...(value.sideEffect !== undefined && value.sideEffect !== "read_only" ? cardTargetProblems(value) : []),
  ];
  if (value.producer === "demo_runtime" || value.producer === "graph_runtime") return [
    ...(value.approvalKind !== "runtime_review" || value.continuationKind !== "runtime" || value.action !== "runtime.continue" ? ["Runtime producer contract"] : []),
    ...(value.resourceType !== "run" || value.resourceName === undefined ? ["Runtime review identity"] : []),
    ...(value.resourceOperation !== "runtime.continue" ? ["Runtime operation"] : []),
    ...(value.sideEffect !== "runtime_state_transition" ? ["Runtime side-effect risk"] : []),
    ...(value.authorityClass !== "single_runtime_continuation" ? ["Runtime authority class"] : []),
  ];
  return ["recognized approval producer"];
}

function cardTargetProblems(value: Readonly<{ affectedTarget: string | undefined; affectedTargetType: string | undefined; affectedTargetId: string | undefined; affectedTargetLabel: string | undefined; affectedTargetSelectorSha256: string | undefined }>): readonly string[] {
  const allowedTargetTypes = ["workspace_path", "workspace", "run", "agent", "task", "schedule", "process", "command", "external_destination", "external_account", "external_entity", "ref"];
  return [
    ...(value.affectedTarget === undefined || value.affectedTargetType === undefined || !allowedTargetTypes.includes(value.affectedTargetType) || value.affectedTargetId === undefined || value.affectedTarget !== `${value.affectedTargetType}:${value.affectedTargetId}` ? ["affected target"] : []),
    ...(value.affectedTargetLabel === undefined ? ["affected-target label"] : []),
    ...(value.affectedTargetSelectorSha256 === undefined ? ["target selector fingerprint"] : []),
  ];
}

function cardAuthorityProblems(value: Readonly<{ authorityTools: string | undefined; authorityMaxSideEffect: string | undefined; authorityAllowNetwork: boolean | undefined; authorityReadableScopes: string | undefined; authorityWritableScopes: string | undefined; authorityConnectionRefs: string | undefined; authorityNetworkScope: string | undefined }>): readonly string[] {
  const allowedSideEffects = ["read_only", "workspace_write", "external_read", "external_write", "host_control", "credentialed_action", "destructive"];
  return value.authorityTools === undefined || value.authorityMaxSideEffect === undefined || !allowedSideEffects.includes(value.authorityMaxSideEffect) || value.authorityAllowNetwork === undefined || value.authorityReadableScopes === undefined || value.authorityWritableScopes === undefined || value.authorityConnectionRefs === undefined || value.authorityNetworkScope === undefined || !/^[A-Za-z0-9][A-Za-z0-9_.:-]*$/.test(value.authorityNetworkScope) ? ["effective authority"] : [];
}

function EvidenceRow({ label, value, code = false }: { readonly label: string; readonly value: string | undefined; readonly code?: boolean }): ReactElement {
  return <div><dt>{label}</dt><dd>{code ? <code title={value ?? ""}>{value ?? "Unavailable"}</code> : value ?? "Unavailable"}</dd></div>;
}

function joinEvidence(first: string | undefined, second: string | undefined): string {
  return `${first ?? "Unavailable"} · ${second ?? "Unavailable"}`;
}

function uniqueEvidenceLabels(values: readonly string[]): readonly string[] { return [...new Set(values)]; }

function cardEvidenceString(value: JsonValue | undefined, maxLength: number): string | undefined {
  if (typeof value !== "string") return undefined;
  const normalized = value.trim();
  return normalized.length > 0 && normalized.length <= maxLength && !/[\u0000-\u001f\u007f-\u009f]/.test(normalized) ? normalized : undefined;
}

function cardDisplayString(value: JsonValue | undefined, maxLength: number): string | undefined {
  if (typeof value !== "string") return undefined;
  const normalized = value.trim();
  return normalized.length > 0 && normalized.length <= maxLength && !/[\u0000\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f]/.test(normalized) ? normalized : undefined;
}

/**
 * A canonical failure event, rendered as a failure. The runtime answers the
 * composer with 202 and then dies; before this the transcript printed
 * "run.failed · canonical event evt_…" and the operator learned nothing.
 */
export function FailureTranscriptBlock({ block }: { readonly block: TranscriptBlock }): ReactElement {
  const data = isRecord(block.data) ? block.data : {};
  const heading = toolBlockString(data.eventKind) ?? "Runtime failure";
  const errorType = toolBlockString(data.errorType);
  const error = typeof data.error === "string" && data.error.trim().length > 0 ? data.error : "The control plane reported a failure without a message.";
  return (
    <div className="wb-failure-block" role="alert">
      <header><b>{heading}</b>{errorType === undefined ? null : <code>{errorType}</code>}</header>
      <p>{error}</p>
      <small>The control plane reports the failure class here; the runtime log holds the full traceback. A turn that cannot create an agent usually means the workspace has no Git repository and no durable Git-activation confirmation.</small>
      <dl>
        <div><dt>Event</dt><dd>{toolBlockString(data.eventId) ?? "unavailable"}</dd></div>
        <div><dt>Actor</dt><dd>{toolBlockString(data.actor) ?? "unavailable"}</dd></div>
        <div><dt>Correlation</dt><dd>{toolBlockString(data.correlation) ?? "unavailable"}</dd></div>
      </dl>
    </div>
  );
}

export function UnknownTranscriptBlock({ block }: { readonly block: TranscriptBlock }): ReactElement {
  return <pre className="wb-unknown-block">Unsupported block · {block.kind}{"\n"}{JSON.stringify(block.data, null, 2)}</pre>;
}

export const TURN_MODES = Object.freeze(["discuss", "plan", "execute", "review"] as const);
export const DEFAULT_TURN_MODE = "execute";

const AUTOMATIC_ROUTE_LABEL = "Automatic · profile";
const AUTOMATIC_REASONING_LABEL = "Route default";
const NO_RUN_REASON = "Select an authoritative run: a model route belongs to a run, not to the window.";
const NO_ROUTE_REASON = "No enabled, healthy route is published by /api/v1/models, so the control plane would refuse every profile.";
const UNPINNED_REASONING_REASON = "Reasoning is a native per-route control. Pin an exact route in Model; while the run routes by profile the gateway picks the model at call time and no level can be validated.";

function noNativeReasoningReason(routeId: string): string {
  return `${routeId} advertises no native reasoning control, so the control plane refuses every level. Automatic is the only honest choice.`;
}

/**
 * The run's authoritative model route, editable between turns.
 *
 * `Inference` is the logical routing profile (`model_profile`) and `Model` is
 * the exact `provider:model` pin (`model_selection`) — the two fields
 * `PATCH /api/v1/runs/{run_id}` accepts, in that order and never swapped. Only
 * enabled, healthy catalog routes are offered, and only profiles a candidate
 * route actually serves, because every other combination is a typed 422.
 *
 * `Thinking` is the per-message native reasoning level carried by the next
 * `POST /runs/{run_id}/messages`. It is offered only when the run pins an exact
 * route that advertises a native control and enumerates its values; otherwise
 * it is disabled and states which of the two facts is missing.
 */
export function InferenceControlsWidget({ context }: { readonly context: WidgetContext }): ReactElement {
  const catalog = useProjection<readonly ModelSummary[]>(context, PROJECTION_KEYS.models);
  const runs = useProjection<readonly RunSummary[]>(context, PROJECTION_KEYS.runs)?.data ?? [];
  const selection = useSelection(context);
  const [failure, setFailure] = useState("");
  const [pending, setPending] = useState(false);
  const run = runs.find((candidate) => candidate.id === selection.runId);
  const routes = (catalog?.data ?? []).filter((route) => route.enabled && route.healthy);
  const pinnedId = run?.modelSelection;
  const pinned = pinnedId === undefined ? undefined : routes.find((route) => route.id === pinnedId);
  const profile = run?.modelProfile ?? "";
  // With an exact route pinned, only the profiles that route serves are legal:
  // the control plane refuses any other pairing rather than dropping the pin.
  const profiles = [...new Set(pinned === undefined ? routes.flatMap((route) => route.profiles) : pinned.profiles)].sort();
  const routeChoices = routes.filter((route) => profile === "" || route.profiles.includes(profile));
  const efforts = pinned?.reasoningEfforts ?? [];
  const catalogProblem = catalog?.health === "ready" ? undefined : catalog?.problem?.message;
  const routeReason = run === undefined ? NO_RUN_REASON : routes.length === 0 ? `${NO_ROUTE_REASON}${catalogProblem === undefined ? "" : ` ${catalogProblem}`}` : undefined;
  // A run whose profile no enabled route serves — including the legacy runs that
  // hold a `provider/model` string where a logical profile belongs — cannot be
  // pinned to anything, because every pin is sent with that same profile and is
  // refused. Choosing a served profile in Inference is what unblocks it.
  const unservedProfileReason = routeReason ?? (profile === "" ? "This run publishes no model profile, so there is nothing to pin an exact route against." : profiles.includes(profile) ? undefined : `No enabled route serves this run's profile ${profile}, so every exact route would be refused with it. Choose a served profile in Inference first.`);
  const reasoningReason = unservedProfileReason ?? (pinned === undefined ? UNPINNED_REASONING_REASON : efforts.length === 0 ? noNativeReasoningReason(pinned.id) : undefined);
  const mode = selection.turnMode ?? DEFAULT_TURN_MODE;
  const reasoningEffort = selection.reasoningEffort ?? "";
  // A chosen level belongs to the route that advertised it. Selecting another
  // run, unpinning, or repointing the run must drop it, or the composer would
  // keep attaching a level the new route never claimed to accept.
  const reasoningStale = reasoningEffort !== "" && (reasoningReason !== undefined || !efforts.includes(reasoningEffort as ReasoningEffort));
  useEffect(() => {
    if (reasoningStale) context.selection.select("reasoningEffort", undefined);
  }, [reasoningStale, context]);

  async function applyRoute(nextProfile: string, nextSelection: string | undefined): Promise<void> {
    if (run === undefined || nextProfile === "") return;
    // Dropped before the request, not after it: the level was validated against
    // the route being replaced.
    if (nextSelection !== pinnedId) context.selection.select("reasoningEffort", undefined);
    setPending(true);
    const outcome = await context.dispatch({
      type: RUN_COMMAND_IDS.setRoute,
      payload: { runId: run.id, modelProfile: nextProfile, ...(nextSelection === undefined ? {} : { modelSelection: nextSelection }) },
    });
    setPending(false);
    if ("message" in outcome) {
      // The server's typed message, verbatim. A route change that the control
      // plane refused must never look like it was applied.
      setFailure(outcome.message);
      context.notifications.show({ title: "Model route rejected", body: outcome.message, severity: "error" });
      context.accessibility.announce(`Model route rejected. ${outcome.message}`, "assertive");
      return;
    }
    setFailure("");
    context.accessibility.announce(`Run ${run.id} now routes through ${nextSelection ?? nextProfile}`);
  }

  function changeReasoning(value: string): void {
    context.selection.select("reasoningEffort", value === "" ? undefined : value);
    context.accessibility.announce(value === "" ? "Reasoning level follows the route default" : `Next turn requests reasoning level ${value}`);
  }

  return <section className="wb-inference" aria-label="Inference controls">
    <label><span>Inference</span><select
      aria-label="Inference profile"
      value={profile}
      disabled={pending || routeReason !== undefined || profiles.length === 0}
      title={routeReason ?? `Logical routing profile (model_profile) for run ${run?.id ?? "unselected"}`}
      onChange={(event) => void applyRoute(event.target.value, pinnedId)}
    >
      {profile === "" ? <option value="">{routeReason === undefined ? "Unpublished" : "Unavailable"}</option> : profiles.includes(profile) ? null : <option value={profile}>{profile} · unserved</option>}
      {profiles.map((value) => <option key={value} value={value}>{value}</option>)}
    </select></label>
    <label><span>Model</span><select
      aria-label="Model route"
      value={pinnedId ?? ""}
      disabled={pending || unservedProfileReason !== undefined}
      title={unservedProfileReason ?? `Exact provider:model route (model_selection); Automatic lets the gateway pick from ${profile}`}
      onChange={(event) => void applyRoute(profile, event.target.value === "" ? undefined : event.target.value)}
    >
      <option value="">{AUTOMATIC_ROUTE_LABEL}</option>
      {pinnedId === undefined || pinned !== undefined ? null : <option value={pinnedId}>{pinnedId} · unavailable</option>}
      {routeChoices.map((route) => <option key={route.id} value={route.id}>{route.id}</option>)}
    </select></label>
    <label><span>Mode</span><select aria-label="Turn mode" value={mode} title="Policy for the next message sent to the run" onChange={(event) => context.selection.select("turnMode", event.target.value)}>{TURN_MODES.map((value) => <option key={value} value={value}>{titleCase(value)}</option>)}</select></label>
    <label><span>Thinking</span><select
      aria-label="Reasoning level"
      value={efforts.includes(reasoningEffort as ReasoningEffort) ? reasoningEffort : ""}
      disabled={reasoningReason !== undefined}
      title={reasoningReason ?? `Native ${pinned?.reasoningControl ?? "reasoning"} level sent with the next turn`}
      onChange={(event) => changeReasoning(event.target.value)}
    >
      <option value="">{AUTOMATIC_REASONING_LABEL}</option>
      {efforts.map((value) => <option key={value} value={value}>{value}</option>)}
    </select></label>
    {failure === "" ? null : <p className="wb-inference-alert" role="alert">Model route rejected · {failure}</p>}
  </section>;
}

export function ComposerWidget({ context, skillCommands }: { readonly context: WidgetContext; readonly skillCommands: SkillCommandRegistry }): ReactElement {
  const selection = useSelection(context);
  const palette = usePaletteState(context);
  const workspaces = useProjection<readonly WorkspaceSummary[]>(context, PROJECTION_KEYS.workspaces)?.data ?? [];
  const runs = useProjection<readonly RunSummary[]>(context, PROJECTION_KEYS.runs)?.data ?? [];
  const git = useProjection<GitWorkspacesProjection>(context, PROJECTION_KEYS.gitWorkspaces);
  const [draft, setDraft] = useState(selection.composerDraft ?? "");
  const [notice, setNotice] = useState("");
  const textarea = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if (selection.composerDraft !== undefined && selection.composerDraft !== draft) {
      setDraft(selection.composerDraft);
      requestAnimationFrame(() => textarea.current?.focus());
    }
  }, [selection.composerDraft]);
  useEffect(() => {
    const listener = (event: KeyboardEvent) => {
      const target = event.target;
      const editing = target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement || target instanceof HTMLSelectElement || (target instanceof HTMLElement && target.isContentEditable);
      if (event.key === "/" && !editing && !event.metaKey && !event.ctrlKey && !event.altKey) {
        event.preventDefault();
        context.palette.open("");
      }
    };
    window.addEventListener("keydown", listener);
    return () => window.removeEventListener("keydown", listener);
  }, [context]);
  const trimmedDraft = draft.trim();
  const targetsSkill = trimmedDraft.startsWith("/");
  const workspace = workspaces.find((candidate) => candidate.id === selection.workspaceId);
  /**
   * The turn-blocking precondition, checked before the message is accepted.
   * The control plane answers 202 and then kills the run with a raw ValueError
   * the operator never sees, so the composer refuses to pretend the turn was
   * sent and offers the operator decision that unblocks it instead.
   */
  const activationBlocked = gitActivationBlocked(workspace, git);
  const selectedRun = runs.find((run) => run.id === selection.runId);
  const terminalRun = selectedRun !== undefined && (selectedRun.state === "failed" || selectedRun.state === "cancelled" || selectedRun.state === "completed");
  // The activation gate outranks the run gate: in a workspace the runtime
  // refuses, selecting or creating a run does not make a turn possible.
  const unavailableReason = targetsSkill
    ? selection.workspaceId === undefined ? "Select an authoritative workspace before invoking a Skill." : undefined
    : activationBlocked ? "Git activation unconfirmed · a turn here cannot create an agent."
      : selection.runId === undefined ? "Select an authoritative run before sending a message."
        : undefined;
  async function send(): Promise<void> {
    const text = trimmedDraft;
    if (!text) return;
    if (text.startsWith("/")) {
      if (selection.workspaceId === undefined) {
        context.notifications.show({ title: "Skill unavailable", body: "Select an authoritative workspace before invoking a Skill.", severity: "warning" });
        return;
      }
      const command = text.split(/\s+/, 1)[0] ?? text;
      const matches = skillCommands.resolveCommand(command);
      if (matches.length !== 1 || !matches[0]?.enabled) {
        context.palette.open(command.slice(1));
        context.notifications.show({ title: "Skill needs resolution", body: matches.length > 1 ? "Select an exact namespaced Skill command." : "No enabled Skill matches this command.", severity: "warning" });
        return;
      }
      const result = await context.dispatch({ type: "skill.invoke", payload: { workspaceId: selection.workspaceId, skillId: matches[0].skillId, input: { argumentsText: text.slice(command.length).trim() } } });
      context.notifications.show({ title: result.status === "accepted" || result.status === "completed" ? "Skill accepted" : "Skill rejected", body: matches[0].title, severity: result.status === "accepted" || result.status === "completed" ? "success" : "error" });
    } else {
      if (selection.runId === undefined) {
        context.notifications.show({ title: "Message unavailable", body: "Select an authoritative run before sending a message.", severity: "warning" });
        return;
      }
      if (activationBlocked) {
        context.notifications.show({ title: "Turn would fail", body: GIT_ACTIVATION_BLOCKED_REASON, severity: "error" });
        return;
      }
      // The reasoning level is per message, so the composer carries the level
      // the Thinking control selected for this run's exact route.
      const outcome = await context.dispatch({ type: "message.send", payload: { runId: selection.runId, content: text, mode: selection.turnMode ?? DEFAULT_TURN_MODE, ...(selection.reasoningEffort === undefined ? {} : { reasoningEffort: selection.reasoningEffort }) } });
      if ("message" in outcome) {
        context.notifications.show({ title: "Message not accepted", body: outcome.message, severity: "error" });
        setNotice(`Message not accepted · ${outcome.message}`);
        return;
      }
      setNotice("");
    }
    setDraft("");
  }
  return (
    // The alerts live beside the composer, never inside it: the composer's own
    // box is a containment contract (its content must always fit it exactly).
    <div className="wb-composer-shell">
      {activationBlocked && workspace !== undefined ? <GitActivationNotice workspace={workspace} context={context} compact /> : notice === "" ? null : <p className="wb-composer-alert" role="alert">{notice}</p>}
      {activationBlocked || !terminalRun || selectedRun === undefined ? null : <p className="wb-composer-alert is-terminal" role="status">This run is {selectedRun.state}. Start a new conversation for a fresh turn.</p>}
      <section className="wb-composer" aria-label="Message composer">
        <textarea ref={textarea} aria-label="Message Primary Agent" placeholder="Message Primary Agent or type / for Skills…" value={draft} onChange={(event) => setDraft(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); void send(); } }} />
        <footer><span className="wb-composer-tools"><button type="button">+ Context</button><button type="button">@ Agent</button><button type="button">/ Command</button><button type="button">Attach</button><button type="button" className={palette.open ? "is-active" : ""} onClick={() => context.palette.open("")}>/ Skill</button></span>{unavailableReason === undefined ? null : <span className="wb-composer-unavailable" role="status">{unavailableReason}</span>}<button type="button" className="wb-send" disabled={!trimmedDraft || unavailableReason !== undefined} title={unavailableReason} onClick={() => void send()}>Send ↵</button></footer>
      </section>
    </div>
  );
}

export function SkillPaletteWidget({ context, skillCommands }: { readonly context: WidgetContext; readonly skillCommands: SkillCommandRegistry }): ReactElement | null {
  const palette = usePaletteState(context);
  const selection = useSelection(context);
  const [query, setQuery] = useState(palette.input);
  const [active, setActive] = useState(0);
  const [preview, setPreview] = useState(selection.workspaceId === undefined ? "Unavailable · Select an authoritative workspace before resolving or invoking a Skill." : "Select a Skill to preview authoritative resolution.");
  const skillsRecord = useProjection<{ readonly skills: readonly SkillSummary[] }>(context, PROJECTION_KEYS.skills);
  const skills = skillsRecord?.data?.skills ?? [];
  const options = useMemo(() => skillCommands.list().filter((registration) => `${registration.command} ${registration.title} ${registration.description}`.toLowerCase().includes(query.toLowerCase())), [query, skillCommands.revision]);
  useEffect(() => { if (palette.open) { setQuery(palette.input); setActive(0); } }, [palette.open, palette.input]);
  useEffect(() => {
    const option = options[active];
    if (!palette.open || option === undefined) return;
    if (selection.workspaceId === undefined) {
      setPreview("Unavailable · Select an authoritative workspace before resolving or invoking a Skill.");
      return;
    }
    let current = true;
    setPreview("Resolving against /api/v1/skills/resolve…");
    void context.services.get("skills").resolve(selection.workspaceId, `${option.command} preview`).then((resolution) => {
      if (!current) return;
      setPreview(resolution.kind === "resolved" ? `Resolved ${resolution.skill?.scope ?? ""} · v${resolution.skill?.version ?? ""} · ${resolution.skill?.executionMode ?? ""}` : `${titleCase(resolution.kind)} · ${resolution.reason ?? "No exact resolution"}`);
    }).catch((error: unknown) => { if (current) setPreview(`Unavailable · ${error instanceof Error ? error.message : "Skills API is unavailable"}`); });
    return () => { current = false; };
  }, [active, palette.open, options, context, selection.workspaceId]);
  if (!palette.open) return null;
  function choose(index: number): void {
    const option = options[index];
    if (option === undefined || !option.enabled || selection.workspaceId === undefined) return;
    context.selection.select("composerDraft", `${option.command} `);
    context.palette.close();
    context.accessibility.announce(`${option.command} inserted into composer`);
  }
  return (
    <div className="wb-overlay-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget) context.palette.close(); }}>
      <section className="wb-skill-palette" role="dialog" aria-modal="true" aria-label="Skill command palette" onKeyDown={(event) => { if (event.key === "Escape") context.palette.close(); if (event.key === "ArrowDown") { event.preventDefault(); setActive((active + 1) % Math.max(options.length, 1)); } if (event.key === "ArrowUp") { event.preventDefault(); setActive((active - 1 + Math.max(options.length, 1)) % Math.max(options.length, 1)); } if (event.key === "Enter") { event.preventDefault(); choose(active); } }}>
        <header><div><b>Invoke a Skill</b><span>Registry commands resolve with current workspace scope and trust.</span></div><kbd>/</kbd><button type="button" aria-label="Close Skill palette" onClick={() => context.palette.close()}>×</button></header>
        <input autoFocus aria-label="Search Skills" placeholder="Search commands, scope or provenance…" value={query} onChange={(event) => { setQuery(event.target.value); setActive(0); }} />
        <div className="wb-scroll wb-palette-options" role="listbox" aria-label="Registered Skill commands">
          {options.map((option, index) => {
            const skill = skills.find((item) => item.id === option.skillId);
            return <button type="button" role="option" aria-selected={index === active} disabled={!option.enabled || selection.workspaceId === undefined} title={selection.workspaceId === undefined ? "Select an authoritative workspace" : option.unavailableReason} className={index === active ? "is-active" : ""} key={option.id} onMouseEnter={() => setActive(index)} onFocus={() => setActive(index)} onClick={() => choose(index)}><code>{option.command}</code><span><b>{option.title}</b><small>{skill?.scope ?? "unknown"} · v{skill?.version ?? option.version} · {skill?.executionMode ?? "unavailable"}{skill?.collision ? " · collision" : ""}{selection.workspaceId === undefined ? " · workspace unavailable" : ""}</small></span></button>;
          })}
          {options.length === 0 ? <div className="wb-empty-state"><b>No matching Skills</b><span>Try a command, title, scope or provenance term.</span></div> : null}
        </div>
        <footer><span>{preview}</span><kbd>↑↓</kbd><kbd>Enter</kbd><kbd>Esc</kbd></footer>
      </section>
    </div>
  );
}

function isRecord(value: JsonValue): value is Record<string, JsonValue> { return value !== null && typeof value === "object" && !Array.isArray(value); }
