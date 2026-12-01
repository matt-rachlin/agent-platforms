interface CostBreakdown {
  totalCost: number;
  totalTokens: { input: number; output: number };
  duration: number;
  perAgent?: Record<string, { cost: number; tokens: { input: number; output: number } }>;
}

interface Props {
  cost: CostBreakdown | null;
  isExpanded: boolean;
  onToggle: () => void;
}

export function CostMonitor({ cost, isExpanded, onToggle }: Props) {
  if (!cost) return null;
  const totalTok = cost.totalTokens.input + cost.totalTokens.output;
  const tokStr = totalTok > 1000 ? `${(totalTok / 1000).toFixed(1)}K` : String(totalTok);

  return (
    <div style={{ position: "relative" }}>
      <button onClick={onToggle} style={{ background: "var(--bg-tertiary)", border: "1px solid var(--border)", borderRadius: 4, padding: "2px 8px", color: "var(--text-secondary)", cursor: "pointer", fontSize: 12 }}>
        💰 ${cost.totalCost.toFixed(3)} · {tokStr} tok · {(cost.duration / 1000).toFixed(1)}s
      </button>
      {isExpanded && (
        <div style={{ position: "absolute", top: "100%", right: 0, marginTop: 4, background: "var(--bg-secondary)", border: "1px solid var(--border)", borderRadius: 8, padding: 16, width: 280, zIndex: 100 }}>
          <div style={{ color: "var(--text-primary)", fontSize: 13, marginBottom: 12 }}>
            <div>Input: {cost.totalTokens.input.toLocaleString()} tokens</div>
            <div>Output: {cost.totalTokens.output.toLocaleString()} tokens</div>
            <div>Cost: ${cost.totalCost.toFixed(4)}</div>
            <div>Time: {(cost.duration / 1000).toFixed(1)}s</div>
          </div>
          {cost.perAgent && Object.entries(cost.perAgent).map(([agent, data]) => (
            <div key={agent} style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 4 }}>
              <span style={{ color: "var(--text-primary)", fontSize: 12, width: 40 }}>{agent}</span>
              <div style={{ flex: 1, height: 6, background: "var(--bg-tertiary)", borderRadius: 3 }}>
                <div style={{ height: "100%", background: "var(--accent)", borderRadius: 3, width: `${Math.min(100, (data.cost / cost.totalCost) * 100)}%` }} />
              </div>
              <span style={{ color: "var(--text-secondary)", fontSize: 11 }}>${data.cost.toFixed(3)}</span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
