# 07 — Acceptance Tests

## Skills

- Create, version, enable, disable, deprecate and resolve a Skill.
- `/review args` resolves the correct scope/version.
- Command collisions are visible and namespaced resolution works.
- Skill invocation cannot expand agent capabilities.
- Inline, delegate and workflow modes complete and emit ordered events.
- Output schema failure produces a typed failure.
- Historical run retains the exact immutable skill version.
- Untrusted project skill is unavailable before workspace trust.
- Skills page and slash palette work with keyboard and mouse.

## Hooks

- Hook order is deterministic across restart/replay.
- Dependency cycles are rejected.
- Fail-closed hook prevents operation.
- Fail-open observer records failure and operation continues.
- Approval hook suspends and resumes correctly.
- Timeout/cancellation works.
- Transformer patch is schema validated.
- `event.after_append` cannot recurse infinitely.
- Project-local hook never runs before trust.
- Sandboxed hook cannot escape filesystem/network policy.
- LangChain adapter invokes the same platform hook records.
- Hooks UI can create, test, simulate, enable and disable definitions.

## Git workspaces

- New directory initializes as local Git repository.
- Existing non-Git directory is initialized only after confirmation.
- Existing repository is imported without history/remote mutation.
- Linked-worktree workspace resolves repository identity correctly.
- Remote is absent by default.
- Hosted remote creation defaults private and requires explicit confirmation.
- Main worktree denies agent writes.
- Two agents receive distinct branches/worktrees and can write concurrently.
- Reviewer mount is read-only.
- Symlink/path escape is blocked.
- Commit contains required trailers.
- Integration preserves conflicts and work.
- Full gate runs against exact integrated commit.
- Only integration owner/operator promotes to main.
- Restart repairs/reconciles worktree records.
- Cleanup never deletes unmerged work.
- Sandbox never receives remote credentials.

## Widget architecture

- Layout is loaded from a versioned manifest.
- Missing widget renders a diagnostic placeholder.
- Widget state migrates between versions.
- Task List implementation can be replaced through registry only.
- Config page can be added without changing the notebook component.
- Transcript renderer can be replaced/added by content kind.
- Widgets cannot import raw fetch/Electron IPC under lint/dependency rules.
- Browser and Electron adapters pass the same contract suite.
- Feature-flag rollback works.

## UI/visual

- Seven tabs: Tools, KB, Skills, Agents, Hooks, Cron, Conf.
- Eight delegated agents visible at 2048×1152.
- Sidebars fill the app height at 2048×1152, 1600×900 and 1380×800.
- Sidebars scroll internally rather than shrinking text.
- No body overflow at target viewports.
- Slash skill palette inserts command.
- Hooks page shows lifecycle/failure/trust fields.
- Worktree strip shows local/private remote posture.
- Toggle knob remains centered in off/on states.
- No overlap, clipping, unreadable labels, empty lower bands or hidden essential controls.

## Security

- No arbitrary Electron shell command.
- No direct UI filesystem/Git mutation bypassing backend authority.
- Skill/Hook packages cannot obtain new capabilities.
- Project config is inert before trust.
- CSP and artifact isolation pass adversarial tests.
- Canonical events contain no raw secrets.
