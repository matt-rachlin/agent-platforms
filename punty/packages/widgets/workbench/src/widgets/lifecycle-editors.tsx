import { useEffect, useRef, useState, type ReactElement, type ReactNode } from "react";
import {
  HOOK_LIFECYCLE_POINTS,
  HOOK_LIFECYCLE_COMMAND_IDS,
  PROJECTION_KEYS,
  SKILL_LIFECYCLE_COMMAND_IDS,
  type HookExecutionResultDetail,
  type HookInvocationContextInput,
  type HookManifestDocument,
  type HookRecordDetail,
  type HookScope,
  type JsonObject,
  type JsonValue,
  type SkillCatalogDetail,
  type SkillDeleteDetail,
  type SkillDefinitionDetail,
  type SkillEvaluationDetail,
  type SkillManifestDocument,
  type SkillPackageDocument,
  type SkillsProjection,
  type UserActionCommand,
} from "@punty/app-contracts";
import type { WidgetContext } from "@punty/widget-runtime";
import { useProjection, useSelection } from "../common.tsx";

const EDITOR_SCOPE = "lifecycleEditor";
export const HOOK_SYSTEM_AUTHORITY_UNAVAILABLE = "system-authority adapter unavailable for non-workspace Hook lifecycle mutations";

type ActionFeedback =
  | { readonly state: "idle"; readonly message: string }
  | { readonly state: "running"; readonly message: string }
  | { readonly state: "succeeded"; readonly message: string }
  | { readonly state: "failed"; readonly message: string; readonly retry: () => void };

export function openSkillEditor(context: WidgetContext, skillId?: string): void {
  context.selection.select(EDITOR_SCOPE, `skill:${skillId ?? "new"}`);
}

export function openHookEditor(context: WidgetContext, hookId?: string, simulate = false): void {
  context.selection.select(EDITOR_SCOPE, simulate ? "hook:simulate" : `hook:${hookId ?? "new"}`);
}

export function SkillEditorWidget({ context }: { readonly context: WidgetContext }): ReactElement | null {
  const token = useSelection(context).lifecycleEditor;
  const skillId = token?.startsWith("skill:") ? token.slice("skill:".length) : undefined;
  const catalog = useProjection<SkillsProjection>(context, PROJECTION_KEYS.skills);
  const workspaceId = context.selection.current().workspaceId;
  const runId = context.selection.current().runId;
  const [detail, setDetail] = useState<SkillCatalogDetail>();
  const [mode, setMode] = useState<"create" | "version" | "clone" | "import">("create");
  const [manifestText, setManifestText] = useState("{}");
  const [filesText, setFilesText] = useState("{}");
  const [packageText, setPackageText] = useState("{}");
  const [suiteRef, setSuiteRef] = useState("");
  const [exportText, setExportText] = useState("");
  const [loadState, setLoadState] = useState("Provide an explicit declarative package. Nothing executes until you choose an action.");
  const [feedback, runAction] = useUserAction(context);

  useEffect(() => {
    if (skillId === undefined) return;
    setExportText("");
    if (skillId === "new") {
      setDetail(undefined);
      setMode("create");
      setManifestText("{}");
      setFilesText("{}");
      setPackageText("{}");
      setLoadState("Provide an explicit declarative package. Nothing executes until you choose an action.");
      return;
    }
    setLoadState("Loading immutable Skill detail…");
    void context.services.get("skills").get(skillId, workspaceId, runId).then((loaded) => {
      setDetail(loaded);
      setMode("version");
      setManifestText(formatJson(loaded.version.manifest));
      setFilesText(formatJson(packageFiles(loaded)));
      setLoadState("Loaded compiler-owned immutable version detail.");
    }).catch((error) => setLoadState(`Detail unavailable · ${errorMessage(error)}`));
  }, [context, runId, skillId, workspaceId]);

  if (skillId === undefined) return null;
  const close = () => context.selection.select(EDITOR_SCOPE, undefined);
  const selectedManifest = () => mode === "import" ? parseSkillPackage(packageText) : Object.freeze({ manifest: parseSkillManifest(manifestText), files: parseStringMap(filesText) });

  const create = (): void => runAction("Create Skill", async (command) => {
    if (workspaceId === undefined) throw new Error("Select an authoritative workspace before creating a Skill");
    const input = { workspaceId, ...(runId === undefined ? {} : { runId }), package: selectedManifest() };
    const created = await dispatchValue<SkillCatalogDetail>(context, SKILL_LIFECYCLE_COMMAND_IDS.create, { input: input as unknown as JsonValue, idempotencyKey: command.idempotencyKey });
    setDetail(created);
    setMode("version");
    context.selection.select(EDITOR_SCOPE, `skill:${created.definition.id}`);
    return `Created ${created.definition.title} v${created.version.semanticVersion}`;
  });
  const createVersion = (): void => runAction("Create immutable Skill version", async (command) => {
    if (workspaceId === undefined || detail === undefined) throw new Error("Load a Skill and workspace before creating a version");
    const input = { workspaceId, ...(runId === undefined ? {} : { runId }), package: selectedManifest(), expectedRevision: detail.definition.revision };
    const created = await dispatchValue<SkillCatalogDetail>(context, SKILL_LIFECYCLE_COMMAND_IDS.createVersion, { skillId: detail.definition.id, input: input as unknown as JsonValue, idempotencyKey: command.idempotencyKey });
    setDetail(created);
    return `Created immutable version ${created.version.semanticVersion}`;
  });
  const changeStatus = (status: "enabled" | "disabled" | "deprecated"): void => runAction(`${title(status)} Skill`, async (command) => {
    if (workspaceId === undefined || detail === undefined) throw new Error("Load a Skill and workspace before changing status");
    const input = { workspaceId, ...(runId === undefined ? {} : { runId }), expectedRevision: detail.definition.revision };
    await dispatchValue<SkillDefinitionDetail>(context, SKILL_LIFECYCLE_COMMAND_IDS.setStatus, { skillId: detail.definition.id, status, input, idempotencyKey: command.idempotencyKey });
    const refreshed = await context.services.get("skills").get(detail.definition.id, workspaceId, runId);
    setDetail(refreshed);
    return `${refreshed.definition.title} is ${refreshed.definition.status}`;
  });
  const test = (): void => runAction("Test Skill", async (command) => {
    if (workspaceId === undefined || detail === undefined) throw new Error("Load a Skill and workspace before testing");
    const input = { workspaceId, ...(runId === undefined ? {} : { runId }), ...(suiteRef.trim() ? { suiteRef: suiteRef.trim() } : {}) };
    const evaluation = await dispatchValue<SkillEvaluationDetail>(context, SKILL_LIFECYCLE_COMMAND_IDS.test, { skillId: detail.definition.id, input, idempotencyKey: command.idempotencyKey });
    return `Evaluation ${evaluation.status} · ${evaluation.evidenceRefs.length} evidence reference(s)`;
  });
  const remove = (): void => runAction("Delete draft Skill", async (command) => {
    if (workspaceId === undefined || detail === undefined) throw new Error("Load a Skill and workspace before deleting");
    const input = { workspaceId, ...(runId === undefined ? {} : { runId }), expectedRevision: detail.definition.revision };
    const result = await dispatchValue<SkillDeleteDetail>(context, SKILL_LIFECYCLE_COMMAND_IDS.delete, { skillId: detail.definition.id, input, idempotencyKey: command.idempotencyKey });
    if (!result.deleted) throw new Error("Only draft Skills can be hard deleted; deprecate an active Skill first");
    close();
    return `Deleted ${result.skillId}`;
  });
  const clone = (): void => {
    if (detail === undefined) return;
    const manifest = { ...detail.version.manifest } as Record<string, unknown>;
    delete manifest.skill_id;
    manifest.name = `${detail.version.manifest.name}-copy`;
    manifest.title = `${detail.version.manifest.title} copy`;
    manifest.status = "draft";
    setManifestText(formatJson(manifest));
    setFilesText(formatJson(packageFiles(detail)));
    setMode("clone");
    setLoadState("Clone prepared locally. Review its explicit package, identity, provenance and version before creating it.");
  };
  const exportPackage = (): void => {
    if (detail === undefined) return;
    setExportText(formatJson({ manifest: detail.version.manifest, files: packageFiles(detail) }));
    context.accessibility.announce("Skill package export prepared");
  };

  const provenance = detail === undefined ? "uncompiled" : provenanceLabel(detail.version.provenance);
  const projectedSkill = catalog?.data?.skills.find((candidate) => candidate.id === detail?.definition.id);
  const collision = projectedSkill === undefined ? "not resolved" : projectedSkill.collision ? "collision · exact identity required" : "none";
  return (
    <EditorDialog title={detail?.definition.title ?? (mode === "import" ? "Import Skill package" : mode === "clone" ? "Clone Skill" : "Create Skill")} label="Skill editor" onClose={close}>
      <div className="wb-editor-summary" aria-label="Skill authority summary">
        <Status label="identity" value={detail?.definition.id ?? "new identity"} />
        <Status label="version" value={detail?.version.semanticVersion ?? "package supplied"} />
        <Status label="status" value={detail?.definition.status ?? "not registered"} />
        <Status label="scope" value={detail?.definition.scope ?? "manifest supplied"} />
        <Status label="provenance / trust" value={provenance} />
        <Status label="command collision" value={collision} />
        <Status label="content" value={detail?.version.contentHash ?? "not compiled"} />
      </div>
      <p className="wb-editor-note">{loadState} Command collisions remain resolver-owned; this editor never silently selects a colliding command.</p>
      <div className="wb-editor-toolbar" aria-label="Skill lifecycle actions">
        <button type="button" onClick={() => { setDetail(undefined); setMode("create"); setManifestText("{}"); setFilesText("{}"); }}>New</button>
        <button type="button" onClick={() => { setDetail(undefined); setMode("import"); setPackageText("{}"); }}>Import package</button>
        <button type="button" onClick={clone} disabled={detail === undefined}>Clone</button>
        <button type="button" onClick={exportPackage} disabled={detail === undefined}>Export</button>
        <button type="button" onClick={() => changeStatus(detail?.definition.status === "enabled" ? "disabled" : "enabled")} disabled={detail === undefined}>{detail?.definition.status === "enabled" ? "Disable" : "Enable"}</button>
        <button type="button" onClick={() => changeStatus("deprecated")} disabled={detail === undefined || detail.definition.status === "deprecated"}>Deprecate</button>
        <button type="button" onClick={remove} disabled={detail?.definition.status !== "draft"}>Delete draft</button>
      </div>
      <div className="wb-editor-body">
        {mode === "import" ? <LabeledEditor label="Declarative Skill package JSON" value={packageText} onChange={setPackageText} /> : <><LabeledEditor label="Skill manifest JSON" value={manifestText} onChange={setManifestText} /><LabeledEditor label="Skill package files JSON" value={filesText} onChange={setFilesText} /></>}
        <aside className="wb-editor-side" aria-label="Skill lifecycle command controls">
          <label>Evaluation suite reference<input value={suiteRef} onChange={(event) => setSuiteRef(event.target.value)} placeholder="Optional eval://…" /></label>
          <button type="button" onClick={test} disabled={detail === undefined}>Test current version</button>
          <button className="is-primary" type="button" onClick={detail !== undefined && mode === "version" ? createVersion : create}>{detail !== undefined && mode === "version" ? "Create immutable version" : mode === "import" ? "Import package" : mode === "clone" ? "Create clone" : "Create Skill"}</button>
          <ActionState feedback={feedback} />
          {exportText ? <LabeledEditor label="Exported package JSON" value={exportText} readOnly /> : null}
        </aside>
      </div>
    </EditorDialog>
  );
}

export function HookEditorWidget({ context }: { readonly context: WidgetContext }): ReactElement | null {
  const token = useSelection(context).lifecycleEditor;
  const hookId = token?.startsWith("hook:") ? token.slice("hook:".length) : undefined;
  const workspaceId = context.selection.current().workspaceId;
  const runId = context.selection.current().runId;
  const simulation = hookId === "simulate";
  const freshContext = () => formatJson({ workspaceId: workspaceId ?? "", ...(runId === undefined ? {} : { runId }), payload: {}, actorType: "operator", actorId: "user_local", correlationId: `desktop-hook-context-${runId ?? workspaceId ?? "unselected"}`, effectiveCapabilities: [] });
  const [detail, setDetail] = useState<HookRecordDetail>();
  const [manifestText, setManifestText] = useState("{}");
  const [contextText, setContextText] = useState(freshContext);
  const [loadState, setLoadState] = useState("Provide a manifest and typed invocation context; no default Hook is executed.");
  const [feedback, runAction] = useUserAction(context);

  useEffect(() => {
    if (hookId === undefined) return;
    setContextText(freshContext());
    if (hookId === "new" || hookId === "simulate") {
      setDetail(undefined);
      setManifestText("{}");
      setLoadState(hookId === "simulate" ? "Simulation requires the visible manifest and typed context below." : "Provide a manifest. Nothing registers until you choose Create Hook.");
      return;
    }
    setLoadState("Loading pinned Hook detail…");
    void context.services.get("hooks").get(hookId).then((loaded) => {
      setDetail(loaded);
      setManifestText(formatJson(loaded.manifest));
      setLoadState("Loaded immutable Hook version and compiler ordering metadata.");
    }).catch((error) => setLoadState(`Detail unavailable · ${errorMessage(error)}`));
  }, [context, hookId, runId, workspaceId]);

  if (hookId === undefined) return null;
  const close = () => context.selection.select(EDITOR_SCOPE, undefined);
  const draftScope = declaredHookScope(manifestText);
  const recordMutationUnavailable = detail !== undefined && detail.scope !== "workspace" ? HOOK_SYSTEM_AUTHORITY_UNAVAILABLE : undefined;
  const versionMutationUnavailable = recordMutationUnavailable
    ?? (draftScope !== undefined && draftScope !== "workspace" ? HOOK_SYSTEM_AUTHORITY_UNAVAILABLE : undefined);
  const createMutationUnavailable = draftScope !== undefined && draftScope !== "workspace"
    ? HOOK_SYSTEM_AUTHORITY_UNAVAILABLE
    : draftScope === "workspace" && workspaceId === undefined
      ? "Select an authoritative workspace before creating a workspace Hook"
      : undefined;
  const primaryMutationUnavailable = detail === undefined ? createMutationUnavailable : versionMutationUnavailable;
  const create = (): void => runAction("Create Hook", async (command) => {
    const manifest = parseHookManifest(manifestText);
    requireWorkspaceHookAuthority(manifest.scope);
    const scopedWorkspaceId = requireWorkspace(workspaceId);
    const created = await dispatchValue<HookRecordDetail>(context, HOOK_LIFECYCLE_COMMAND_IDS.create, { workspaceId: scopedWorkspaceId, manifest: manifest as unknown as JsonValue, idempotencyKey: command.idempotencyKey });
    setDetail(created);
    context.selection.select(EDITOR_SCOPE, `hook:${created.id}`);
    return `Created ${created.title} v${created.manifest.version}`;
  });
  const createVersion = (): void => runAction("Create immutable Hook version", async (command) => {
    if (detail === undefined) throw new Error("Load a Hook before creating a new version");
    const manifest = parseHookManifest(manifestText);
    requireWorkspaceHookAuthority(detail.scope);
    requireWorkspaceHookAuthority(manifest.scope);
    const created = await dispatchValue<HookRecordDetail>(context, HOOK_LIFECYCLE_COMMAND_IDS.createVersion, { hookId: detail.id, manifest: manifest as unknown as JsonValue, expectedRevision: detail.revision, idempotencyKey: command.idempotencyKey });
    setDetail(created);
    return `Created immutable version ${created.manifest.version}`;
  });
  const toggle = (): void => runAction(detail?.status === "enabled" ? "Disable Hook" : "Enable Hook", async (command) => {
    if (detail === undefined) throw new Error("Load a Hook before changing status");
    requireWorkspaceHookAuthority(detail.scope);
    await dispatchValue(context, HOOK_LIFECYCLE_COMMAND_IDS.setEnabled, { hookId: detail.id, enabled: detail.status !== "enabled", expectedRevision: detail.revision, idempotencyKey: command.idempotencyKey });
    const refreshed = await context.services.get("hooks").get(detail.id);
    setDetail(refreshed);
    return `${refreshed.title} is ${refreshed.status}`;
  });
  const deprecate = (): void => runAction("Deprecate Hook", async (command) => {
    if (detail === undefined) throw new Error("Load a Hook before deprecating it");
    requireWorkspaceHookAuthority(detail.scope);
    const deprecated = await dispatchValue<HookRecordDetail>(context, HOOK_LIFECYCLE_COMMAND_IDS.deprecate, { hookId: detail.id, expectedRevision: detail.revision, idempotencyKey: command.idempotencyKey });
    setDetail(deprecated);
    return `${deprecated.title} is deprecated; Hook DELETE is a soft lifecycle transition`;
  });
  const execute = (kind: "test" | "simulate"): void => runAction(`${title(kind)} Hook`, async (command) => {
    const invocation = parseHookContext(contextText);
    const result = kind === "simulate"
      ? await dispatchValue<HookExecutionResultDetail>(context, HOOK_LIFECYCLE_COMMAND_IDS.simulate, { manifest: parseHookManifest(manifestText) as unknown as JsonValue, context: invocation as unknown as JsonValue, idempotencyKey: command.idempotencyKey })
      : detail === undefined
        ? (() => { throw new Error("Load a registered Hook before testing it"); })()
        : await dispatchValue<HookExecutionResultDetail>(context, HOOK_LIFECYCLE_COMMAND_IDS.test, { hookId: detail.id, context: invocation as unknown as JsonValue, idempotencyKey: command.idempotencyKey });
    return `${title(kind)} decision ${result.decision}${result.reason ? ` · ${result.reason}` : ""}`;
  });

  return (
    <EditorDialog title={simulation ? "Simulate Hook manifest" : detail?.title ?? "Create Hook"} label="Hook editor" onClose={close}>
      <div className="wb-editor-summary" aria-label="Hook authority summary">
        <Status label="identity" value={detail?.id ?? "unregistered manifest"} />
        <Status label="version" value={detail?.manifest.version ?? "manifest supplied"} />
        <Status label="status" value={detail?.status ?? "not registered"} />
        <Status label="scope" value={detail?.scope ?? draftScope ?? "manifest supplied"} />
        <Status label="trust" value={detail?.trustClass ?? "compiler decides"} />
        <Status label="ordering" value={detail === undefined ? "compiler decides" : `${detail.orderingClass}:${detail.manifest.priority ?? 100}`} />
        <Status label="content" value={detail?.contentHash ?? "not compiled"} />
      </div>
      <p className="wb-editor-note">{loadState} Reorder remains explicitly unavailable because ordering is compiler-owned.{recordMutationUnavailable ?? createMutationUnavailable ? <span role="status"> {recordMutationUnavailable ?? createMutationUnavailable}. Test and simulation remain available only with a user-provided typed context containing a real workspace.</span> : null}</p>
      <div className="wb-editor-toolbar" aria-label="Hook lifecycle actions">
        <button type="button" onClick={() => openHookEditor(context)}>New</button>
        <button type="button" onClick={() => openHookEditor(context, undefined, true)}>Simulate manifest</button>
        <button type="button" onClick={toggle} disabled={detail === undefined || recordMutationUnavailable !== undefined} title={recordMutationUnavailable}>{detail?.status === "enabled" ? "Disable" : "Enable"}</button>
        <button type="button" onClick={deprecate} disabled={detail === undefined || detail.status === "deprecated" || recordMutationUnavailable !== undefined} title={recordMutationUnavailable}>Deprecate / delete</button>
        <button type="button" disabled title="Hook ordering is compiler-owned">Reorder unavailable</button>
      </div>
      <div className="wb-editor-body is-hook">
        <LabeledEditor label="Hook manifest JSON" value={manifestText} onChange={setManifestText} />
        <LabeledEditor label="Typed Hook invocation context JSON" value={contextText} onChange={setContextText} />
        <aside className="wb-editor-side" aria-label="Hook lifecycle command controls">
          <button type="button" onClick={() => execute("test")} disabled={detail === undefined}>Test registered Hook</button>
          <button type="button" onClick={() => execute("simulate")}>Simulate visible manifest</button>
          <button className="is-primary" type="button" onClick={detail === undefined ? create : createVersion} disabled={primaryMutationUnavailable !== undefined} title={primaryMutationUnavailable}>{detail === undefined ? "Create Hook" : "Create immutable version"}</button>
          <ActionState feedback={feedback} />
        </aside>
      </div>
    </EditorDialog>
  );
}

function EditorDialog({ title: dialogTitle, label, onClose, children }: { readonly title: string; readonly label: string; readonly onClose: () => void; readonly children: ReactNode }): ReactElement {
  const dialog = useRef<HTMLElement>(null);
  useEffect(() => { dialog.current?.focus(); }, []);
  return <div className="wb-resource-editor-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}><section ref={dialog} className="wb-resource-editor" role="dialog" aria-modal="true" aria-label={label} tabIndex={-1} data-keyboard-dismiss="Escape" onKeyDown={(event) => { if (event.key === "Escape") { event.preventDefault(); onClose(); } }}><header><div><small>Platform contract editor</small><h2>{dialogTitle}</h2></div><button type="button" aria-label={`Close ${label}`} onClick={onClose}>×</button></header>{children}</section></div>;
}

function LabeledEditor({ label, value, onChange, readOnly = false }: { readonly label: string; readonly value: string; readonly onChange?: (value: string) => void; readonly readOnly?: boolean }): ReactElement {
  return <label className="wb-json-editor"><span>{label}</span><textarea aria-label={label} value={value} onChange={(event) => onChange?.(event.target.value)} readOnly={readOnly} spellCheck={false} /></label>;
}

function Status({ label, value }: { readonly label: string; readonly value: string }): ReactElement {
  return <span><small>{label}</small><b title={value}>{value}</b></span>;
}

function ActionState({ feedback }: { readonly feedback: ActionFeedback }): ReactElement {
  return <div className={`wb-editor-action-state is-${feedback.state}`} role={feedback.state === "failed" ? "alert" : "status"}><span>{feedback.message}</span>{feedback.state === "failed" ? <button type="button" onClick={feedback.retry}>Retry same action</button> : null}</div>;
}

async function dispatchValue<T>(context: WidgetContext, type: string, payload: Readonly<Record<string, JsonValue>>): Promise<T> {
  const outcome = await context.dispatch({ type, payload });
  if ("message" in outcome) throw new Error(outcome.message);
  if (outcome.value === undefined) throw new Error(`${type} completed without a lifecycle result`);
  return outcome.value as unknown as T;
}

function useUserAction(context: WidgetContext): readonly [ActionFeedback, (label: string, work: (command: UserActionCommand) => Promise<string>) => void] {
  const [feedback, setFeedback] = useState<ActionFeedback>({ state: "idle", message: "No lifecycle command submitted." });
  const start = (label: string, work: (command: UserActionCommand) => Promise<string>): void => {
    const command = Object.freeze({ idempotencyKey: `desktop-${slug(label)}-${crypto.randomUUID()}` });
    const execute = (): void => {
      setFeedback({ state: "running", message: `${label}…` });
      void work(command).then((message) => {
        setFeedback({ state: "succeeded", message });
        context.accessibility.announce(message);
        context.notifications.show({ title: label, body: message, severity: "success" });
      }).catch((error) => {
        const message = `${label} failed · ${errorMessage(error)}`;
        setFeedback({ state: "failed", message, retry: execute });
        context.accessibility.announce(message, "assertive");
      });
    };
    execute();
  };
  return [feedback, start] as const;
}

function parseSkillPackage(value: string): SkillPackageDocument {
  const parsed = parseObject(value, "Skill package");
  if (!isRecord(parsed.manifest)) throw new Error("Skill package.manifest must be an object");
  if (!isRecord(parsed.files)) throw new Error("Skill package.files must be an object");
  return Object.freeze({ manifest: validateSkillManifest(parsed.manifest), files: validateStringMap(parsed.files) });
}

function parseSkillManifest(value: string): SkillManifestDocument { return validateSkillManifest(parseObject(value, "Skill manifest")); }
function validateSkillManifest(value: Record<string, unknown>): SkillManifestDocument {
  for (const field of ["name", "title", "description", "version", "command", "scope", "owner", "status"] as const) if (typeof value[field] !== "string") throw new Error(`Skill manifest.${field} must be a string`);
  if (!isRecord(value.execution) || !["inline", "delegate", "workflow"].includes(String(value.execution.mode))) throw new Error("Skill manifest.execution.mode is invalid");
  if (!isRecord(value.instructions) || typeof value.instructions.entrypoint !== "string") throw new Error("Skill manifest.instructions.entrypoint is required");
  if (!isRecord(value.capability_policy) || !Array.isArray(value.capability_policy.required)) throw new Error("Skill manifest.capability_policy.required must be an array");
  if (!(isRecord(value.arguments_schema) || typeof value.arguments_schema === "string")) throw new Error("Skill manifest.arguments_schema must be an object or package path");
  if (!(isRecord(value.result_schema) || typeof value.result_schema === "string")) throw new Error("Skill manifest.result_schema must be an object or package path");
  if (!isRecord(value.provenance) || Object.keys(value.provenance).length === 0) throw new Error("Skill manifest.provenance must be a non-empty object");
  return value as unknown as SkillManifestDocument;
}

function parseStringMap(value: string): Readonly<Record<string, string>> { return validateStringMap(parseObject(value, "Package files")); }
function validateStringMap(value: Record<string, unknown>): Readonly<Record<string, string>> {
  for (const [path, content] of Object.entries(value)) if (!path || typeof content !== "string") throw new Error("Package files must map non-empty paths to UTF-8 strings");
  return value as Readonly<Record<string, string>>;
}

function parseHookManifest(value: string): HookManifestDocument {
  const parsed = parseObject(value, "Hook manifest");
  for (const field of ["hook_id", "name", "title", "version", "lifecycle_point", "kind", "scope", "status", "failure_policy"] as const) if (typeof parsed[field] !== "string") throw new Error(`Hook manifest.${field} must be a string`);
  if (!(HOOK_LIFECYCLE_POINTS as readonly string[]).includes(String(parsed.lifecycle_point))) throw new Error("Hook manifest.lifecycle_point is not canonical");
  if (!isRecord(parsed.execution) || !["builtin", "service", "sandboxed"].includes(String(parsed.execution.mode)) || typeof parsed.execution.handler_ref !== "string") throw new Error("Hook manifest.execution requires a canonical mode and handler_ref");
  if (!isRecord(parsed.input_schema) || !isRecord(parsed.output_schema)) throw new Error("Hook input_schema and output_schema must be objects");
  return parsed as unknown as HookManifestDocument;
}

function declaredHookScope(value: string): HookScope | undefined {
  try {
    const parsed: unknown = JSON.parse(value);
    if (!isRecord(parsed)) return undefined;
    return parsed.scope === "system" || parsed.scope === "user" || parsed.scope === "workspace" ? parsed.scope : undefined;
  } catch {
    return undefined;
  }
}

function parseHookContext(value: string): HookInvocationContextInput {
  const parsed = parseObject(value, "Hook context");
  if (typeof parsed.workspaceId !== "string" || !parsed.workspaceId.trim()) throw new Error("Hook context.workspaceId is required");
  if (!isRecord(parsed.payload)) throw new Error("Hook context.payload must be an object");
  if (typeof parsed.correlationId !== "string" || !parsed.correlationId.trim()) throw new Error("Hook context.correlationId is required");
  if (parsed.actorType !== undefined && !["operator", "agent", "system", "service"].includes(String(parsed.actorType))) throw new Error("Hook context.actorType is invalid");
  return parsed as unknown as HookInvocationContextInput;
}

function parseObject(value: string, label: string): Record<string, unknown> {
  let parsed: unknown;
  try { parsed = JSON.parse(value); } catch (error) { throw new Error(`${label} is not valid JSON: ${errorMessage(error)}`); }
  if (!isRecord(parsed)) throw new Error(`${label} must be a JSON object`);
  return parsed;
}

function packageFiles(detail: SkillCatalogDetail): Readonly<Record<string, string>> {
  return Object.freeze({ [detail.version.manifest.instructions.entrypoint]: detail.version.compiled.instructionText, ...detail.version.compiled.modules });
}

function provenanceLabel(provenance: JsonObject): string {
  const source = typeof provenance.source === "string" ? provenance.source : "declared";
  const trust = typeof provenance.trust === "string" ? provenance.trust : typeof provenance.signer === "string" ? `signed:${provenance.signer}` : "signature unreported";
  return `${source} · ${trust}`;
}

function requireWorkspace(value: string | undefined): string { if (value === undefined || !value.trim()) throw new Error("Select an authoritative workspace"); return value; }
function requireWorkspaceHookAuthority(scope: HookScope): void { if (scope !== "workspace") throw new Error(HOOK_SYSTEM_AUTHORITY_UNAVAILABLE); }
function formatJson(value: unknown): string { return JSON.stringify(value, null, 2); }
function errorMessage(error: unknown): string { return error instanceof Error ? error.message : "Unknown lifecycle error"; }
function slug(value: string): string { return value.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, ""); }
function title(value: string): string { return value[0]?.toUpperCase() + value.slice(1); }
function isRecord(value: unknown): value is Record<string, unknown> { return value !== null && typeof value === "object" && !Array.isArray(value); }

export const RESOURCE_EDITOR_SELECTION_SCOPE = EDITOR_SCOPE;
