import type {
  CommandDispatcher,
  CommandEnvelope,
  CommandOutcome,
  JsonValue,
  ServiceCatalog,
} from "@punty/app-contracts";
import { assertValidLayout, type LayoutManifest } from "./layout.ts";
import type {
  ThemeSnapshot,
  WidgetContext,
  WidgetRegistration,
} from "./contracts.ts";
import { AuthoritativeRegistry } from "./registry.ts";

export class WidgetRegistry<TRenderOutput = unknown> extends AuthoritativeRegistry<
  WidgetRegistration<TRenderOutput>
> {
  constructor() {
    super("WidgetRegistry");
  }

  override register(entry: WidgetRegistration<TRenderOutput>): void {
    assertWidgetRegistration(entry);
    super.register(entry);
  }

  override registerAll(entries: readonly WidgetRegistration<TRenderOutput>[]): void {
    entries.forEach(assertWidgetRegistration);
    super.registerAll(entries);
  }

  override replace(entry: WidgetRegistration<TRenderOutput>): WidgetRegistration<TRenderOutput> {
    assertWidgetRegistration(entry);
    return super.replace(entry);
  }
}

export interface ConfigurationPageRegistration<TRenderOutput = unknown> {
  readonly id: string;
  readonly version: string;
  readonly title: string;
  readonly icon: string;
  readonly order: number;
  readonly widget: WidgetRegistration<TRenderOutput>;
  readonly deprecated?: {
    readonly since: string;
    readonly replacementId?: string;
    readonly removalVersion?: string;
  };
}

export class ConfigurationPageRegistry<TRenderOutput = unknown> extends AuthoritativeRegistry<
  ConfigurationPageRegistration<TRenderOutput>
> {
  constructor() {
    super("ConfigurationPageRegistry");
  }

  ordered(): readonly ConfigurationPageRegistration<TRenderOutput>[] {
    return Object.freeze(
      [...this.list()].sort((left, right) => left.order - right.order || left.id.localeCompare(right.id)),
    );
  }
}

export const STANDARD_CONFIGURATION_PAGES = Object.freeze([
  "tools",
  "knowledge",
  "skills",
  "agents",
  "hooks",
  "cron",
  "settings",
] as const);

export function configurationNotebookDiagnostics(
  registry: ConfigurationPageRegistry,
): readonly string[] {
  const registered = new Set(registry.ordered().map((page) => page.id));
  const expected = new Set<string>(STANDARD_CONFIGURATION_PAGES);
  const diagnostics = [
    ...STANDARD_CONFIGURATION_PAGES.filter((id) => !registered.has(id)).map((id) => `Missing configuration page ${id}`),
    ...[...registered].filter((id) => !expected.has(id)).sort().map((id) => `Unexpected configuration page ${id}`),
  ];
  return Object.freeze(diagnostics);
}

export interface TranscriptBlock {
  readonly id: string;
  readonly kind:
    | "text.user"
    | "text.agent"
    | "text.system"
    | "model.trace"
    | "tool.call"
    | "tool.result"
    | "approval"
    | "code"
    | "diff"
    | "table"
    | "chart"
    | "media"
    | "artifact.html"
    | (string & {});
  readonly data: JsonValue;
  readonly mediaType?: string;
}

export interface TranscriptRendererRegistration<TRenderOutput = unknown> {
  readonly id: string;
  readonly version: string;
  readonly priority: number;
  supports(block: TranscriptBlock): boolean;
  render(block: TranscriptBlock, context: WidgetContext): TRenderOutput;
  readonly deprecated?: {
    readonly since: string;
    readonly replacementId?: string;
    readonly removalVersion?: string;
  };
}

export class TranscriptRendererRegistry<TRenderOutput = unknown> extends AuthoritativeRegistry<
  TranscriptRendererRegistration<TRenderOutput>
> {
  constructor() {
    super("TranscriptRendererRegistry");
  }

  rendererFor(block: TranscriptBlock): TranscriptRendererRegistration<TRenderOutput> | undefined {
    return [...this.list()]
      .sort((left, right) => right.priority - left.priority || left.id.localeCompare(right.id))
      .find((renderer) => renderer.supports(block));
  }
}

export interface ArtifactDescriptor {
  readonly id: string;
  readonly mediaType: string;
  readonly trust: "trusted-text" | "download" | "isolated-frame";
  readonly metadata?: Readonly<Record<string, JsonValue>>;
}

export interface ArtifactRendererRegistration<TRenderOutput = unknown> {
  readonly id: string;
  readonly version: string;
  readonly priority: number;
  readonly isolation: "trusted-dom" | "sandboxed-frame" | "download-only";
  supports(artifact: ArtifactDescriptor): boolean;
  render(artifact: ArtifactDescriptor, context: WidgetContext): TRenderOutput;
  readonly deprecated?: {
    readonly since: string;
    readonly replacementId?: string;
    readonly removalVersion?: string;
  };
}

export class ArtifactRendererRegistry<TRenderOutput = unknown> extends AuthoritativeRegistry<
  ArtifactRendererRegistration<TRenderOutput>
> {
  constructor() {
    super("ArtifactRendererRegistry");
  }

  rendererFor(artifact: ArtifactDescriptor): ArtifactRendererRegistration<TRenderOutput> | undefined {
    return [...this.list()]
      .sort((left, right) => right.priority - left.priority || left.id.localeCompare(right.id))
      .find((renderer) => renderer.supports(artifact) && rendererIsolationMatches(renderer, artifact));
  }
}

export interface CommandExecutionContext {
  readonly services: ServiceCatalog;
  readonly widget?: WidgetContext;
}

export interface CommandRegistration {
  readonly id: string;
  readonly version: string;
  readonly title: string;
  readonly description?: string;
  readonly defaultKeybindings?: readonly string[];
  readonly inputSchema?: Readonly<Record<string, JsonValue>>;
  execute(
    command: CommandEnvelope,
    context: CommandExecutionContext,
  ): Promise<CommandOutcome>;
  readonly deprecated?: {
    readonly since: string;
    readonly replacementId?: string;
    readonly removalVersion?: string;
  };
}

export class CommandRegistry extends AuthoritativeRegistry<CommandRegistration> {
  constructor() {
    super("CommandRegistry");
  }
}

export class RegistryCommandDispatcher implements CommandDispatcher {
  readonly #registry: CommandRegistry;
  readonly #services: ServiceCatalog;

  constructor(registry: CommandRegistry, services: ServiceCatalog) {
    this.#registry = registry;
    this.#services = services;
  }

  async dispatch<TValue extends JsonValue = JsonValue>(
    command: CommandEnvelope,
  ): Promise<CommandOutcome<TValue>> {
    return (await this.#registry.require(command.type).execute(command, {
      services: this.#services,
    })) as CommandOutcome<TValue>;
  }
}

export interface SkillCommandRegistration {
  readonly id: string;
  readonly version: string;
  readonly command: `/${string}`;
  readonly skillId: string;
  readonly title: string;
  readonly description: string;
  readonly aliases?: readonly `/${string}`[];
  readonly enabled: boolean;
  readonly unavailableReason?: string;
  readonly deprecated?: {
    readonly since: string;
    readonly replacementId?: string;
    readonly removalVersion?: string;
  };
}

export class SkillCommandRegistry extends AuthoritativeRegistry<SkillCommandRegistration> {
  constructor() {
    super("SkillCommandRegistry");
  }

  resolveCommand(command: string): readonly SkillCommandRegistration[] {
    const normalized = command.startsWith("/") ? command : `/${command}`;
    return Object.freeze(
      this.list().filter(
        (entry) => entry.command === normalized || entry.aliases?.includes(normalized as `/${string}`),
      ),
    );
  }
}

export interface HookUiContributionRegistration<TRenderOutput = unknown> {
  readonly id: string;
  readonly version: string;
  readonly hookId: string;
  readonly lifecyclePoint: string;
  readonly slotId: string;
  readonly order: number;
  render(context: WidgetContext): TRenderOutput;
  readonly deprecated?: {
    readonly since: string;
    readonly replacementId?: string;
    readonly removalVersion?: string;
  };
}

export class HookUiContributionRegistry<TRenderOutput = unknown> extends AuthoritativeRegistry<
  HookUiContributionRegistration<TRenderOutput>
> {
  constructor() {
    super("HookUiContributionRegistry");
  }

  forSlot(slotId: string): readonly HookUiContributionRegistration<TRenderOutput>[] {
    return Object.freeze(
      this.list()
        .filter((entry) => entry.slotId === slotId)
        .sort((left, right) => left.order - right.order || left.id.localeCompare(right.id)),
    );
  }
}

export interface IconRegistration<TRenderOutput = unknown> {
  readonly id: string;
  readonly version: string;
  readonly accessibleLabel?: string;
  render(size: number): TRenderOutput;
  readonly deprecated?: {
    readonly since: string;
    readonly replacementId?: string;
    readonly removalVersion?: string;
  };
}

export class IconRegistry<TRenderOutput = unknown> extends AuthoritativeRegistry<
  IconRegistration<TRenderOutput>
> {
  constructor() {
    super("IconRegistry");
  }
}

export interface LayoutPresetRegistration {
  readonly id: string;
  readonly version: string;
  readonly title: string;
  readonly description?: string;
  readonly manifest: LayoutManifest;
  readonly deprecated?: {
    readonly since: string;
    readonly replacementId?: string;
    readonly removalVersion?: string;
  };
}

export class LayoutPresetRegistry extends AuthoritativeRegistry<LayoutPresetRegistration> {
  constructor() {
    super("LayoutPresetRegistry");
  }

  override register(entry: LayoutPresetRegistration): void {
    assertLayoutPreset(entry);
    super.register(entry);
  }

  override registerAll(entries: readonly LayoutPresetRegistration[]): void {
    entries.forEach(assertLayoutPreset);
    super.registerAll(entries);
  }

  override replace(entry: LayoutPresetRegistration): LayoutPresetRegistration {
    assertLayoutPreset(entry);
    return super.replace(entry);
  }
}

export interface ThemeRegistration {
  readonly id: string;
  readonly version: string;
  readonly title: string;
  readonly snapshot: ThemeSnapshot;
  readonly cssEntry: string;
  readonly deprecated?: {
    readonly since: string;
    readonly replacementId?: string;
    readonly removalVersion?: string;
  };
}

export class ThemeRegistry extends AuthoritativeRegistry<ThemeRegistration> {
  constructor() {
    super("ThemeRegistry");
  }
}

export interface WorkbenchRegistriesOptions<
  TWidgetOutput = unknown,
  TTranscriptOutput = unknown,
  TArtifactOutput = unknown,
  THookOutput = unknown,
  TIconOutput = unknown,
> {
  readonly widgets?: WidgetRegistry<TWidgetOutput>;
  readonly configurationPages?: ConfigurationPageRegistry<TWidgetOutput>;
  readonly transcriptRenderers?: TranscriptRendererRegistry<TTranscriptOutput>;
  readonly artifactRenderers?: ArtifactRendererRegistry<TArtifactOutput>;
  readonly commands?: CommandRegistry;
  readonly skillCommands?: SkillCommandRegistry;
  readonly hookContributions?: HookUiContributionRegistry<THookOutput>;
  readonly icons?: IconRegistry<TIconOutput>;
  readonly layoutPresets?: LayoutPresetRegistry;
  readonly themes?: ThemeRegistry;
}

export class WorkbenchRegistries<
  TWidgetOutput = unknown,
  TTranscriptOutput = unknown,
  TArtifactOutput = unknown,
  THookOutput = unknown,
  TIconOutput = unknown,
> {
  readonly widgets: WidgetRegistry<TWidgetOutput>;
  readonly configurationPages: ConfigurationPageRegistry<TWidgetOutput>;
  readonly transcriptRenderers: TranscriptRendererRegistry<TTranscriptOutput>;
  readonly artifactRenderers: ArtifactRendererRegistry<TArtifactOutput>;
  readonly commands: CommandRegistry;
  readonly skillCommands: SkillCommandRegistry;
  readonly hookContributions: HookUiContributionRegistry<THookOutput>;
  readonly icons: IconRegistry<TIconOutput>;
  readonly layoutPresets: LayoutPresetRegistry;
  readonly themes: ThemeRegistry;

  constructor(options: WorkbenchRegistriesOptions<
    TWidgetOutput,
    TTranscriptOutput,
    TArtifactOutput,
    THookOutput,
    TIconOutput
  > = {}) {
    this.widgets = options.widgets ?? new WidgetRegistry<TWidgetOutput>();
    this.configurationPages = options.configurationPages ?? new ConfigurationPageRegistry<TWidgetOutput>();
    this.transcriptRenderers = options.transcriptRenderers ?? new TranscriptRendererRegistry<TTranscriptOutput>();
    this.artifactRenderers = options.artifactRenderers ?? new ArtifactRendererRegistry<TArtifactOutput>();
    this.commands = options.commands ?? new CommandRegistry();
    this.skillCommands = options.skillCommands ?? new SkillCommandRegistry();
    this.hookContributions = options.hookContributions ?? new HookUiContributionRegistry<THookOutput>();
    this.icons = options.icons ?? new IconRegistry<TIconOutput>();
    this.layoutPresets = options.layoutPresets ?? new LayoutPresetRegistry();
    this.themes = options.themes ?? new ThemeRegistry();
  }
}

function assertWidgetRegistration(entry: WidgetRegistration): void {
  if (entry.id !== entry.descriptor.id || entry.version !== entry.descriptor.version) {
    throw new Error(`Widget registration ${entry.id} identity must match its descriptor`);
  }
}

function assertLayoutPreset(entry: LayoutPresetRegistration): void {
  if (entry.id !== entry.manifest.layoutId || entry.version !== entry.manifest.presetVersion) {
    throw new Error(`Layout preset ${entry.id} identity must match its manifest`);
  }
  assertValidLayout(entry.manifest);
}

function rendererIsolationMatches(
  renderer: ArtifactRendererRegistration,
  artifact: ArtifactDescriptor,
): boolean {
  switch (artifact.trust) {
    case "trusted-text":
      return renderer.isolation === "trusted-dom";
    case "isolated-frame":
      return renderer.isolation === "sandboxed-frame";
    case "download":
      return renderer.isolation === "download-only";
  }
}
