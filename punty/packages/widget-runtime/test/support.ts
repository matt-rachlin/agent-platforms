import type {
  CommandDispatcher,
  EventSubscription,
  NavigationService,
  ProjectionReader,
  SelectionService,
  ServiceCatalog,
} from "../../app-contracts/src/index.ts";
import {
  MemoryWidgetLocalStateStore,
  type AccessibilityService,
  type CommandPaletteService,
  type NotificationService,
  type TelemetryService,
  type ThemeService,
  type WidgetContextDependencies,
} from "../src/index.ts";

export function createDependencies(
  overrides: Partial<WidgetContextDependencies> = {},
): WidgetContextDependencies {
  const projections: ProjectionReader = {
    read: () => undefined,
    select: (_key, selector) => selector(undefined, undefined),
    subscribe: () => () => undefined,
  };
  const commands: CommandDispatcher = {
    dispatch: async () => ({
      status: "completed",
      correlationId: "test-correlation",
    }),
  };
  const events: EventSubscription = {
    subscribe: () => () => undefined,
  };
  const navigation: NavigationService = {
    navigate: () => undefined,
    back: () => undefined,
  };
  const selection: SelectionService = {
    current: () => ({}),
    select: () => undefined,
    subscribe: () => () => undefined,
  };
  const theme: ThemeService = {
    current: () => ({ id: "lumen-slate", version: "1.0.0", mode: "dark", tokens: {} }),
    subscribe: () => () => undefined,
  };
  const palette: CommandPaletteService = {
    search: () => [],
    open: () => undefined,
    close: () => undefined,
    current: () => ({ open: false, input: "" }),
    subscribe: () => () => undefined,
  };
  const notifications: NotificationService = { show: () => undefined };
  const telemetry: TelemetryService = { record: () => undefined };
  const accessibility: AccessibilityService = {
    announce: () => undefined,
    stableId: (id) => id,
  };
  return {
    projections,
    services: {} as ServiceCatalog,
    commands,
    events,
    navigation,
    selection,
    localStateStore: new MemoryWidgetLocalStateStore(),
    theme,
    palette,
    notifications,
    telemetry,
    accessibility,
    ...overrides,
  };
}

export const defaultEnvironment = Object.freeze({
  featureFlags: Object.freeze({ "feature.inspector": true }),
  projectionHealth: Object.freeze({ tasks: "ready" as const }),
  capabilities: new Set<string>(["overlay.approvals"]),
  viewport: Object.freeze({ width: 2048, height: 1152 }),
});
