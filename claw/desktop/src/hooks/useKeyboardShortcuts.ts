import { useCallback, useEffect, useRef } from "react";

export type ShortcutCategory = "Navigation" | "Panels" | "Actions";

export interface ShortcutDef {
	key: string;
	ctrl?: boolean;
	shift?: boolean;
	action: () => void;
	description: string;
	category: ShortcutCategory;
}

export interface ShortcutMeta {
	key: string;
	ctrl?: boolean;
	shift?: boolean;
	description: string;
	category: ShortcutCategory;
}

/** Static metadata for display — actions are bound at the call site. */
export const SHORTCUTS: Record<string, ShortcutMeta> = {
	commandPalette: {
		key: "k",
		ctrl: true,
		description: "Toggle command palette",
		category: "Navigation",
	},
	showHelp: {
		key: "?",
		ctrl: true,
		description: "Show keyboard shortcuts",
		category: "Navigation",
	},
	globalSearch: {
		key: "F",
		ctrl: true,
		shift: true,
		description: "Global search",
		category: "Navigation",
	},
	cycleAgent: {
		key: "a",
		ctrl: true,
		description: "Cycle to next agent",
		category: "Navigation",
	},
	prevConversation: {
		key: "[",
		ctrl: true,
		description: "Previous conversation",
		category: "Navigation",
	},
	nextConversation: {
		key: "]",
		ctrl: true,
		description: "Next conversation",
		category: "Navigation",
	},
	chatTab: {
		key: "1",
		ctrl: true,
		description: "Switch to Chat tab",
		category: "Navigation",
	},
	filesTab: {
		key: "2",
		ctrl: true,
		description: "Switch to Files tab",
		category: "Navigation",
	},
	planTab: {
		key: "3",
		ctrl: true,
		description: "Switch to Plan tab",
		category: "Navigation",
	},
	toggleTerminal: {
		key: "`",
		ctrl: true,
		description: "Toggle activity terminal",
		category: "Panels",
	},
	toggleLeftSidebar: {
		key: "b",
		ctrl: true,
		description: "Toggle left sidebar",
		category: "Panels",
	},
	toggleRightSidebar: {
		key: "i",
		ctrl: true,
		description: "Toggle right sidebar",
		category: "Panels",
	},
	toggleCost: {
		key: "$",
		ctrl: true,
		description: "Toggle cost expanded",
		category: "Panels",
	},
	newChat: {
		key: "n",
		ctrl: true,
		description: "New conversation",
		category: "Actions",
	},
	emergencyStop: {
		key: "S",
		ctrl: true,
		shift: true,
		description: "Emergency stop all agents",
		category: "Actions",
	},
	expandAllTraces: {
		key: "E",
		ctrl: true,
		shift: true,
		description: "Expand all traces",
		category: "Actions",
	},
	editAgentPrompt: {
		key: "P",
		ctrl: true,
		shift: true,
		description: "Edit agent prompt",
		category: "Actions",
	},
	zoomIn: {
		key: "+",
		ctrl: true,
		description: "Zoom in",
		category: "Actions",
	},
	zoomOut: {
		key: "-",
		ctrl: true,
		description: "Zoom out",
		category: "Actions",
	},
	zoomReset: {
		key: "0",
		ctrl: true,
		description: "Reset zoom",
		category: "Actions",
	},
};

/**
 * Registers a single keydown listener for the given shortcut definitions.
 * Pass `initial` shortcuts (with actions) that close over component state.
 * Use `registerShortcut` / `unregisterShortcut` for dynamic registrations.
 *
 * Key matching: checks `key` (as reported by KeyboardEvent.key), `ctrl`, and
 * `shift` (only if explicitly set — leaves it unchecked when undefined, which
 * handles characters like "?" that implicitly require shift).
 */
export function useKeyboardShortcuts(initial: Record<string, ShortcutDef> = {}) {
	// Always points to the latest render's shortcuts so closures stay fresh.
	const shortcutsRef = useRef(initial);
	shortcutsRef.current = initial;

	// Dynamic shortcuts registered after mount.
	const dynamicRef = useRef<Record<string, ShortcutDef>>({});

	useEffect(() => {
		const handler = (e: KeyboardEvent) => {
			const all = { ...shortcutsRef.current, ...dynamicRef.current };
			for (const def of Object.values(all)) {
				const keyMatch = e.key === def.key;
				const ctrlMatch = !!e.ctrlKey === !!def.ctrl;
				const shiftMatch = def.shift === undefined || !!e.shiftKey === def.shift;
				if (keyMatch && ctrlMatch && shiftMatch) {
					e.preventDefault();
					def.action();
					return;
				}
			}
		};
		window.addEventListener("keydown", handler);
		return () => window.removeEventListener("keydown", handler);
	}, []);

	const registerShortcut = useCallback((id: string, def: ShortcutDef) => {
		dynamicRef.current[id] = def;
	}, []);

	const unregisterShortcut = useCallback((id: string) => {
		delete dynamicRef.current[id];
	}, []);

	return { registerShortcut, unregisterShortcut };
}
