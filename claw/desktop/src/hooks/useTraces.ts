import { useState, useCallback } from "react";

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

export function useTraces() {
  const [spans, _setSpans] = useState<Span[]>([]);
  const [activeSpan, setActiveSpan] = useState<Span | null>(null);

  const selectSpan = useCallback((span: Span) => setActiveSpan(span), []);

  return { spans, activeSpan, selectSpan };
}
