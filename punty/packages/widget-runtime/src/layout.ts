import type { JsonValue, ProjectionHealth, ProjectionKey } from "@punty/app-contracts";
import { assertBoundedJsonValue, cloneFrozenJsonValue } from "./schema.ts";

export const CURRENT_LAYOUT_SCHEMA_VERSION = 2 as const;

interface LayoutNodeBase {
  readonly id: string;
  readonly size?: number;
  readonly minSize?: number;
}

export interface SplitLayoutNode extends LayoutNodeBase {
  readonly type: "split";
  readonly direction: "horizontal" | "vertical";
  readonly children: readonly LayoutNode[];
}

export interface StackLayoutNode extends LayoutNodeBase {
  readonly type: "stack";
  readonly direction?: "horizontal" | "vertical";
  readonly children: readonly LayoutNode[];
}

export interface LayoutTab {
  readonly id: string;
  readonly title: string;
  readonly node: LayoutNode;
}

export interface TabsLayoutNode extends LayoutNodeBase {
  readonly type: "tabs";
  readonly tabs: readonly LayoutTab[];
  readonly defaultActiveTabId?: string;
}

export interface WidgetLayoutNode extends LayoutNodeBase {
  readonly type: "widget";
  readonly widgetId: string;
  readonly instanceId: string;
  readonly settings?: JsonValue;
}

export interface OverlaySlotLayoutNode extends LayoutNodeBase {
  readonly type: "overlay-slot";
  readonly slotId: string;
  readonly base: LayoutNode;
  readonly overlays: readonly LayoutNode[];
}

export type LayoutCondition =
  | { readonly kind: "feature-flag"; readonly flag: string; readonly equals?: boolean }
  | {
      readonly kind: "projection-health";
      readonly projection: ProjectionKey;
      readonly oneOf: readonly ProjectionHealth[];
    }
  | { readonly kind: "capability"; readonly capability: string }
  | { readonly kind: "viewport-min"; readonly width?: number; readonly height?: number }
  | { readonly kind: "all"; readonly conditions: readonly LayoutCondition[] }
  | { readonly kind: "any"; readonly conditions: readonly LayoutCondition[] }
  | { readonly kind: "not"; readonly condition: LayoutCondition };

export interface ConditionalLayoutNode extends LayoutNodeBase {
  readonly type: "conditional";
  readonly condition: LayoutCondition;
  readonly whenTrue: LayoutNode;
  readonly whenFalse?: LayoutNode;
}

export type LayoutNode =
  | SplitLayoutNode
  | StackLayoutNode
  | TabsLayoutNode
  | WidgetLayoutNode
  | OverlaySlotLayoutNode
  | ConditionalLayoutNode;

export interface LayoutManifest {
  readonly schemaVersion: typeof CURRENT_LAYOUT_SCHEMA_VERSION;
  readonly layoutId: string;
  readonly presetVersion: string;
  readonly root: LayoutNode;
}

export interface LayoutEnvironment {
  readonly featureFlags: Readonly<Record<string, boolean>>;
  readonly projectionHealth: Readonly<Record<ProjectionKey, ProjectionHealth>>;
  readonly capabilities: ReadonlySet<string>;
  readonly viewport: { readonly width: number; readonly height: number };
}

export interface LayoutValidationIssue {
  readonly path: string;
  readonly code: string;
  readonly message: string;
}

export class LayoutValidationError extends Error {
  readonly issues: readonly LayoutValidationIssue[];

  constructor(issues: readonly LayoutValidationIssue[]) {
    super(issues.map((issue) => `${issue.path}: ${issue.message}`).join("; "));
    this.name = "LayoutValidationError";
    this.issues = Object.freeze([...issues]);
  }
}

export interface LayoutSchemaMigration {
  readonly id: string;
  readonly from: number;
  readonly to: number;
  migrate(input: unknown): unknown;
}

export interface LayoutMigrationResult {
  readonly manifest: LayoutManifest;
  readonly appliedMigrations: readonly string[];
}

export class LayoutMigrationRegistry {
  readonly #migrations = new Map<number, LayoutSchemaMigration>();

  register(migration: LayoutSchemaMigration): void {
    if (migration.to !== migration.from + 1) {
      throw new Error(`Layout migration ${migration.id} must advance exactly one schema version`);
    }
    if (this.#migrations.has(migration.from)) {
      throw new Error(`Layout migration already registered from schema ${migration.from}`);
    }
    this.#migrations.set(migration.from, migration);
  }

  migrate(input: unknown): LayoutMigrationResult {
    let value = input;
    let version = detectSchemaVersion(value);
    const appliedMigrations: string[] = [];
    while (version < CURRENT_LAYOUT_SCHEMA_VERSION) {
      const migration = this.#migrations.get(version);
      if (migration === undefined) {
        throw new Error(`No layout migration registered from schema ${version}`);
      }
      value = migration.migrate(value);
      version = migration.to;
      appliedMigrations.push(migration.id);
    }
    if (version > CURRENT_LAYOUT_SCHEMA_VERSION) {
      throw new Error(
        `Layout schema ${version} is newer than supported schema ${CURRENT_LAYOUT_SCHEMA_VERSION}`,
      );
    }
    const manifest = parseCurrentManifest(value);
    assertValidLayout(manifest);
    return Object.freeze({ manifest, appliedMigrations: Object.freeze(appliedMigrations) });
  }
}

export function createDefaultLayoutMigrationRegistry(): LayoutMigrationRegistry {
  const registry = new LayoutMigrationRegistry();
  registry.register({
    id: "layout-schema-1-to-2",
    from: 1,
    to: 2,
    migrate: migrateSchemaOneToTwo,
  });
  return registry;
}

export function migrateLayout(input: unknown): LayoutMigrationResult {
  return createDefaultLayoutMigrationRegistry().migrate(input);
}

export function validateLayout(manifest: LayoutManifest): readonly LayoutValidationIssue[] {
  const issues: LayoutValidationIssue[] = [];
  const ids = new Set<string>();
  if (!manifest.layoutId.trim()) {
    issues.push(issue("layoutId", "layout.id.empty", "Layout id cannot be empty"));
  }
  if (!manifest.presetVersion.trim()) {
    issues.push(issue("presetVersion", "layout.version.empty", "Preset version cannot be empty"));
  }
  validateNode(manifest.root, "root", issues, ids);
  return Object.freeze(issues);
}

export function assertValidLayout(manifest: LayoutManifest): void {
  const issues = validateLayout(manifest);
  if (issues.length > 0) {
    throw new LayoutValidationError(issues);
  }
}

export function evaluateLayoutCondition(
  condition: LayoutCondition,
  environment: LayoutEnvironment,
): boolean {
  switch (condition.kind) {
    case "feature-flag":
      return (environment.featureFlags[condition.flag] ?? false) === (condition.equals ?? true);
    case "projection-health":
      return condition.oneOf.includes(environment.projectionHealth[condition.projection] ?? "loading");
    case "capability":
      return environment.capabilities.has(condition.capability);
    case "viewport-min":
      return (
        environment.viewport.width >= (condition.width ?? 0) &&
        environment.viewport.height >= (condition.height ?? 0)
      );
    case "all":
      return condition.conditions.every((item) => evaluateLayoutCondition(item, environment));
    case "any":
      return condition.conditions.some((item) => evaluateLayoutCondition(item, environment));
    case "not":
      return !evaluateLayoutCondition(condition.condition, environment);
  }
}

function validateNode(
  node: LayoutNode,
  path: string,
  issues: LayoutValidationIssue[],
  ids: Set<string>,
): void {
  if (!node.id.trim()) {
    issues.push(issue(`${path}.id`, "layout.node.id.empty", "Node id cannot be empty"));
  } else if (ids.has(node.id)) {
    issues.push(issue(`${path}.id`, "layout.node.id.duplicate", `Duplicate node id ${node.id}`));
  } else {
    ids.add(node.id);
  }
  if (node.size !== undefined && (!Number.isFinite(node.size) || node.size <= 0)) {
    issues.push(issue(`${path}.size`, "layout.node.size.invalid", "Size must be greater than zero"));
  }
  if (node.minSize !== undefined && (!Number.isFinite(node.minSize) || node.minSize < 0)) {
    issues.push(issue(`${path}.minSize`, "layout.node.min-size.invalid", "Minimum size cannot be negative"));
  }

  switch (node.type) {
    case "split":
    case "stack":
      if (node.children.length === 0) {
        issues.push(issue(`${path}.children`, "layout.children.empty", `${node.type} requires children`));
      }
      node.children.forEach((child, index) => validateNode(child, `${path}.children[${index}]`, issues, ids));
      break;
    case "tabs": {
      if (node.tabs.length === 0) {
        issues.push(issue(`${path}.tabs`, "layout.tabs.empty", "Tabs requires at least one tab"));
      }
      const tabIds = new Set<string>();
      node.tabs.forEach((tab, index) => {
        if (!tab.id.trim() || tabIds.has(tab.id)) {
          issues.push(issue(`${path}.tabs[${index}].id`, "layout.tab.id.invalid", "Tab ids must be non-empty and unique"));
        }
        tabIds.add(tab.id);
        validateNode(tab.node, `${path}.tabs[${index}].node`, issues, ids);
      });
      if (node.defaultActiveTabId !== undefined && !tabIds.has(node.defaultActiveTabId)) {
        issues.push(issue(`${path}.defaultActiveTabId`, "layout.tabs.default.missing", "Default tab is not registered"));
      }
      break;
    }
    case "widget":
      if (!node.widgetId.trim() || !node.instanceId.trim()) {
        issues.push(issue(path, "layout.widget.invalid", "Widget id and instance id are required"));
      }
      if (node.settings !== undefined) {
        try {
          assertBoundedJsonValue(node.settings, `${path}.settings`);
        } catch (error) {
          issues.push(issue(
            `${path}.settings`,
            "layout.widget.settings.invalid",
            error instanceof Error ? error.message : "Widget settings are invalid",
          ));
        }
      }
      break;
    case "overlay-slot":
      if (!node.slotId.trim()) {
        issues.push(issue(`${path}.slotId`, "layout.overlay.slot.empty", "Overlay slot id cannot be empty"));
      }
      validateNode(node.base, `${path}.base`, issues, ids);
      node.overlays.forEach((overlay, index) => validateNode(overlay, `${path}.overlays[${index}]`, issues, ids));
      break;
    case "conditional":
      validateCondition(node.condition, `${path}.condition`, issues);
      validateNode(node.whenTrue, `${path}.whenTrue`, issues, ids);
      if (node.whenFalse !== undefined) {
        validateNode(node.whenFalse, `${path}.whenFalse`, issues, ids);
      }
      break;
  }
}

function validateCondition(
  condition: LayoutCondition,
  path: string,
  issues: LayoutValidationIssue[],
): void {
  switch (condition.kind) {
    case "feature-flag":
      if (!condition.flag.trim()) {
        issues.push(issue(`${path}.flag`, "layout.condition.flag.empty", "Feature flag cannot be empty"));
      }
      break;
    case "projection-health":
      if (!condition.projection.trim() || condition.oneOf.length === 0) {
        issues.push(issue(path, "layout.condition.projection.invalid", "Projection and accepted health states are required"));
      }
      break;
    case "capability":
      if (!condition.capability.trim()) {
        issues.push(issue(`${path}.capability`, "layout.condition.capability.empty", "Capability cannot be empty"));
      }
      break;
    case "viewport-min":
      if (
        (condition.width ?? 0) < 0 ||
        (condition.height ?? 0) < 0 ||
        (condition.width === undefined && condition.height === undefined)
      ) {
        issues.push(issue(path, "layout.condition.viewport.invalid", "Viewport minimum cannot be negative"));
      }
      break;
    case "all":
    case "any":
      condition.conditions.forEach((item, index) => validateCondition(item, `${path}.conditions[${index}]`, issues));
      break;
    case "not":
      validateCondition(condition.condition, `${path}.condition`, issues);
      break;
  }
}

function detectSchemaVersion(input: unknown): number {
  const value = asRecord(input, "layout");
  if (typeof value.schemaVersion === "number") {
    return value.schemaVersion;
  }
  if (typeof value.layout_id === "string") {
    return 1;
  }
  throw new Error("Layout does not declare schemaVersion and is not a recognized schema-1 manifest");
}

function parseCurrentManifest(input: unknown): LayoutManifest {
  const value = asRecord(input, "layout");
  if (value.schemaVersion !== CURRENT_LAYOUT_SCHEMA_VERSION) {
    throw new Error(`Expected layout schema ${CURRENT_LAYOUT_SCHEMA_VERSION}`);
  }
  if (typeof value.layoutId !== "string" || typeof value.presetVersion !== "string") {
    throw new Error("Current layout requires layoutId and presetVersion strings");
  }
  return Object.freeze({
    schemaVersion: CURRENT_LAYOUT_SCHEMA_VERSION,
    layoutId: value.layoutId,
    presetVersion: value.presetVersion,
    root: parseCurrentNode(value.root, "root"),
  });
}

function parseCurrentNode(input: unknown, path: string): LayoutNode {
  const value = asRecord(input, path);
  const id = requireString(value.id, `${path}.id`);
  const common = {
    id,
    ...(numberOrUndefined(value.size, `${path}.size`) === undefined ? {} : { size: value.size as number }),
    ...(numberOrUndefined(value.minSize, `${path}.minSize`) === undefined
      ? {}
      : { minSize: value.minSize as number }),
  };
  switch (value.type) {
    case "split":
      return Object.freeze({
        ...common,
        type: "split",
        direction: requireDirection(value.direction, `${path}.direction`),
        children: requireArray(value.children, `${path}.children`).map((child, index) =>
          parseCurrentNode(child, `${path}.children[${index}]`),
        ),
      });
    case "stack":
      return Object.freeze({
        ...common,
        type: "stack",
        ...(value.direction === undefined
          ? {}
          : { direction: requireDirection(value.direction, `${path}.direction`) }),
        children: requireArray(value.children, `${path}.children`).map((child, index) =>
          parseCurrentNode(child, `${path}.children[${index}]`),
        ),
      });
    case "tabs":
      return Object.freeze({
        ...common,
        type: "tabs",
        tabs: requireArray(value.tabs, `${path}.tabs`).map((tabInput, index) => {
          const tab = asRecord(tabInput, `${path}.tabs[${index}]`);
          return Object.freeze({
            id: requireString(tab.id, `${path}.tabs[${index}].id`),
            title: requireString(tab.title, `${path}.tabs[${index}].title`),
            node: parseCurrentNode(tab.node, `${path}.tabs[${index}].node`),
          });
        }),
        ...(typeof value.defaultActiveTabId === "string"
          ? { defaultActiveTabId: value.defaultActiveTabId }
          : {}),
      });
    case "widget":
      return Object.freeze({
        ...common,
        type: "widget",
        widgetId: requireString(value.widgetId, `${path}.widgetId`),
        instanceId: requireString(value.instanceId, `${path}.instanceId`),
        ...(value.settings === undefined
          ? {}
          : { settings: cloneFrozenJsonValue(value.settings as JsonValue, `${path}.settings`) }),
      });
    case "overlay-slot":
      return Object.freeze({
        ...common,
        type: "overlay-slot",
        slotId: requireString(value.slotId, `${path}.slotId`),
        base: parseCurrentNode(value.base, `${path}.base`),
        overlays: requireArray(value.overlays, `${path}.overlays`).map((overlay, index) =>
          parseCurrentNode(overlay, `${path}.overlays[${index}]`),
        ),
      });
    case "conditional":
      return Object.freeze({
        ...common,
        type: "conditional",
        condition: parseCondition(value.condition, `${path}.condition`),
        whenTrue: parseCurrentNode(value.whenTrue, `${path}.whenTrue`),
        ...(value.whenFalse === undefined
          ? {}
          : { whenFalse: parseCurrentNode(value.whenFalse, `${path}.whenFalse`) }),
      });
    default:
      throw new Error(`${path}.type is not a supported layout node`);
  }
}

function migrateSchemaOneToTwo(input: unknown): LayoutManifest {
  const legacy = asRecord(input, "layout");
  const layoutId = requireString(legacy.layout_id, "layout.layout_id");
  const presetVersion = requireString(legacy.version, "layout.version");
  return Object.freeze({
    schemaVersion: CURRENT_LAYOUT_SCHEMA_VERSION,
    layoutId,
    presetVersion,
    root: migrateLegacyNode(legacy, "root"),
  });
}

function migrateLegacyNode(input: unknown, path: string): LayoutNode {
  const value = asRecord(input, path);
  const type = requireString(value.type, `${path}.type`);
  const id = typeof value.id === "string" && value.id.trim() ? value.id : stableNodeId(path, type);
  const common = {
    id,
    ...(typeof value.size === "number" ? { size: value.size } : {}),
  };
  const children = Array.isArray(value.children) ? value.children : [];
  switch (type) {
    case "split":
      return Object.freeze({
        ...common,
        type: "split",
        direction: value.direction === "vertical" ? "vertical" : "horizontal",
        children: children.map((child, index) => migrateLegacyNode(child, `${path}.children.${index}`)),
      });
    case "stack":
      return Object.freeze({
        ...common,
        type: "stack",
        direction: value.direction === "horizontal" ? "horizontal" : "vertical",
        children: children.map((child, index) => migrateLegacyNode(child, `${path}.children.${index}`)),
      });
    case "tabs":
      return Object.freeze({
        ...common,
        type: "tabs",
        tabs: children.map((child, index) => {
          const legacyChild = asRecord(child, `${path}.children.${index}`);
          const node = migrateLegacyNode(child, `${path}.children.${index}`);
          return Object.freeze({
            id: typeof legacyChild.id === "string" ? legacyChild.id : `${id}.tab.${index + 1}`,
            title:
              typeof legacyChild.title === "string"
                ? legacyChild.title
                : typeof legacyChild.widget_id === "string"
                  ? legacyChild.widget_id
                  : `Tab ${index + 1}`,
            node,
          });
        }),
        ...(typeof value.active_tab === "string" ? { defaultActiveTabId: value.active_tab } : {}),
      });
    case "widget": {
      const widgetId = requireString(value.widget_id, `${path}.widget_id`);
      return Object.freeze({
        ...common,
        type: "widget",
        widgetId,
        instanceId: typeof value.instance_id === "string" ? value.instance_id : id,
        ...(value.settings === undefined
          ? {}
          : { settings: cloneFrozenJsonValue(value.settings as JsonValue, `${path}.settings`) }),
      });
    }
    case "overlay-slot": {
      if (children.length === 0) {
        throw new Error(`${path} overlay-slot requires at least a base child`);
      }
      const base = children[0];
      return Object.freeze({
        ...common,
        type: "overlay-slot",
        slotId: typeof value.slot_id === "string" ? value.slot_id : id,
        base: migrateLegacyNode(base, `${path}.children.0`),
        overlays: children.slice(1).map((child, index) => migrateLegacyNode(child, `${path}.children.${index + 1}`)),
      });
    }
    case "conditional":
      return Object.freeze({
        ...common,
        type: "conditional",
        condition: parseCondition(value.condition, `${path}.condition`),
        whenTrue: migrateLegacyNode(value.when_true, `${path}.when_true`),
        ...(value.when_false === undefined
          ? {}
          : { whenFalse: migrateLegacyNode(value.when_false, `${path}.when_false`) }),
      });
    default:
      throw new Error(`${path}.type ${type} is not supported`);
  }
}

function parseCondition(input: unknown, path: string): LayoutCondition {
  const value = asRecord(input, path);
  switch (value.kind) {
    case "feature-flag":
      return Object.freeze({
        kind: "feature-flag",
        flag: requireString(value.flag, `${path}.flag`),
        ...(typeof value.equals === "boolean" ? { equals: value.equals } : {}),
      });
    case "projection-health":
      return Object.freeze({
        kind: "projection-health",
        projection: requireString(value.projection, `${path}.projection`),
        oneOf: parseProjectionHealthArray(value.oneOf, `${path}.oneOf`),
      });
    case "capability":
      return Object.freeze({
        kind: "capability",
        capability: requireString(value.capability, `${path}.capability`),
      });
    case "viewport-min":
      return Object.freeze({
        kind: "viewport-min",
        ...(typeof value.width === "number" ? { width: value.width } : {}),
        ...(typeof value.height === "number" ? { height: value.height } : {}),
      });
    case "all":
    case "any":
      return Object.freeze({
        kind: value.kind,
        conditions: requireArray(value.conditions, `${path}.conditions`).map((item, index) =>
          parseCondition(item, `${path}.conditions[${index}]`),
        ),
      });
    case "not":
      return Object.freeze({ kind: "not", condition: parseCondition(value.condition, `${path}.condition`) });
    default:
      throw new Error(`${path}.kind is not a supported declarative condition`);
  }
}

function stableNodeId(path: string, type: string): string {
  return `${type}.${path.replace(/[^a-zA-Z0-9]+/g, ".").replace(/^\.|\.$/g, "")}`;
}

function issue(path: string, code: string, message: string): LayoutValidationIssue {
  return Object.freeze({ path, code, message });
}

function asRecord(value: unknown, path: string): Record<string, unknown> {
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    throw new Error(`${path} must be an object`);
  }
  return value as Record<string, unknown>;
}

function requireString(value: unknown, path: string): string {
  if (typeof value !== "string") {
    throw new Error(`${path} must be a string`);
  }
  return value;
}

function requireArray(value: unknown, path: string): readonly unknown[] {
  if (!Array.isArray(value)) {
    throw new Error(`${path} must be an array`);
  }
  return value;
}

function numberOrUndefined(value: unknown, path: string): number | undefined {
  if (value === undefined) {
    return undefined;
  }
  if (typeof value !== "number") {
    throw new Error(`${path} must be a number`);
  }
  return value;
}

function requireDirection(value: unknown, path: string): "horizontal" | "vertical" {
  if (value !== "horizontal" && value !== "vertical") {
    throw new Error(`${path} must be horizontal or vertical`);
  }
  return value;
}

function parseProjectionHealthArray(value: unknown, path: string): readonly ProjectionHealth[] {
  const healthValues = requireArray(value, path);
  const allowed = new Set<ProjectionHealth>([
    "loading",
    "ready",
    "stale",
    "degraded",
    "unavailable",
  ]);
  return healthValues.map((health, index) => {
    if (typeof health !== "string" || !allowed.has(health as ProjectionHealth)) {
      throw new Error(`${path}[${index}] is not a projection health value`);
    }
    return health as ProjectionHealth;
  });
}
