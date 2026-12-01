interface AgentNode {
  id: string;
  name: string;
  state: "active" | "working" | "idle" | "error" | "done";
  cost: number;
}

interface DelegationEdge {
  source: string;
  target: string;
  active: boolean;
  depth: number;
}

interface Props {
  nodes: AgentNode[];
  edges: DelegationEdge[];
  onSelectNode?: (nodeId: string) => void;
}

const STATE_COLORS: Record<string, string> = {
  active: "#3fb950",
  working: "#58a6ff",
  idle: "#6b7280",
  error: "#da3633",
  done: "#8b949e",
};

export function AgentGraph({ nodes, edges, onSelectNode }: Props) {
  if (nodes.length === 0) {
    return <div style={{ padding: 16, color: "var(--text-secondary)", textAlign: "center" }}>No active agents</div>;
  }

  // Simple vertical layout
  const nodePositions = new Map<string, { x: number; y: number }>();
  nodes.forEach((n, i) => {
    nodePositions.set(n.id, { x: 120 + (i % 3) * 140, y: 40 + Math.floor(i / 3) * 100 });
  });

  return (
    <svg width="100%" height="100%" viewBox="0 0 500 300" style={{ background: "var(--bg-primary)" }}>
      {edges.map((e, i) => {
        const from = nodePositions.get(e.source);
        const to = nodePositions.get(e.target);
        if (!from || !to) return null;
        return (
          <line key={i} x1={from.x} y1={from.y + 20} x2={to.x} y2={to.y - 20}
            stroke={e.active ? "#58a6ff" : "#30363d"} strokeWidth={e.active ? 2 : 1}
            strokeDasharray={e.active ? "none" : "4,4"} />
        );
      })}
      {nodes.map((n) => {
        const pos = nodePositions.get(n.id)!;
        const color = STATE_COLORS[n.state] || "#666";
        return (
          <g key={n.id} onClick={() => onSelectNode?.(n.id)} style={{ cursor: "pointer" }}>
            <rect x={pos.x - 50} y={pos.y - 18} width={100} height={36} rx={6}
              fill="transparent" stroke={color} strokeWidth={2} />
            <text x={pos.x} y={pos.y - 2} textAnchor="middle" fill="#e6edf3" fontSize={12} fontFamily="sans-serif">
              {n.name}
            </text>
            <text x={pos.x} y={pos.y + 12} textAnchor="middle" fill="#8b949e" fontSize={10}>
              {n.state} · ${n.cost.toFixed(3)}
            </text>
            {n.state === "active" && (
              <circle cx={pos.x + 42} cy={pos.y - 10} r={4} fill={color}>
                <animate attributeName="opacity" values="1;0.3;1" dur="1.5s" repeatCount="indefinite" />
              </circle>
            )}
          </g>
        );
      })}
    </svg>
  );
}
