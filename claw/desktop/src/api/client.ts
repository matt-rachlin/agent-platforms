import type {
	Agent,
	AgentNode,
	ApprovalRequest,
	ChatMessage,
	ChatResponse,
	Conversation,
	ConversationFolder,
	CostBreakdown,
	DelegationEdge,
	HealthStatus,
	Span,
	StreamChunk,
	WorkspaceFile,
} from "../types";

const BASE_URL = "http://localhost:8100";

export async function fetchHealth(): Promise<HealthStatus> {
	const res = await fetch(`${BASE_URL}/health`);
	return res.json();
}

export async function fetchAgents(): Promise<Agent[]> {
	const res = await fetch(`${BASE_URL}/agents`);
	return res.json();
}

export async function fetchMessages(
	conversationId: string,
): Promise<ChatMessage[]> {
	const res = await fetch(`${BASE_URL}/chat/chat/${conversationId}/messages`);
	return res.json();
}

export async function sendMessage(
	message: string,
	agentId?: string,
	conversationId?: string,
	images?: string[],
): Promise<ChatResponse> {
	const body: Record<string, unknown> = { message, source: "desktop" };
	if (agentId) body.agent_id = agentId;
	if (conversationId) body.conversation_id = conversationId;
	if (images && images.length > 0) body.images = images;

	const res = await fetch(`${BASE_URL}/chat/chat`, {
		method: "POST",
		headers: { "Content-Type": "application/json" },
		body: JSON.stringify(body),
	});
	return res.json();
}

export function subscribeToStream(
	streamUrl: string,
	onChunk: (chunk: StreamChunk) => void,
	onDone: () => void,
	onError?: (err: Event) => void,
): EventSource {
	const es = new EventSource(`${BASE_URL}${streamUrl}`);

	es.addEventListener("chunk", (e) => {
		const chunk: StreamChunk = JSON.parse(e.data);
		onChunk(chunk);
		if (chunk.done) {
			es.close();
			onDone();
		}
	});

	es.addEventListener("done", () => {
		es.close();
		onDone();
	});

	es.onerror = (err) => {
		es.close();
		onError?.(err);
	};

	return es;
}

export async function fetchConversations(
	agentId: string,
): Promise<{ conversations: Conversation[]; folders: ConversationFolder[] }> {
	const res = await fetch(
		`${BASE_URL}/conversations?agent_id=${encodeURIComponent(agentId)}`,
	);
	return res.json();
}

export async function updateConversation(
	id: string,
	data: { title?: string; icon?: string; folder_id?: string | null; position?: number },
): Promise<void> {
	await fetch(`${BASE_URL}/conversations/${id}`, {
		method: "PATCH",
		headers: { "Content-Type": "application/json" },
		body: JSON.stringify(data),
	});
}

export async function createConversationFolder(
	agentId: string,
	name: string,
	parentId?: string,
): Promise<{ id: string }> {
	const res = await fetch(`${BASE_URL}/conversations/folders`, {
		method: "POST",
		headers: { "Content-Type": "application/json" },
		body: JSON.stringify({
			agent_id: agentId,
			name,
			parent_id: parentId,
		}),
	});
	return res.json();
}

export async function deleteConversation(id: string): Promise<void> {
	await fetch(`${BASE_URL}/conversations/${id}`, { method: "DELETE" });
}

export async function deleteConversationFolder(id: string): Promise<void> {
	await fetch(`${BASE_URL}/conversations/folders/${id}`, {
		method: "DELETE",
	});
}

export async function fetchContextUsage(
	conversationId: string,
): Promise<{
	tokens_used: number;
	context_limit: number;
	usage_percent: number;
}> {
	const res = await fetch(`${BASE_URL}/conversations/${conversationId}/context`);
	return res.json();
}

export async function compactConversation(
	conversationId: string,
): Promise<Record<string, unknown>> {
	const res = await fetch(
		`${BASE_URL}/conversations/${conversationId}/compact`,
		{ method: "POST" },
	);
	return res.json();
}

export function subscribeToActivity(
	onEvent: (event: Record<string, unknown>) => void,
): EventSource {
	const es = new EventSource(`${BASE_URL}/activity/stream`);

	es.onmessage = (e) => {
		onEvent(JSON.parse(e.data));
	};

	return es;
}

export async function fetchTraces(convId: string): Promise<Span[]> {
	const res = await fetch(`${BASE_URL}/conversations/${convId}/traces`);
	return res.json();
}

export async function fetchConversationCost(convId: string): Promise<CostBreakdown> {
	const res = await fetch(`${BASE_URL}/conversations/${convId}/cost`);
	return res.json();
}

export async function fetchSessionCost(): Promise<CostBreakdown> {
	const res = await fetch(`${BASE_URL}/cost/session`);
	return res.json();
}

export async function fetchTopology(): Promise<{ nodes: AgentNode[]; edges: DelegationEdge[] }> {
	const res = await fetch(`${BASE_URL}/agents/topology`);
	return res.json();
}

export async function fetchWorkspaceFiles(agentId: string): Promise<WorkspaceFile[]> {
	const res = await fetch(`${BASE_URL}/agents/${agentId}/files`);
	return res.json();
}

export async function fetchFileContent(agentId: string, path: string): Promise<string> {
	const res = await fetch(
		`${BASE_URL}/agents/${agentId}/files/content?path=${encodeURIComponent(path)}`,
	);
	return res.text();
}

export async function respondToApproval(
	id: string,
	action: "approve" | "reject",
	params?: Record<string, unknown>,
): Promise<void> {
	await fetch(`${BASE_URL}/approvals/${id}`, {
		method: "POST",
		headers: { "Content-Type": "application/json" },
		body: JSON.stringify({ action, params }),
	});
}

export async function globalSearch(
	q: string,
	scope?: "conversations" | "files" | "all",
): Promise<Record<string, unknown>[]> {
	const params = new URLSearchParams({ q });
	if (scope) params.set("scope", scope);
	const res = await fetch(`${BASE_URL}/search?${params}`);
	return res.json();
}

export function subscribeToTraces(
	convId: string,
	onSpan: (span: Span) => void,
): EventSource {
	const es = new EventSource(`${BASE_URL}/conversations/${convId}/traces/stream`);
	es.onmessage = (e) => {
		onSpan(JSON.parse(e.data));
	};
	return es;
}

export function subscribeToApprovals(
	onReq: (req: ApprovalRequest) => void,
): EventSource {
	const es = new EventSource(`${BASE_URL}/approvals/stream`);
	es.onmessage = (e) => {
		onReq(JSON.parse(e.data));
	};
	return es;
}
