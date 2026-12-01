import { useCallback, useEffect, useMemo, useState } from "react";
import { Allotment } from "allotment";
import "allotment/dist/style.css";
import { ApprovalDialog } from "./components/ApprovalDialog";
import { ChatPanel } from "./components/ChatPanel";
import { CommandPalette } from "./components/CommandPalette";
import { CostMonitor } from "./components/CostMonitor";
import { FileBrowser } from "./components/FileBrowser";
import { GlobalSearch } from "./components/GlobalSearch";
import { LeftSidebar } from "./components/LeftSidebar";
import { RightSidebar } from "./components/RightSidebar";
import { ShortcutsHelp } from "./components/ShortcutsHelp";
import { PlanView } from "./components/PlanView";
import { TerminalPanel } from "./components/TerminalPanel";
import { Timeline } from "./components/Timeline";
import { TracePanel } from "./components/TracePanel";
import { subscribeToApprovals } from "./api/client";
import { useActivity } from "./hooks/useActivity";
import { useAgents } from "./hooks/useAgents";
import { useChat } from "./hooks/useChat";
import { useConversations } from "./hooks/useConversations";
import { useHealth } from "./hooks/useHealth";
import { useKeyboardShortcuts } from "./hooks/useKeyboardShortcuts";
import { useTraces } from "./hooks/useTraces";

export default function App() {
	const { connected } = useHealth();
	const agents = useAgents();
	const [activeAgent, setActiveAgent] = useState("ada");
	const [terminalOpen, setTerminalOpen] = useState(false);
	const [leftVisible, setLeftVisible] = useState(true);
	const [rightVisible, setRightVisible] = useState(true);
	const chat = useChat(activeAgent);
	const convs = useConversations(activeAgent);
	const activityEvents = useActivity(terminalOpen);
	const { spans, selectSpan } = useTraces();

	// New Wave 1+2 state
	const [commandPaletteOpen, setCommandPaletteOpen] = useState(false);
	const [shortcutsHelpOpen, setShortcutsHelpOpen] = useState(false);
	const [costExpanded, setCostExpanded] = useState(false);
	const [rightTab, setRightTab] = useState<"agents" | "trace">("agents");
	const [mainTab, setMainTab] = useState<"chat" | "files" | "plan">("chat");
	const [bottomTab, setBottomTab] = useState<"timeline" | "activity" | "terminal">("terminal");

	// GlobalSearch state
	const [globalSearchOpen, setGlobalSearchOpen] = useState(false);

	// Approval dialog state
	const [approvalRequest, setApprovalRequest] = useState<{
		id: string;
		agentId: string;
		toolName: string;
		params: Record<string, unknown>;
	} | null>(null);

	// Subscribe to approval requests via SSE
	useEffect(() => {
		if (!connected) return;
		const es = subscribeToApprovals((req) => setApprovalRequest(req));
		return () => es.close();
	}, [connected]);

	// Cost monitor state (placeholder — real data comes from traces/backend)
	const costData = useMemo(() => {
		if (spans.length === 0) return null;
		let totalCost = 0;
		let totalInput = 0;
		let totalOutput = 0;
		let maxDuration = 0;
		for (const s of spans) {
			totalCost += s.cost;
			totalInput += s.tokens.input;
			totalOutput += s.tokens.output;
			const dur = s.endTime != null ? s.endTime - s.startTime : 0;
			if (dur > maxDuration) maxDuration = dur;
		}
		return {
			totalCost,
			totalTokens: { input: totalInput, output: totalOutput },
			duration: maxDuration,
		};
	}, [spans]);

	const handleSelectAgent = useCallback(
		(id: string) => {
			if (id !== activeAgent) {
				setActiveAgent(id);
				chat.reset();
			}
		},
		[activeAgent, chat],
	);

	const activeAgentName =
		agents.find((a) => a.id === activeAgent)?.name ?? activeAgent;

	const activeConvUsage = useMemo(() => {
		if (!chat.conversationId) return null;
		const c = convs.conversations.find((x) => x.id === chat.conversationId);
		return c?.context_usage_percent ?? null;
	}, [chat.conversationId, convs.conversations]);

	const [zoom, setZoom] = useState(100);

	// Unified keyboard shortcuts via useKeyboardShortcuts
	useKeyboardShortcuts({
		commandPalette: {
			key: "k",
			ctrl: true,
			description: "Toggle command palette",
			category: "Navigation",
			action: () => setCommandPaletteOpen((prev) => !prev),
		},
		toggleTerminal: {
			key: "`",
			ctrl: true,
			description: "Toggle activity terminal",
			category: "Panels",
			action: () => setTerminalOpen((prev) => !prev),
		},
		toggleLeftSidebar: {
			key: "b",
			ctrl: true,
			description: "Toggle left sidebar",
			category: "Panels",
			action: () => setLeftVisible((prev) => !prev),
		},
		toggleRightSidebar: {
			key: "i",
			ctrl: true,
			description: "Toggle right sidebar",
			category: "Panels",
			action: () => setRightVisible((prev) => !prev),
		},
		emergencyStop: {
			key: "S",
			ctrl: true,
			shift: true,
			description: "Emergency stop all agents",
			category: "Actions",
			action: () => {
				fetch("http://localhost:8100/chat/chat/stop", { method: "POST" }).catch(() => {});
			},
		},
		chatTab: {
			key: "1",
			ctrl: true,
			description: "Switch to Chat tab",
			category: "Navigation",
			action: () => setMainTab("chat"),
		},
		filesTab: {
			key: "2",
			ctrl: true,
			description: "Switch to Files tab",
			category: "Navigation",
			action: () => setMainTab("files"),
		},
		planTab: {
			key: "3",
			ctrl: true,
			description: "Switch to Plan tab",
			category: "Navigation",
			action: () => setMainTab("plan"),
		},
		newChat: {
			key: "n",
			ctrl: true,
			description: "New conversation",
			category: "Actions",
			action: () => {
				chat.reset();
				convs.refresh();
			},
		},
		switchFiles: {
			key: "e",
			ctrl: true,
			description: "Switch to Files tab",
			category: "Navigation",
			action: () => setMainTab("files"),
		},
		switchPlan: {
			key: "p",
			ctrl: true,
			description: "Switch to Plan tab",
			category: "Navigation",
			action: () => setMainTab("plan"),
		},
		cycleAgent: {
			key: "a",
			ctrl: true,
			description: "Cycle to next agent",
			category: "Navigation",
			action: () => {
				if (agents.length === 0) return;
				const idx = agents.findIndex((a) => a.id === activeAgent);
				const next = agents[(idx + 1) % agents.length];
				handleSelectAgent(next.id);
			},
		},
		toggleCost: {
			key: "$",
			ctrl: true,
			description: "Toggle cost expanded",
			category: "Panels",
			action: () => setCostExpanded((prev) => !prev),
		},
		expandAllTraces: {
			key: "E",
			ctrl: true,
			shift: true,
			description: "Expand all traces",
			category: "Actions",
			action: () => {
				console.log("[App] Expand all traces — placeholder");
			},
		},
		prevConversation: {
			key: "[",
			ctrl: true,
			description: "Previous conversation",
			category: "Navigation",
			action: () => {
				const list = convs.conversations;
				if (list.length === 0) return;
				const idx = list.findIndex((c) => c.id === chat.conversationId);
				const prev = idx <= 0 ? list[list.length - 1] : list[idx - 1];
				chat.loadConversation(prev.id);
				convs.refresh();
			},
		},
		nextConversation: {
			key: "]",
			ctrl: true,
			description: "Next conversation",
			category: "Navigation",
			action: () => {
				const list = convs.conversations;
				if (list.length === 0) return;
				const idx = list.findIndex((c) => c.id === chat.conversationId);
				const next = idx < 0 || idx >= list.length - 1 ? list[0] : list[idx + 1];
				chat.loadConversation(next.id);
				convs.refresh();
			},
		},
		editAgentPrompt: {
			key: "P",
			ctrl: true,
			shift: true,
			description: "Edit agent prompt",
			category: "Actions",
			action: () => {
				console.log("[App] Edit agent prompt — placeholder");
			},
		},
		globalSearch: {
			key: "F",
			ctrl: true,
			shift: true,
			description: "Global search",
			category: "Navigation",
			action: () => setGlobalSearchOpen((prev) => !prev),
		},
		showHelp: {
			key: "?",
			ctrl: true,
			description: "Show keyboard shortcuts",
			category: "Navigation",
			action: () => setShortcutsHelpOpen((prev) => !prev),
		},
		zoomIn: {
			key: "=",
			ctrl: true,
			description: "Zoom in",
			category: "Actions",
			action: () => setZoom((z) => Math.min(200, z + 10)),
		},
		zoomOut: {
			key: "-",
			ctrl: true,
			description: "Zoom out",
			category: "Actions",
			action: () => setZoom((z) => Math.max(50, z - 10)),
		},
		zoomReset: {
			key: "0",
			ctrl: true,
			description: "Reset zoom",
			category: "Actions",
			action: () => setZoom(100),
		},
	});

	// Block scroll-zoom
	useEffect(() => {
		const wheelHandler = (e: WheelEvent) => {
			if (e.ctrlKey) {
				e.preventDefault();
				setZoom((z) => {
					const delta = e.deltaY > 0 ? -10 : 10;
					return Math.min(200, Math.max(50, z + delta));
				});
			}
		};
		window.addEventListener("wheel", wheelHandler, { passive: false });
		return () => window.removeEventListener("wheel", wheelHandler);
	}, []);

	return (
		<div style={{ background: "var(--bg-primary)", width: "100vw", height: "100vh" }}>
			{/* Root-level overlays */}
			<ApprovalDialog
				request={approvalRequest}
				onApprove={(id) => {
					console.log("[App] Approved:", id);
					setApprovalRequest(null);
				}}
				onReject={(id) => {
					console.log("[App] Rejected:", id);
					setApprovalRequest(null);
				}}
			/>
			<CommandPalette
				open={commandPaletteOpen}
				onClose={() => setCommandPaletteOpen(false)}
				agents={agents}
				conversations={convs.conversations}
				onSelectAgent={(id) => {
					handleSelectAgent(id);
				}}
				onSelectConversation={(id) => {
					chat.loadConversation(id);
					convs.refresh();
				}}
				onNewChat={() => {
					chat.reset();
					convs.refresh();
				}}
				onToggleTerminal={() => setTerminalOpen((prev) => !prev)}
				onCompact={
					chat.conversationId
						? async () => {
								const { compactConversation } = await import("./api/client");
								await compactConversation(chat.conversationId!);
								await chat.loadConversation(chat.conversationId!);
								await convs.refresh();
							}
						: null
				}
			/>
			<ShortcutsHelp
				open={shortcutsHelpOpen}
				onClose={() => setShortcutsHelpOpen(false)}
			/>
			<GlobalSearch
				open={globalSearchOpen}
				onClose={() => setGlobalSearchOpen(false)}
				onNavigate={(result) => {
					console.log("[App] Navigate to search result:", result);
					setGlobalSearchOpen(false);
				}}
			/>

			<Allotment>
				<Allotment.Pane minSize={180} maxSize={400} preferredSize={280} visible={leftVisible}>
					<LeftSidebar
						conversations={convs.conversations}
						folders={convs.folders}
						activeConversationId={chat.conversationId}
						onSelectConversation={(id) => {
							chat.loadConversation(id);
							convs.refresh();
						}}
						onMoveConversation={convs.moveConversation}
						onRenameConversation={convs.renameConversation}
						onUpdateIcon={async (id, icon) => {
							const { updateConversation } = await import("./api/client");
							await updateConversation(id, { icon });
							await convs.refresh();
						}}
						onDeleteConversation={async (id) => {
							const { deleteConversation } = await import("./api/client");
							await deleteConversation(id);
							if (chat.conversationId === id) chat.reset();
							await convs.refresh();
						}}
						onAddFolder={convs.addFolder}
						onRemoveFolder={convs.removeFolder}
					/>
				</Allotment.Pane>

				{/* Center column: top bar + tabbed content + terminal */}
				<Allotment.Pane>
					<div className="flex flex-col" style={{ height: "100%", fontSize: `${zoom}%` }}>
						{/* Top bar: agent name, cost monitor, context usage */}
						<div
							style={{
								display: "flex",
								alignItems: "center",
								gap: "8px",
								padding: "4px 12px",
								borderBottom: "1px solid var(--border)",
								background: "var(--bg-secondary)",
								flexShrink: 0,
							}}
						>
							<span style={{ fontWeight: 600, fontSize: "0.85em", color: "var(--fg-primary)" }}>
								{activeAgentName}
							</span>
							<div style={{ flex: 1 }} />
							<CostMonitor
								cost={costData}
								isExpanded={costExpanded}
								onToggle={() => setCostExpanded((prev) => !prev)}
							/>
							{activeConvUsage !== null && (
								<span
									style={{
										fontSize: "0.75em",
										color: activeConvUsage > 80 ? "var(--color-warning)" : "var(--fg-muted)",
									}}
								>
									ctx {Math.round(activeConvUsage)}%
								</span>
							)}
						</div>

						{/* Main tab bar */}
						<div
							style={{
								display: "flex",
								borderBottom: "1px solid var(--border)",
								background: "var(--bg-secondary)",
								flexShrink: 0,
							}}
						>
							{(["chat", "files", "plan"] as const).map((tab) => (
								<button
									key={tab}
									onClick={() => setMainTab(tab)}
									style={{
										padding: "6px 16px",
										border: "none",
										background: "transparent",
										color: mainTab === tab ? "var(--fg-primary)" : "var(--fg-muted)",
										borderBottom: mainTab === tab ? "2px solid var(--color-accent)" : "2px solid transparent",
										cursor: "pointer",
										fontSize: "0.8em",
										fontWeight: mainTab === tab ? 600 : 400,
										textTransform: "capitalize",
									}}
								>
									{tab}
								</button>
							))}
						</div>

						<Allotment vertical>
							<Allotment.Pane>
								{mainTab === "chat" ? (
									<ChatPanel
										messages={chat.messages}
										isThinking={chat.isThinking}
										toolActivity={chat.toolActivity}
										onSend={(text, images) => {
											const imageDataUrls = images.map((img) => img.dataUrl);
											let message = text;
											if (images.length > 0) {
												const tags = images.map((img) => `\n\n[Image: ${img.name}]`);
												message = text + tags.join("");
											}
											chat.send(message, imageDataUrls).then(() => convs.refresh());
										}}
										agentName={activeAgentName}
										contextUsagePercent={activeConvUsage}
										onCompact={
											chat.conversationId
												? async () => {
														const { compactConversation } = await import("./api/client");
														await compactConversation(chat.conversationId!);
														await chat.loadConversation(chat.conversationId!);
														await convs.refresh();
													}
												: null
										}
									/>
								) : mainTab === "files" ? (
									<FileBrowser agentId={activeAgent} />
								) : (
									<PlanView steps={[]} />
								)}
							</Allotment.Pane>

							<Allotment.Pane minSize={80} maxSize={400} preferredSize={200} snap visible={terminalOpen}>
								<div style={{ display: "flex", flexDirection: "column", height: "100%" }}>
									{/* Bottom tab bar */}
									<div
										style={{
											display: "flex",
											borderBottom: "1px solid var(--border)",
											background: "var(--bg-secondary)",
											flexShrink: 0,
										}}
									>
										{(["timeline", "activity", "terminal"] as const).map((tab) => (
											<button
												key={tab}
												onClick={() => setBottomTab(tab)}
												style={{
													padding: "4px 12px",
													border: "none",
													background: "transparent",
													color: bottomTab === tab ? "var(--fg-primary)" : "var(--fg-muted)",
													borderBottom: bottomTab === tab ? "2px solid var(--color-accent)" : "2px solid transparent",
													cursor: "pointer",
													fontSize: "0.75em",
													fontWeight: bottomTab === tab ? 600 : 400,
													textTransform: "capitalize",
												}}
											>
												{tab}
											</button>
										))}
										<div style={{ flex: 1 }} />
										<button
											onClick={() => setTerminalOpen(false)}
											style={{
												padding: "4px 8px",
												border: "none",
												background: "transparent",
												color: "var(--fg-muted)",
												cursor: "pointer",
												fontSize: "0.75em",
											}}
										>
											×
										</button>
									</div>
									<div style={{ flex: 1, overflow: "hidden" }}>
										{bottomTab === "timeline" ? (
											<Timeline spans={spans} onSelectSpan={(s) => selectSpan(s as typeof spans[number])} />
										) : (
											<TerminalPanel
												events={activityEvents}
												visible={terminalOpen}
												onClose={() => setTerminalOpen(false)}
											/>
										)}
									</div>
								</div>
							</Allotment.Pane>
						</Allotment>
					</div>
				</Allotment.Pane>

				{/* Right column: tabbed Agents / Trace */}
				<Allotment.Pane minSize={200} maxSize={500} preferredSize={320} visible={rightVisible}>
					<div className="flex flex-col" style={{ height: "100%" }}>
						{/* Right tab bar */}
						<div
							style={{
								display: "flex",
								borderBottom: "1px solid var(--border)",
								background: "var(--bg-secondary)",
								flexShrink: 0,
							}}
						>
							{(["agents", "trace"] as const).map((tab) => (
								<button
									key={tab}
									onClick={() => setRightTab(tab)}
									style={{
										padding: "6px 16px",
										border: "none",
										background: "transparent",
										color: rightTab === tab ? "var(--fg-primary)" : "var(--fg-muted)",
										borderBottom: rightTab === tab ? "2px solid var(--color-accent)" : "2px solid transparent",
										cursor: "pointer",
										fontSize: "0.8em",
										fontWeight: rightTab === tab ? 600 : 400,
										textTransform: "capitalize",
									}}
								>
									{tab === "agents" ? "Agents" : "Trace"}
								</button>
							))}
						</div>

						<div style={{ flex: 1, overflow: "hidden" }}>
							{rightTab === "agents" ? (
								<RightSidebar
									agents={agents}
									activeAgent={activeAgent}
									onSelectAgent={handleSelectAgent}
									connected={connected}
									onNewChat={() => {
										chat.reset();
										convs.refresh();
									}}
								/>
							) : (
								<TracePanel
									spans={spans}
									onSelectSpan={selectSpan}
								/>
							)}
						</div>
					</div>
				</Allotment.Pane>
			</Allotment>
		</div>
	);
}
