import emojiData from "unicode-emoji-json";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

const FAVORITES_KEY = "claw-emoji-favorites";

interface EmojiEntry {
	emoji: string;
	name: string;
	group: string;
}

// Build flat emoji list from the dataset
const ALL_EMOJIS: EmojiEntry[] = Object.entries(
	emojiData as Record<string, { name: string; group: string }>,
).map(([emoji, data]) => ({
	emoji,
	name: data.name.toLowerCase(),
	group: data.group,
}));

function loadFavorites(): string[] {
	try {
		return JSON.parse(localStorage.getItem(FAVORITES_KEY) || "[]");
	} catch {
		return [];
	}
}

function saveFavorites(favs: string[]) {
	localStorage.setItem(FAVORITES_KEY, JSON.stringify(favs));
}

interface Props {
	onSelect: (emoji: string) => void;
	onClose: () => void;
}

export function EmojiPicker({ onSelect, onClose }: Props) {
	const [search, setSearch] = useState("");
	const [favorites, setFavorites] = useState<string[]>(loadFavorites);
	const inputRef = useRef<HTMLInputElement>(null);
	const containerRef = useRef<HTMLDivElement>(null);

	useEffect(() => {
		inputRef.current?.focus();
	}, []);

	// Close on outside click
	useEffect(() => {
		const handler = (e: MouseEvent) => {
			if (
				containerRef.current &&
				!containerRef.current.contains(e.target as Node)
			) {
				onClose();
			}
		};
		document.addEventListener("mousedown", handler);
		return () => document.removeEventListener("mousedown", handler);
	}, [onClose]);

	// Close on Escape
	useEffect(() => {
		const handler = (e: KeyboardEvent) => {
			if (e.key === "Escape") onClose();
		};
		window.addEventListener("keydown", handler);
		return () => window.removeEventListener("keydown", handler);
	}, [onClose]);

	const filtered = useMemo(() => {
		if (!search) return ALL_EMOJIS.slice(0, 200);
		const q = search.toLowerCase();
		return ALL_EMOJIS.filter((e) => e.name.includes(q)).slice(0, 200);
	}, [search]);

	const toggleFavorite = useCallback(
		(emoji: string) => {
			setFavorites((prev) => {
				const next = prev.includes(emoji)
					? prev.filter((e) => e !== emoji)
					: [...prev, emoji];
				saveFavorites(next);
				return next;
			});
		},
		[],
	);

	const handleClick = useCallback(
		(e: React.MouseEvent, emoji: string) => {
			e.stopPropagation();
			if (e.ctrlKey || e.metaKey) {
				toggleFavorite(emoji);
			} else {
				onSelect(emoji);
			}
		},
		[onSelect, toggleFavorite],
	);

	return (
		<div
			ref={containerRef}
			onClick={(e) => e.stopPropagation()}
			style={{
				position: "absolute",
				top: 24,
				left: 0,
				zIndex: 50,
				background: "var(--bg-tertiary)",
				border: "1px solid var(--border)",
				borderRadius: 8,
				padding: 8,
				width: 280,
				maxHeight: 340,
				display: "flex",
				flexDirection: "column",
				boxShadow: "0 8px 24px rgba(0,0,0,0.4)",
			}}
		>
			{/* Search */}
			<input
				ref={inputRef}
				value={search}
				onChange={(e) => setSearch(e.target.value)}
				placeholder="Search emoji..."
				className="text-xs outline-none mb-1"
				style={{
					background: "var(--bg-primary)",
					color: "var(--text-primary)",
					border: "1px solid var(--border)",
					borderRadius: 4,
					padding: "4px 8px",
					width: "100%",
				}}
			/>

			<div
				style={{ flex: 1, overflowY: "auto", overflowX: "hidden" }}
			>
				{/* Favorites */}
				{favorites.length > 0 && (
					<div className="mb-1">
						<div
							className="text-xs px-1 mb-1"
							style={{ color: "var(--text-secondary)" }}
						>
							Favorites
						</div>
						<div
							style={{
								display: "grid",
								gridTemplateColumns: "repeat(8, 1fr)",
								gap: 1,
							}}
						>
							{favorites.map((emoji) => (
								<EmojiButton
									key={`fav-${emoji}`}
									emoji={emoji}
									isFavorite
									onClick={handleClick}
								/>
							))}
						</div>
					</div>
				)}

				{/* All / Search results */}
				<div
					className="text-xs px-1 mb-1"
					style={{ color: "var(--text-secondary)" }}
				>
					{search ? "Results" : "All"}
				</div>
				<div
					style={{
						display: "grid",
						gridTemplateColumns: "repeat(8, 1fr)",
						gap: 1,
					}}
				>
					{filtered.map((entry) => (
						<EmojiButton
							key={entry.emoji}
							emoji={entry.emoji}
							isFavorite={favorites.includes(entry.emoji)}
							onClick={handleClick}
						/>
					))}
				</div>
				{filtered.length === 0 && (
					<div
						className="text-xs text-center py-2"
						style={{ color: "var(--text-secondary)" }}
					>
						No emoji found
					</div>
				)}
			</div>

			<div
				className="text-xs mt-1 pt-1"
				style={{
					color: "var(--text-secondary)",
					borderTop: "1px solid var(--border)",
				}}
			>
				click to select · ctrl+click to favorite
			</div>
		</div>
	);
}

function EmojiButton({
	emoji,
	isFavorite,
	onClick,
}: {
	emoji: string;
	isFavorite: boolean;
	onClick: (e: React.MouseEvent, emoji: string) => void;
}) {
	return (
		<button
			type="button"
			onClick={(e) => onClick(e, emoji)}
			className="cursor-pointer"
			style={{
				background: "none",
				border: isFavorite ? "1px solid var(--accent)" : "1px solid transparent",
				fontSize: 16,
				padding: 3,
				borderRadius: 4,
				lineHeight: 1,
			}}
			onMouseOver={(e) => {
				(e.currentTarget as HTMLElement).style.background =
					"var(--bg-primary)";
			}}
			onMouseOut={(e) => {
				(e.currentTarget as HTMLElement).style.background = "none";
			}}
		>
			{emoji}
		</button>
	);
}
