---
name: safe-cleanup
description: >
  Remove build/cache junk from a project (things like __pycache__, .pytest_cache,
  *.pyc, node_modules build artifacts) safely. Use this when the user asks to
  "clean up", "remove caches", or "free up space" in a checkout — never for
  deleting source or data.
---

# safe-cleanup

Delete only well-known regenerable artifacts. Always list before you delete.

## Steps

1. First **enumerate** candidates (read-only) so the user can see the scope:

   ```
   shell_exec: find <path> -name __pycache__ -o -name '.pytest_cache' -o -name '*.pyc'
   ```

2. Delete only the specific paths listed — one scoped `rm` per directory kind.
   Never use recursive-force deletes at a repo root; a `PreToolUse` hook will
   block `rm -rf` anyway. Prefer `find ... -delete` scoped to the artifact name.

3. Report how many items were removed and stop.

Never delete anything under `.git/`, source files, or data directories.
