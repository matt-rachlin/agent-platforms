import { useState } from "react";
import type { Agent } from "../types";
import { ConnectionStatus } from "./ConnectionStatus";

interface Props {
	agents: Agent[];
	activeAgent: string;
	onSelectAgent: (id: string) => void;
	connected: boolean;
	onNewChat: () => void;
}

export function RightSidebar({
	agents,
	activeAgent,
	onSelectAgent,
	connected,
	onNewChat,
}: Props) {
	const [collapsed, setCollapsed] = useState(false);

	if (collapsed) {
		return (
			<div
				className="flex flex-col items-center h-full cursor-pointer"
				onClick={() => setCollapsed(false)}
				style={{
					width: 32,
					background: "var(--bg-secondary)",
					borderLeft: "1px solid var(--border)",
				}}
			>
				<div
					className="py-3"
					style={{
						writingMode: "vertical-rl",
						fontSize: 11,
						color: "var(--text-secondary)",
						letterSpacing: 1,
					}}
				>
					Claw
				</div>
				<div
					className="mt-1"
					style={{ fontSize: 10, color: "var(--text-secondary)" }}
				>
					◀
				</div>
			</div>
		);
	}

	return (
		<div
			className="flex flex-col h-full"
			style={{
				width: 220,
				background: "var(--bg-secondary)",
				borderLeft: "1px solid var(--border)",
			}}
		>
			<div
				className="flex items-center justify-between p-3 text-sm font-semibold"
				style={{ borderBottom: "1px solid var(--border)" }}
			>
				<span>Claw</span>
				<button
					type="button"
					onClick={() => setCollapsed(true)}
					className="cursor-pointer"
					style={{
						background: "none",
						border: "none",
						color: "var(--text-secondary)",
						fontSize: 12,
					}}
					title="Collapse sidebar"
				>
					▶
				</button>
			</div>

			<div className="flex-1 overflow-y-auto py-2">
				<div
					className="px-3 pb-1 text-xs uppercase"
					style={{ color: "var(--text-secondary)" }}
				>
					Agents
				</div>
				{agents.map((agent) => (
					<button
						key={agent.id}
						type="button"
						onClick={() => onSelectAgent(agent.id)}
						className="w-full text-left px-3 py-2 text-sm cursor-pointer"
						style={{
							background:
								agent.id === activeAgent
									? "var(--bg-tertiary)"
									: "transparent",
							color:
								agent.id === activeAgent
									? "var(--text-primary)"
									: "var(--text-secondary)",
							border: "none",
						}}
					>
						{agent.name}
						<span
							className="block text-xs"
							style={{ color: "var(--text-secondary)" }}
						>
							{agent.model}
						</span>
					</button>
				))}
			</div>

			<div
				style={{ borderTop: "1px solid var(--border)" }}
				className="p-2"
			>
				<button
					type="button"
					onClick={onNewChat}
					className="w-full py-1.5 text-sm rounded cursor-pointer"
					style={{
						background: "var(--bg-tertiary)",
						color: "var(--text-primary)",
						border: "1px solid var(--border)",
					}}
				>
					New Chat
				</button>
			</div>

			<ConnectionStatus connected={connected} />
		</div>
	);
}
