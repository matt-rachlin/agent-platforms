# Local Completion

This directory is where target-machine facts and Claude Code's local completion work live.

1. Read `KNOWN_OPERATOR_CONTEXT.md`; treat it as unverified operator context.
2. Run `./scripts/collect-system-info.sh` on the target Fedora workstation.
3. Inspect `local/system-info/latest.md` before sharing or deliberately committing a redacted copy.
4. Start Claude Code at the repository root.
5. Give Claude `prompts/CLAUDE_CODE_KICKOFF.md` or the narrower `CLAUDE_LOCAL_FINISH_PROMPT.md`.
6. Do not enable or label the production executor safe until `LOCAL_ACCEPTANCE_CHECKLIST.md` passes with recorded evidence.
