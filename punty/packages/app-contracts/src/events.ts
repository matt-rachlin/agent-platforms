import type { CorrelationId, EventId, ProjectionKey } from "./ids.ts";
import type { JsonValue } from "./json.ts";

export interface CanonicalEvent<TPayload extends JsonValue = JsonValue> {
  readonly eventId: EventId;
  readonly eventType: string;
  readonly occurredAt: string;
  readonly cursor: string;
  readonly correlationId: CorrelationId;
  readonly causationId?: EventId;
  readonly actor: {
    readonly type: "operator" | "agent" | "service" | "system";
    readonly id: string;
  };
  readonly workspaceId?: string;
  readonly runId?: string;
  readonly resource?: {
    readonly projection: ProjectionKey;
    readonly id?: string;
  };
  readonly policy?: {
    readonly decisionId?: string;
    readonly version?: string;
  };
  readonly evidence?: Readonly<Record<string, JsonValue>>;
  readonly payload: TPayload;
}

export type EventUnsubscribe = () => void;

export interface EventSubscription {
  subscribe(
    eventTypes: readonly string[],
    listener: (event: CanonicalEvent) => void,
  ): EventUnsubscribe;
}
