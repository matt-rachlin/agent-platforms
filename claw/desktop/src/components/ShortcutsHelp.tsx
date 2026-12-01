import { useEffect } from "react";
import { SHORTCUTS, type ShortcutCategory, type ShortcutMeta } from "../hooks/useKeyboardShortcuts";

interface Props {
	open: boolean;
	onClose: () => void;
}

const CATEGORIES: ShortcutCategory[] = ["Navigation", "Panels", "Actions"];

function formatKey(meta: ShortcutMeta): string {
	const parts: string[] = [];
	if (meta.ctrl) parts.push("Ctrl");
	if (meta.shift) parts.push("Shift");
	parts.push(meta.key === " " ? "Space" : meta.key);
	return parts.join("+");
}

const grouped = CATEGORIES.map((cat) => ({
	category: cat,
	shortcuts: Object.entries(SHORTCUTS).filter(([, m]) => m.category === cat),
})).filter((g) => g.shortcuts.length > 0);

export function ShortcutsHelp({ open, onClose }: Props) {
	useEffect(() => {
		if (!open) return;
		const handler = (e: KeyboardEvent) => {
			if (e.key === "Escape") {
				e.preventDefault();
				onClose();
			}
		};
		window.addEventListener("keydown", handler);
		return () => window.removeEventListener("keydown", handler);
	}, [open, onClose]);

	if (!open) return null;

	return (
		<div
			style={{
				position: "fixed",
				inset: 0,
				background: "rgba(0,0,0,0.6)",
				display: "flex",
				alignItems: "center",
				justifyContent: "center",
				zIndex: 1000,
			}}
			onClick={onClose}
		>
			<div
				style={{
					background: "var(--bg-secondary)",
					border: "1px solid var(--border)",
					borderRadius: 8,
					minWidth: 360,
					maxWidth: 480,
					overflow: "hidden",
				}}
				onClick={(e) => e.stopPropagation()}
			>
				<div
					className="flex items-center justify-between px-4 py-3"
					style={{ borderBottom: "1px solid var(--border)" }}
				>
					<span
						className="text-sm font-semibold"
						style={{ color: "var(--text-primary)" }}
					>
						Keyboard Shortcuts
					</span>
					<button
						type="button"
						onClick={onClose}
						className="cursor-pointer text-xs"
						style={{ background: "none", border: "none", color: "var(--text-secondary)" }}
					>
						✕
					</button>
				</div>

				<div className="px-4 py-3" style={{ display: "flex", flexDirection: "column", gap: 16 }}>
					{grouped.map(({ category, shortcuts }) => (
						<div key={category}>
							<div
								className="text-xs font-semibold mb-2"
								style={{ color: "var(--text-secondary)", textTransform: "uppercase", letterSpacing: "0.05em" }}
							>
								{category}
							</div>
							<table style={{ width: "100%", borderCollapse: "collapse" }}>
								<tbody>
									{shortcuts.map(([id, meta]) => (
										<tr key={id}>
											<td
												className="text-sm py-1"
												style={{ color: "var(--text-primary)", paddingRight: 24 }}
											>
												{meta.description}
											</td>
											<td className="text-right py-1">
												<kbd
													style={{
														background: "var(--bg-primary)",
														border: "1px solid var(--border)",
														borderRadius: 4,
														padding: "1px 6px",
														fontSize: "0.75rem",
														fontFamily: "monospace",
														color: "var(--text-secondary)",
													}}
												>
													{formatKey(meta)}
												</kbd>
											</td>
										</tr>
									))}
								</tbody>
							</table>
						</div>
					))}
				</div>

				<div
					className="px-4 py-2 text-xs"
					style={{
						borderTop: "1px solid var(--border)",
						color: "var(--text-secondary)",
						textAlign: "center",
					}}
				>
					Press <kbd
						style={{
							background: "var(--bg-primary)",
							border: "1px solid var(--border)",
							borderRadius: 3,
							padding: "0 4px",
							fontFamily: "monospace",
						}}
					>Esc</kbd> to close
				</div>
			</div>
		</div>
	);
}
