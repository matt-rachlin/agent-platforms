import { useCallback, useRef, useState } from "react";
import { fetchMessages, sendMessage, subscribeToStream } from "../api/client";
import type { ChatMessage, StreamChunk } from "../types";

export function useChat(agentId: string) {
	const [messages, setMessages] = useState<ChatMessage[]>([]);
	const [isThinking, setIsThinking] = useState(false);
	const [toolActivity, setToolActivity] = useState<string[]>([]);
	const [conversationId, setConversationId] = useState<string | null>(null);
	const streamingContent = useRef("");
	const esRef = useRef<EventSource | null>(null);

	const send = useCallback(
		async (text: string, images?: string[]) => {
			// Add user message with images
			setMessages((prev) => [
				...prev,
				{ role: "user", content: text, images },
			]);
			setIsThinking(true);
			setToolActivity([]);
			streamingContent.current = "";

			try {
				const res = await sendMessage(
					text,
					agentId,
					conversationId ?? undefined,
					images,
				);
				setConversationId(res.conversation_id);

				// Add empty assistant message to stream into
				setMessages((prev) => [
					...prev,
					{ role: "assistant", content: "" },
				]);

				esRef.current = subscribeToStream(
					res.stream_url,
					(chunk: StreamChunk) => {
						if (
							chunk.type === "tool_call" ||
							chunk.type === "status"
						) {
							setToolActivity((prev) => [
								...prev,
								chunk.content,
							]);
						} else if (chunk.type === "content") {
							streamingContent.current += chunk.content;
							const content = streamingContent.current;
							setMessages((prev) => {
								const updated = [...prev];
								updated[updated.length - 1] = {
									role: "assistant",
									content,
								};
								return updated;
							});
						}
					},
					() => setIsThinking(false),
					() => setIsThinking(false),
				);
			} catch {
				setIsThinking(false);
				setMessages((prev) => [
					...prev,
					{
						role: "assistant",
						content: "Error: Failed to send message.",
					},
				]);
			}
		},
		[agentId, conversationId],
	);

	const reset = useCallback(() => {
		esRef.current?.close();
		setMessages([]);
		setConversationId(null);
		setIsThinking(false);
		setToolActivity([]);
	}, []);

	const loadConversation = useCallback(async (convId: string) => {
		esRef.current?.close();
		setIsThinking(false);
		setToolActivity([]);
		setConversationId(convId);
		try {
			const msgs = await fetchMessages(convId);
			setMessages(
				msgs
					.filter((m) => m.role === "user" || m.role === "assistant")
					.map((m) => ({
						role: m.role as "user" | "assistant",
						content: m.content,
					})),
			);
		} catch {
			setMessages([]);
		}
	}, []);

	return {
		messages,
		isThinking,
		toolActivity,
		conversationId,
		send,
		reset,
		loadConversation,
	};
}
