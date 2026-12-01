interface ApprovalRequest {
  id: string;
  agentId: string;
  toolName: string;
  params: Record<string, unknown>;
}

interface Props {
  request: ApprovalRequest | null;
  onApprove: (id: string) => void;
  onReject: (id: string) => void;
}

export function ApprovalDialog({ request, onApprove, onReject }: Props) {
  if (!request) return null;

  return (
    <div style={{ position: "fixed", inset: 0, background: "rgba(0,0,0,0.6)", display: "flex", alignItems: "center", justifyContent: "center", zIndex: 1000 }}>
      <div style={{ background: "var(--bg-secondary)", border: "1px solid var(--border)", borderRadius: 8, padding: 24, maxWidth: 500, width: "90%" }}>
        <h3 style={{ color: "var(--text-primary)", margin: "0 0 8px", fontSize: 16 }}>🔧 Approval Required</h3>
        <p style={{ color: "var(--text-secondary)", margin: "0 0 16px", fontSize: 14 }}>
          <strong>{request.agentId}</strong> wants to run <strong style={{ color: "#d29922" }}>{request.toolName}</strong>
        </p>
        <pre style={{ background: "var(--bg-tertiary)", padding: 12, borderRadius: 4, fontSize: 12, color: "var(--text-primary)", overflow: "auto", maxHeight: 200, margin: "0 0 16px" }}>
          {JSON.stringify(request.params, null, 2)}
        </pre>
        <div style={{ display: "flex", gap: 8, justifyContent: "flex-end" }}>
          <button onClick={() => onReject(request.id)} style={{ padding: "8px 16px", background: "#da3633", color: "white", border: "none", borderRadius: 4, cursor: "pointer" }}>
            Reject
          </button>
          <button onClick={() => onApprove(request.id)} style={{ padding: "8px 16px", background: "#238636", color: "white", border: "none", borderRadius: 4, cursor: "pointer" }}>
            Approve
          </button>
        </div>
      </div>
    </div>
  );
}
