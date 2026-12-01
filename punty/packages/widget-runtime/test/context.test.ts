import assert from "node:assert/strict";
import test from "node:test";

import type { ServiceCatalog } from "../../app-contracts/src/index.ts";
import {
  MemoryWidgetLocalStateStore,
  WidgetSchemaContractError,
  WidgetSchemaValidationError,
  WidgetScopeError,
  createWidgetContext,
} from "../src/index.ts";
import { createDependencies } from "./support.ts";

test("WidgetContext restricts projections, services, and commands to descriptor declarations", async () => {
  const dependencies = createDependencies({
    services: { tasks: { marker: "tasks" } } as unknown as ServiceCatalog,
  });
  const context = createWidgetContext(
    {
      id: "workbench.tasks",
      version: "1.0.0",
      title: "Tasks",
      icon: "task",
      category: "operations",
      minSize: { width: 240, height: 180 },
      requiredProjections: ["tasks"],
      requiredServices: ["tasks"],
      commands: ["task.select"],
    },
    "tasks.primary",
    dependencies,
  );

  assert.doesNotThrow(() => context.projections.read("tasks"));
  assert.doesNotThrow(() => context.services.get("tasks"));
  await assert.doesNotReject(() => context.dispatch({ type: "task.select", payload: { taskId: "task-1" } }));
  assert.throws(() => context.projections.read("agents"), WidgetScopeError);
  assert.throws(() => context.services.get("agents"), WidgetScopeError);
  await assert.rejects(
    () => context.dispatch({ type: "process.kill", payload: { processId: "process-1" } }),
    WidgetScopeError,
  );
  assert.equal(context.accessibility.stableId("row-1"), "tasks.primary-row-1");
});

test("widget-local presentation state migrates by declared version path", () => {
  const stateStore = new MemoryWidgetLocalStateStore();
  stateStore.save({
    widgetId: "workbench.tasks",
    widgetVersion: "1.0.0",
    instanceId: "tasks.primary",
    value: { dense: false },
  });
  const context = createWidgetContext(
    {
      id: "workbench.tasks",
      version: "2.0.0",
      title: "Tasks",
      icon: "task",
      category: "operations",
      minSize: { width: 240, height: 180 },
      requiredProjections: [],
      commands: [],
      migrations: [
        {
          id: "tasks-state-1-to-2",
          fromVersion: "1.0.0",
          toVersion: "2.0.0",
          migrate: (value) => ({ density: value === undefined ? "comfortable" : "compact" }),
        },
      ],
    },
    "tasks.primary",
    createDependencies({ localStateStore: stateStore }),
  );

  assert.deepEqual(context.localState.get(), { density: "compact" });
  assert.equal(stateStore.load("tasks.primary")?.widgetVersion, "2.0.0");
  context.localState.set({ density: "comfortable" });
  assert.equal(stateStore.load("tasks.primary")?.widgetVersion, "2.0.0");
});

test("widget state schemas validate persisted, migrated, set, and update values before use", () => {
  const descriptor = {
    id: "workbench.schema-state",
    version: "2.0.0",
    title: "Schema state",
    icon: "state",
    category: "test",
    minSize: { width: 1, height: 1 },
    requiredProjections: [],
    commands: [],
    stateSchema: {
      type: "object",
      additionalProperties: false,
      required: ["density"],
      properties: {
        density: { type: "string", enum: ["compact", "comfortable"] },
      },
    },
    migrations: [{
      id: "schema-state-1-to-2",
      fromVersion: "1.0.0",
      toVersion: "2.0.0",
      migrate: () => ({ density: 42 }),
    }],
  } as const;
  const invalidPersisted = new MemoryWidgetLocalStateStore();
  invalidPersisted.save({
    widgetId: descriptor.id,
    widgetVersion: descriptor.version,
    instanceId: "schema.persisted",
    value: { density: "wide" },
  });
  assert.throws(
    () => createWidgetContext(descriptor, "schema.persisted", createDependencies({ localStateStore: invalidPersisted })),
    WidgetSchemaValidationError,
  );

  const invalidMigrated = new MemoryWidgetLocalStateStore();
  invalidMigrated.save({
    widgetId: descriptor.id,
    widgetVersion: "1.0.0",
    instanceId: "schema.migrated",
    value: { dense: true },
  });
  assert.throws(
    () => createWidgetContext(descriptor, "schema.migrated", createDependencies({ localStateStore: invalidMigrated })),
    WidgetSchemaValidationError,
  );
  assert.equal(invalidMigrated.load("schema.migrated")?.widgetVersion, "1.0.0");

  const store = new MemoryWidgetLocalStateStore();
  const context = createWidgetContext(descriptor, "schema.writes", createDependencies({ localStateStore: store }));
  assert.throws(
    () => context.localState.set({ density: "wide" }),
    WidgetSchemaValidationError,
  );
  assert.equal(context.localState.get(), undefined);
  assert.equal(store.load("schema.writes"), undefined);
  context.localState.set({ density: "compact" });
  assert.throws(
    () => context.localState.update(() => ({ density: 9 } as never)),
    WidgetSchemaValidationError,
  );
  assert.deepEqual(context.localState.get(), { density: "compact" });
  assert.deepEqual(store.load("schema.writes")?.value, { density: "compact" });
});

test("widget schemas resolve bounded local refs and reject cycles, retrieval, and regular expressions", () => {
  const base = {
    id: "workbench.schema-contract",
    version: "1.0.0",
    title: "Schema contract",
    icon: "schema",
    category: "test",
    minSize: { width: 1, height: 1 },
    requiredProjections: [],
    commands: [],
  } as const;
  const localRef = createWidgetContext(
    {
      ...base,
      stateSchema: {
        type: "object",
        additionalProperties: false,
        required: ["density"],
        properties: { density: { $ref: "#/$defs/density~1name" } },
        $defs: { "density/name": { type: "string", const: "compact" } },
      },
    },
    "schema.local-ref",
    createDependencies(),
  );
  assert.doesNotThrow(() => localRef.localState.set({ density: "compact" }));
  assert.throws(() => localRef.localState.set({ density: "wide" }), WidgetSchemaValidationError);

  assert.throws(
    () => createWidgetContext(
      {
        ...base,
        stateSchema: {
          type: "object",
          properties: { value: { $ref: "#/$defs/loop" } },
          $defs: { loop: { $ref: "#/$defs/loop" } },
        },
      },
      "schema.cycle",
      createDependencies(),
    ),
    WidgetSchemaContractError,
  );
  for (const unsafeSchema of [
    { $ref: "https://schemas.example.test/state.json" },
    { type: "string", pattern: "(a+)+$" },
  ]) {
    assert.throws(
      () => createWidgetContext(
        { ...base, stateSchema: unsafeSchema },
        "schema.unsafe",
        createDependencies(),
      ),
      WidgetSchemaContractError,
    );
  }
});

test("WidgetContext exposes only deeply frozen settings that satisfy settingsSchema", () => {
  const descriptor = {
    id: "workbench.settings-contract",
    version: "1.0.0",
    title: "Settings contract",
    icon: "settings",
    category: "test",
    minSize: { width: 1, height: 1 },
    requiredProjections: [],
    commands: [],
    settingsSchema: {
      type: "object",
      additionalProperties: false,
      required: ["display"],
      properties: {
        display: {
          type: "object",
          additionalProperties: false,
          required: ["density"],
          properties: { density: { type: "string", enum: ["compact", "comfortable"] } },
        },
      },
    },
  } as const;
  const input = { display: { density: "compact" } } as const;
  const context = createWidgetContext(descriptor, "settings.valid", createDependencies(), input);
  assert.deepEqual(context.settings, input);
  assert.notEqual(context.settings, input);
  assert.ok(Object.isFrozen(context.settings));
  assert.ok(Object.isFrozen((context.settings as { display: object }).display));
  assert.throws(() => {
    (context.settings as { display: { density: string } }).display.density = "comfortable";
  }, TypeError);
  assert.deepEqual(input, { display: { density: "compact" } });

  assert.throws(
    () => createWidgetContext(
      descriptor,
      "settings.invalid",
      createDependencies(),
      { display: { density: "wide" } },
    ),
    WidgetSchemaValidationError,
  );
});

test("WidgetContext enforces declared UI capabilities at every privileged facade", () => {
  const observed: string[] = [];
  const dependencies = createDependencies({
    events: { subscribe: () => { observed.push("events"); return () => undefined; } },
    navigation: {
      navigate: () => observed.push("navigation"),
      back: () => observed.push("navigation.back"),
    },
    selection: {
      current: () => { observed.push("selection.current"); return {}; },
      select: () => observed.push("selection.select"),
      subscribe: () => { observed.push("selection.subscribe"); return () => undefined; },
    },
    notifications: { show: () => observed.push("notifications") },
    telemetry: { record: () => observed.push("telemetry") },
  });
  const baseDescriptor = {
    id: "workbench.capability-test",
    version: "1.0.0",
    title: "Capability test",
    icon: "shield",
    category: "test",
    minSize: { width: 1, height: 1 },
    requiredProjections: [],
    commands: [],
  } as const;
  const denied = createWidgetContext(baseDescriptor, "capability.denied", dependencies);

  assert.throws(() => denied.events.subscribe([], () => undefined), WidgetScopeError);
  assert.throws(() => denied.navigation.navigate({ surface: "tasks" }), WidgetScopeError);
  assert.throws(() => denied.navigation.back(), WidgetScopeError);
  assert.throws(() => denied.selection.current(), WidgetScopeError);
  assert.throws(() => denied.selection.select("taskId", "task-1"), WidgetScopeError);
  assert.throws(() => denied.selection.subscribe(() => undefined), WidgetScopeError);
  assert.throws(() => denied.notifications.show({ title: "Denied", body: "Denied" }), WidgetScopeError);
  assert.throws(() => denied.telemetry.record("denied"), WidgetScopeError);
  assert.deepEqual(observed, []);

  const allowed = createWidgetContext(
    {
      ...baseDescriptor,
      capabilities: [
        "events.subscribe",
        "navigation",
        "selection",
        "notifications.show",
        "telemetry",
      ],
    },
    "capability.allowed",
    dependencies,
  );
  allowed.events.subscribe([], () => undefined)();
  allowed.navigation.navigate({ surface: "tasks" });
  allowed.navigation.back();
  allowed.selection.current();
  allowed.selection.select("taskId", "task-1");
  allowed.selection.subscribe(() => undefined)();
  allowed.notifications.show({ title: "Allowed", body: "Allowed" });
  allowed.telemetry.record("allowed");
  assert.deepEqual(observed, [
    "events",
    "navigation",
    "navigation.back",
    "selection.current",
    "selection.select",
    "selection.subscribe",
    "notifications",
    "telemetry",
  ]);
});

test("WidgetContext service facades expose queries and deny mutation methods", async () => {
  const observed: string[] = [];
  const tasks = {
    async list() { observed.push("list"); return { items: [] }; },
    async get() { observed.push("get"); return { id: "task-1" }; },
    async update() { observed.push("update"); return { id: "task-1" }; },
  };
  const context = createWidgetContext(
    {
      id: "workbench.query-only",
      version: "1.0.0",
      title: "Query only",
      icon: "shield",
      category: "test",
      minSize: { width: 1, height: 1 },
      requiredProjections: [],
      requiredServices: ["tasks"],
      commands: [],
    },
    "query-only.primary",
    createDependencies({ services: { tasks } as unknown as ServiceCatalog }),
  );
  const service = context.services.get("tasks");

  await service.list("run-1");
  await service.get("task-1");
  assert.throws(() => service.update, WidgetScopeError);
  assert.equal("update" in service, false);
  assert.deepEqual(Object.keys(service).sort(), ["get", "list"]);
  assert.deepEqual(observed, ["list", "get"]);
});
