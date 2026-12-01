import type { CommandId, CorrelationId } from "./ids.ts";
import type { JsonValue } from "./json.ts";

export interface CommandEnvelope<TPayload extends JsonValue = JsonValue> {
  readonly type: CommandId;
  readonly payload: TPayload;
  readonly correlationId?: CorrelationId;
  readonly expectedRevision?: number;
}

export type CommandOutcome<TValue extends JsonValue = JsonValue> =
  | {
      readonly status: "accepted" | "completed";
      readonly correlationId: CorrelationId;
      readonly value?: TValue;
    }
  | {
      readonly status: "rejected" | "failed";
      readonly correlationId?: CorrelationId;
      readonly code: string;
      readonly message: string;
      readonly retryable: boolean;
    };

export interface CommandDispatcher {
  dispatch<TValue extends JsonValue = JsonValue>(
    command: CommandEnvelope,
  ): Promise<CommandOutcome<TValue>>;
}
