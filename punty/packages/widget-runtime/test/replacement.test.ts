import assert from "node:assert/strict";
import test from "node:test";

import {
  WorkbenchRegistries,
  WorkbenchRuntime,
} from "../src/index.ts";
import {
  createConfigurationPageDouble,
  createLayoutPresetDouble,
  createTranscriptRendererDouble,
  createWidgetRegistrationDouble,
} from "../src/testing.ts";
import { createDependencies, defaultEnvironment } from "./support.ts";

test("Task List, transcript, config page, artifact, and layout replace through registries only", () => {
  const registries = new WorkbenchRegistries<unknown, unknown, unknown>();
  registries.widgets.register(createWidgetRegistrationDouble("workbench.tasks", "task-list-a"));
  registries.configurationPages.register(createConfigurationPageDouble("skills", "skills-page-a"));
  registries.transcriptRenderers.register(createTranscriptRendererDouble("agent-text", "text.agent", "message-a"));
  registries.artifactRenderers.register({
    id: "artifact-text",
    version: "test.1",
    priority: 100,
    isolation: "trusted-dom",
    supports: () => true,
    render: () => "artifact-a",
  });
  registries.layoutPresets.register(createLayoutPresetDouble("layout.default", "workbench.tasks"));

  const runtime = new WorkbenchRuntime(registries, createDependencies());
  const firstLayout = runtime.resolvePreset("layout.default", defaultEnvironment);
  assert.equal(firstLayout.root.type, "widget");
  if (firstLayout.root.type !== "widget") throw new Error("expected widget root");
  const firstMount = runtime.mountWidget(firstLayout.root);
  if (!("context" in firstMount)) throw new Error("expected mounted widget");
  assert.equal(firstMount.registration, registries.widgets.require("workbench.tasks"));
  assert.equal(firstMount.output, "task-list-a");
  assert.equal(runtime.mountConfigurationPage("skills").output, "skills-page-a");
  assert.equal(runtime.renderTranscript({ id: "message", kind: "text.agent", data: "hi" }, firstMount.context), "message-a");
  assert.equal(
    runtime.renderArtifact({ id: "artifact", mediaType: "text/plain", trust: "trusted-text" }, firstMount.context),
    "artifact-a",
  );

  registries.widgets.replace(createWidgetRegistrationDouble("workbench.tasks", "task-list-b"));
  registries.configurationPages.replace(createConfigurationPageDouble("skills", "skills-page-b"));
  registries.transcriptRenderers.replace(createTranscriptRendererDouble("agent-text", "text.agent", "message-b"));
  registries.artifactRenderers.replace({
    id: "artifact-text",
    version: "test.2",
    priority: 100,
    isolation: "trusted-dom",
    supports: () => true,
    render: () => "artifact-b",
  });
  registries.layoutPresets.replace(createLayoutPresetDouble("layout.default", "workbench.tasks"));

  const replacedLayout = runtime.resolvePreset("layout.default", defaultEnvironment);
  if (replacedLayout.root.type !== "widget") throw new Error("expected widget root");
  const replacedMount = runtime.mountWidget(replacedLayout.root);
  if (!("context" in replacedMount)) throw new Error("expected mounted widget");
  assert.equal(replacedMount.output, "task-list-b");
  assert.equal(runtime.mountConfigurationPage("skills").output, "skills-page-b");
  assert.equal(runtime.renderTranscript({ id: "message", kind: "text.agent", data: "hi" }, replacedMount.context), "message-b");
  assert.equal(
    runtime.renderArtifact({ id: "artifact", mediaType: "text/plain", trust: "trusted-text" }, replacedMount.context),
    "artifact-b",
  );
});
