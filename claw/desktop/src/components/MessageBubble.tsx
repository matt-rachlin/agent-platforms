import type { Components } from "react-markdown";
import ReactMarkdown from "react-markdown";
import rehypeHighlight from "rehype-highlight";
import remarkGfm from "remark-gfm";
import type { ChatMessage } from "../types";
import { MermaidDiagram } from "./MermaidDiagram";

interface Props {
	message: ChatMessage;
}

const markdownComponents: Components = {
	code({ className, children, ...props }) {
		const match = /language-(\w+)/.exec(className || "");
		const lang = match?.[1];
		const content = String(children).replace(/\n$/, "");

		// Render mermaid code blocks as diagrams
		if (lang === "mermaid") {
			return <MermaidDiagram chart={content} />;
		}

		// Inline code (no language class)
		if (!className) {
			return (
				<code className={className} {...props}>
					{children}
				</code>
			);
		}

		// Block code — let rehype-highlight handle it
		return (
			<code className={className} {...props}>
				{children}
			</code>
		);
	},
};

export function MessageBubble({ message }: Props) {
	const isUser = message.role === "user";

	// Strip image attachment markers from displayed text
	const displayContent = isUser
		? message.content.replace(/\n\n\[Image: [^\]]+\]/g, "").trim()
		: message.content;

	return (
		<div className={`px-4 py-3 ${isUser ? "flex justify-end" : ""}`}>
			<div
				className="w-full"
				style={{
					background: isUser ? "var(--bg-tertiary)" : "transparent",
					borderRadius: isUser ? 12 : 0,
					padding: isUser ? "10px 16px" : 0,
				}}
			>
				{isUser ? (
					<>
						{displayContent && (
							<p
								className="m-0 text-sm"
								style={{ color: "var(--text-primary)" }}
							>
								{displayContent}
							</p>
						)}
						{message.images && message.images.length > 0 && (
							<div className="flex flex-wrap gap-2 mt-2">
								{message.images.map((src, i) => (
									<img
										key={`img-${i}`}
										src={src}
										alt="Attached"
										className="rounded"
										style={{
											maxWidth: 300,
											maxHeight: 200,
											objectFit: "contain",
											border: "1px solid var(--border)",
										}}
									/>
								))}
							</div>
						)}
					</>
				) : (
					<div className="prose prose-invert prose-sm max-w-none">
						<ReactMarkdown
							remarkPlugins={[remarkGfm]}
							rehypePlugins={[rehypeHighlight]}
							components={markdownComponents}
						>
							{message.content}
						</ReactMarkdown>
					</div>
				)}
			</div>
		</div>
	);
}
