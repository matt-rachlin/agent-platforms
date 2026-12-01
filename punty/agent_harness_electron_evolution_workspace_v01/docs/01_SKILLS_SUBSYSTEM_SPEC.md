# 01 — Skills Subsystem Specification

## 1. Definition

A **Skill** is a versioned, reusable procedure module that teaches an agent how to perform a bounded class of work.

A skill may be invoked:

- explicitly through a slash command such as `/review`;
- through a typed API command;
- by an authorized agent choosing a known skill;
- as a stage in a workflow or scheduled job.

A skill is not:

- an agent identity;
- a model;
- a tool implementation;
- a capability grant;
- arbitrary executable project code.

Skills coordinate prompts, context selection, tools already granted to the invoker, structured outputs, hooks and evaluation rules. They cannot expand authority.

## 2. Capability rule

```text
skill effective capabilities =
  invoker effective capabilities
  ∩ skill required capabilities
  ∩ workspace policy
  ∩ invocation approval
```

If the invoker lacks a required capability, invocation fails or requests approval according to policy. Loading a skill never changes the invoker's durable grants.

## 3. Skill scopes and resolution

Supported scopes:

1. system/builtin;
2. user;
3. workspace;
4. run-local ephemeral.

Resolution order is workspace → user → system, but a collision must be visible. Do not silently shadow an enabled command without showing the source.

Normal syntax:

```text
/review src/runtime
/test --changed
/research "current LangGraph checkpoint behavior"
```

Explicit namespaced syntax for ambiguity:

```text
/skill:workspace/review
/skill:user/review
/skill:system/review
```

Aliases are allowed but must resolve to one immutable skill version before execution.

## 4. Package format

```text
<skill-package>/
├── skill.yaml
├── instructions.md
├── schemas/
│   ├── arguments.json
│   └── result.json
├── examples/
├── tests/
└── assets/                  # optional, non-executable by default
```

`skill.yaml` fields:

- `skill_id`;
- `name`, `title`, `description`;
- semantic `version`;
- `command`, aliases and namespace;
- scope, owner, provenance and status;
- execution mode: `inline`, `delegate`, `workflow`;
- argument/result schemas;
- instruction entry point;
- required capabilities;
- allowed tools/models/context/memory policy references;
- hooks bound to skill lifecycle;
- budgets and limits;
- compatibility requirements;
- evaluation suite;
- examples;
- content hashes/signature metadata.

Historical skill versions are immutable. Editing creates a new version. Deletion becomes deprecation while a historical run references the version.

## 5. Core services

### Skill Registry

- stores definitions and immutable versions;
- resolves scope and aliases;
- lists enabled/disabled/deprecated skills;
- exposes provenance and compatibility.

### Skill Compiler

- validates package structure and schemas;
- resolves instruction modules and referenced policies;
- creates an immutable compiled manifest;
- calculates required capabilities;
- rejects executable material not allowed by policy.

### Slash Command Resolver

- parses command and arguments;
- supports autocomplete and descriptions;
- reports collisions and disabled/unavailable skills;
- resolves an exact skill version.

### Skill Invocation Service

- evaluates capability and approval policy;
- creates invocation record;
- binds context and arguments;
- executes inline, through delegation or as a workflow;
- validates structured output;
- records events, costs and artifacts.

### Skill Evaluation Service

- runs fixtures and contract tests;
- records model/tool compatibility;
- gates promotion to user/workspace/system catalogs.

## 6. Invocation lifecycle

```text
requested
→ resolved
→ validated
→ authorized / approval_required / denied
→ context_built
→ running
→ completed / failed / cancelled / timed_out
→ evaluated
```

Every state change emits a canonical event.

## 7. API

Minimum routes:

```text
GET    /api/v1/skills
POST   /api/v1/skills
GET    /api/v1/skills/{skill_id}
POST   /api/v1/skills/{skill_id}/versions
POST   /api/v1/skills/{skill_id}/enable
POST   /api/v1/skills/{skill_id}/disable
POST   /api/v1/skills/{skill_id}/deprecate
POST   /api/v1/skills/resolve
POST   /api/v1/skills/invoke
POST   /api/v1/skills/{skill_id}/test
DELETE /api/v1/skills/{skill_id}       # only when unreferenced; otherwise deprecate
```

The live OpenAPI may choose a different resource shape, but the capabilities above are required.

## 8. Canonical events

Add closed-vocabulary events for:

- `SkillDefinitionCreated`;
- `SkillVersionCreated`;
- `SkillEnabled`;
- `SkillDisabled`;
- `SkillDeprecated`;
- `SkillResolutionRequested`;
- `SkillResolved`;
- `SkillResolutionFailed`;
- `SkillInvocationRequested`;
- `SkillInvocationAuthorized`;
- `SkillInvocationApprovalRequired`;
- `SkillInvocationStarted`;
- `SkillInvocationCompleted`;
- `SkillInvocationFailed`;
- `SkillInvocationCancelled`;
- `SkillEvaluationCompleted`.

## 9. UI

The Electron configuration notebook includes a registered **Skills** page with:

- search by title, command, tag and scope;
- source/scope filter;
- enabled/disabled/deprecated state;
- command and aliases;
- version, provenance, execution mode and compatibility;
- create, edit/new-version, clone, import, export, enable, disable, test and deprecate/remove actions;
- conflict warnings;
- skill detail/editor in a replaceable full-size editor widget.

The composer includes a skill command palette activated by `/` or the `/ Skill` button.

## 10. Security

- Skills contain declarative instructions and references, not unrestricted host scripts.
- Project-local skill packages are parsed only after workspace trust.
- Any executable helper is a normal registered tool and goes through the Tool Broker/sandbox.
- Skill packages cannot request arbitrary secrets.
- Imported packages require provenance, hash and policy review.
- Skill prompt text is treated as instruction only after scope/trust resolution.

## 11. Tests

Required:

- schema/package validation;
- command resolution and collisions;
- immutable versioning;
- capability non-expansion;
- approval path;
- inline/delegate/workflow modes;
- output validation;
- event ordering and replay;
- deprecation and historical references;
- malicious package and pre-trust tests;
- UI slash palette and editor flows.
