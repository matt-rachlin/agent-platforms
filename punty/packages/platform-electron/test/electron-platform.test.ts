import assert from "node:assert/strict";
import test from "node:test";

import { defineServiceContractConformanceSuite } from "../../app-contracts/test/service-contract-conformance.ts";
import {
  createPuntyServiceClientFactory,
  createBrowserPlatform,
  type EventSourceLike,
} from "@punty/platform-browser";
import {
  InvalidElectronBridgeError,
  assertSafeNotification,
  createElectronApplicationPlatform,
  createElectronHostPlatform,
} from "../src/index.ts";
import type { EventSubscription, ServiceCatalog } from "../../app-contracts/src/index.ts";

defineServiceContractConformanceSuite("electron", (backend) => {
  const dataPlane = createBrowserPlatform({
    apiBaseUrl: "https://harness.example.test/",
    fetchImpl: backend.fetch,
    eventSourceFactory: () => fakeEventSource(),
    serviceClientFactory: createPuntyServiceClientFactory(),
  });
  const platform = createElectronApplicationPlatform(validBridge(), {
    services: dataPlane.services,
    events: dataPlane.events,
  });
  return Object.freeze({ kind: platform.kind, services: platform.data.services });
});

test("accepts only the narrow fixed preload surface", () => {
  const bridge = {
    app: { getMetadata: async () => ({ name: "Punty", version: "1.0.0", platform: "linux" as const, dataPlane: { controlPlaneOrigin: "http://127.0.0.1:8000", authentication: "authenticated" as const } }) },
    window: {
      minimize: async () => undefined,
      toggleMaximize: async () => undefined,
      close: async () => undefined,
    },
    notifications: { show: async () => undefined },
    lifecycle: { subscribe: () => () => undefined },
  };
  const platform = createElectronHostPlatform(bridge);
  assert.equal(platform.kind, "electron");
  assert.deepEqual([...platform.capabilities], [
    "app.metadata",
    "window.controls",
    "notifications.show",
    "host.lifecycle",
  ]);
  assert.equal("invoke" in platform.bridge, false);
  assert.equal("filesystem" in platform.bridge, false);
  assert.equal("git" in platform.bridge, false);
  assert.equal("process" in platform.bridge, false);
  assert.equal("shell" in platform.bridge, false);
});

test("Electron delegates the same service and event contracts used by the browser data plane", () => {
  const bridge = {
    app: { getMetadata: async () => ({ name: "Punty", version: "1.0.0", platform: "linux" as const, dataPlane: { controlPlaneOrigin: "http://127.0.0.1:8000", authentication: "authenticated" as const } }) },
    window: {
      minimize: async () => undefined,
      toggleMaximize: async () => undefined,
      close: async () => undefined,
    },
    notifications: { show: async () => undefined },
    lifecycle: { subscribe: () => () => undefined },
  };
  const services = {} as ServiceCatalog;
  const events: EventSubscription = { subscribe: () => () => undefined };
  const platform = createElectronApplicationPlatform(bridge, { services, events });
  assert.equal(platform.data.services, services);
  assert.equal(platform.data.events, events);
});

test("fails closed when preload adds a generic or privileged capability", () => {
  assert.throws(
    () =>
      createElectronHostPlatform({
        app: { getMetadata: async () => ({}) },
        window: { minimize() {}, toggleMaximize() {}, close() {} },
        notifications: { show() {} },
        lifecycle: { subscribe() {} },
        invoke: () => undefined,
      }),
    InvalidElectronBridgeError,
  );
});

test("notification payloads are bounded and stripped of surrounding whitespace", () => {
  assert.deepEqual(assertSafeNotification({ title: " Build complete ", body: " Ready " }), {
    title: "Build complete",
    body: "Ready",
  });
  assert.throws(() => assertSafeNotification({ title: "", body: "body" }));
  assert.throws(() => assertSafeNotification({ title: "title", body: "x".repeat(501) }));
});

function validBridge() {
  return {
    app: { getMetadata: async () => ({ name: "Punty", version: "1.0.0", platform: "linux" as const, dataPlane: { controlPlaneOrigin: "https://harness.example.test", authentication: "authenticated" as const } }) },
    window: {
      minimize: async () => undefined,
      toggleMaximize: async () => undefined,
      close: async () => undefined,
    },
    notifications: { show: async () => undefined },
    lifecycle: { subscribe: () => () => undefined },
  };
}

function fakeEventSource(): EventSourceLike {
  return {
    onopen: null,
    onmessage: null,
    onerror: null,
    close: () => undefined,
  };
}
