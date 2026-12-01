# 10 — Source Notes

These sources informed the subsystem design. Product choices and exact contracts remain Agent Harness decisions.

## LangChain middleware/hooks

Official LangChain documentation describes node-style hooks such as before/after agent/model stages and wrapper middleware around model/tool calls. The Harness should adapt these behind stable platform hooks rather than exposing framework callbacks as the platform contract.

- https://docs.langchain.com/oss/python/langchain/middleware/custom
- https://docs.langchain.com/oss/python/langchain/agents

## Codex hooks

OpenAI describes Codex hooks as a mechanism for scanning prompts, running validators, logging work, creating memories and customizing behavior by repository/directory. This supports treating hooks as explicit lifecycle integrations rather than scattered callbacks.

- https://openai.com/index/work-with-codex-from-anywhere/

## Workspace trust and project hooks

Anthropic has described the risk of project-local hook/config execution before trust. Agent Harness therefore requires workspace trust before project Skills, Hooks or executable configuration becomes active.

- https://www.anthropic.com/engineering/how-we-contain-claude
- https://www.anthropic.com/engineering/claude-code-sandboxing

## Git linked worktrees

Git documents that linked worktrees share one repository while each has its own working tree, HEAD and index. Relevant lifecycle commands include add, list, lock, remove, prune and repair.

- https://git-scm.com/docs/git-worktree.html

## Private remote creation

GitHub CLI supports creating a repository from an existing source tree and selecting private visibility explicitly.

- https://cli.github.com/manual/gh_repo_create
