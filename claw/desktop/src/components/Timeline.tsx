import { useMemo } from "react";

interface Span {
  id: string;
  type: string;
  name: string;
  agentId: string;
  startTime: number;
  endTime: number | null;
  status: string;
}

interface Props {
  spans: Span[];
  onSelectSpan?: (span: Span) => void;
}

const COLORS: Record<string, string> = {
  agent: "#3fb950",
  llm: "#58a6ff",
  tool: "#d29922",
  delegate: "#bc8cff",
};

export function Timeline({ spans, onSelectSpan }: Props) {
  const { agents, bars } = useMemo(() => {
    if (spans.length === 0) return { agents: [], timeRange: [0, 1] as [number, number], bars: [] };
    const agentSet = new Set(spans.map((s) => s.agentId));
    const agents = Array.from(agentSet);
    const starts = spans.map((s) => s.startTime);
    const ends = spans.filter((s) => s.endTime).map((s) => s.endTime!);
    const minT = Math.min(...starts);
    const maxT = ends.length > 0 ? Math.max(...ends) : Date.now();
    const range = maxT - minT || 1;
    const bars = spans.map((s) => ({
      span: s,
      left: ((s.startTime - minT) / range) * 100,
      width: (((s.endTime || Date.now()) - s.startTime) / range) * 100,
    }));
    return { agents, timeRange: [minT, maxT] as [number, number], bars };
  }, [spans]);

  if (spans.length === 0) {
    return <div style={{ padding: 16, color: "var(--text-secondary)", textAlign: "center" }}>No activity yet</div>;
  }

  return (
    <div style={{ padding: 8, overflow: "auto", height: "100%" }}>
      {agents.map((agent) => (
        <div key={agent} style={{ display: "flex", alignItems: "center", marginBottom: 4 }}>
          <div style={{ width: 60, fontSize: 11, color: "var(--text-secondary)", flexShrink: 0 }}>{agent}</div>
          <div style={{ flex: 1, height: 20, background: "var(--bg-tertiary)", borderRadius: 3, position: "relative", overflow: "hidden" }}>
            {bars.filter((b) => b.span.agentId === agent).map((b) => (
              <div
                key={b.span.id}
                onClick={() => onSelectSpan?.(b.span)}
                title={`${b.span.name} (${b.span.type})`}
                style={{
                  position: "absolute",
                  left: `${b.left}%`,
                  width: `${Math.max(b.width, 0.5)}%`,
                  height: "100%",
                  background: COLORS[b.span.type] || "#666",
                  borderRadius: 2,
                  cursor: "pointer",
                  opacity: 0.8,
                }}
              />
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}
