import {
  assertBoundedJsonValue,
  cloneFrozenJsonValue,
  type AccessibilityService,
  type CommandPaletteService,
  type NotificationMessage,
  type NotificationService,
  type PaletteItem,
  type PersistedWidgetState,
  type TelemetryService,
  type ThemeService,
  type ThemeSnapshot,
  type WidgetLocalStateStore,
} from "@punty/widget-runtime";
import type {
  JsonValue,
  NavigationService,
  NavigationTarget,
  SelectionService,
  SelectionSnapshot,
} from "@punty/app-contracts";

export class WorkbenchSelection implements SelectionService {
  #snapshot: SelectionSnapshot;
  readonly #listeners = new Set<(selection: SelectionSnapshot) => void>();

  constructor(initial: SelectionSnapshot = {}) {
    this.#snapshot = Object.freeze({ ...initial });
  }

  current(): SelectionSnapshot { return this.#snapshot; }

  select(scope: string, id: string | undefined): void {
    this.#snapshot = Object.freeze({ ...this.#snapshot, [scope]: id });
    for (const listener of this.#listeners) listener(this.#snapshot);
  }

  subscribe(listener: (selection: SelectionSnapshot) => void): () => void {
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  }
}

export class WorkbenchPalette implements CommandPaletteService {
  #state: { readonly open: boolean; readonly input: string } = Object.freeze({ open: false, input: "" });
  #items: readonly PaletteItem[] = Object.freeze([]);
  readonly #listeners = new Set<() => void>();

  setItems(items: readonly PaletteItem[]): void {
    this.#items = Object.freeze([...items]);
    this.#emit();
  }

  search(input: string): readonly PaletteItem[] {
    const terms = input.toLowerCase().trim().split(/\s+/).filter(Boolean);
    if (terms.length === 0) return this.#items;
    return Object.freeze(this.#items.filter((item) => {
      const haystack = [item.title, item.description ?? "", ...(item.keywords ?? [])].join(" ").toLowerCase();
      return terms.every((term) => haystack.includes(term));
    }));
  }

  open(input = ""): void {
    this.#state = Object.freeze({ open: true, input });
    this.#emit();
  }

  close(): void {
    this.#state = Object.freeze({ ...this.#state, open: false });
    this.#emit();
  }

  current(): { readonly open: boolean; readonly input: string } { return this.#state; }

  subscribe(listener: () => void): () => void {
    this.#listeners.add(listener);
    return () => this.#listeners.delete(listener);
  }

  #emit(): void { for (const listener of this.#listeners) listener(); }
}

const DEFAULT_WIDGET_STATE_NAMESPACE = "punty.widget-state.v1";
const DEFAULT_WIDGET_STATE_MAX_BYTES = 1024 * 1024;
const DEFAULT_WIDGET_STATE_MAX_ENTRIES = 256;
const MAX_STATE_ID_BYTES = 512;
const MAX_STATE_VERSION_BYTES = 128;

export interface WorkbenchKeyValueStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export interface WorkbenchLocalStateStoreOptions {
  /** Defaults to browser/Electron renderer localStorage; null forces the fallback. */
  readonly storage?: WorkbenchKeyValueStorage | null;
  /** Injectable synchronous fallback, useful when browser storage is unavailable. */
  readonly fallback?: WorkbenchKeyValueStorage;
  readonly namespace?: string;
  readonly maxBytes?: number;
  readonly maxEntries?: number;
}

export class WorkbenchLocalStateStoreError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "WorkbenchLocalStateStoreError";
  }
}

export class MemoryWorkbenchKeyValueStorage implements WorkbenchKeyValueStorage {
  readonly #values = new Map<string, string>();

  getItem(key: string): string | null { return this.#values.get(key) ?? null; }
  setItem(key: string, value: string): void { this.#values.set(key, value); }
}

interface WorkbenchStateDocument {
  readonly schemaVersion: 1;
  readonly states: Readonly<Record<string, PersistedWidgetState>>;
}

export class WorkbenchLocalStateStore implements WidgetLocalStateStore {
  readonly #storage: WorkbenchKeyValueStorage | undefined;
  readonly #fallback: WorkbenchKeyValueStorage;
  readonly #namespace: string;
  readonly #maxBytes: number;
  readonly #maxEntries: number;

  constructor(options: WorkbenchLocalStateStoreOptions = {}) {
    const namespace = options.namespace ?? DEFAULT_WIDGET_STATE_NAMESPACE;
    if (!/^[a-zA-Z0-9._:-]{1,128}$/.test(namespace)) {
      throw new WorkbenchLocalStateStoreError("Widget-state namespace is invalid");
    }
    this.#namespace = namespace;
    this.#storage = options.storage === undefined ? defaultBrowserStorage() : options.storage ?? undefined;
    this.#fallback = options.fallback ?? new MemoryWorkbenchKeyValueStorage();
    this.#maxBytes = boundedInteger(options.maxBytes, DEFAULT_WIDGET_STATE_MAX_BYTES, "maxBytes");
    this.#maxEntries = boundedInteger(options.maxEntries, DEFAULT_WIDGET_STATE_MAX_ENTRIES, "maxEntries");
  }

  load(instanceId: string): PersistedWidgetState | undefined {
    assertStateIdentifier(instanceId, "instance id", MAX_STATE_ID_BYTES);
    const document = this.#readDocument();
    const state = Object.hasOwn(document.states, instanceId) ? document.states[instanceId] : undefined;
    return state === undefined ? undefined : clonePersistedState(state, instanceId);
  }

  save(state: PersistedWidgetState): void {
    const normalized = clonePersistedState(state, state.instanceId);
    const current = this.#readDocument();
    const replacing = Object.hasOwn(current.states, normalized.instanceId);
    if (!replacing && Object.keys(current.states).length >= this.#maxEntries) {
      throw new WorkbenchLocalStateStoreError(`Widget-state entry count exceeds ${this.#maxEntries}`);
    }
    const document: WorkbenchStateDocument = Object.freeze({
      schemaVersion: 1,
      states: Object.freeze({ ...current.states, [normalized.instanceId]: normalized }),
    });
    const encoded = encodeDocument(document, this.#maxBytes);
    let persisted = false;
    try {
      this.#fallback.setItem(this.#namespace, encoded);
      persisted = true;
    } catch {
      // The primary renderer store can still provide durability.
    }
    if (this.#storage !== undefined) {
      try {
        this.#storage.setItem(this.#namespace, encoded);
        persisted = true;
      } catch {
        // The synchronized fallback already owns the latest valid document.
      }
    }
    if (!persisted) throw new WorkbenchLocalStateStoreError("Widget state could not be persisted");
  }

  #readDocument(): WorkbenchStateDocument {
    const primary = readStoredDocument(
      this.#storage,
      this.#namespace,
      this.#maxBytes,
      this.#maxEntries,
    );
    if (primary.document !== undefined) return primary.document;

    const fallback = readStoredDocument(
      this.#fallback,
      this.#namespace,
      this.#maxBytes,
      this.#maxEntries,
    );
    const recovered = fallback.document ?? emptyStateDocument();
    if (primary.invalid || fallback.invalid || primary.missing || fallback.missing) {
      this.#repairDocument(recovered);
    }
    return recovered;
  }

  #repairDocument(document: WorkbenchStateDocument): void {
    const encoded = encodeDocument(document, this.#maxBytes);
    try {
      this.#fallback.setItem(this.#namespace, encoded);
    } catch {
      // A valid primary store is sufficient for recovery.
    }
    if (this.#storage !== undefined) {
      try {
        this.#storage.setItem(this.#namespace, encoded);
      } catch {
        // Keep serving the recovered in-memory or injected fallback document.
      }
    }
  }
}

interface StoredDocumentRead {
  readonly document?: WorkbenchStateDocument;
  readonly invalid: boolean;
  readonly missing: boolean;
}

function readStoredDocument(
  storage: WorkbenchKeyValueStorage | undefined,
  namespace: string,
  maxBytes: number,
  maxEntries: number,
): StoredDocumentRead {
  if (storage === undefined) return Object.freeze({ invalid: false, missing: true });
  let encoded: string | null;
  try {
    encoded = storage.getItem(namespace);
  } catch {
    return Object.freeze({ invalid: true, missing: true });
  }
  if (encoded === null) return Object.freeze({ invalid: false, missing: true });
  try {
    return Object.freeze({
      document: decodeDocument(encoded, maxBytes, maxEntries),
      invalid: false,
      missing: false,
    });
  } catch {
    return Object.freeze({ invalid: true, missing: false });
  }
}

function defaultBrowserStorage(): WorkbenchKeyValueStorage | undefined {
  try {
    return typeof globalThis.localStorage === "object" ? globalThis.localStorage : undefined;
  } catch {
    return undefined;
  }
}

function boundedInteger(value: number | undefined, fallback: number, name: string): number {
  const resolved = value ?? fallback;
  if (!Number.isSafeInteger(resolved) || resolved < 1 || resolved > DEFAULT_WIDGET_STATE_MAX_BYTES) {
    throw new WorkbenchLocalStateStoreError(`${name} must be a positive bounded integer`);
  }
  return resolved;
}

function emptyStateDocument(): WorkbenchStateDocument {
  return Object.freeze({ schemaVersion: 1, states: Object.freeze({}) });
}

function encodeDocument(document: WorkbenchStateDocument, maxBytes: number): string {
  const encoded = JSON.stringify(document);
  if (new TextEncoder().encode(encoded).byteLength > maxBytes) {
    throw new WorkbenchLocalStateStoreError(`Widget-state document exceeds ${maxBytes} encoded bytes`);
  }
  return encoded;
}

function decodeDocument(encoded: string, maxBytes: number, maxEntries: number): WorkbenchStateDocument {
  if (new TextEncoder().encode(encoded).byteLength > maxBytes) {
    throw new WorkbenchLocalStateStoreError(`Persisted widget-state document exceeds ${maxBytes} encoded bytes`);
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(encoded) as unknown;
  } catch {
    throw new WorkbenchLocalStateStoreError("Persisted widget-state document is not valid JSON");
  }
  assertBoundedJsonValue(parsed, "Persisted workbench widget state");
  if (!isPlainRecord(parsed) || parsed.schemaVersion !== 1 || !isPlainRecord(parsed.states)) {
    throw new WorkbenchLocalStateStoreError("Persisted widget-state document has an invalid envelope");
  }
  if (Object.keys(parsed).some((key) => key !== "schemaVersion" && key !== "states")) {
    throw new WorkbenchLocalStateStoreError("Persisted widget-state document has unexpected fields");
  }
  const entries = Object.entries(parsed.states);
  if (entries.length > maxEntries) {
    throw new WorkbenchLocalStateStoreError(`Persisted widget-state entry count exceeds ${maxEntries}`);
  }
  const states = Object.create(null) as Record<string, PersistedWidgetState>;
  for (const [instanceId, value] of entries) {
    states[instanceId] = clonePersistedState(value, instanceId);
  }
  return Object.freeze({ schemaVersion: 1, states: Object.freeze(states) });
}

function clonePersistedState(value: unknown, expectedInstanceId: string): PersistedWidgetState {
  if (!isPlainRecord(value)) {
    throw new WorkbenchLocalStateStoreError("Persisted widget state must be an object");
  }
  if (Object.keys(value).some((key) => !["instanceId", "value", "widgetId", "widgetVersion"].includes(key))) {
    throw new WorkbenchLocalStateStoreError("Persisted widget state has unexpected fields");
  }
  assertStateIdentifier(value.instanceId, "instance id", MAX_STATE_ID_BYTES);
  assertStateIdentifier(value.widgetId, "widget id", MAX_STATE_ID_BYTES);
  assertStateIdentifier(value.widgetVersion, "widget version", MAX_STATE_VERSION_BYTES);
  if (value.instanceId !== expectedInstanceId) {
    throw new WorkbenchLocalStateStoreError("Persisted widget-state key does not match its instance id");
  }
  const stateValue = Object.hasOwn(value, "value")
    ? cloneFrozenJsonValue(value.value as JsonValue, `Widget ${value.widgetId} persisted state`)
    : undefined;
  return Object.freeze({
    widgetId: value.widgetId,
    widgetVersion: value.widgetVersion,
    instanceId: value.instanceId,
    ...(stateValue === undefined ? {} : { value: stateValue }),
  });
}

function assertStateIdentifier(value: unknown, label: string, maxBytes: number): asserts value is string {
  if (
    typeof value !== "string"
    || !value.trim()
    || new TextEncoder().encode(value).byteLength > maxBytes
  ) {
    throw new WorkbenchLocalStateStoreError(`Widget-state ${label} is invalid`);
  }
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return false;
  const prototype = Object.getPrototypeOf(value) as unknown;
  return prototype === Object.prototype || prototype === null;
}

export class WorkbenchNavigation implements NavigationService {
  readonly history: NavigationTarget[] = [];
  navigate(target: NavigationTarget): void { this.history.push(Object.freeze({ ...target })); }
  back(): void { this.history.pop(); }
}

export class WorkbenchNotifications implements NotificationService {
  readonly messages: NotificationMessage[] = [];
  readonly #listeners = new Set<() => void>();
  show(message: NotificationMessage): void {
    this.messages.push(Object.freeze({ ...message }));
    for (const listener of this.#listeners) listener();
  }
  subscribe(listener: () => void): () => void { this.#listeners.add(listener); return () => this.#listeners.delete(listener); }
}

export class WorkbenchTelemetry implements TelemetryService {
  readonly records: { readonly name: string; readonly attributes?: Readonly<Record<string, JsonValue>> }[] = [];
  record(name: string, attributes?: Readonly<Record<string, JsonValue>>): void {
    this.records.push(Object.freeze({ name, ...(attributes === undefined ? {} : { attributes }) }));
  }
}

export function createAccessibilityService(): AccessibilityService {
  return Object.freeze({
    announce(message: string): void {
      if (typeof document === "undefined") return;
      const region = document.querySelector<HTMLElement>("#workbench-announcer");
      if (region !== null) region.textContent = message;
    },
    stableId(localId: string): string { return `ah-${localId.replace(/[^a-zA-Z0-9_-]/g, "-")}`; },
  });
}

export function createThemeService(): ThemeService {
  const snapshot: ThemeSnapshot = Object.freeze({ id: "lumen-slate", version: "1.0.0", mode: "dark", tokens: Object.freeze({}) });
  return Object.freeze({ current: () => snapshot, subscribe: () => () => undefined });
}
