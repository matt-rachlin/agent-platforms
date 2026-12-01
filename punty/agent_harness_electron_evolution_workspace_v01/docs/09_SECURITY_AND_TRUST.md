# 09 — Security and Trust Addendum

## Workspace trust is the first gate

Before a workspace is trusted, the Harness may inspect only the minimum metadata required to present a trust decision.

Before trust, it must not:

- execute project hooks;
- compile or invoke project Skills;
- run project scripts;
- install dependencies;
- load MCP configuration;
- expose secrets;
- create writable agent sandboxes;
- push Git changes.

## Skills

- declarative by default;
- no arbitrary executable files;
- capabilities cannot expand;
- imported packages are hashed and provenance recorded;
- prompt/instruction content is authority-labelled;
- executable helpers are normal brokered tools.

## Hooks

- built-ins are audited and version pinned;
- project/external hooks run sandboxed;
- explicit timeout/resource/failure policy;
- no shared mutable in-process object access;
- output schema validation;
- recursion prevention;
- trust gate before discovery/execution.

## Git

- main worktree protected;
- agent paths resolved and mapped by worktree ID;
- no remote credentials in sandboxes;
- remote visibility explicit and private by default;
- push/network approval controlled;
- Git executable hooks disabled or separately trusted;
- integration/promotion exact-commit and evidence-backed.

## Electron

- context isolation enabled;
- sandboxed renderer;
- no Node integration in renderer;
- narrow typed preload bridge;
- no generic IPC invoke channel;
- no arbitrary shell/process API;
- no direct Git/filesystem authority;
- strict CSP;
- untrusted HTML artifacts in sandboxed iframe or zero-capability webview;
- extension/widget contributions cannot acquire Electron authority.

## Canonical evidence

Every Skill, Hook and Git operation emits correlation, actor, policy, version and evidence metadata without embedding secret values.
