# Skills platform core

This package is a control-plane subsystem, not a prompt widget. Its boundaries are:

- `SkillCompiler`: trust-first, bounded package inspection; `yaml.safe_load`; no
  symlinks, executable material, remote schema references, or secret-shaped inputs.
- `SkillRepository`: backend-neutral SQL access through public `SqlStore` helpers;
  immutable semantic versions and exact invocation/evaluation references.
- `SlashCommandParser` / `SkillResolver`: normal and namespaced syntax, scope
  precedence, aliases, exact versions, and visible collision candidates.
- `SkillRegistry`: transactional definition/version/status operations plus canonical
  journal events.
- `SkillInvocationService`: schema validation, four-way grant attenuation, approval
  suspension/resume, mode adapters, timeouts, durable state, and ordered events.
- `SkillWorkflowRegistry`: exact deployment-owned workflow references. The built-in
  `workflow://focused-test` handler invokes only the registered `test.run` capability
  through `ToolBroker`; it never constructs a host subprocess.
- `SkillEvaluationSuiteRegistry` / `BrokeredSkillEvaluator`: exact declared suites,
  current agent/run/workspace authority, immutable results, and Tool Broker evidence.
- `SkillPlatform` and `api.routers.skills`: server-derived actor/trust/grants and typed,
  idempotent HTTP commands. Catalog lists expose metadata summaries, not instruction
  text; project content cannot be loaded before trust.

## Composition seams

Integration owns all ambient authority. Compose one `SkillPlatform` on
`app.state.harness.skill_platform`, then mount `punty.api.routers.skills.router`.
Provide:

1. an authoritative `workspace_id -> bool` trust provider;
2. current invoker and workspace `GrantSet` providers;
3. inline/delegate/workflow adapters backed by the existing runtime, agent control
   plane, and `SkillWorkflowRegistry` (packages never provide executable handlers);
4. an approval requester and an approval decision verifier before calling
   `resume_approved`;
5. a brokered evaluator callback and exact evaluation-suite registry;
6. the live `EventJournal` after registering every event in `SQL_CONTRACT.md`.

Construct `SkillCompiler` with a `reference_validator` backed by the live tool,
workflow, policy, hook, and model registries, plus a `package_reviewer` for local import
policy/signature decisions. The built-in review always requires named provenance and
well-formed declared signature metadata; the injected reviewer can enforce deployment
specific allowlists and signature verification after the canonical hash exists.

The API derives actors and grants server-side. `Idempotency-Key` is mandatory for every
command route and reuses the live durable idempotency store. Correlation and causation
IDs are typed request fields; callers may omit correlation and receive a generated one.

An approval-requiring invocation stops durably in `approval_required`; the injected
requester may attach the live approval ID but never executes the Skill. After the shared
approval service has verified an approval decision, integration calls `resume_approved`
with that ID and its approved grant ceiling. Resume intersects current invoker/workspace
grants, the immutable Skill ceiling, the approval ceiling, **and the pre-approval grant
snapshot**, so delayed approval cannot acquire authority added after the request.

The deployment catalog idempotently hydrates the immutable system `/test` Skill at
version `2.0.1`. Its workflow and evaluation contracts remain installed and visible
when `test.run` is unavailable, but catalog projections report that state and execution
fails closed until the validated rootless Podman test adapter is configured. Every
executable or mutating Skills boundary rechecks current ACTIVE + TRUSTED workspace
authority; archived or revoked workspaces retain metadata-only catalog visibility.

Filesystem imports must receive a package directory already resolved beneath the
trusted workspace boundary. The compiler independently rejects final-root symlinks,
entry symlinks, non-regular files, executable bits/extensions, oversize/deep packages,
YAML anchors/aliases, non-UTF-8 instruction/schema references, and remote `$ref` values.
Binary non-executable assets are hashed but never interpreted.

See `SQL_CONTRACT.md` for the exact four-table contract and integration-owned indexes,
foreign keys, and event vocabulary additions.
