import { useCallback, useEffect, useState } from "react";
import {
	createConversationFolder,
	deleteConversationFolder,
	fetchContextUsage,
	fetchConversations,
	updateConversation,
} from "../api/client";
import type { Conversation, ConversationFolder } from "../types";

export function useConversations(agentId: string) {
	const [conversations, setConversations] = useState<Conversation[]>([]);
	const [folders, setFolders] = useState<ConversationFolder[]>([]);

	const refresh = useCallback(async () => {
		try {
			const data = await fetchConversations(agentId);
			// Fetch context usage for each conversation
			const withUsage = await Promise.all(
				data.conversations.map(async (c) => {
					try {
						const ctx = await fetchContextUsage(c.id);
						return { ...c, context_usage_percent: ctx.usage_percent };
					} catch {
						return { ...c, context_usage_percent: null };
					}
				}),
			);
			setConversations(withUsage);
			setFolders(data.folders);
		} catch {
			setConversations([]);
			setFolders([]);
		}
	}, [agentId]);

	useEffect(() => {
		refresh();
	}, [refresh]);

	const moveConversation = useCallback(
		async (convId: string, folderId: string | null, position = 0) => {
			// Optimistic update
			setConversations((prev) =>
				prev.map((c) =>
					c.id === convId
						? { ...c, folder_id: folderId, position }
						: c,
				),
			);
			await updateConversation(convId, {
				folder_id: folderId,
				position,
			});
		},
		[],
	);

	const renameConversation = useCallback(
		async (convId: string, title: string) => {
			setConversations((prev) =>
				prev.map((c) => (c.id === convId ? { ...c, title } : c)),
			);
			await updateConversation(convId, { title });
		},
		[],
	);

	const addFolder = useCallback(
		async (name: string) => {
			const result = await createConversationFolder(agentId, name);
			await refresh();
			return result.id;
		},
		[agentId, refresh],
	);

	const removeFolder = useCallback(
		async (folderId: string) => {
			await deleteConversationFolder(folderId);
			await refresh();
		},
		[refresh],
	);

	return {
		conversations,
		folders,
		refresh,
		moveConversation,
		renameConversation,
		addFolder,
		removeFolder,
	};
}
