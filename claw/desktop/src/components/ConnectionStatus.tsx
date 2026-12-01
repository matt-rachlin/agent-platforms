interface Props {
	connected: boolean;
}

export function ConnectionStatus({ connected }: Props) {
	return (
		<div className="flex items-center gap-2 px-3 py-2 text-xs" style={{ color: "var(--text-secondary)" }}>
			<span
				className="w-2 h-2 rounded-full"
				style={{ background: connected ? "#3fb950" : "#f85149" }}
			/>
			{connected ? "Connected" : "Disconnected"}
		</div>
	);
}
