# Local Handoff to Claude Code

From the extracted repository root:

```bash
./scripts/prepare-claude-workspace.sh
claude
```

Then instruct Claude Code:

```text
Read prompts/CLAUDE_CODE_KICKOFF.md and carry it out.
```

Claude must read:

- `local/KNOWN_OPERATOR_CONTEXT.md` for operator-stated assumptions;
- `local/system-info/latest.md` for current detected facts;
- `local/CLAUDE_LOCAL_FINISH_PROMPT.md` for the target-host mission;
- `local/LOCAL_ACCEPTANCE_CHECKLIST.md` before claiming any production-safe executor or deployment.

The generated system report is intentionally absent from the distributed ZIP. It is created on the operator's machine and ignored by Git. Review it before sharing because command output may contain hostnames or local paths, although the probe does not dump environment variables or credential stores.
