import type {
  CommandDispatcher,
  CommandEnvelope,
  CommandId,
  CommandOutcome,
  EventSubscription,
  IconId,
  JsonSchema,
  JsonValue,
  NavigationService,
  NavigationTarget,
  ProjectionKey,
  ProjectionReader,
  ProjectionRecord,
  SelectionService,
  ServiceCatalog,
  ServiceKey,
  ThemeId,
  WidgetId,
} from "@punty/app-contracts";

export interface WidgetSize {
  readonly width: number;
  readonly height: number;
}

export type UiCapability =
  | "clipboard.write"
  | "events.subscribe"
  | "notifications.show"
  | "navigation"
  | "selection"
  | "telemetry"
  | "artifact.isolated-frame"
  | (string & {});

export interface SlotDescriptor {
  readonly id: string;
  readonly accepts?: readonly string[];
  readonly cardinality?: "one" | "many";
}

export interface WidgetMigration {
  readonly id: string;
  readonly fromVersion: string;
  readonly toVersion: string;
  migrate(state: JsonValue | undefined): JsonValue | undefined;
}

export interface WidgetDescriptor {
  readonly id: WidgetId;
  readonly version: string;
  readonly title: string;
  readonly icon: IconId;
  readonly category: string;
  readonly minSize: WidgetSize;
  readonly preferredRegion?: string;
  readonly requiredProjections: readonly ProjectionKey[];
  readonly requiredServices?: readonly ServiceKey[];
  readonly commands: readonly CommandId[];
  readonly settingsSchema?: JsonSchema;
  readonly stateSchema?: JsonSchema;
  readonly migrations?: readonly WidgetMigration[];
  readonly slots?: readonly SlotDescriptor[];
  readonly capabilities?: readonly UiCapability[];
  readonly compatibility?: {
    readonly runtime: string;
    readonly projections?: Readonly<Record<ProjectionKey, string>>;
  };
  readonly deprecated?: {
    readonly since: string;
    readonly replacementId?: WidgetId;
    readonly removalVersion?: string;
  };
}

export interface PersistedWidgetState {
  readonly widgetId: WidgetId;
  readonly widgetVersion: string;
  readonly instanceId: string;
  readonly value?: JsonValue;
}

export interface WidgetLocalState {
  get<T extends JsonValue = JsonValue>(): T | undefined;
  set<T extends JsonValue = JsonValue>(next: T): void;
  update<T extends JsonValue = JsonValue>(updater: (current: T | undefined) => T): void;
}

export interface ThemeSnapshot {
  readonly id: ThemeId;
  readonly version: string;
  readonly mode: "light" | "dark" | "system";
  readonly tokens: Readonly<Record<string, JsonValue>>;
}

export interface ThemeService {
  current(): ThemeSnapshot;
  subscribe(listener: (theme: ThemeSnapshot) => void): () => void;
}

export interface PaletteItem {
  readonly id: string;
  readonly title: string;
  readonly description?: string;
  readonly keywords?: readonly string[];
  readonly disabledReason?: string;
}

export interface CommandPaletteService {
  search(input: string): readonly PaletteItem[];
  open(input?: string): void;
  close(): void;
  current(): { readonly open: boolean; readonly input: string };
  subscribe(listener: () => void): () => void;
}

export interface NotificationMessage {
  readonly title: string;
  readonly body: string;
  readonly severity?: "info" | "success" | "warning" | "error";
}

export interface NotificationService {
  show(notification: NotificationMessage): void;
}

export interface TelemetryService {
  record(name: string, attributes?: Readonly<Record<string, JsonValue>>): void;
}

export interface AccessibilityService {
  announce(message: string, priority?: "polite" | "assertive"): void;
  stableId(localId: string): string;
}

export interface ScopedProjectionAccess {
  read<T = unknown>(key: ProjectionKey): ProjectionRecord<T> | undefined;
  select<TSource, TResult>(
    key: ProjectionKey,
    selector: (
      value: TSource | undefined,
      record: ProjectionRecord<TSource> | undefined,
    ) => TResult,
  ): TResult;
  subscribe(keys: readonly ProjectionKey[], listener: () => void): () => void;
}

export interface ScopedServiceAccess {
  get<TKey extends ServiceKey>(key: TKey): ServiceCatalog[TKey];
}

export interface WidgetContext {
  readonly widgetId: WidgetId;
  readonly instanceId: string;
  /** Immutable, layout-owned settings validated against the widget descriptor. */
  readonly settings: JsonValue | undefined;
  readonly projections: ScopedProjectionAccess;
  readonly services: ScopedServiceAccess;
  dispatch<TValue extends JsonValue = JsonValue>(
    command: CommandEnvelope,
  ): Promise<CommandOutcome<TValue>>;
  readonly events: EventSubscription;
  readonly navigation: NavigationService;
  readonly selection: SelectionService;
  readonly localState: WidgetLocalState;
  readonly theme: ThemeService;
  readonly palette: CommandPaletteService;
  readonly notifications: NotificationService;
  readonly telemetry: TelemetryService;
  readonly accessibility: AccessibilityService;
}

export interface WidgetFactory<TRenderOutput = unknown> {
  create(context: WidgetContext): TRenderOutput;
}

export interface WidgetRegistration<TRenderOutput = unknown> {
  readonly id: WidgetId;
  readonly version: string;
  readonly descriptor: WidgetDescriptor;
  readonly factory: WidgetFactory<TRenderOutput>;
  readonly deprecated?: WidgetDescriptor["deprecated"];
}

export interface WidgetContextDependencies {
  readonly projections: ProjectionReader;
  readonly services: ServiceCatalog;
  readonly commands: CommandDispatcher;
  readonly events: EventSubscription;
  readonly navigation: NavigationService;
  readonly selection: SelectionService;
  readonly localStateStore: WidgetLocalStateStore;
  readonly theme: ThemeService;
  readonly palette: CommandPaletteService;
  readonly notifications: NotificationService;
  readonly telemetry: TelemetryService;
  readonly accessibility: AccessibilityService;
}

export interface WidgetLocalStateStore {
  load(instanceId: string): PersistedWidgetState | undefined;
  save(state: PersistedWidgetState): void;
}

export interface WidgetMount<TRenderOutput = unknown> {
  readonly registration: WidgetRegistration<TRenderOutput>;
  readonly context: WidgetContext;
  readonly output: TRenderOutput;
}

export interface WidgetNavigationRequest {
  readonly target: NavigationTarget;
}
