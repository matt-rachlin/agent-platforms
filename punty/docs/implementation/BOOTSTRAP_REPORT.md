# Bootstrap Implementation Report

## Delivered

This workspace contains a functional offline vertical slice of Punty. It exercises the intended authority boundaries without pretending the development adapters are production infrastructure.

The working flow is:

1. create a workspace and run;
2. append canonical run and turn events;
3. instantiate a root agent from a declarative definition;
4. build a source-linked context manifest;
5. route a logical request through the fake Model Gateway provider;
6. create tasks and dynamically instantiate a specialist team;
7. authorize and execute a governed shell job through an execution envelope;
8. request an operator network approval and interrupt the run;
9. accept or deny the approval;
10. resume and complete the run while preserving a verifiable event hash chain.

## Tested here

- 15 backend unit/integration tests pass.
- Event tampering is detected.
- Workspace path escape is rejected.
- Agent capability attenuation is enforced.
- Fake model routing and usage accounting work.
- Local executor avoids shell parsing and roots its working directory.
- API and static workbench endpoints function.
- Demo interrupt/resume completes after approval.

## Not locally testable in this environment

- npm dependency installation and the React production build;
- rootless Podman execution and SELinux behavior;
- PostgreSQL, NATS and LanceDB adapters;
- current LangChain/LangGraph extras;
- NVIDIA GPU/local inference behavior;
- user-systemd Quadlet installation;
- browser visual tests on the operator's exact system.

The local Claude Code mission is explicitly scoped to those items.
