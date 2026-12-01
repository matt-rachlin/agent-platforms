import type { WidgetContextDependencies, WidgetMount, WidgetRegistration } from "./contracts.ts";
import { createWidgetContext } from "./context.ts";
import {
  assertValidLayout,
  evaluateLayoutCondition,
  type ConditionalLayoutNode,
  type LayoutEnvironment,
  type LayoutManifest,
  type LayoutNode,
  type LayoutTab,
  type OverlaySlotLayoutNode,
  type SplitLayoutNode,
  type StackLayoutNode,
  type TabsLayoutNode,
  type WidgetLayoutNode,
} from "./layout.ts";
import type {
  ArtifactDescriptor,
  TranscriptBlock,
} from "./registries.ts";
import { RegistryCommandDispatcher, WorkbenchRegistries } from "./registries.ts";

export type WorkbenchRuntimeDependencies = Omit<WidgetContextDependencies, "commands">;

export interface MissingWidgetDiagnostic {
  readonly code: "widget.missing";
  readonly widgetId: string;
  readonly instanceId: string;
  readonly title: string;
  readonly message: string;
  readonly recoverable: true;
}

export interface WidgetMountDiagnostic {
  readonly code: "widget.mount_failed";
  readonly widgetId: string;
  readonly instanceId: string;
  readonly title: string;
  readonly message: string;
  readonly recoverable: true;
}

export type WidgetMountResult<TWidgetOutput> =
  | WidgetMount<TWidgetOutput>
  | MissingWidgetDiagnostic
  | WidgetMountDiagnostic;

export type ResolvedWidgetLayoutNode<TRenderOutput> =
  | {
      readonly type: "widget";
      readonly id: string;
      readonly source: WidgetLayoutNode;
      readonly status: "ready";
      readonly registration: WidgetRegistration<TRenderOutput>;
    }
  | {
      readonly type: "widget";
      readonly id: string;
      readonly source: WidgetLayoutNode;
      readonly status: "missing";
      readonly diagnostic: MissingWidgetDiagnostic;
    };

export interface ResolvedSplitLayoutNode<TRenderOutput> {
  readonly type: "split";
  readonly id: string;
  readonly source: SplitLayoutNode;
  readonly children: readonly ResolvedLayoutNode<TRenderOutput>[];
}

export interface ResolvedStackLayoutNode<TRenderOutput> {
  readonly type: "stack";
  readonly id: string;
  readonly source: StackLayoutNode;
  readonly children: readonly ResolvedLayoutNode<TRenderOutput>[];
}

export interface ResolvedTab<TRenderOutput> extends Omit<LayoutTab, "node"> {
  readonly node: ResolvedLayoutNode<TRenderOutput>;
}

export interface ResolvedTabsLayoutNode<TRenderOutput> {
  readonly type: "tabs";
  readonly id: string;
  readonly source: TabsLayoutNode;
  readonly tabs: readonly ResolvedTab<TRenderOutput>[];
}

export interface ResolvedOverlaySlotLayoutNode<TRenderOutput> {
  readonly type: "overlay-slot";
  readonly id: string;
  readonly source: OverlaySlotLayoutNode;
  readonly base: ResolvedLayoutNode<TRenderOutput>;
  readonly overlays: readonly ResolvedLayoutNode<TRenderOutput>[];
}

export interface ResolvedConditionalLayoutNode<TRenderOutput> {
  readonly type: "conditional";
  readonly id: string;
  readonly source: ConditionalLayoutNode;
  readonly matched: boolean;
  readonly active?: ResolvedLayoutNode<TRenderOutput>;
}

export type ResolvedLayoutNode<TRenderOutput = unknown> =
  | ResolvedWidgetLayoutNode<TRenderOutput>
  | ResolvedSplitLayoutNode<TRenderOutput>
  | ResolvedStackLayoutNode<TRenderOutput>
  | ResolvedTabsLayoutNode<TRenderOutput>
  | ResolvedOverlaySlotLayoutNode<TRenderOutput>
  | ResolvedConditionalLayoutNode<TRenderOutput>;

export interface ResolvedLayout<TRenderOutput = unknown> {
  readonly manifest: LayoutManifest;
  readonly root: ResolvedLayoutNode<TRenderOutput>;
  readonly diagnostics: readonly MissingWidgetDiagnostic[];
}

export class WorkbenchRuntime<
  TWidgetOutput = unknown,
  TTranscriptOutput = unknown,
  TArtifactOutput = unknown,
  THookOutput = unknown,
  TIconOutput = unknown,
> {
  readonly registries: WorkbenchRegistries<
    TWidgetOutput,
    TTranscriptOutput,
    TArtifactOutput,
    THookOutput,
    TIconOutput
  >;
  readonly #dependencies: WidgetContextDependencies;

  constructor(
    registries: WorkbenchRegistries<
      TWidgetOutput,
      TTranscriptOutput,
      TArtifactOutput,
      THookOutput,
      TIconOutput
    >,
    dependencies: WorkbenchRuntimeDependencies,
  ) {
    this.registries = registries;
    this.#dependencies = Object.freeze({
      ...dependencies,
      commands: new RegistryCommandDispatcher(registries.commands, dependencies.services),
    });
  }

  resolvePreset(presetId: string, environment: LayoutEnvironment): ResolvedLayout<TWidgetOutput> {
    const preset = this.registries.layoutPresets.require(presetId);
    return this.resolveLayout(preset.manifest, environment);
  }

  resolveLayout(manifest: LayoutManifest, environment: LayoutEnvironment): ResolvedLayout<TWidgetOutput> {
    assertValidLayout(manifest);
    const diagnostics: MissingWidgetDiagnostic[] = [];
    const root = this.#resolveNode(manifest.root, environment, diagnostics);
    return Object.freeze({
      manifest,
      root,
      diagnostics: Object.freeze(diagnostics),
    });
  }

  mountWidget(node: ResolvedWidgetLayoutNode<TWidgetOutput>): WidgetMountResult<TWidgetOutput> {
    if (node.status === "missing") {
      return node.diagnostic;
    }
    try {
      return this.#mount(node.registration, node.source.instanceId, node.source.settings);
    } catch {
      return Object.freeze({
        code: "widget.mount_failed",
        widgetId: node.registration.id,
        instanceId: node.source.instanceId,
        title: "Widget recovery required",
        message: "This widget could not mount because its settings or local state were invalid. Other widgets remain available.",
        recoverable: true,
      });
    }
  }

  mountConfigurationPage(pageId: string, instanceId = `configuration.${pageId}`): WidgetMount<TWidgetOutput> {
    const page = this.registries.configurationPages.require(pageId);
    return this.#mount(page.widget, instanceId);
  }

  renderTranscript(block: TranscriptBlock, context: WidgetMount<TWidgetOutput>["context"]): TTranscriptOutput {
    const renderer = this.registries.transcriptRenderers.rendererFor(block);
    if (renderer === undefined) {
      throw new Error(`No transcript renderer supports ${block.kind}`);
    }
    return renderer.render(block, context);
  }

  renderArtifact(
    artifact: ArtifactDescriptor,
    context: WidgetMount<TWidgetOutput>["context"],
  ): TArtifactOutput {
    const renderer = this.registries.artifactRenderers.rendererFor(artifact);
    if (renderer === undefined) {
      throw new Error(`No artifact renderer supports ${artifact.mediaType}`);
    }
    return renderer.render(artifact, context);
  }

  #mount(
    registration: WidgetRegistration<TWidgetOutput>,
    instanceId: string,
    settings?: WidgetLayoutNode["settings"],
  ): WidgetMount<TWidgetOutput> {
    const context = createWidgetContext(registration.descriptor, instanceId, this.#dependencies, settings);
    return Object.freeze({
      registration,
      context,
      output: registration.factory.create(context),
    });
  }

  #resolveNode(
    node: LayoutNode,
    environment: LayoutEnvironment,
    diagnostics: MissingWidgetDiagnostic[],
  ): ResolvedLayoutNode<TWidgetOutput> {
    switch (node.type) {
      case "widget": {
        const registration = this.registries.widgets.resolve(node.widgetId);
        if (registration === undefined) {
          const diagnostic: MissingWidgetDiagnostic = Object.freeze({
            code: "widget.missing",
            widgetId: node.widgetId,
            instanceId: node.instanceId,
            title: "Widget unavailable",
            message: `The layout references ${node.widgetId}, but no compatible widget is registered.`,
            recoverable: true,
          });
          diagnostics.push(diagnostic);
          return Object.freeze({
            type: "widget",
            id: node.id,
            source: node,
            status: "missing",
            diagnostic,
          });
        }
        return Object.freeze({
          type: "widget",
          id: node.id,
          source: node,
          status: "ready",
          registration,
        });
      }
      case "split":
        return Object.freeze({
          type: "split",
          id: node.id,
          source: node,
          children: node.children.map((child) => this.#resolveNode(child, environment, diagnostics)),
        });
      case "stack":
        return Object.freeze({
          type: "stack",
          id: node.id,
          source: node,
          children: node.children.map((child) => this.#resolveNode(child, environment, diagnostics)),
        });
      case "tabs":
        return Object.freeze({
          type: "tabs",
          id: node.id,
          source: node,
          tabs: node.tabs.map((tab) =>
            Object.freeze({
              id: tab.id,
              title: tab.title,
              node: this.#resolveNode(tab.node, environment, diagnostics),
            }),
          ),
        });
      case "overlay-slot":
        return Object.freeze({
          type: "overlay-slot",
          id: node.id,
          source: node,
          base: this.#resolveNode(node.base, environment, diagnostics),
          overlays: node.overlays.map((overlay) => this.#resolveNode(overlay, environment, diagnostics)),
        });
      case "conditional": {
        const matched = evaluateLayoutCondition(node.condition, environment);
        const selected = matched ? node.whenTrue : node.whenFalse;
        return Object.freeze({
          type: "conditional",
          id: node.id,
          source: node,
          matched,
          ...(selected === undefined
            ? {}
            : { active: this.#resolveNode(selected, environment, diagnostics) }),
        });
      }
    }
  }
}
