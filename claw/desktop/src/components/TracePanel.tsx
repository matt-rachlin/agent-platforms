import { useState } from "react";

interface Span {
  id: string;
  type: "agent" | "llm" | "tool" | "delegate";
  name: string;
  agentId: string;
  startTime: number;
  endTime: number | null;
  tokens: { input: number; output: number };
  cost: number;
  status: "running" | "success" | "error";
  children: Span[];
}

interface Props {
  spans: Span[];
  onSelectSpan?: (span: Span) => void;
}

const TYPE_COLORS: Record<string, string> = {
  agent: "#3fb950",
  llm: "#58a6ff",
  tool: "#d29922",
  delegate: "#bc8cff",
};

function SpanRow({ span, depth, onSelect, rootDuration }: { span: Span; depth: number; onSelect?: (s: Span) => void; rootDuration: number }) {
  const [expanded, setExpanded] = useState(true);
  const hasChildren = span.children.length > 0;
  const duration = span.endTime ? span.endTime - span.startTime : null;
  const totalTokens = span.tokens.input + span.tokens.output;

  return (
    <>
      <div
        onClick={() => onSelect?.(span)}
        style={{
          paddingLeft: `${depth * 20 + 8}px`,
          display: "flex",
          alignItems: "center",
          gap: "8px",
          padding: "4px 8px",
          cursor: "pointer",
          borderBottom: "1px solid var(--border)",
          fontSize: "13px",
        }}
        className="hover:bg-[var(--bg-tertiary)]"
      >
        <span
          onClick={(e) => { e.stopPropagation(); if (hasChildren) setExpanded(!expanded); }}
          style={{ width: 16, textAlign: "center", color: "var(--text-secondary)" }}
        >
          {hasChildren ? (expanded ? "▼" : "▶") : "·"}
        </span>
        <span style={{ width: 8, height: 8, borderRadius: "50%", background: TYPE_COLORS[span.type] || "#666", flexShrink: 0 }} />
        <span style={{ color: "var(--text-primary)", flex: 1 }}>{span.name}</span>
        {duration !== null && rootDuration > 0 && (
          <span
            style={{
              width: 60,
              height: 4,
              borderRadius: 2,
              background: "var(--bg-tertiary)",
              flexShrink: 0,
              overflow: "hidden",
            }}
          >
            <span
              style={{
                display: "block",
                width: `${Math.max(2, (duration / rootDuration) * 100)}%`,
                height: "100%",
                borderRadius: 2,
                background: TYPE_COLORS[span.type] || "#666",
              }}
            />
          </span>
        )}
        {duration !== null && (
          <span style={{ color: "var(--text-secondary)", fontSize: "11px" }}>{duration}ms</span>
        )}
        {totalTokens > 0 && (
          <span style={{ color: "var(--text-secondary)", fontSize: "11px", background: "var(--bg-tertiary)", padding: "1px 6px", borderRadius: 4 }}>
            {totalTokens > 1000 ? `${(totalTokens / 1000).toFixed(1)}K` : totalTokens} tok
          </span>
        )}
        {span.cost > 0 && (
          <span style={{ color: "#d29922", fontSize: "11px" }}>${span.cost.toFixed(4)}</span>
        )}
        <span style={{ fontSize: "11px" }}>
          {span.status === "running" ? "⏳" : span.status === "success" ? "✅" : "❌"}
        </span>
      </div>
      {expanded && span.children.map((child) => (
        <SpanRow key={child.id} span={child} depth={depth + 1} onSelect={onSelect} rootDuration={rootDuration} />
      ))}
    </>
  );
}

export function TracePanel({ spans, onSelectSpan }: Props) {
  const [search, setSearch] = useState("");

  const filtered = search
    ? spans.filter((s) => JSON.stringify(s).toLowerCase().includes(search.toLowerCase()))
    : spans;

  return (
    <div style={{ display: "flex", flexDirection: "column", height: "100%", background: "var(--bg-primary)" }}>
      <div style={{ padding: "8px", borderBottom: "1px solid var(--border)" }}>
        <input
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Search traces..."
          style={{
            width: "100%",
            background: "var(--bg-tertiary)",
            border: "1px solid var(--border)",
            borderRadius: 4,
            padding: "4px 8px",
            color: "var(--text-primary)",
            fontSize: "12px",
          }}
        />
      </div>
      <div style={{ flex: 1, overflow: "auto" }}>
        {filtered.length === 0 ? (
          <div style={{ padding: 16, color: "var(--text-secondary)", textAlign: "center" }}>No traces yet</div>
        ) : (
          filtered.map((span) => {
            const rd = span.endTime ? span.endTime - span.startTime : 1;
            return <SpanRow key={span.id} span={span} depth={0} onSelect={onSelectSpan} rootDuration={rd} />;
          })
        )}
      </div>
    </div>
  );
}
