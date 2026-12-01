import assert from "node:assert/strict";
import test from "node:test";

import type { CanonicalEvent } from "../../app-contracts/src/index.ts";
import {
  InMemoryProjectionStore,
  ProjectionReducerRegistry,
} from "../src/index.ts";

const event: CanonicalEvent = {
  eventId: "event-1",
  eventType: "task.updated",
  occurredAt: "2026-08-10T12:00:00Z",
  cursor: "cursor-1",
  correlationId: "correlation-1",
  actor: { type: "service", id: "runtime" },
  resource: { projection: "tasks" },
  payload: { taskId: "task-1", title: "Contract test" },
};

test("canonical events reduce once and preserve cursor/health", () => {
  const reducers = new ProjectionReducerRegistry();
  reducers.register("task.updated", (_current, nextEvent) => ({
    key: "tasks",
    data: [nextEvent.payload],
    health: "ready",
  }));
  const store = new InMemoryProjectionStore(reducers);
  let notifications = 0;
  store.subscribe(["tasks"], () => notifications++);

  assert.equal(store.apply(event), true);
  assert.equal(store.apply(event), false);
  assert.equal(notifications, 1);
  assert.equal(store.read("tasks")?.cursor, "cursor-1");
  assert.equal(store.read("tasks")?.health, "ready");
  assert.deepEqual(store.select("tasks", (value) => value), [event.payload]);
});

test("resource health is explicit and snapshots restore without transport state", () => {
  const store = new InMemoryProjectionStore();
  store.publish({ key: "skills.catalog", data: { skills: [] }, health: "ready" });
  const snapshot = store.snapshot();
  store.setHealth("skills.catalog", "stale", {
    code: "events.disconnected",
    message: "Waiting to reconnect",
    retryable: true,
    observedAt: "2026-08-10T12:01:00Z",
  });
  assert.equal(store.read("skills.catalog")?.health, "stale");

  store.restore(snapshot);
  assert.equal(store.read("skills.catalog")?.health, "ready");
});
