import {
  createElectronApplicationPlatform,
  type ElectronApplicationPlatform,
} from "@punty/platform-electron";
import {
  WorkbenchRuntime,
  type LayoutEnvironment,
  type ResolvedLayout,
  type WorkbenchRuntimeDependencies,
  type WorkbenchRegistries,
} from "@punty/widget-runtime";

export interface ElectronRendererHostOptions<TRenderOutput = unknown> {
  readonly bridge?: unknown;
  readonly registries: WorkbenchRegistries<TRenderOutput>;
  readonly widgetContext: WorkbenchRuntimeDependencies;
  readonly initialLayout: {
    readonly presetId: string;
    readonly environment: LayoutEnvironment;
  };
}

export interface ElectronRendererHost<TRenderOutput = unknown> {
  readonly host: ElectronApplicationPlatform;
  readonly runtime: WorkbenchRuntime<TRenderOutput>;
  readonly layout: ResolvedLayout<TRenderOutput>;
}

export function createElectronRendererHost<TRenderOutput = unknown>(
  options: ElectronRendererHostOptions<TRenderOutput>,
): ElectronRendererHost<TRenderOutput> {
  const candidate = options.bridge ?? window.puntyHost;
  const runtime = new WorkbenchRuntime(options.registries, options.widgetContext);
  return Object.freeze({
    host: createElectronApplicationPlatform(candidate, {
      services: options.widgetContext.services,
      events: options.widgetContext.events,
    }),
    runtime,
    layout: runtime.resolvePreset(
      options.initialLayout.presetId,
      options.initialLayout.environment,
    ),
  });
}
