import assert from "node:assert/strict";
import test from "node:test";

import type { ServiceCatalog } from "../../app-contracts/src/index.ts";
import {
  DuplicateRegistrationError,
  RegistryCommandDispatcher,
  WorkbenchRegistries,
} from "../src/index.ts";
import {
  createConfigurationPageDouble,
  createTranscriptRendererDouble,
  createWidgetRegistrationDouble,
} from "../src/testing.ts";

test("the registry bundle owns all ten authoritative extension points", () => {
  const registries = new WorkbenchRegistries();
  assert.deepEqual(
    [
      registries.widgets.name,
      registries.configurationPages.name,
      registries.transcriptRenderers.name,
      registries.artifactRenderers.name,
      registries.commands.name,
      registries.skillCommands.name,
      registries.hookContributions.name,
      registries.icons.name,
      registries.layoutPresets.name,
      registries.themes.name,
    ],
    [
      "WidgetRegistry",
      "ConfigurationPageRegistry",
      "TranscriptRendererRegistry",
      "ArtifactRendererRegistry",
      "CommandRegistry",
      "SkillCommandRegistry",
      "HookUiContributionRegistry",
      "IconRegistry",
      "LayoutPresetRegistry",
      "ThemeRegistry",
    ],
  );
});

test("command dispatch and artifact isolation resolve through authoritative registries", async () => {
  const registries = new WorkbenchRegistries();
  registries.commands.register({
    id: "task.select",
    version: "1.0.0",
    title: "Select task",
    execute: async (command) => ({
      status: "completed",
      correlationId: "command-correlation",
      value: command.payload,
    }),
  });
  const dispatcher = new RegistryCommandDispatcher(registries.commands, {} as ServiceCatalog);
  const outcome = await dispatcher.dispatch({ type: "task.select", payload: { taskId: "task-1" } });
  assert.equal(outcome.status, "completed");

  registries.artifactRenderers.register({
    id: "trusted-html",
    version: "1.0.0",
    priority: 200,
    isolation: "trusted-dom",
    supports: () => true,
    render: () => "unsafe-for-untrusted-html",
  });
  const isolatedArtifact = { id: "html", mediaType: "text/html", trust: "isolated-frame" as const };
  assert.equal(registries.artifactRenderers.rendererFor(isolatedArtifact), undefined);
  registries.artifactRenderers.register({
    id: "sandboxed-html",
    version: "1.0.0",
    priority: 100,
    isolation: "sandboxed-frame",
    supports: (artifact) => artifact.mediaType === "text/html",
    render: () => "isolated-frame",
  });
  assert.equal(registries.artifactRenderers.rendererFor(isolatedArtifact)?.id, "sandboxed-html");
});

test("registration is deterministic and duplicate ids fail closed", () => {
  const registries = new WorkbenchRegistries();
  registries.widgets.register(createWidgetRegistrationDouble("workbench.zeta", "zeta"));
  registries.widgets.register(createWidgetRegistrationDouble("workbench.alpha", "alpha"));
  assert.deepEqual(registries.widgets.list().map((entry) => entry.id), ["workbench.alpha", "workbench.zeta"]);
  assert.throws(
    () => registries.widgets.register(createWidgetRegistrationDouble("workbench.alpha", "duplicate")),
    DuplicateRegistrationError,
  );
});

test("configuration, skill command, and transcript selection are registry-driven", () => {
  const registries = new WorkbenchRegistries();
  registries.configurationPages.register(createConfigurationPageDouble("hooks", "hooks", 40));
  registries.configurationPages.register(createConfigurationPageDouble("skills", "skills", 30));
  assert.deepEqual(registries.configurationPages.ordered().map((page) => page.id), ["skills", "hooks"]);

  registries.skillCommands.register({
    id: "skill.review",
    version: "1.0.0",
    command: "/review",
    aliases: ["/critique"],
    skillId: "review",
    title: "Review",
    description: "Review selected changes",
    enabled: true,
  });
  assert.equal(registries.skillCommands.resolveCommand("critique")[0]?.skillId, "review");

  registries.transcriptRenderers.register(createTranscriptRendererDouble("fallback", "text.agent", "fallback"));
  registries.transcriptRenderers.register({
    ...createTranscriptRendererDouble("preferred", "text.agent", "preferred"),
    priority: 200,
  });
  assert.equal(
    registries.transcriptRenderers.rendererFor({ id: "block", kind: "text.agent", data: "hello" })?.id,
    "preferred",
  );
});
