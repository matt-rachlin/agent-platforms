import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import {
  MemoryWorkbenchKeyValueStorage,
  WorkbenchReactHost,
  WorkbenchLocalStateStore,
  WorkbenchLocalStateStoreError,
  createWorkbenchComposition,
  createWorkbenchFixture,
  type WorkbenchKeyValueStorage,
} from "../src/index.ts";

describe("durable bounded workbench widget state", () => {
  it("persists isolated values across fresh store instances", () => {
    const storage = new MemoryWorkbenchKeyValueStorage();
    const namespace = "test.widget-state.durable";
    const first = new WorkbenchLocalStateStore({ storage, namespace });
    const source = { filters: ["open"] };
    first.save({
      widgetId: "workbench.tasks",
      widgetVersion: "1.0.0",
      instanceId: "tasks.primary",
      value: source,
    });
    source.filters.push("closed");

    const second = new WorkbenchLocalStateStore({ storage, namespace });
    const loaded = second.load("tasks.primary");
    expect(loaded).toEqual({
      widgetId: "workbench.tasks",
      widgetVersion: "1.0.0",
      instanceId: "tasks.primary",
      value: { filters: ["open"] },
    });
    expect(Object.isFrozen(loaded)).toBe(true);
    expect(Object.isFrozen(loaded?.value)).toBe(true);
  });

  it("uses an injectable synchronized fallback when renderer storage is unavailable", () => {
    const unavailable: WorkbenchKeyValueStorage = {
      getItem: () => { throw new Error("storage unavailable"); },
      setItem: () => { throw new Error("storage unavailable"); },
    };
    const fallback = new MemoryWorkbenchKeyValueStorage();
    const namespace = "test.widget-state.fallback";
    new WorkbenchLocalStateStore({ storage: unavailable, fallback, namespace }).save({
      widgetId: "workbench.tasks",
      widgetVersion: "1.0.0",
      instanceId: "tasks.fallback",
      value: { density: "compact" },
    });

    expect(
      new WorkbenchLocalStateStore({ storage: unavailable, fallback, namespace })
        .load("tasks.fallback")?.value,
    ).toEqual({ density: "compact" });
  });

  it("repairs corrupted primary state from a valid fallback and fresh composition still renders", () => {
    const corruptedStorage = new MemoryWorkbenchKeyValueStorage();
    const fallback = new MemoryWorkbenchKeyValueStorage();
    const corruptedNamespace = "test.widget-state.corrupt";
    new WorkbenchLocalStateStore({ storage: null, fallback, namespace: corruptedNamespace }).save({
      widgetId: "workbench.tasks",
      widgetVersion: "1.0.0",
      instanceId: "tasks.primary",
      value: { filters: ["open"] },
    });
    corruptedStorage.setItem(corruptedNamespace, "{not-json");
    const repaired = new WorkbenchLocalStateStore({
      storage: corruptedStorage,
      fallback,
      namespace: corruptedNamespace,
    });
    expect(repaired.load("tasks.primary")?.value).toEqual({ filters: ["open"] });
    expect(corruptedStorage.getItem(corruptedNamespace)).toBe(fallback.getItem(corruptedNamespace));

    const fixture = createWorkbenchFixture();
    const composition = createWorkbenchComposition({
      projections: fixture.store,
      services: fixture.services,
      localStateStore: repaired,
    });
    const markup = renderToStaticMarkup(createElement(WorkbenchReactHost, {
      runtime: composition.runtime,
      layout: composition.layout,
      projections: fixture.store,
    }));
    expect(markup).toContain("Punty workbench");
    expect(markup).not.toContain("Widget recovery required");
  });

  it("overwrites corrupt primary and fallback documents with an empty versioned document", () => {
    const primary = new MemoryWorkbenchKeyValueStorage();
    const fallback = new MemoryWorkbenchKeyValueStorage();
    const namespace = "test.widget-state.empty-recovery";
    primary.setItem(namespace, "{not-json");
    fallback.setItem(namespace, JSON.stringify({ schemaVersion: 0, states: {} }));
    const recovered = new WorkbenchLocalStateStore({ storage: primary, fallback, namespace });

    expect(recovered.load("tasks.primary")).toBeUndefined();
    expect(JSON.parse(primary.getItem(namespace) ?? "null")).toEqual({ schemaVersion: 1, states: {} });
    expect(primary.getItem(namespace)).toBe(fallback.getItem(namespace));
  });

  it("rejects oversized writes and over-capacity state documents", () => {

    const bounded = new WorkbenchLocalStateStore({
      storage: new MemoryWorkbenchKeyValueStorage(),
      namespace: "test.widget-state.bytes",
      maxBytes: 192,
    });
    expect(() => bounded.save({
      widgetId: "workbench.tasks",
      widgetVersion: "1.0.0",
      instanceId: "tasks.large",
      value: { draft: "x".repeat(256) },
    })).toThrow(WorkbenchLocalStateStoreError);

    const capacity = new WorkbenchLocalStateStore({
      storage: new MemoryWorkbenchKeyValueStorage(),
      namespace: "test.widget-state.capacity",
      maxEntries: 1,
    });
    capacity.save({
      widgetId: "workbench.tasks",
      widgetVersion: "1.0.0",
      instanceId: "tasks.one",
      value: null,
    });
    expect(() => capacity.save({
      widgetId: "workbench.tasks",
      widgetVersion: "1.0.0",
      instanceId: "tasks.two",
      value: null,
    })).toThrow(WorkbenchLocalStateStoreError);
  });

  it("restores widget-local state across fresh workbench compositions", () => {
    const fixture = createWorkbenchFixture();
    const storage = new MemoryWorkbenchKeyValueStorage();
    const namespace = "test.widget-state.composition";
    const first = createWorkbenchComposition({
      projections: fixture.store,
      services: fixture.services,
      localStateStore: new WorkbenchLocalStateStore({ storage, namespace }),
    });
    first.runtime.mountConfigurationPage("settings").context.localState.set({
      section: "runtime-defaults",
    });

    const second = createWorkbenchComposition({
      projections: fixture.store,
      services: fixture.services,
      localStateStore: new WorkbenchLocalStateStore({ storage, namespace }),
    });
    expect(second.runtime.mountConfigurationPage("settings").context.localState.get()).toEqual({
      section: "runtime-defaults",
    });
  });
});
