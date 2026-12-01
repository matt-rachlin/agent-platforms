import type {
  CommandEnvelope,
  JsonValue,
  ProjectionKey,
  ProjectionRecord,
  ServiceCatalog,
  ServiceKey,
} from "@punty/app-contracts";
import type {
  PersistedWidgetState,
  WidgetContext,
  WidgetContextDependencies,
  WidgetDescriptor,
  WidgetLocalState,
  WidgetLocalStateStore,
} from "./contracts.ts";
import {
  assertBoundedJsonValue,
  cloneFrozenJsonValue,
  compileWidgetSchema,
  type CompiledWidgetSchema,
} from "./schema.ts";

export class WidgetScopeError extends Error {
  constructor(widgetId: string, boundary: string, requested: string) {
    super(`Widget ${widgetId} did not declare ${boundary} ${requested}`);
    this.name = "WidgetScopeError";
  }
}

export class WidgetStateMigrationError extends Error {
  constructor(widgetId: string, fromVersion: string, toVersion: string) {
    super(`No widget-state migration path for ${widgetId}: ${fromVersion} -> ${toVersion}`);
    this.name = "WidgetStateMigrationError";
  }
}

const WIDGET_SERVICE_QUERY_METHODS: Readonly<Record<ServiceKey, readonly string[]>> =
  Object.freeze({
    workspaces: Object.freeze(["list", "get"]),
    runs: Object.freeze(["list", "get"]),
    tasks: Object.freeze(["list", "get"]),
    agents: Object.freeze(["list", "get"]),
    skills: Object.freeze(["list", "get", "resolve"]),
    hooks: Object.freeze(["list", "get", "recentInvocations"]),
    gitWorkspaces: Object.freeze(["getWorkspaceStatus", "listRepositories", "getWorktree"]),
    models: Object.freeze(["list"]),
    tools: Object.freeze(["list"]),
    processes: Object.freeze(["list"]),
    // Reads only. Ending a session removes a live container, so it is a command
    // (`shell.close`), and attaching one is a host capability, not a service.
    interactiveSessions: Object.freeze(["list", "health"]),
    artifacts: Object.freeze(["list", "get"]),
    workspaceFiles: Object.freeze(["list"]),
    transcript: Object.freeze(["snapshot", "workspaceSnapshot"]),
    approvals: Object.freeze(["list"]),
  });

export class MemoryWidgetLocalStateStore implements WidgetLocalStateStore {
  readonly #states = new Map<string, PersistedWidgetState>();

  load(instanceId: string): PersistedWidgetState | undefined {
    const state = this.#states.get(instanceId);
    return state === undefined ? undefined : clone(state);
  }

  save(state: PersistedWidgetState): void {
    this.#states.set(state.instanceId, clone(state));
  }

  snapshot(): readonly PersistedWidgetState[] {
    return Object.freeze([...this.#states.values()].map((state) => clone(state)));
  }
}

export function createWidgetContext(
  descriptor: WidgetDescriptor,
  instanceId: string,
  dependencies: WidgetContextDependencies,
  settings?: JsonValue,
): WidgetContext {
  assertDescriptor(descriptor);
  if (!instanceId.trim()) {
    throw new Error(`Widget ${descriptor.id} requires a non-empty instance id`);
  }

  const allowedProjections = new Set(descriptor.requiredProjections);
  const allowedCommands = new Set(descriptor.commands);
  const allowedServices = new Set<ServiceKey>(descriptor.requiredServices ?? []);
  const allowedCapabilities = new Set(descriptor.capabilities ?? []);
  const stateBoundary = `Widget ${descriptor.id} local state`;
  const stateSchema = descriptor.stateSchema === undefined
    ? undefined
    : compileWidgetSchema(descriptor.stateSchema, stateBoundary);
  const settingsBoundary = `Widget ${descriptor.id} layout settings`;
  const settingsSchema = descriptor.settingsSchema === undefined
    ? undefined
    : compileWidgetSchema(descriptor.settingsSchema, settingsBoundary);
  const contextSettings = settings === undefined
    ? undefined
    : validatedFrozenValue(settings, settingsSchema, settingsBoundary);
  const persisted = dependencies.localStateStore.load(instanceId);
  let state = prepareWidgetStateWithSchema(descriptor, instanceId, persisted, stateSchema, stateBoundary);
  if (
    persisted !== undefined
    && persisted.widgetId === descriptor.id
    && persisted.widgetVersion !== descriptor.version
  ) {
    dependencies.localStateStore.save(state);
  }

  const assertProjection = (key: ProjectionKey): void => {
    if (!allowedProjections.has(key)) {
      throw new WidgetScopeError(descriptor.id, "projection", key);
    }
  };

  const assertCapability = (capability: string): void => {
    if (!allowedCapabilities.has(capability)) {
      throw new WidgetScopeError(descriptor.id, "capability", capability);
    }
  };

  const scopedServices = new Map<ServiceKey, object>();
  const scopedService = <TKey extends ServiceKey>(key: TKey): ServiceCatalog[TKey] => {
    const existing = scopedServices.get(key);
    if (existing !== undefined) return existing as unknown as ServiceCatalog[TKey];
    const source = dependencies.services[key] as unknown as Record<string, unknown>;
    const facade: Record<string, unknown> = {};
    for (const method of WIDGET_SERVICE_QUERY_METHODS[key]) {
      const implementation = source[method];
      if (typeof implementation === "function") {
        facade[method] = (...args: readonly unknown[]) => Reflect.apply(implementation, source, args);
      }
    }
    const governed = new Proxy(Object.freeze(facade), {
      get(target, property, receiver) {
        if (typeof property === "string" && !Object.hasOwn(target, property)) {
          throw new WidgetScopeError(descriptor.id, "service method", `${key}.${property}`);
        }
        return Reflect.get(target, property, receiver);
      },
      has(target, property) {
        return typeof property === "string" && Object.hasOwn(target, property);
      },
    });
    scopedServices.set(key, governed);
    return governed as unknown as ServiceCatalog[TKey];
  };

  const localState: WidgetLocalState = Object.freeze({
    get<T extends JsonValue = JsonValue>(): T | undefined {
      return state.value === undefined ? undefined : clone(state.value as T);
    },
    set<T extends JsonValue = JsonValue>(next: T): void {
      const value = validatedClone(next, stateSchema, stateBoundary);
      const nextState = Object.freeze({ ...state, value });
      dependencies.localStateStore.save(nextState);
      state = nextState;
    },
    update<T extends JsonValue = JsonValue>(updater: (current: T | undefined) => T): void {
      const current = state.value === undefined ? undefined : clone(state.value as T);
      const next = updater(current);
      const value = validatedClone(next, stateSchema, stateBoundary);
      const nextState = Object.freeze({ ...state, value });
      dependencies.localStateStore.save(nextState);
      state = nextState;
    },
  });

  return Object.freeze({
    widgetId: descriptor.id,
    instanceId,
    settings: contextSettings,
    projections: Object.freeze({
      read<T = unknown>(key: ProjectionKey) {
        assertProjection(key);
        return dependencies.projections.read<T>(key);
      },
      select<TSource, TResult>(
        key: ProjectionKey,
        selector: (
          value: TSource | undefined,
          record: ProjectionRecord<TSource> | undefined,
        ) => TResult,
      ): TResult {
        assertProjection(key);
        return dependencies.projections.select(key, selector);
      },
      subscribe(keys: readonly ProjectionKey[], listener: () => void) {
        for (const key of keys) {
          assertProjection(key);
        }
        return dependencies.projections.subscribe(keys, listener);
      },
    }),
    services: Object.freeze({
      get<TKey extends ServiceKey>(key: TKey) {
        if (!allowedServices.has(key)) {
          throw new WidgetScopeError(descriptor.id, "service", key);
        }
        return scopedService(key);
      },
    }),
    async dispatch<TValue extends JsonValue = JsonValue>(command: CommandEnvelope) {
      if (!allowedCommands.has(command.type)) {
        throw new WidgetScopeError(descriptor.id, "command", command.type);
      }
      return dependencies.commands.dispatch<TValue>(command);
    },
    events: Object.freeze({
      subscribe(eventTypes, listener) {
        assertCapability("events.subscribe");
        return dependencies.events.subscribe(eventTypes, listener);
      },
    } satisfies WidgetContext["events"]),
    navigation: Object.freeze({
      navigate(target) {
        assertCapability("navigation");
        dependencies.navigation.navigate(target);
      },
      back() {
        assertCapability("navigation");
        dependencies.navigation.back();
      },
    } satisfies WidgetContext["navigation"]),
    selection: Object.freeze({
      current() {
        assertCapability("selection");
        return dependencies.selection.current();
      },
      select(scope, id) {
        assertCapability("selection");
        dependencies.selection.select(scope, id);
      },
      subscribe(listener) {
        assertCapability("selection");
        return dependencies.selection.subscribe(listener);
      },
    } satisfies WidgetContext["selection"]),
    localState,
    theme: dependencies.theme,
    palette: dependencies.palette,
    notifications: Object.freeze({
      show(notification) {
        assertCapability("notifications.show");
        dependencies.notifications.show(notification);
      },
    } satisfies WidgetContext["notifications"]),
    telemetry: Object.freeze({
      record(name, attributes) {
        assertCapability("telemetry");
        dependencies.telemetry.record(name, attributes);
      },
    } satisfies WidgetContext["telemetry"]),
    accessibility: Object.freeze({
      announce(message: string, priority?: "polite" | "assertive") {
        dependencies.accessibility.announce(message, priority);
      },
      stableId(localId: string) {
        return dependencies.accessibility.stableId(`${instanceId}-${localId}`);
      },
    }),
  });
}

export function prepareWidgetState(
  descriptor: WidgetDescriptor,
  instanceId: string,
  persisted: PersistedWidgetState | undefined,
): PersistedWidgetState {
  assertDescriptor(descriptor);
  const boundary = `Widget ${descriptor.id} local state`;
  const schema = descriptor.stateSchema === undefined
    ? undefined
    : compileWidgetSchema(descriptor.stateSchema, boundary);
  return prepareWidgetStateWithSchema(descriptor, instanceId, persisted, schema, boundary);
}

function prepareWidgetStateWithSchema(
  descriptor: WidgetDescriptor,
  instanceId: string,
  persisted: PersistedWidgetState | undefined,
  schema: CompiledWidgetSchema | undefined,
  boundary: string,
): PersistedWidgetState {
  if (persisted === undefined || persisted.widgetId !== descriptor.id) {
    return Object.freeze({
      widgetId: descriptor.id,
      widgetVersion: descriptor.version,
      instanceId,
    });
  }
  if (persisted.instanceId !== instanceId) {
    throw new WidgetStateMigrationError(descriptor.id, persisted.widgetVersion, descriptor.version);
  }
  if (typeof persisted.widgetVersion !== "string" || !persisted.widgetVersion.trim()) {
    throw new WidgetStateMigrationError(descriptor.id, String(persisted.widgetVersion), descriptor.version);
  }
  if (Object.hasOwn(persisted, "value") && persisted.value === undefined) {
    throw new WidgetStateMigrationError(descriptor.id, persisted.widgetVersion, descriptor.version);
  }
  if (persisted.widgetVersion === descriptor.version) {
    const value = persisted.value === undefined
      ? undefined
      : validatedClone(persisted.value, schema, boundary);
    return Object.freeze({
      widgetId: descriptor.id,
      widgetVersion: descriptor.version,
      instanceId,
      ...(value === undefined ? {} : { value }),
    });
  }

  let version = persisted.widgetVersion;
  let value = persisted.value === undefined
    ? undefined
    : boundedClone(persisted.value, `${boundary} persisted input`);
  const visited = new Set<string>();
  while (version !== descriptor.version) {
    if (visited.has(version)) {
      throw new WidgetStateMigrationError(descriptor.id, persisted.widgetVersion, descriptor.version);
    }
    visited.add(version);
    const migration = descriptor.migrations?.find((candidate) => candidate.fromVersion === version);
    if (migration === undefined) {
      throw new WidgetStateMigrationError(descriptor.id, persisted.widgetVersion, descriptor.version);
    }
    value = migration.migrate(value);
    if (value !== undefined) value = boundedClone(value, `${boundary} migration ${migration.id}`);
    version = migration.toVersion;
  }
  if (value !== undefined) schema?.validate(value);
  return Object.freeze({
    widgetId: descriptor.id,
    widgetVersion: descriptor.version,
    instanceId,
    ...(value === undefined ? {} : { value: clone(value) }),
  });
}

function validatedClone(
  value: unknown,
  schema: CompiledWidgetSchema | undefined,
  boundary: string,
): JsonValue {
  assertBoundedJsonValue(value, boundary);
  schema?.validate(value);
  return structuredClone(value);
}

function boundedClone(value: unknown, boundary: string): JsonValue {
  assertBoundedJsonValue(value, boundary);
  return structuredClone(value);
}

function validatedFrozenValue(
  value: JsonValue,
  schema: CompiledWidgetSchema | undefined,
  boundary: string,
): JsonValue {
  schema?.validate(value);
  return cloneFrozenJsonValue(value, boundary);
}

function assertDescriptor(descriptor: WidgetDescriptor): void {
  if (!descriptor.id.trim() || !descriptor.version.trim() || !descriptor.title.trim()) {
    throw new Error("Widget descriptor id, version, and title are required");
  }
  if (descriptor.minSize.width < 0 || descriptor.minSize.height < 0) {
    throw new Error(`Widget ${descriptor.id} has an invalid minimum size`);
  }
  const migrationSources = new Set<string>();
  const migrationIds = new Set<string>();
  for (const migration of descriptor.migrations ?? []) {
    if (
      !migration.id.trim()
      || !migration.fromVersion.trim()
      || !migration.toVersion.trim()
      || migration.fromVersion === migration.toVersion
      || migrationIds.has(migration.id)
      || migrationSources.has(migration.fromVersion)
    ) {
      throw new Error(`Widget ${descriptor.id} has an invalid state migration declaration`);
    }
    migrationIds.add(migration.id);
    migrationSources.add(migration.fromVersion);
  }
}

function clone<T>(value: T): T {
  return structuredClone(value);
}
