export interface Agent {
	id: string;
	name: string;
	model: string;
}

export interface HealthStatus {
	status: "ok" | "degraded";
	db: boolean;
	redis: boolean;
	ollama: boolean;
}

export interface ChatMessage {
	id?: string;
	role: "user" | "assistant";
	content: string;
	images?: string[]; // data URLs for user-attached images
	model?: string;
	created_at?: string;
}

export interface StreamChunk {
	content: string;
	done: boolean;
	type: "content" | "tool_call" | "tool_result" | "status";
}

export interface ChatResponse {
	conversation_id: string;
	agent_id: string;
	stream_url: string;
}

export interface Conversation {
	id: string;
	agent_id: string;
	title: string | null;
	icon: string;
	folder_id: string | null;
	position: number;
	updated_at: string | null;
	context_usage_percent: number | null;
}

export interface ConversationFolder {
	id: string;
	name: string;
	agent_id: string;
	parent_id: string | null;
	position: number;
}

export interface ActivityEvent {
	event_type: string;
	agent_id: string;
	conversation_id: string;
	data: Record<string, unknown>;
	timestamp: string;
}

export interface Span {
	id: string;
	parentId: string | null;
	type: "agent" | "llm" | "tool" | "delegate" | "think";
	name: string;
	agentId: string;
	startTime: string;
	endTime: string | null;
	tokens: { input: number; output: number } | null;
	cost: number | null;
	status: "running" | "success" | "error";
	data: Record<string, unknown>;
	children: Span[];
}

export interface AgentNode {
	id: string;
	name: string;
	model: string;
	state: "active" | "working" | "idle" | "error" | "done";
	cost: number;
}

export interface DelegationEdge {
	source: string;
	target: string;
	active: boolean;
	depth: number;
}

export interface CostBreakdown {
	totalCost: number;
	totalTokens: { input: number; output: number };
	perAgent: Record<string, number>;
	duration: number;
}

export interface ApprovalRequest {
	id: string;
	agentId: string;
	toolName: string;
	params: Record<string, unknown>;
}

export interface WorkspaceFile {
	path: string;
	name: string;
	size: number;
	modified: string;
	isDir: boolean;
	isNew: boolean;
}

export interface PlanStep {
	index: number;
	description: string;
	status: "done" | "current" | "pending";
	cost: number | null;
	duration: number | null;
	trace: string | null;
}
