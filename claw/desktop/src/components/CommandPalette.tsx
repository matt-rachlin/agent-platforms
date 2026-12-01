import { Command } from "cmdk";
import { useEffect } from "react";
import type { Agent, Conversation } from "../types";

interface CommandPaletteProps {
	open: boolean;
	onClose: () => void;
	agents: Agent[];
	conversations: Conversation[];
	onSelectAgent: (id: string) => void;
	onSelectConversation: (id: string) => void;
	onNewChat: () => void;
	onToggleTerminal: () => void;
	onCompact?: (() => void) | null;
}

export function CommandPalette({
	open,
	onClose,
	agents,
	conversations,
	onSelectAgent,
	onSelectConversation,
	onNewChat,
	onToggleTerminal,
	onCompact,
}: CommandPaletteProps) {
	useEffect(() => {
		const handler = (e: KeyboardEvent) => {
			if (e.key === "Escape") onClose();
		};
		if (open) document.addEventListener("keydown", handler);
		return () => document.removeEventListener("keydown", handler);
	}, [open, onClose]);

	if (!open) return null;

	const run = (fn: () => void) => {
		fn();
		onClose();
	};

	return (
		<div className="cmd-backdrop" onClick={onClose}>
			<div className="cmd-modal" onClick={(e) => e.stopPropagation()}>
				<Command label="Command palette">
					<Command.Input placeholder="Type a command or search..." className="cmd-input" />
					<Command.List className="cmd-list">
						<Command.Empty className="cmd-empty">No results found.</Command.Empty>

						<Command.Group heading="Actions" className="cmd-group">
							<Command.Item
								className="cmd-item"
								onSelect={() => run(onNewChat)}
							>
								<span className="cmd-icon">+</span>
								New chat
							</Command.Item>
							<Command.Item
								className="cmd-item"
								onSelect={() => run(onToggleTerminal)}
							>
								<span className="cmd-icon">&gt;_</span>
								Toggle terminal
							</Command.Item>
							{onCompact && (
								<Command.Item
									className="cmd-item"
									onSelect={() => run(onCompact)}
								>
									<span className="cmd-icon">⇡</span>
									Compact conversation
								</Command.Item>
							)}
						</Command.Group>

						<Command.Group heading="Agents" className="cmd-group">
							{agents.map((agent) => (
								<Command.Item
									key={agent.id}
									className="cmd-item"
									onSelect={() => run(() => onSelectAgent(agent.id))}
								>
									<span className="cmd-icon">@</span>
									{agent.name}
									<span className="cmd-hint">{agent.model}</span>
								</Command.Item>
							))}
						</Command.Group>

						{conversations.length > 0 && (
							<Command.Group heading="Conversations" className="cmd-group">
								{conversations.slice(0, 20).map((conv) => (
									<Command.Item
										key={conv.id}
										className="cmd-item"
										onSelect={() => run(() => onSelectConversation(conv.id))}
									>
										<span className="cmd-icon">{conv.icon || "💬"}</span>
										{conv.title ?? "Untitled"}
									</Command.Item>
								))}
							</Command.Group>
						)}
					</Command.List>
				</Command>
			</div>
		</div>
	);
}
