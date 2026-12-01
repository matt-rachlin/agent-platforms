import type { JsonValue } from "@punty/app-contracts";
import type { LayoutManifest } from "./layout.ts";
import type {
  ConfigurationPageRegistration,
  LayoutPresetRegistration,
  TranscriptBlock,
  TranscriptRendererRegistration,
} from "./registries.ts";
import type { WidgetRegistration } from "./contracts.ts";

export function createWidgetRegistrationDouble(
  id: string,
  output: JsonValue,
): WidgetRegistration<JsonValue> {
  return Object.freeze({
    id,
    version: "test.1",
    descriptor: Object.freeze({
      id,
      version: "test.1",
      title: `Test widget ${id}`,
      icon: "test.icon",
      category: "test",
      minSize: Object.freeze({ width: 0, height: 0 }),
      requiredProjections: Object.freeze([]),
      requiredServices: Object.freeze([]),
      commands: Object.freeze([]),
    }),
    factory: Object.freeze({
      create: () => structuredClone(output),
    }),
  });
}

export function createConfigurationPageDouble(
  id: string,
  output: JsonValue,
  order = 0,
): ConfigurationPageRegistration<JsonValue> {
  return Object.freeze({
    id,
    version: "test.1",
    title: `Test page ${id}`,
    icon: "test.icon",
    order,
    widget: createWidgetRegistrationDouble(`config.${id}`, output),
  });
}

export function createTranscriptRendererDouble(
  id: string,
  kind: string,
  output: JsonValue,
): TranscriptRendererRegistration<JsonValue> {
  return Object.freeze({
    id,
    version: "test.1",
    priority: 100,
    supports: (block: TranscriptBlock) => block.kind === kind,
    render: () => structuredClone(output),
  });
}

export function createLayoutPresetDouble(
  id: string,
  rootWidgetId: string,
): LayoutPresetRegistration {
  const manifest: LayoutManifest = Object.freeze({
    schemaVersion: 2,
    layoutId: id,
    presetVersion: "test.1",
    root: Object.freeze({
      type: "widget",
      id: `${id}.root`,
      widgetId: rootWidgetId,
      instanceId: `${id}.root`,
    }),
  });
  return Object.freeze({
    id,
    version: "test.1",
    title: `Test layout ${id}`,
    manifest,
  });
}
