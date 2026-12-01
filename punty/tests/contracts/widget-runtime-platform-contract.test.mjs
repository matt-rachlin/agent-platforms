import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import {
  WorkbenchRegistries,
  WorkbenchRuntime,
  migrateLayout,
} from "../../packages/widget-runtime/src/index.ts";
import { createWidgetRegistrationDouble } from "../../packages/widget-runtime/src/testing.ts";
import {
  createDependencies,
  defaultEnvironment,
} from "../../packages/widget-runtime/test/support.ts";

async function readJson(relativePath) {
  return JSON.parse(await readFile(new URL(`../../${relativePath}`, import.meta.url), "utf8"));
}

function collectNodeKinds(node, kinds = new Set()) {
  kinds.add(node.type);
  switch (node.type) {
    case "split":
    case "stack":
      node.children.forEach((child) => collectNodeKinds(child, kinds));
      break;
    case "tabs":
      node.tabs.forEach((tab) => collectNodeKinds(tab.node, kinds));
      break;
    case "overlay-slot":
      collectNodeKinds(node.base, kinds);
      node.overlays.forEach((overlay) => collectNodeKinds(overlay, kinds));
      break;
    case "conditional":
      collectNodeKinds(node.whenTrue, kinds);
      if (node.whenFalse !== undefined) collectNodeKinds(node.whenFalse, kinds);
      break;
  }
  return kinds;
}

test("root layout fixtures follow the versioned migration contract", async () => {
  const legacy = await readJson("examples/layouts/migrations/default-workbench.layout.v1.json");
  const current = await readJson("examples/layouts/default-workbench.layout.v2.json");

  const migrated = migrateLayout(legacy);
  assert.equal(migrated.manifest.schemaVersion, 2);
  assert.equal(migrated.manifest.layoutId, "layout.default-workbench");
  assert.deepEqual(migrated.appliedMigrations, ["layout-schema-1-to-2"]);

  const loaded = migrateLayout(current);
  assert.equal(loaded.manifest.schemaVersion, 2);
  assert.deepEqual(loaded.appliedMigrations, []);
});

test("schema-1 migration preserves all six hierarchical layout node kinds", () => {
  const migrated = migrateLayout({
    layout_id: "layout.all-node-kinds",
    version: "1.0.0",
    type: "overlay-slot",
    id: "root.overlay",
    slot_id: "global.overlay",
    children: [
      {
        type: "split",
        id: "content.split",
        direction: "horizontal",
        children: [
          {
            type: "stack",
            id: "operations.stack",
            children: [
              {
                type: "tabs",
                id: "configuration.tabs",
                children: [
                  {
                    type: "widget",
                    id: "skills.widget",
                    widget_id: "config.skills",
                    title: "Skills",
                  },
                ],
              },
            ],
          },
          {
            type: "conditional",
            id: "responsive.condition",
            condition: { kind: "viewport-min", width: 1380 },
            when_true: {
              type: "widget",
              id: "wide.widget",
              widget_id: "workbench.workspace-browser",
            },
            when_false: {
              type: "widget",
              id: "compact.widget",
              widget_id: "workbench.tasks",
            },
          },
        ],
      },
      {
        type: "widget",
        id: "approval.widget",
        widget_id: "workbench.approval",
      },
    ],
  });

  assert.deepEqual(
    [...collectNodeKinds(migrated.manifest.root)].sort(),
    ["conditional", "overlay-slot", "split", "stack", "tabs", "widget"],
  );
});

test("an unknown widget is recoverable after late registration and replacement", () => {
  const registries = new WorkbenchRegistries();
  const runtime = new WorkbenchRuntime(registries, createDependencies());
  const manifest = migrateLayout({
    schemaVersion: 2,
    layoutId: "layout.late-widget",
    presetVersion: "2.0.0",
    root: {
      type: "widget",
      id: "late.widget.node",
      widgetId: "workbench.late-widget",
      instanceId: "late.widget.instance",
    },
  }).manifest;

  const unresolved = runtime.resolveLayout(manifest, defaultEnvironment);
  assert.equal(unresolved.diagnostics.length, 1);
  assert.equal(unresolved.diagnostics[0].code, "widget.missing");
  assert.equal(unresolved.diagnostics[0].recoverable, true);

  registries.widgets.register(
    createWidgetRegistrationDouble("workbench.late-widget", "registered-late"),
  );
  const registered = runtime.resolveLayout(manifest, defaultEnvironment);
  assert.equal(registered.diagnostics.length, 0);
  assert.equal(registered.root.status, "ready");
  assert.equal(runtime.mountWidget(registered.root).output, "registered-late");

  registries.widgets.replace(
    createWidgetRegistrationDouble("workbench.late-widget", "replacement"),
  );
  const replaced = runtime.resolveLayout(manifest, defaultEnvironment);
  assert.equal(replaced.root.status, "ready");
  assert.equal(runtime.mountWidget(replaced.root).output, "replacement");
  assert.equal(registries.widgets.revision, 2);
});
