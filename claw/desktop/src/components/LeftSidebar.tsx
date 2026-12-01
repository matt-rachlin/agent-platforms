import { useCallback, useRef, useState } from "react";
import type { Conversation, ConversationFolder } from "../types";
import { EmojiPicker } from "./EmojiPicker";

interface Props {
	conversations: Conversation[];
	folders: ConversationFolder[];
	activeConversationId: string | null;
	onSelectConversation: (id: string) => void;
	onMoveConversation: (
		convId: string,
		folderId: string | null,
		position: number,
	) => void;
	onRenameConversation: (convId: string, title: string) => void;
	onDeleteConversation: (convId: string) => void;
	onUpdateIcon: (convId: string, icon: string) => void;
	onAddFolder: (name: string) => void;
	onRemoveFolder: (folderId: string) => void;
}

export function LeftSidebar({
	conversations,
	folders,
	activeConversationId,
	onSelectConversation,
	onMoveConversation,
	onRenameConversation,
	onDeleteConversation,
	onUpdateIcon,
	onAddFolder,
	onRemoveFolder,
}: Props) {
	const [dragId, setDragId] = useState<string | null>(null);
	const [dropTarget, setDropTarget] = useState<string | null>(null);
	const [iconPickerId, setIconPickerId] = useState<string | null>(null);
	const [editingId, setEditingId] = useState<string | null>(null);
	const [editValue, setEditValue] = useState("");
	const editRef = useRef<HTMLInputElement>(null);

	// Group conversations by folder
	const rootConvs = conversations.filter((c) => !c.folder_id);
	const folderConvs = (folderId: string) =>
		conversations.filter((c) => c.folder_id === folderId);

	const handleDragStart = useCallback(
		(e: React.DragEvent, id: string) => {
			setDragId(id);
			e.dataTransfer.effectAllowed = "move";
			e.dataTransfer.setData("text/plain", id);
		},
		[],
	);

	const handleDragOver = useCallback(
		(e: React.DragEvent, targetId: string | null) => {
			e.preventDefault();
			e.dataTransfer.dropEffect = "move";
			setDropTarget(targetId);
		},
		[],
	);

	const handleDragLeave = useCallback(() => {
		setDropTarget(null);
	}, []);

	const handleDrop = useCallback(
		(e: React.DragEvent, folderId: string | null) => {
			e.preventDefault();
			const convId = e.dataTransfer.getData("text/plain");
			if (convId) {
				onMoveConversation(convId, folderId, 0);
			}
			setDragId(null);
			setDropTarget(null);
		},
		[onMoveConversation],
	);

	const handleDragEnd = useCallback(() => {
		setDragId(null);
		setDropTarget(null);
	}, []);

	const startRename = useCallback((id: string, currentTitle: string) => {
		setEditingId(id);
		setEditValue(currentTitle);
		setTimeout(() => editRef.current?.focus(), 0);
	}, []);

	const commitRename = useCallback(() => {
		if (editingId && editValue.trim()) {
			onRenameConversation(editingId, editValue.trim());
		}
		setEditingId(null);
	}, [editingId, editValue, onRenameConversation]);

	const convTitle = (c: Conversation) =>
		c.title || `Chat ${c.id.slice(0, 8)}`;

	const renderConversation = (conv: Conversation, indent = false) => {
		const isDragging = dragId === conv.id;
		const isActive = activeConversationId === conv.id;
		const isEditing = editingId === conv.id;

		return (
			<div
				key={conv.id}
				draggable
				onDragStart={(e) => handleDragStart(e, conv.id)}
				onDragEnd={handleDragEnd}
				onClick={() => !isEditing && onSelectConversation(conv.id)}
				onDoubleClick={() => startRename(conv.id, convTitle(conv))}
				className="flex items-center gap-1.5 px-2 py-1.5 text-sm cursor-pointer select-none group"
				style={{
					paddingLeft: indent ? 24 : 8,
					opacity: isDragging ? 0.3 : 1,
					background: isActive
						? "var(--bg-tertiary)"
						: "transparent",
					color: isActive
						? "var(--text-primary)"
						: "var(--text-secondary)",
					borderRadius: 4,
				}}
			>
				<span
					style={{ fontSize: 12, cursor: "pointer", position: "relative" }}
					onClick={(e) => {
						e.stopPropagation();
						setIconPickerId(iconPickerId === conv.id ? null : conv.id);
					}}
					title="Change icon"
				>
					{conv.icon || "💬"}
					{iconPickerId === conv.id && (
						<EmojiPicker
							onSelect={(icon) => {
								onUpdateIcon(conv.id, icon);
								setIconPickerId(null);
							}}
							onClose={() => setIconPickerId(null)}
						/>
					)}
				</span>
				{isEditing ? (
					<input
						ref={editRef}
						value={editValue}
						onChange={(e) => setEditValue(e.target.value)}
						onBlur={commitRename}
						onKeyDown={(e) => {
							if (e.key === "Enter") commitRename();
							if (e.key === "Escape") setEditingId(null);
						}}
						className="flex-1 text-sm outline-none"
						style={{
							background: "var(--bg-tertiary)",
							color: "var(--text-primary)",
							border: "1px solid var(--accent)",
							borderRadius: 3,
							padding: "0 4px",
						}}
					/>
				) : (
					<div className="flex-1 min-w-0">
						<span className="truncate block">{convTitle(conv)}</span>
						{conv.context_usage_percent != null && conv.context_usage_percent > 0 && (
							<div
								className="mt-0.5 h-1 rounded-full overflow-hidden"
								style={{ background: "var(--bg-primary)" }}
								title={`${conv.context_usage_percent}% context used`}
							>
								<div
									className="h-full rounded-full"
									style={{
										width: `${Math.min(100, conv.context_usage_percent)}%`,
										background:
											conv.context_usage_percent > 80
												? "#f85149"
												: conv.context_usage_percent > 50
													? "#d29922"
													: "#3fb950",
									}}
								/>
							</div>
						)}
					</div>
				)}
				<button
					type="button"
					onClick={(e) => {
						e.stopPropagation();
						onDeleteConversation(conv.id);
					}}
					className="opacity-0 group-hover:opacity-100 text-xs cursor-pointer"
					style={{
						background: "none",
						border: "none",
						color: "var(--text-secondary)",
					}}
					title="Delete conversation"
				>
					✕
				</button>
			</div>
		);
	};

	const handleNewFolder = useCallback(() => {
		const name = prompt("Folder name:");
		if (name?.trim()) {
			onAddFolder(name.trim());
		}
	}, [onAddFolder]);

	return (
		<div
			className="flex flex-col h-full"
			style={{
				width: 300,
				background: "var(--bg-secondary)",
				borderRight: "1px solid var(--border)",
			}}
		>
			{/* Header */}
			<div
				className="flex items-center justify-between px-3 py-2"
				style={{ borderBottom: "1px solid var(--border)" }}
			>
				<span className="text-xs uppercase" style={{ color: "var(--text-secondary)" }}>
					Conversations
				</span>
				<button
					type="button"
					onClick={handleNewFolder}
					title="New folder"
					className="text-xs px-1.5 py-0.5 rounded cursor-pointer"
					style={{
						background: "transparent",
						color: "var(--text-secondary)",
						border: "none",
					}}
				>
					📁+
				</button>
			</div>

			{/* Tree */}
			<div
				className="flex-1 overflow-y-auto py-1"
				onDragOver={(e) => handleDragOver(e, null)}
				onDragLeave={handleDragLeave}
				onDrop={(e) => handleDrop(e, null)}
				style={{
					background:
						dropTarget === null && dragId
							? "rgba(88, 166, 255, 0.05)"
							: "transparent",
				}}
			>
				{/* Folders */}
				{folders.map((folder) => (
					<FolderItem
						key={folder.id}
						folder={folder}
						conversations={folderConvs(folder.id)}
						dragId={dragId}
						dropTarget={dropTarget}
						onDragOver={handleDragOver}
						onDragLeave={handleDragLeave}
						onDrop={handleDrop}
						onRemove={onRemoveFolder}
						renderConversation={(c) => renderConversation(c, true)}
					/>
				))}

				{/* Root conversations */}
				{rootConvs.map((conv) => renderConversation(conv))}

				{/* Drop ghost */}
				{dragId && dropTarget === null && (
					<div
						className="mx-2 my-0.5 py-1.5 px-2 text-xs rounded"
						style={{
							border: "1px dashed var(--accent)",
							color: "var(--accent)",
							opacity: 0.5,
						}}
					>
						Drop here (unfiled)
					</div>
				)}

				{conversations.length === 0 && folders.length === 0 && (
					<div
						className="px-3 py-4 text-xs text-center"
						style={{ color: "var(--text-secondary)" }}
					>
						No conversations yet
					</div>
				)}
			</div>
		</div>
	);
}

function FolderItem({
	folder,
	conversations,
	dragId,
	dropTarget,
	
	onDragOver,
	onDragLeave,
	onDrop,
	onRemove,
	renderConversation,
}: {
	folder: ConversationFolder;
	conversations: Conversation[];
	dragId: string | null;
	dropTarget: string | null;
	onDragOver: (e: React.DragEvent, id: string) => void;
	onDragLeave: () => void;
	onDrop: (e: React.DragEvent, folderId: string) => void;
	onRemove: (id: string) => void;
	renderConversation: (c: Conversation) => React.ReactNode;
}) {
	const [open, setOpen] = useState(true);
	const isDropTarget = dropTarget === folder.id;

	return (
		<div>
			<div
				className="flex items-center gap-1 px-2 py-1.5 text-sm cursor-pointer select-none group"
				style={{
					color: "var(--text-secondary)",
					background: isDropTarget
						? "rgba(88, 166, 255, 0.1)"
						: "transparent",
					borderRadius: 4,
				}}
				onClick={() => setOpen(!open)}
				onDragOver={(e) => {
					e.stopPropagation();
					onDragOver(e, folder.id);
				}}
				onDragLeave={(e) => {
					e.stopPropagation();
					onDragLeave();
				}}
				onDrop={(e) => {
					e.stopPropagation();
					onDrop(e, folder.id);
				}}
			>
				<span style={{ fontSize: 10 }}>{open ? "▼" : "▶"}</span>
				<span style={{ fontSize: 12 }}>📁</span>
				<span className="flex-1 truncate">{folder.name}</span>
				<button
					type="button"
					onClick={(e) => {
						e.stopPropagation();
						onRemove(folder.id);
					}}
					className="opacity-0 group-hover:opacity-100 text-xs cursor-pointer"
					style={{
						background: "none",
						border: "none",
						color: "var(--text-secondary)",
					}}
					title="Delete folder"
				>
					✕
				</button>
			</div>

			{open && (
				<div>
					{conversations.map(renderConversation)}
					{/* Drop ghost inside folder */}
					{dragId && isDropTarget && (
						<div
							className="mx-2 ml-6 my-0.5 py-1 px-2 text-xs rounded"
							style={{
								border: "1px dashed var(--accent)",
								color: "var(--accent)",
								opacity: 0.5,
							}}
						>
							Drop here
						</div>
					)}
				</div>
			)}
		</div>
	);
}

