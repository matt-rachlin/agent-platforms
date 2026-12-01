import type { EntityRef } from "./ids.ts";
import type { JsonValue } from "./json.ts";

export interface NavigationTarget {
  readonly surface: string;
  readonly entity?: EntityRef;
  readonly params?: Readonly<Record<string, JsonValue>>;
}

export interface NavigationService {
  navigate(target: NavigationTarget): void;
  back(): void;
}

export interface SelectionSnapshot {
  readonly workspaceId?: string;
  readonly runId?: string;
  readonly taskId?: string;
  readonly agentId?: string;
  readonly processId?: string;
  readonly artifactId?: string;
  readonly configurationPageId?: string;
  /** Turn policy for the next message: discuss, plan, execute or review. */
  readonly turnMode?: string;
  readonly [scope: string]: string | undefined;
}

export interface SelectionService {
  current(): SelectionSnapshot;
  select(scope: string, id: string | undefined): void;
  subscribe(listener: (selection: SelectionSnapshot) => void): () => void;
}
