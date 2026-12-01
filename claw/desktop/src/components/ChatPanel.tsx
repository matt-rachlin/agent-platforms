import { useEffect, useRef } from "react";
import type { ChatMessage } from "../types";
import type { ImageAttachment } from "./ChatInput";
import { ChatInput } from "./ChatInput";
import { MessageBubble } from "./MessageBubble";
import { ThinkingIndicator } from "./ThinkingIndicator";

interface Props {
	messages: ChatMessage[];
	isThinking: boolean;
	toolActivity: string[];
	onSend: (text: string, images: ImageAttachment[]) => void;
	agentName: string;
	contextUsagePercent: number | null;
	onCompact: (() => void) | null;
}

export function ChatPanel({
	messages,
	isThinking,
	toolActivity,
	onSend,
	agentName,
	contextUsagePercent,
	onCompact,
}: Props) {
	const bottomRef = useRef<HTMLDivElement>(null);

	useEffect(() => {
		bottomRef.current?.scrollIntoView({ behavior: "smooth" });
	}, [messages, isThinking, toolActivity]);

	return (
		<div className="flex flex-col flex-1 h-full">
			<div
				className="flex items-center justify-between px-4 py-2 text-sm"
				style={{
					borderBottom: "1px solid var(--border)",
					color: "var(--text-secondary)",
				}}
			>
				<span className="font-medium">{agentName}</span>
				<div className="flex items-center gap-2">
					{contextUsagePercent != null && contextUsagePercent > 0 && (
						<span
							className="text-xs"
							style={{
								color:
									contextUsagePercent > 80
										? "#f85149"
										: contextUsagePercent > 50
											? "#d29922"
											: "var(--text-secondary)",
							}}
						>
							{contextUsagePercent.toFixed(0)}%
						</span>
					)}
					{onCompact && contextUsagePercent != null && contextUsagePercent > 20 && (
						<button
							type="button"
							onClick={onCompact}
							className="text-xs px-2 py-0.5 rounded cursor-pointer"
							style={{
								background: "var(--bg-tertiary)",
								color: "var(--text-secondary)",
								border: "1px solid var(--border)",
							}}
							title="Compact conversation — summarize older messages to free context"
						>
							Compact
						</button>
					)}
				</div>
			</div>

			<div className="flex-1 overflow-y-auto">
				{messages.length === 0 && !isThinking && (
					<div
						className="flex items-center justify-center h-full text-sm"
						style={{ color: "var(--text-secondary)" }}
					>
						Start a conversation with {agentName}
					</div>
				)}

				{messages.map((msg, i) => (
					<MessageBubble key={`msg-${i}`} message={msg} />
				))}

				{isThinking && <ThinkingIndicator toolActivity={toolActivity} />}

				<div ref={bottomRef} />
			</div>

			<ChatInput onSend={onSend} disabled={isThinking} />
		</div>
	);
}
