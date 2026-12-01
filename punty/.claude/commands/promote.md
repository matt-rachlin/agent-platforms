Promote the exact proposed integration commit.

1. verify a clean integration worktree;
2. record commit SHA and dependency/tool versions;
3. run migrations from empty and upgrade path;
4. run format, lint, type checks, unit, contract, integration, security, E2E, and affected visual tests;
5. verify no secrets in logs/artifacts;
6. generate an attestation manifest;
7. merge/promote only on success;
8. on failure, leave the branch parked with a concise report and do not partially merge.
