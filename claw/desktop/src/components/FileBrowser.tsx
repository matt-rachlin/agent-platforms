import { useState, useEffect, useMemo, useCallback } from "react";

interface WorkspaceFile {
  path: string;
  size: number;
  mtime: string;
  mime: string | null;
}

interface Props {
  agentId: string;
}

interface TreeNode {
  name: string;
  path: string;
  isDir: boolean;
  children: TreeNode[];
  file?: WorkspaceFile;
  isNew: boolean;
}

function buildTree(files: WorkspaceFile[]): TreeNode[] {
  const root: TreeNode[] = [];
  const now = Date.now();
  const fiveMinutes = 5 * 60 * 1000;

  for (const f of files) {
    const parts = f.path.split("/").filter(Boolean);
    let current = root;

    for (let i = 0; i < parts.length; i++) {
      const part = parts[i];
      const isLast = i === parts.length - 1;
      const existing = current.find((n) => n.name === part && n.isDir === !isLast);

      if (existing) {
        current = existing.children;
      } else if (isLast) {
        const isNew = f.mtime ? now - new Date(f.mtime).getTime() < fiveMinutes : false;
        current.push({
          name: part,
          path: f.path,
          isDir: false,
          children: [],
          file: f,
          isNew,
        });
      } else {
        const dirPath = parts.slice(0, i + 1).join("/");
        const dir: TreeNode = { name: part, path: dirPath, isDir: true, children: [], isNew: false };
        current.push(dir);
        current = dir.children;
      }
    }
  }

  // Sort: dirs first, then alphabetical
  function sortNodes(nodes: TreeNode[]) {
    nodes.sort((a, b) => {
      if (a.isDir !== b.isDir) return a.isDir ? -1 : 1;
      return a.name.localeCompare(b.name);
    });
    for (const n of nodes) {
      if (n.children.length > 0) sortNodes(n.children);
    }
  }
  sortNodes(root);
  return root;
}

function DirNode({
  node,
  depth,
  selected,
  onSelect,
}: {
  node: TreeNode;
  depth: number;
  selected: string | null;
  onSelect: (path: string) => void;
}) {
  const [expanded, setExpanded] = useState(depth < 2);

  if (node.isDir) {
    return (
      <>
        <div
          onClick={() => setExpanded(!expanded)}
          style={{
            paddingLeft: depth * 16 + 8,
            padding: "3px 8px 3px " + (depth * 16 + 8) + "px",
            cursor: "pointer",
            fontSize: 13,
            color: "var(--text-secondary)",
            display: "flex",
            alignItems: "center",
            gap: 4,
          }}
          className="hover:bg-[var(--bg-tertiary)]"
        >
          <span style={{ fontSize: 10, width: 12, textAlign: "center" }}>
            {expanded ? "▼" : "▶"}
          </span>
          <span>📁</span>
          <span>{node.name}</span>
        </div>
        {expanded &&
          node.children.map((child) => (
            <DirNode
              key={child.path}
              node={child}
              depth={depth + 1}
              selected={selected}
              onSelect={onSelect}
            />
          ))}
      </>
    );
  }

  return (
    <div
      onClick={() => onSelect(node.path)}
      style={{
        paddingLeft: depth * 16 + 8,
        padding: "3px 8px 3px " + (depth * 16 + 8) + "px",
        cursor: "pointer",
        fontSize: 13,
        color: selected === node.path ? "var(--accent)" : "var(--text-primary)",
        background: selected === node.path ? "var(--bg-tertiary)" : "transparent",
        borderRadius: 4,
        display: "flex",
        alignItems: "center",
        gap: 4,
      }}
      className="hover:bg-[var(--bg-tertiary)]"
    >
      <span style={{ width: 12 }} />
      <span>📄</span>
      <span>{node.name}</span>
      {node.isNew && (
        <span
          style={{
            width: 7,
            height: 7,
            borderRadius: "50%",
            background: "#3fb950",
            flexShrink: 0,
            marginLeft: 4,
          }}
          title="Modified in last 5 minutes"
        />
      )}
    </div>
  );
}

export function FileBrowser({ agentId }: Props) {
  const [files, setFiles] = useState<WorkspaceFile[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [content, setContent] = useState<string>("");

  useEffect(() => {
    fetch(`http://localhost:8100/workspace/${agentId}/files`)
      .then((r) => r.json())
      .then((data) => setFiles(data.files || []))
      .catch(() => setFiles([]));
  }, [agentId]);

  const tree = useMemo(() => buildTree(files), [files]);

  const loadFile = useCallback(async (path: string) => {
    setSelected(path);
    try {
      const res = await fetch(`http://localhost:8100/workspace/${agentId}/file?path=${encodeURIComponent(path)}`);
      const data = await res.json();
      setContent(data.content || "");
    } catch {
      setContent("Failed to load file");
    }
  }, [agentId]);

  return (
    <div style={{ display: "flex", height: "100%", background: "var(--bg-primary)" }}>
      <div style={{ width: 250, borderRight: "1px solid var(--border)", overflow: "auto", padding: 8 }}>
        <div style={{ fontSize: 12, color: "var(--text-secondary)", padding: "4px 8px", marginBottom: 4 }}>
          📁 workspaces/{agentId}/
        </div>
        {tree.map((node) => (
          <DirNode
            key={node.path}
            node={node}
            depth={0}
            selected={selected}
            onSelect={loadFile}
          />
        ))}
        {files.length === 0 && (
          <div style={{ color: "var(--text-secondary)", fontSize: 12, padding: 8 }}>Empty workspace</div>
        )}
      </div>
      <div style={{ flex: 1, overflow: "auto", padding: 16 }}>
        {selected ? (
          <>
            <div style={{ fontSize: 12, color: "var(--text-secondary)", marginBottom: 8 }}>{selected}</div>
            <pre style={{ fontSize: 13, color: "var(--text-primary)", fontFamily: "'JetBrains Mono', monospace", whiteSpace: "pre-wrap", lineHeight: 1.5 }}>
              {content}
            </pre>
          </>
        ) : (
          <div style={{ color: "var(--text-secondary)", textAlign: "center", paddingTop: 40 }}>Select a file to view</div>
        )}
      </div>
    </div>
  );
}
