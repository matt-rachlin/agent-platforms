---
name: repo-snapshot
description: >
  Summarize the current state of a git repository — branch, dirty/clean working
  tree, and the last few commits. Use this when the user asks "what's the state
  of the repo", "what changed recently", or wants a quick orientation before
  starting work in a checkout.
---

# repo-snapshot

Produce a compact snapshot of a git repository's current state.

## Steps

1. Run the sibling script to gather the raw facts (its **output** is what you
   act on — you never need to read its source):

   ```
   shell_exec: python <this-skill-dir>/snapshot.py <repo-path>
   ```

2. Read the JSON it prints: `branch`, `dirty` (bool), `ahead`/`behind`, and
   `recent` (last commits).

3. Report in three short lines: the branch + clean/dirty state, how far
   ahead/behind upstream, and the most recent commit subject. Stop.

Do not run any destructive git commands. This skill is read-only.
