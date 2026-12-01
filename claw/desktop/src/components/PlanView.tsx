export interface PlanStep {
	index: number;
	description: string;
	status: "done" | "current" | "pending";
	cost?: number;
	duration?: number;
}

interface Props {
	steps: PlanStep[];
	onPause?: () => void;
	onSkip?: (index: number) => void;
	onEdit?: (index: number) => void;
}

const STATUS_ICON: Record<PlanStep["status"], string> = {
	done: "\u2705",
	current: "\uD83D\uDD04",
	pending: "\u2B1C",
};

export function PlanView({ steps, onPause, onSkip, onEdit }: Props) {
	if (steps.length === 0) {
		return (
			<div
				style={{
					display: "flex",
					alignItems: "center",
					justifyContent: "center",
					height: "100%",
					color: "var(--fg-muted)",
					fontSize: "0.9em",
				}}
			>
				No plan detected
			</div>
		);
	}

	return (
		<div style={{ padding: 12, overflow: "auto", height: "100%" }}>
			{/* Top controls */}
			<div style={{ display: "flex", gap: 8, marginBottom: 12 }}>
				<button
					onClick={() => onPause?.()}
					style={{
						padding: "4px 12px",
						border: "1px solid var(--border)",
						borderRadius: 4,
						background: "var(--bg-secondary)",
						color: "var(--fg-primary)",
						cursor: "pointer",
						fontSize: "0.8em",
					}}
				>
					Pause
				</button>
			</div>

			{/* Step list */}
			{steps.map((step) => (
				<div
					key={step.index}
					style={{
						display: "flex",
						alignItems: "flex-start",
						gap: 10,
						padding: "8px 10px",
						marginBottom: 6,
						borderRadius: 6,
						background:
							step.status === "current"
								? "var(--bg-tertiary, rgba(255,255,255,0.05))"
								: "transparent",
						border:
							step.status === "current"
								? "1px solid var(--color-accent, #58a6ff)"
								: "1px solid transparent",
					}}
				>
					{/* Status icon */}
					<span
						style={{
							fontSize: "1em",
							lineHeight: "1.4em",
							animation:
								step.status === "current"
									? "spin 1.5s linear infinite"
									: undefined,
						}}
					>
						{STATUS_ICON[step.status]}
					</span>

					{/* Content */}
					<div style={{ flex: 1, minWidth: 0 }}>
						<div
							style={{
								fontSize: "0.85em",
								color:
									step.status === "done"
										? "var(--fg-muted)"
										: "var(--fg-primary)",
								lineHeight: 1.4,
							}}
						>
							{step.description}
						</div>
						<div
							style={{
								display: "flex",
								gap: 8,
								marginTop: 4,
								fontSize: "0.75em",
								color: "var(--fg-muted)",
							}}
						>
							{step.cost != null && (
								<span
									style={{
										padding: "1px 6px",
										borderRadius: 3,
										background: "var(--bg-secondary)",
										border: "1px solid var(--border)",
									}}
								>
									${step.cost.toFixed(4)}
								</span>
							)}
							{step.duration != null && (
								<span>
									{step.duration < 1000
										? `${step.duration}ms`
										: `${(step.duration / 1000).toFixed(1)}s`}
								</span>
							)}
						</div>
					</div>

					{/* Action buttons */}
					<div style={{ display: "flex", gap: 4, flexShrink: 0 }}>
						{step.status === "pending" && (
							<button
								onClick={() => onSkip?.(step.index)}
								title="Skip"
								style={{
									padding: "2px 6px",
									border: "1px solid var(--border)",
									borderRadius: 3,
									background: "transparent",
									color: "var(--fg-muted)",
									cursor: "pointer",
									fontSize: "0.75em",
								}}
							>
								Skip
							</button>
						)}
						<button
							onClick={() => onEdit?.(step.index)}
							title="Edit"
							style={{
								padding: "2px 6px",
								border: "1px solid var(--border)",
								borderRadius: 3,
								background: "transparent",
								color: "var(--fg-muted)",
								cursor: "pointer",
								fontSize: "0.75em",
							}}
						>
							Edit
						</button>
					</div>
				</div>
			))}
		</div>
	);
}
