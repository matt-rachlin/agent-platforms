import assert from "node:assert/strict";
import test from "node:test";

import {
  WorkbenchRegistries,
  WorkbenchRuntime,
  evaluateLayoutCondition,
  migrateLayout,
  validateLayout,
} from "../src/index.ts";
import { createDependencies, defaultEnvironment } from "./support.ts";

test("schema-1 handoff layouts migrate deterministically to schema 2", () => {
  const legacy = {
    layout_id: "layout.default-workbench",
    version: "1.0.0",
    type: "split",
    direction: "horizontal",
    children: [
      {
        type: "stack",
        id: "left.operations",
        children: [{ type: "widget", widget_id: "workbench.tasks" }],
      },
      {
        type: "tabs",
        id: "configuration.notebook",
        children: [{ type: "widget", widget_id: "config.skills", title: "Skills" }],
      },
    ],
  };
  const first = migrateLayout(legacy);
  const second = migrateLayout(legacy);

  assert.equal(first.manifest.schemaVersion, 2);
  assert.deepEqual(first, second);
  assert.deepEqual(first.appliedMigrations, ["layout-schema-1-to-2"]);
  assert.equal(validateLayout(first.manifest).length, 0);
});

test("all hierarchical node kinds validate and declarative conditions do not eval code", () => {
  const result = migrateLayout({
    schemaVersion: 2,
    layoutId: "layout.contract-test",
    presetVersion: "2.0.0",
    root: {
      type: "overlay-slot",
      id: "root",
      slotId: "global.approvals",
      base: {
        type: "split",
        id: "split",
        direction: "horizontal",
        children: [
          {
            type: "stack",
            id: "stack",
            children: [
              { type: "widget", id: "task-node", widgetId: "workbench.tasks", instanceId: "tasks" },
            ],
          },
          {
            type: "tabs",
            id: "tabs",
            tabs: [
              {
                id: "skills-tab",
                title: "Skills",
                node: { type: "widget", id: "skills-node", widgetId: "config.skills", instanceId: "skills" },
              },
            ],
          },
        ],
      },
      overlays: [
        {
          type: "conditional",
          id: "approval-condition",
          condition: { kind: "capability", capability: "overlay.approvals" },
          whenTrue: {
            type: "widget",
            id: "approval-node",
            widgetId: "workbench.approval",
            instanceId: "approval",
          },
        },
      ],
    },
  });

  assert.equal(result.appliedMigrations.length, 0);
  assert.equal(validateLayout(result.manifest).length, 0);
  assert.equal(
    evaluateLayoutCondition({ kind: "feature-flag", flag: "feature.inspector" }, defaultEnvironment),
    true,
  );
});

test("missing widgets resolve to recoverable diagnostics instead of aborting the shell", () => {
  const registries = new WorkbenchRegistries<string>();
  const runtime = new WorkbenchRuntime(registries, createDependencies());
  const manifest = migrateLayout({
    schemaVersion: 2,
    layoutId: "layout.missing",
    presetVersion: "2.0.0",
    root: {
      type: "widget",
      id: "missing-node",
      widgetId: "workbench.not-installed",
      instanceId: "missing-instance",
    },
  }).manifest;

  const resolved = runtime.resolveLayout(manifest, defaultEnvironment);
  assert.equal(resolved.diagnostics.length, 1);
  assert.equal(resolved.diagnostics[0]?.code, "widget.missing");
  assert.equal(resolved.diagnostics[0]?.recoverable, true);
  assert.equal(resolved.root.type, "widget");
  if (resolved.root.type === "widget") {
    assert.equal(resolved.root.status, "missing");
  }
});

test("runtime passes each layout node's validated settings into its frozen WidgetContext", () => {
  const registries = new WorkbenchRegistries<unknown>();
  registries.widgets.register({
    id: "workbench.settings-aware",
    version: "1.0.0",
    descriptor: {
      id: "workbench.settings-aware",
      version: "1.0.0",
      title: "Settings aware",
      icon: "settings",
      category: "test",
      minSize: { width: 1, height: 1 },
      requiredProjections: [],
      commands: [],
      settingsSchema: {
        type: "object",
        additionalProperties: false,
        required: ["density"],
        properties: { density: { type: "string", const: "compact" } },
      },
    },
    factory: { create: (context) => context.settings },
  });
  const runtime = new WorkbenchRuntime(registries, createDependencies());
  const manifest = migrateLayout({
    schemaVersion: 2,
    layoutId: "layout.settings",
    presetVersion: "1.0.0",
    root: {
      type: "widget",
      id: "settings-node",
      widgetId: "workbench.settings-aware",
      instanceId: "settings.primary",
      settings: { density: "compact" },
    },
  }).manifest;
  const resolved = runtime.resolveLayout(manifest, defaultEnvironment);
  if (resolved.root.type !== "widget") throw new Error("expected widget root");
  const mounted = runtime.mountWidget(resolved.root);
  if (!("context" in mounted)) throw new Error("expected mounted widget");
  assert.deepEqual(mounted.context.settings, { density: "compact" });
  assert.equal(mounted.output, mounted.context.settings);
  assert.ok(Object.isFrozen(mounted.context.settings));

  const invalid = runtime.resolveLayout(
    {
      ...manifest,
      root: {
        type: "widget",
        id: "settings-node-invalid",
        widgetId: "workbench.settings-aware",
        instanceId: "settings.invalid",
        settings: { density: "wide" },
      },
    },
    defaultEnvironment,
  );
  if (invalid.root.type !== "widget") throw new Error("expected widget root");
  const failedMount = runtime.mountWidget(invalid.root);
  assert.deepEqual(failedMount, {
    code: "widget.mount_failed",
    widgetId: "workbench.settings-aware",
    instanceId: "settings.invalid",
    title: "Widget recovery required",
    message: "This widget could not mount because its settings or local state were invalid. Other widgets remain available.",
    recoverable: true,
  });
});
