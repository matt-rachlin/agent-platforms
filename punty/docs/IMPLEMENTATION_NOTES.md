# Implementation Notes

## Why the bootstrap uses SQLite and in-process fan-out

The target production architecture uses PostgreSQL, NATS JetStream, LanceDB, and rootless Podman. Those services require target-machine installation, SELinux-aware volume configuration, port selection, GPU/runtime inspection, and live integration tests. The bootstrap keeps the domain boundary intact but supplies zero-dependency local adapters so the API, event model, Agent Factory, workbench, and demo runtime can be exercised immediately.

## Adapter replacement points

- `punty.store.sqlite.LocalStore` → PostgreSQL/SQLAlchemy repositories.
- `punty.events.hub.EventHub` → NATS JetStream publisher/subscriber.
- `punty.memory.store.MemoryStore` → metadata in PostgreSQL plus LanceDB vector index.
- `punty.execution.backends.local_dev.LocalDevExecutor` → rootless Podman executor.
- `punty.models.providers.fake.FakeModelProvider` → live cloud/local providers.
- `punty.runtime.demo.DemoRuntime` → production LangChain/LangGraph runtime.

These are interfaces, not permission to change event semantics or IDs independently.

## Current framework assumptions

The implementation package pins at local-install time. The generated dependency ranges target LangChain 1.3 and LangGraph 1.2. Current LangChain agents are graph-backed, and LangGraph persistence/checkpointing is required for interrupts, replay, and recovery. Claude Code must verify exact compatible releases on the target machine before producing the lock file.
