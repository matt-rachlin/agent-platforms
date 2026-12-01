import { useCallback, useRef, useState } from "react";

export interface ImageAttachment {
	name: string;
	size: number;
	dataUrl: string; // data:image/png;base64,...
}

interface Props {
	onSend: (text: string, images: ImageAttachment[]) => void;
	disabled?: boolean;
}

export function ChatInput({ onSend, disabled }: Props) {
	const [value, setValue] = useState("");
	const [history, setHistory] = useState<string[]>([]);
	const [historyIndex, setHistoryIndex] = useState(-1);
	const [images, setImages] = useState<ImageAttachment[]>([]);
	const inputRef = useRef<HTMLTextAreaElement>(null);
	const fileRef = useRef<HTMLInputElement>(null);

	const handleSend = useCallback(() => {
		const text = value.trim();
		if ((!text && images.length === 0) || disabled) return;
		if (text) setHistory((prev) => [...prev, text]);
		setHistoryIndex(-1);
		onSend(text, images);
		setValue("");
		setImages([]);
	}, [value, disabled, onSend, images]);

	const handleKeyDown = useCallback(
		(e: React.KeyboardEvent) => {
			if (e.key === "Enter" && !e.shiftKey) {
				e.preventDefault();
				handleSend();
			} else if (e.key === "ArrowUp" && !value) {
				e.preventDefault();
				const newIndex =
					historyIndex === -1
						? history.length - 1
						: Math.max(0, historyIndex - 1);
				if (history[newIndex]) {
					setHistoryIndex(newIndex);
					setValue(history[newIndex]);
				}
			} else if (e.key === "ArrowDown" && historyIndex >= 0) {
				e.preventDefault();
				const newIndex = historyIndex + 1;
				if (newIndex >= history.length) {
					setHistoryIndex(-1);
					setValue("");
				} else {
					setHistoryIndex(newIndex);
					setValue(history[newIndex]);
				}
			}
		},
		[handleSend, value, history, historyIndex],
	);

	const handleFiles = useCallback(async (files: FileList | null) => {
		if (!files) return;
		const newImages: ImageAttachment[] = [];
		for (const file of Array.from(files)) {
			if (!file.type.startsWith("image/")) continue;
			const dataUrl = await new Promise<string>((resolve) => {
				const reader = new FileReader();
				reader.onload = () => resolve(reader.result as string);
				reader.readAsDataURL(file);
			});
			newImages.push({ name: file.name, size: file.size, dataUrl });
		}
		setImages((prev) => [...prev, ...newImages]);
	}, []);

	const removeImage = useCallback((index: number) => {
		setImages((prev) => prev.filter((_, i) => i !== index));
	}, []);

	return (
		<div
			className="p-3"
			style={{ borderTop: "1px solid var(--border)" }}
		>
			{/* Image previews */}
			{images.length > 0 && (
				<div className="flex flex-wrap gap-2 mb-2 ml-10">
					{images.map((img, i) => (
						<div
							key={`${img.name}-${i}`}
							className="relative"
							style={{ width: 64, height: 64 }}
						>
							<img
								src={img.dataUrl}
								alt={img.name}
								className="rounded"
								style={{
									width: 64,
									height: 64,
									objectFit: "cover",
									border: "1px solid var(--border)",
								}}
							/>
							<button
								type="button"
								onClick={() => removeImage(i)}
								className="cursor-pointer"
								style={{
									position: "absolute",
									top: -6,
									right: -6,
									background: "var(--bg-primary)",
									border: "1px solid var(--border)",
									color: "var(--text-secondary)",
									borderRadius: "50%",
									width: 16,
									height: 16,
									fontSize: 9,
									display: "flex",
									alignItems: "center",
									justifyContent: "center",
									lineHeight: 1,
								}}
							>
								✕
							</button>
						</div>
					))}
				</div>
			)}

			<div className="flex items-center gap-2">
				{/* Attach button */}
				<button
					type="button"
					onClick={() => fileRef.current?.click()}
					disabled={disabled}
					className="attach-btn cursor-pointer flex-shrink-0"
					style={{
						background: "none",
						border: "none",
						color: "var(--text-secondary)",
						fontSize: 20,
						width: 32,
						height: 32,
						display: "flex",
						alignItems: "center",
						justifyContent: "center",
						borderRadius: "50%",
						transition: "all 0.2s ease",
					}}
					title="Attach images"
				>
					<span
						style={{
							display: "inline-block",
							transition: "transform 0.2s ease",
						}}
						className="attach-icon"
					>
						+
					</span>
				</button>
				<input
					ref={fileRef}
					type="file"
					multiple
					accept="image/*"
					style={{ display: "none" }}
					onChange={(e) => {
						handleFiles(e.target.files);
						e.target.value = "";
					}}
				/>

				{/* Input box */}
				<div
					className="flex items-end gap-2 rounded-lg px-3 py-2 flex-1"
					style={{
						background: "var(--bg-tertiary)",
						border: "1px solid var(--border)",
					}}
				>
					<textarea
						ref={inputRef}
						value={value}
						onChange={(e) => setValue(e.target.value)}
						onKeyDown={handleKeyDown}
						placeholder="Type a message..."
						disabled={disabled}
						rows={1}
						className="flex-1 resize-none outline-none text-sm"
						style={{
							background: "transparent",
							color: "var(--text-primary)",
							border: "none",
							minHeight: 20,
							maxHeight: 120,
						}}
					/>
					<button
						type="button"
						onClick={handleSend}
						disabled={
							disabled ||
							(!value.trim() && images.length === 0)
						}
						className="text-sm px-3 py-1 rounded cursor-pointer"
						style={{
							background:
								value.trim() || images.length > 0
									? "var(--accent)"
									: "var(--border)",
							color:
								value.trim() || images.length > 0
									? "#fff"
									: "var(--text-secondary)",
							border: "none",
						}}
					>
						Send
					</button>
				</div>
			</div>
		</div>
	);
}
