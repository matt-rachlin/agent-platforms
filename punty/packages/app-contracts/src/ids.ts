export type WorkspaceId = string;
export type RunId = string;
export type TaskId = string;
export type AgentId = string;
export type SkillId = string;
export type HookId = string;
export type RepositoryId = string;
export type WorktreeId = string;
export type ModelId = string;
export type ToolId = string;
export type ProcessId = string;
export type ArtifactId = string;
export type ApprovalId = string;
export type CommandId = string;
export type IconId = string;
export type ThemeId = string;
export type WidgetId = string;
export type LayoutPresetId = string;
export type CorrelationId = string;
export type EventId = string;
export type ProjectionKey = string;

export interface EntityRef {
  readonly kind: string;
  readonly id: string;
}
