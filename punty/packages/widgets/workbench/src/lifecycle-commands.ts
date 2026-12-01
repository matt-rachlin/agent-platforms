import {
  HOOK_LIFECYCLE_COMMAND_IDS,
  SKILL_LIFECYCLE_COMMAND_IDS,
  type CommandEnvelope,
  type CommandOutcome,
  type HookInvocationContextInput,
  type HookManifestDocument,
  type JsonValue,
  type ServiceCatalog,
  type SkillCreateInput,
  type SkillLifecycleInput,
  type SkillStatus,
  type SkillTestInput,
  type SkillVersionCreateInput,
  type UserActionCommand,
} from "@punty/app-contracts";
import type { CommandExecutionContext, CommandRegistration, CommandRegistry } from "@punty/widget-runtime";

type LifecycleExecutor = (
  payload: Readonly<Record<string, JsonValue>>,
  services: ServiceCatalog,
  command: UserActionCommand,
) => Promise<unknown>;

class LifecycleCommandInputError extends Error {}

export function registerLifecycleCommands(registry: CommandRegistry): void {
  registry.registerAll([
    lifecycleCommand(SKILL_LIFECYCLE_COMMAND_IDS.create, "Create Skill", async (payload, services, command) =>
      services.skills.create(skillCreateInput(record(payload, "input")), command)),
    lifecycleCommand(SKILL_LIFECYCLE_COMMAND_IDS.createVersion, "Create immutable Skill version", async (payload, services, command) =>
      services.skills.createVersion(text(payload, "skillId"), skillVersionInput(record(payload, "input")), command)),
    lifecycleCommand(SKILL_LIFECYCLE_COMMAND_IDS.setStatus, "Change Skill status", async (payload, services, command) =>
      services.skills.setStatus(text(payload, "skillId"), skillStatus(payload.status), skillLifecycleInput(record(payload, "input")), command)),
    lifecycleCommand(SKILL_LIFECYCLE_COMMAND_IDS.test, "Test Skill", async (payload, services, command) =>
      services.skills.test(text(payload, "skillId"), skillTestInput(record(payload, "input")), command)),
    lifecycleCommand(SKILL_LIFECYCLE_COMMAND_IDS.delete, "Delete draft Skill", async (payload, services, command) =>
      services.skills.delete(text(payload, "skillId"), skillLifecycleInput(record(payload, "input")), command)),
    lifecycleCommand(HOOK_LIFECYCLE_COMMAND_IDS.create, "Create Hook", async (payload, services, command) =>
      services.hooks.create(optionalText(payload, "workspaceId"), hookManifest(record(payload, "manifest")), command)),
    lifecycleCommand(HOOK_LIFECYCLE_COMMAND_IDS.createVersion, "Create immutable Hook version", async (payload, services, command) =>
      services.hooks.createVersion(text(payload, "hookId"), hookManifest(record(payload, "manifest")), integer(payload, "expectedRevision"), command)),
    lifecycleCommand(HOOK_LIFECYCLE_COMMAND_IDS.setEnabled, "Enable or disable Hook", async (payload, services, command) =>
      services.hooks.setEnabled(text(payload, "hookId"), booleanValue(payload, "enabled"), integer(payload, "expectedRevision"), command)),
    lifecycleCommand(HOOK_LIFECYCLE_COMMAND_IDS.deprecate, "Deprecate Hook", async (payload, services, command) =>
      services.hooks.deprecate(text(payload, "hookId"), integer(payload, "expectedRevision"), command)),
    lifecycleCommand(HOOK_LIFECYCLE_COMMAND_IDS.test, "Test registered Hook", async (payload, services, command) =>
      services.hooks.test(text(payload, "hookId"), hookContext(record(payload, "context")), command)),
    lifecycleCommand(HOOK_LIFECYCLE_COMMAND_IDS.simulate, "Simulate Hook manifest", async (payload, services, command) =>
      services.hooks.simulate(hookManifest(record(payload, "manifest")), hookContext(record(payload, "context")), command)),
  ]);
}

function lifecycleCommand(id: string, title: string, run: LifecycleExecutor): CommandRegistration {
  return Object.freeze({
    id,
    version: "1.0.0",
    title,
    description: "Execute a typed lifecycle mutation through the scoped platform service catalog.",
    async execute(envelope: CommandEnvelope, execution: CommandExecutionContext): Promise<CommandOutcome> {
      try {
        const payload = commandPayload(envelope);
        const action = userAction(payload);
        const value = await run(payload, execution.services, action);
        return Object.freeze({
          status: "completed" as const,
          correlationId: envelope.correlationId ?? `${id}:${action.idempotencyKey}`,
          value: value as unknown as JsonValue,
        });
      } catch (error) {
        const invalid = error instanceof LifecycleCommandInputError;
        return Object.freeze({
          status: "failed" as const,
          code: invalid ? "lifecycle.command.invalid" : "lifecycle.command.unavailable",
          message: error instanceof Error ? error.message : `${title} unavailable`,
          retryable: !invalid,
        });
      }
    },
  });
}

function commandPayload(command: CommandEnvelope): Readonly<Record<string, JsonValue>> {
  if (!isRecord(command.payload)) throw new LifecycleCommandInputError(`${command.type} requires an object payload`);
  return command.payload;
}

function userAction(payload: Readonly<Record<string, JsonValue>>): UserActionCommand {
  const idempotencyKey = text(payload, "idempotencyKey");
  if (idempotencyKey.length < 8 || idempotencyKey.length > 256) throw new LifecycleCommandInputError("idempotencyKey must contain 8-256 characters");
  return Object.freeze({ idempotencyKey });
}

function skillCreateInput(value: Readonly<Record<string, JsonValue>>): SkillCreateInput {
  const workspaceId = text(value, "workspaceId");
  const runId = optionalText(value, "runId");
  const packageValue = record(value, "package");
  record(packageValue, "manifest");
  record(packageValue, "files");
  return Object.freeze({ workspaceId, ...(runId === undefined ? {} : { runId }), package: packageValue as unknown as SkillCreateInput["package"] });
}

function skillVersionInput(value: Readonly<Record<string, JsonValue>>): SkillVersionCreateInput {
  const input = skillCreateInput(value);
  const expectedRevision = integer(value, "expectedRevision");
  return Object.freeze({ ...input, expectedRevision });
}

function skillLifecycleInput(value: Readonly<Record<string, JsonValue>>): SkillLifecycleInput {
  const workspaceId = text(value, "workspaceId");
  const runId = optionalText(value, "runId");
  const expectedRevision = integer(value, "expectedRevision");
  return Object.freeze({ workspaceId, ...(runId === undefined ? {} : { runId }), expectedRevision });
}

function skillTestInput(value: Readonly<Record<string, JsonValue>>): SkillTestInput {
  const workspaceId = text(value, "workspaceId");
  const runId = optionalText(value, "runId");
  const suiteRef = optionalText(value, "suiteRef");
  return Object.freeze({ workspaceId, ...(runId === undefined ? {} : { runId }), ...(suiteRef === undefined ? {} : { suiteRef }) });
}

function skillStatus(value: JsonValue | undefined): Exclude<SkillStatus, "draft"> {
  if (value === "enabled" || value === "disabled" || value === "deprecated") return value;
  throw new LifecycleCommandInputError("status must be enabled, disabled, or deprecated");
}

function hookManifest(value: Readonly<Record<string, JsonValue>>): HookManifestDocument {
  for (const field of ["hook_id", "name", "title", "version", "lifecycle_point", "kind", "scope", "status", "failure_policy"] as const) text(value, field);
  record(value, "execution");
  record(value, "input_schema");
  record(value, "output_schema");
  return value as unknown as HookManifestDocument;
}

function hookContext(value: Readonly<Record<string, JsonValue>>): HookInvocationContextInput {
  text(value, "workspaceId");
  text(value, "correlationId");
  record(value, "payload");
  return value as unknown as HookInvocationContextInput;
}

function record(value: Readonly<Record<string, JsonValue>>, key: string): Readonly<Record<string, JsonValue>> {
  const candidate = value[key];
  if (!isRecord(candidate)) throw new LifecycleCommandInputError(`${key} must be an object`);
  return candidate;
}

function text(value: Readonly<Record<string, JsonValue>>, key: string): string {
  const candidate = value[key];
  if (typeof candidate !== "string" || !candidate.trim()) throw new LifecycleCommandInputError(`${key} must be a non-empty string`);
  return candidate;
}

function optionalText(value: Readonly<Record<string, JsonValue>>, key: string): string | undefined {
  const candidate = value[key];
  if (candidate === undefined) return undefined;
  if (typeof candidate !== "string" || !candidate.trim()) throw new LifecycleCommandInputError(`${key} must be a non-empty string when supplied`);
  return candidate;
}

function integer(value: Readonly<Record<string, JsonValue>>, key: string): number {
  const candidate = value[key];
  if (typeof candidate !== "number" || !Number.isInteger(candidate) || candidate < 1) throw new LifecycleCommandInputError(`${key} must be a positive integer`);
  return candidate;
}

function booleanValue(value: Readonly<Record<string, JsonValue>>, key: string): boolean {
  const candidate = value[key];
  if (typeof candidate !== "boolean") throw new LifecycleCommandInputError(`${key} must be a boolean`);
  return candidate;
}

function isRecord(value: JsonValue | undefined): value is Readonly<Record<string, JsonValue>> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
