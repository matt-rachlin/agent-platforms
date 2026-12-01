# Workspace File Index

This index points Claude Code and the operator to the major parts of the bootstrap. It is not a normative architecture document.

## Entry points

- `START_HERE.md`
- `README.md`
- `CLAUDE.md`
- `BUILD_STATUS.md`
- `TASKS.md`

## Application

- `src/punty/` — 135 files
- `apps/static-demo/` — 2 files
- `apps/web/` — 19 files

## Contracts

- `schemas/` — 15 files
- `examples/` — 7 files

## Deployment

- `deploy/` — 11 files

## Claude Code

- `.claude/` — 19 files
- `prompts/` — 2 files
- `local/` — 7 files

## Documentation

- `docs/specification/` — 20 files
- `docs/reference/` — 5 files
- `docs/implementation/` — 5 files

## Verification

- `tests/` — 42 files
- `scripts/` — 18 files
- `.github/workflows/ci.yml`

## Gate commands

```bash
make contracts
make test-backend
make smoke
make check
```
