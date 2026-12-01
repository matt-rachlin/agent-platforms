import { useEffect, useRef } from "react";
import type { ActivityEvent } from "../types";

interface Props {
	events: ActivityEvent[];
	visible: boolean;
	onClose: () => void;
}

const EVENT_COLORS: Record<string, string> = {
	"agent.started": "#3fb950",
	"agent.completed": "#3fb950",
	"llm.requested": "#58a6ff",
	"llm.responded": "#58a6ff",
	"tool.called": "#d29922",
	"tool.result": "#d29922",
	"delegate.started": "#bc8cff",
	"delegate.completed": "#bc8cff",
};

function formatEvent(event: ActivityEvent): string {
	const data = event.data;
	switch (event.event_type) {
		case "agent.started":
			return `agent=${event.agent_id} started`;
		case "agent.completed":
			return `agent=${event.agent_id} completed`;
		case "llm.requested":
			return `llm request model=${data.model} msgs=${data.message_count}`;
		case "llm.responded":
			return `llm response ${data.duration_ms}ms tools=${data.has_tool_calls}`;
		case "tool.called":
			return `tool ${data.tool}(${JSON.stringify(data.args)})`.slice(0, 120);
		case "tool.result":
			return `tool ${data.tool} ${data.success ? "ok" : "FAIL"} ${data.output_length}b ${data.duration_ms}ms`;
		case "delegate.started":
			return `delegate → ${data.target} depth=${data.depth}`;
		case "delegate.completed":
			return `delegate ← ${data.target} ${data.success ? "ok" : "FAIL"} ${data.duration_ms}ms`;
		default:
			return `${event.event_type} ${JSON.stringify(data)}`;
	}
}

export function TerminalPanel({ events, visible, onClose }: Props) {
	const bottomRef = useRef<HTMLDivElement>(null);

	useEffect(() => {
		bottomRef.current?.scrollIntoView({ behavior: "smooth" });
	}, [events]);

	if (!visible) return null;

	return (
		<div
			style={{
				height: 200,
				background: "var(--bg-secondary)",
				borderTop: "1px solid var(--border)",
			}}
			className="flex flex-col"
		>
			<div
				className="flex items-center justify-between px-3 py-1 text-xs"
				style={{ borderBottom: "1px solid var(--border)", color: "var(--text-secondary)" }}
			>
				<span>Activity</span>
				<button
					type="button"
					onClick={onClose}
					className="cursor-pointer"
					style={{ background: "none", border: "none", color: "var(--text-secondary)" }}
				>
					✕
				</button>
			</div>

			<div className="flex-1 overflow-y-auto p-2 font-mono text-xs" style={{ lineHeight: 1.6 }}>
				{events.map((event, i) => (
					<div key={`event-${i}`} style={{ color: EVENT_COLORS[event.event_type] ?? "var(--text-secondary)" }}>
						<span style={{ color: "var(--text-secondary)" }}>
							{event.timestamp.slice(11, 19)}
						</span>{" "}
						{formatEvent(event)}
					</div>
				))}
				<div ref={bottomRef} />
			</div>
		</div>
	);
}
