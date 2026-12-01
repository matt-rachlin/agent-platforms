import { useCallback, useEffect, useRef, useState } from "react";
import { globalSearch } from "../api/client";

interface SearchResult {
	type: string;
	content?: string;
	path?: string;
	timestamp?: string;
	[key: string]: unknown;
}

interface Props {
	open: boolean;
	onClose: () => void;
	onNavigate: (result: SearchResult) => void;
}

const TYPE_ICONS: Record<string, string> = {
	messages: "💬",
	traces: "📊",
	files: "📄",
};

export function GlobalSearch({ open, onClose, onNavigate }: Props) {
	const [query, setQuery] = useState("");
	const [results, setResults] = useState<SearchResult[]>([]);
	const [loading, setLoading] = useState(false);
	const inputRef = useRef<HTMLInputElement>(null);
	const debounceRef = useRef<ReturnType<typeof setTimeout>>(undefined);

	useEffect(() => {
		if (open) {
			setQuery("");
			setResults([]);
			setTimeout(() => inputRef.current?.focus(), 50);
		}
	}, [open]);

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

	const doSearch = useCallback(
		(q: string) => {
			if (debounceRef.current) clearTimeout(debounceRef.current);
			if (!q.trim()) {
				setResults([]);
				return;
			}
			debounceRef.current = setTimeout(async () => {
				setLoading(true);
				try {
					const raw = await globalSearch(q);
					setResults(raw as SearchResult[]);
				} catch {
					setResults([]);
				} finally {
					setLoading(false);
				}
			}, 300);
		},
		[],
	);

	const handleChange = (val: string) => {
		setQuery(val);
		doSearch(val);
	};

	if (!open) return null;

	// Group results by type
	const grouped: Record<string, SearchResult[]> = {};
	for (const r of results) {
		const t = r.type || "other";
		if (!grouped[t]) grouped[t] = [];
		grouped[t].push(r);
	}

	return (
		<div
			style={{
				position: "fixed",
				inset: 0,
				background: "rgba(0,0,0,0.6)",
				display: "flex",
				alignItems: "flex-start",
				justifyContent: "center",
				paddingTop: "15vh",
				zIndex: 1000,
			}}
			onClick={onClose}
		>
			<div
				style={{
					background: "var(--bg-secondary)",
					border: "1px solid var(--border)",
					borderRadius: 8,
					width: 520,
					maxHeight: "60vh",
					display: "flex",
					flexDirection: "column",
					overflow: "hidden",
				}}
				onClick={(e) => e.stopPropagation()}
			>
				<div style={{ padding: "12px 16px", borderBottom: "1px solid var(--border)" }}>
					<input
						ref={inputRef}
						value={query}
						onChange={(e) => handleChange(e.target.value)}
						placeholder="Search conversations, files, traces..."
						style={{
							width: "100%",
							background: "var(--bg-tertiary)",
							border: "1px solid var(--border)",
							borderRadius: 6,
							padding: "8px 12px",
							color: "var(--text-primary)",
							fontSize: "14px",
							outline: "none",
						}}
					/>
				</div>

				<div style={{ flex: 1, overflow: "auto", padding: "8px 0" }}>
					{loading && (
						<div style={{ padding: "12px 16px", color: "var(--text-secondary)", fontSize: 13 }}>
							Searching...
						</div>
					)}
					{!loading && query && results.length === 0 && (
						<div style={{ padding: "12px 16px", color: "var(--text-secondary)", fontSize: 13, textAlign: "center" }}>
							No results found
						</div>
					)}
					{!loading &&
						Object.entries(grouped).map(([type, items]) => (
							<div key={type}>
								<div
									style={{
										padding: "4px 16px",
										fontSize: 11,
										fontWeight: 600,
										color: "var(--text-secondary)",
										textTransform: "uppercase",
										letterSpacing: "0.05em",
									}}
								>
									{TYPE_ICONS[type] || "🔍"} {type}
								</div>
								{items.map((item, i) => {
									const preview =
										typeof item.content === "string"
											? item.content.slice(0, 100)
											: item.path || JSON.stringify(item).slice(0, 100);
									return (
										<div
											key={`${type}-${i}`}
											onClick={() => onNavigate(item)}
											style={{
												padding: "6px 16px 6px 28px",
												cursor: "pointer",
												display: "flex",
												alignItems: "center",
												gap: 8,
												fontSize: 13,
												color: "var(--text-primary)",
											}}
											className="hover:bg-[var(--bg-tertiary)]"
										>
											<span style={{ flex: 1, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
												{preview}
											</span>
											{item.timestamp && (
												<span style={{ fontSize: 11, color: "var(--text-secondary)", flexShrink: 0 }}>
													{new Date(item.timestamp).toLocaleTimeString()}
												</span>
											)}
										</div>
									);
								})}
							</div>
						))}
				</div>

				<div
					style={{
						padding: "6px 16px",
						borderTop: "1px solid var(--border)",
						fontSize: 11,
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
