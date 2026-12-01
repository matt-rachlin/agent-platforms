# 05 — API, Event, and Data Contract Additions

The live repository's naming and API conventions remain authoritative. This document defines capabilities that must exist.

## 1. New authoritative entities

### Skill Definition / Version / Invocation

IDs:

- `skill_id`;
- `skill_version_id`;
- `skill_invocation_id`.

### Hook Definition / Version / Invocation

- `hook_id`;
- `hook_version_id`;
- `hook_invocation_id`.

### Repository / Worktree / Integration

- `repository_id`;
- `worktree_id`;
- `integration_id`.

### Widget/Layout metadata

Frontend-local but versioned:

- `widget_id`;
- `widget_version`;
- `layout_id`;
- `layout_version`.

## 2. Command envelopes

Every new mutation uses the existing command envelope and includes:

- actor/user/service identity;
- workspace/run/task/agent correlation;
- idempotency key;
- expected version where optimistic concurrency applies;
- command payload;
- causation/correlation IDs.

## 3. Event requirements

Every new event includes:

- `event_id` and sequence;
- event kind/version;
- occurred/recorded timestamps;
- actor;
- workspace/run/turn/task/agent IDs as relevant;
- skill/hook/repository/worktree/integration IDs as relevant;
- causation and correlation IDs;
- definition/runtime versions;
- payload or immutable references;
- trust/policy decision metadata.

Extend the closed event vocabulary through the normal generated-enum process. Never emit free-form event kinds.

## 4. Projection requirements

Frontend projections must support:

- skills catalog and invocation status;
- hook registry, ordering and recent invocations;
- repository/worktree/integration state;
- widget-relevant unavailable/degraded/stale indicators.

## 5. Example Skill Invocation

```json
{
  "command": "skill.invoke",
  "workspace_id": "ws_...",
  "run_id": "run_...",
  "agent_instance_id": "agi_...",
  "skill_ref": {"scope": "workspace", "command": "review", "version": "1.3.0"},
  "arguments": {"paths": ["src/runtime"]},
  "idempotency_key": "..."
}
```

## 6. Example Hook Definition

See `schemas/hook-definition.schema.json` and `examples/hooks/`.

## 7. Example Worktree Creation

```json
{
  "command": "git.worktree.create",
  "workspace_id": "ws_...",
  "run_id": "run_...",
  "agent_instance_id": "agi_...",
  "task_id": "task_...",
  "base_commit": "<sha>",
  "mode": "writable",
  "ttl_seconds": 86400
}
```

## 8. Compatibility

- Schema and event versions are explicit.
- UI must safely render unknown event kinds.
- Layout/widget state has independent migrations.
- Historical runs retain exact Skill/Hook/Git manifest references.
