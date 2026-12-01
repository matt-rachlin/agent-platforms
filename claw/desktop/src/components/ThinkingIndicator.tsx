export function ThinkingIndicator({ toolActivity }: { toolActivity: string[] }) {
	return (
		<div className="px-4 py-3">
			<div className="flex items-center gap-2 text-sm" style={{ color: "var(--text-secondary)" }}>
				<span className="animate-pulse">●</span>
				thinking...
			</div>
			{toolActivity.map((activity, i) => (
				<div
					key={`${activity}-${i}`}
					className="text-xs pl-6 py-0.5"
					style={{ color: "var(--text-secondary)" }}
				>
					{activity}
				</div>
			))}
		</div>
	);
}
