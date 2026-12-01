export type WidgetId = string;
export type CommandId = string;
export type ProjectionKey = string;

export interface WidgetDescriptor {
  widgetId: WidgetId;
  version: string;
  title: string;
  icon?: string;
  category: string;
  minSize: { width: number; height: number };
  preferredRegion?: string;
  requiredProjections: ProjectionKey[];
  commands: CommandId[];
  settingsSchema?: object;
  stateSchema?: object;
  migrations?: readonly string[];
  slots?: readonly string[];
  capabilities?: readonly string[];
}

export interface WidgetContext {
  select<T>(projection: ProjectionKey, selector: (value: unknown) => T): T;
  dispatch(command: { type: CommandId; payload: unknown }): Promise<unknown>;
  navigate(target: unknown): void;
  getLocalState<T>(): T;
  setLocalState<T>(next: T): void;
  announce(message: string): void;
}

export interface WidgetFactory {
  descriptor: WidgetDescriptor;
  create(context: WidgetContext): JSX.Element;
}
