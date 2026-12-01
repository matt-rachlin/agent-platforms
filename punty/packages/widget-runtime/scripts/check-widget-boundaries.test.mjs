import assert from "node:assert/strict";
import test from "node:test";

import { auditWidgetSource } from "./check-widget-boundaries.mjs";

test("allows contract, runtime, token, and primitive imports", () => {
  const source = `
    import type { TaskSummary } from "@punty/app-contracts";
    import type { WidgetContext } from "@punty/widget-runtime";
    import { primitiveClassName } from "@punty/ui-primitives";
    export const create = (context: WidgetContext) => context.projections.read<TaskSummary[]>("tasks");
  `;
  assert.deepEqual(auditWidgetSource(source), []);
});

test("rejects transport, Electron IPC, filesystem, Git, and process authority", () => {
  const samples = [
    `export const load = () => fetch("/api/tasks")`,
    `export const stream = new EventSource("/events")`,
    `import { ipcRenderer } from "electron"`,
    `import { readFile } from "node:fs/promises"`,
    `import git from "simple-git"`,
    `import { bridge } from "@punty/platform-electron"`,
    `export const bridge = window.puntyHost`,
    `export const environment = process.env`,
  ];
  for (const source of samples) {
    assert.ok(auditWidgetSource(source).length > 0, source);
  }
});

test("comments do not create false positives", () => {
  assert.deepEqual(auditWidgetSource("// fetch('/not-code')\nexport const safe = true"), []);
});
