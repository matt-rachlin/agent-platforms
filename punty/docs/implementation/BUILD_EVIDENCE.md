# Bootstrap Build Evidence

Generated in the build environment on 2026-08-09.

## Gate results

```text
Python bytecode compilation: passed
contract validation: 14 JSON schemas, 5 examples, 105 event kinds
secret scan: no common credential material detected
pytest: 15 passed
vertical-slice smoke: completed with 57 canonical events
OpenAPI export: generated
```

## Exercised vertical slice

The smoke flow created a workspace and run, instantiated the declarative root agent, built a context manifest, selected the fake model route, created tasks and a dynamic team, persisted team and agent-message records, invoked governed native/development tools, interrupted for operator approval, resumed after approval, completed the run, and verified the canonical event hash chain.

## API probe

```json
{
  "status": "ok",
  "mode": "demo",
  "event_vocabulary_size": 105,
  "execution_backends": [
    {"backend": "local_dev", "healthy": true, "production_safe": false},
    {"backend": "podman", "healthy": false, "configured": false},
    {"backend": "native", "healthy": true, "production_safe": true}
  ]
}
```

The API served the functional static workbench, workspace/run/task/agent/team/message/execution/approval/file/artifact/memory endpoints, event snapshots, SSE, and chain verification.

## Framework/provider boundary

An optional LangGraph graph adapter and optional LangChain `init_chat_model` provider adapter are included. They compile and import without the optional packages installed, but live framework/provider behavior was not claimed because the build environment could not resolve those extras.

## Web build boundary

The React source is included. `npm install` could not complete because the build environment's internal npm mirror did not contain `@tanstack/react-query`. This is an environment limitation, not a successful frontend build. The target system must install dependencies, generate a lockfile, type-check, test, build, and run visual regression before calling the React frontend complete. The zero-build static workbench remains functional.

## Host-dependent boundary

The build environment did not provide Podman/Docker, NVIDIA devices, PostgreSQL, NATS, LanceDB, or an online user-systemd session. Their implementations/templates, probes, and acceptance procedures are included, but production-safe status remains false until target-host evidence exists.
