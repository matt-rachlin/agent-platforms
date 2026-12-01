# UI implementation notes

## Approved design

- Typography: Urbanist for hierarchy, Rubik for interface/prose, DM Mono for machine data.
- Palette: Red Pencil.
- Target display: approximately 2048×1152.
- Center of gravity: canonical transcript/event spine.
- Permanent surrounding surfaces: run/workspace navigator, live inspector, composer, terminal/task drawer, global capability rail.

## Required production work

- virtualize long event streams while retaining stable event anchors;
- keyboard-first navigation and command palette;
- reconnect with sequence cursors and visible stale/offline state;
- graph, context-manifest, model-route, tool-envelope, policy and provenance inspectors;
- PTY over a dedicated authenticated WebSocket to a sandbox job;
- file/Git worktree browser and artifact preview;
- accessibility and high-contrast checks;
- visual regression at 2048×1152 and smaller supported widths;
- no raw secrets, provider keys or full sensitive prompts in browser state.
