import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";

import { migrateLayout } from "../src/index.ts";

test("package schemas and the handoff layout example stay aligned with runtime contracts", async () => {
  const widgetSchema = JSON.parse(
    await readFile(new URL("../schemas/widget-manifest.schema.json", import.meta.url), "utf8"),
  ) as { required: string[]; properties: Record<string, unknown> };
  const layoutSchema = JSON.parse(
    await readFile(new URL("../schemas/layout-manifest.schema.json", import.meta.url), "utf8"),
  ) as { required: string[]; $defs: Record<string, unknown> };
  const legacyExample = JSON.parse(
    await readFile(new URL("../examples/default-workbench.layout.v1.json", import.meta.url), "utf8"),
  ) as unknown;
  const currentExample = JSON.parse(
    await readFile(new URL("../examples/default-workbench.layout.v2.json", import.meta.url), "utf8"),
  ) as unknown;
  const rootWidgetSchema = JSON.parse(
    await readFile(new URL("../../../schemas/widget-manifest.schema.json", import.meta.url), "utf8"),
  ) as { required: string[]; properties: Record<string, unknown> };
  const rootLayoutSchema = JSON.parse(
    await readFile(new URL("../../../schemas/layout-manifest.schema.json", import.meta.url), "utf8"),
  ) as { required: string[]; $defs: Record<string, unknown> };

  assert.ok(widgetSchema.required.includes("schema_version"));
  assert.ok(widgetSchema.required.includes("required_projections"));
  assert.ok(widgetSchema.required.includes("commands"));
  assert.deepEqual(layoutSchema.required, ["schemaVersion", "layoutId", "presetVersion", "root"]);
  assert.deepEqual(rootWidgetSchema, widgetSchema);
  assert.deepEqual(rootLayoutSchema, layoutSchema);
  assert.deepEqual(
    ["split", "stack", "tabs", "widget", "overlaySlot", "conditional"].every(
      (definition) => definition in layoutSchema.$defs,
    ),
    true,
  );

  const migrated = migrateLayout(legacyExample);
  assert.equal(migrated.manifest.schemaVersion, 2);
  assert.equal(migrated.manifest.layoutId, "layout.default-workbench");
  assert.deepEqual(migrated.appliedMigrations, ["layout-schema-1-to-2"]);
  const current = migrateLayout(currentExample);
  assert.equal(current.manifest.schemaVersion, 2);
  assert.deepEqual(current.appliedMigrations, []);
});
