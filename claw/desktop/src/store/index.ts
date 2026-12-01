import { create } from "zustand";
import type { AgentNode, CostBreakdown, DelegationEdge, Span } from "../types";

type RightTab = "agents" | "traces" | "cost" | "plan" | "files";
type MainTab = "chat" | "canvas";
type BottomTab = "activity" | "terminal" | "approvals";

interface PanelState {
	left: boolean;
	right: boolean;
	bottom: boolean;
	rightTab: RightTab;
	mainTab: MainTab;
	bottomTab: BottomTab;
}

interface TopologyState {
	nodes: AgentNode[];
	edges: DelegationEdge[];
}

interface CostState {
	conversation: CostBreakdown | null;
	session: CostBreakdown | null;
	budget: number | null;
}

interface ClawStore {
	panels: PanelState;
	activeSpan: Span | null;
	activeRun: string | null;
	traces: Map<string, Span[]>;
	topology: TopologyState;
	cost: CostState;

	togglePanel: (panel: "left" | "right" | "bottom") => void;
	setRightTab: (tab: RightTab) => void;
	setMainTab: (tab: MainTab) => void;
	setBottomTab: (tab: BottomTab) => void;
	selectSpan: (span: Span | null) => void;
	setActiveRun: (runId: string | null) => void;
	updateTraces: (convId: string, spans: Span[]) => void;
	updateTopology: (nodes: AgentNode[], edges: DelegationEdge[]) => void;
	updateCost: (cost: Partial<CostState>) => void;
}

export const useClawStore = create<ClawStore>((set) => ({
	panels: {
		left: true,
		right: false,
		bottom: false,
		rightTab: "agents",
		mainTab: "chat",
		bottomTab: "activity",
	},
	activeSpan: null,
	activeRun: null,
	traces: new Map(),
	topology: { nodes: [], edges: [] },
	cost: { conversation: null, session: null, budget: null },

	togglePanel: (panel) =>
		set((s) => ({
			panels: { ...s.panels, [panel]: !s.panels[panel] },
		})),

	setRightTab: (tab) =>
		set((s) => ({ panels: { ...s.panels, rightTab: tab } })),

	setMainTab: (tab) =>
		set((s) => ({ panels: { ...s.panels, mainTab: tab } })),

	setBottomTab: (tab) =>
		set((s) => ({ panels: { ...s.panels, bottomTab: tab } })),

	selectSpan: (span) => set({ activeSpan: span }),

	setActiveRun: (runId) => set({ activeRun: runId }),

	updateTraces: (convId, spans) =>
		set((s) => {
			const next = new Map(s.traces);
			next.set(convId, spans);
			return { traces: next };
		}),

	updateTopology: (nodes, edges) => set({ topology: { nodes, edges } }),

	updateCost: (cost) =>
		set((s) => ({ cost: { ...s.cost, ...cost } })),
}));
