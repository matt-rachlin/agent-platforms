# Git Remote Operation Contract

Fetch and push are host-authority operations. The API and `GitWorkspaceService` accept
only a managed remote name, full branch refs, a full 40- or 64-character object ID,
explicit confirmation, expected repository version, and an idempotency key. They never
accept a remote URL, credential, token, credential-helper configuration, or arbitrary Git
arguments.

The injected host credential broker receives the canonical repository root, managed remote
name, the exact credential-free endpoint identity persisted at operator confirmation,
server-derived actor, exact derived refspec, full expected commit, and idempotency key. The
service requires one matching fetch URL and no `pushurl` override before broker dispatch;
multiple endpoints or any later config drift fail closed. The broker resolves credentials
from host-owned storage, uses the supplied endpoint as the literal destination with local
repository configuration disabled, and echoes the endpoint identity in its closed,
secret-free result. The managed remote name is evidence only and cannot select or rewrite
the destination. Repository URL rewrites, credential helpers, HTTP/proxy controls, and
remote upload/receive commands are rejected during hardened repository discovery.
The production default is disabled and fails closed; no fallback invokes network Git
directly.

## Network approval boundary

For this local single-operator deployment, approval is the authenticated operator's
explicit `confirmed: true` on each exact fetch or push command. Actor identity is derived by
the protected API and cannot be supplied in the request. This contract does **not** claim a
shared durable approval continuation. Capability health reports the confirmation boundary
as unavailable when operator authentication is disabled.

## Exactness and recovery

- Fetch permits one `refs/heads/<branch>:refs/remotes/<remote>/<branch>` refspec and verifies
  that the resulting local tracking ref resolves to the expected full commit.
- Push permits only `<promoted-commit>:refs/heads/<default-branch>`. The source must be the
  clean primary worktree HEAD and match an exact `PROMOTED` integration record.
- Only the explicitly managed remote with recorded `private` visibility is eligible.
- Completed idempotency keys return the stored typed result without invoking the broker or
  emitting duplicate canonical events.
- Once a broker call begins, any exception or inexact outcome is recorded with a fixed,
  secret-free message as `recovery_required`. Startup recovery keeps it in that state for
  explicit operator reconciliation; it never guesses that a remote side effect completed.

`git.before_push` gates the operation before the broker call. `git.after_push` runs only
after the authoritative service result and is observational: it cannot falsify an already
committed remote outcome.
