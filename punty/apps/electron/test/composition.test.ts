import assert from "node:assert/strict";
import test from "node:test";

import type {
  EventSubscription,
  ServiceCatalog,
} from "../../../packages/app-contracts/src/index.ts";
import { lumenSlateThemeContribution } from "../../../packages/design-tokens/src/index.ts";
import {
  MemoryWidgetLocalStateStore,
  WorkbenchRegistries,
  type WorkbenchRuntimeDependencies,
} from "../../../packages/widget-runtime/src/index.ts";
import {
  createLayoutPresetDouble,
  createWidgetRegistrationDouble,
} from "../../../packages/widget-runtime/src/testing.ts";
import { createElectronRendererHost } from "../src/renderer/bootstrap.ts";

test("Electron host composes the authoritative registry and layout runtime", () => {
  const registries = new WorkbenchRegistries();
  registries.themes.register(lumenSlateThemeContribution);
  registries.widgets.register(createWidgetRegistrationDouble("workbench.tasks", "task-list"));
  registries.layoutPresets.register(createLayoutPresetDouble("layout.default", "workbench.tasks"));
  const services = {} as ServiceCatalog;
  const events: EventSubscription = { subscribe: () => () => undefined };
  const widgetContext: WorkbenchRuntimeDependencies = {
    projections: {
      read: () => undefined,
      select: (_key, selector) => selector(undefined, undefined),
      subscribe: () => () => undefined,
    },
    services,
    events,
    navigation: { navigate: () => undefined, back: () => undefined },
    selection: {
      current: () => ({}),
      select: () => undefined,
      subscribe: () => () => undefined,
    },
    localStateStore: new MemoryWidgetLocalStateStore(),
    theme: {
      current: () => ({ id: "lumen-slate", version: "1.0.0", mode: "dark", tokens: {} }),
      subscribe: () => () => undefined,
    },
    palette: { search: () => [], open: () => undefined, close: () => undefined, current: () => ({ open: false, input: "" }), subscribe: () => () => undefined },
    notifications: { show: () => undefined },
    telemetry: { record: () => undefined },
    accessibility: { announce: () => undefined, stableId: (id) => id },
  };
  const bridge = {
    app: { getMetadata: async () => ({ name: "Punty", version: "0.1.0", platform: "linux" as const, dataPlane: { controlPlaneOrigin: "http://127.0.0.1:8000", authentication: "authenticated" as const } }) },
    window: {
      minimize: async () => undefined,
      toggleMaximize: async () => undefined,
      close: async () => undefined,
    },
    notifications: { show: async () => undefined },
    lifecycle: { subscribe: () => () => undefined },
  };
  const host = createElectronRendererHost({
    bridge,
    registries,
    widgetContext,
    initialLayout: {
      presetId: "layout.default",
      environment: {
        featureFlags: {},
        projectionHealth: {},
        capabilities: new Set(),
        viewport: { width: 2048, height: 1152 },
      },
    },
  });

  assert.equal(host.host.kind, "electron");
  assert.equal(host.runtime.registries.themes.require("lumen-slate").snapshot.version, "1.0.0");
  assert.equal(host.host.data.services, services);
  assert.equal(host.layout.root.type, "widget");
  if (host.layout.root.type !== "widget") throw new Error("Expected widget root");
  const mounted = host.runtime.mountWidget(host.layout.root);
  assert.ok("output" in mounted);
  if ("output" in mounted) assert.equal(mounted.output, "task-list");
});
