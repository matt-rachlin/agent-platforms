SHELL := /usr/bin/env bash
PYTHON ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
RUFF ?= $(if $(wildcard .venv/bin/ruff),.venv/bin/ruff,ruff)
MYPY ?= $(if $(wildcard .venv/bin/mypy),.venv/bin/mypy,mypy)
UV ?= uv

ifneq (,$(wildcard ./.env))
include .env
export
endif

WORKBENCH_PREFIX ?= $(HOME)/.local
WORKBENCH_STAGE ?= $(CURDIR)/.local/workbench-stage

.PHONY: help bootstrap dev-api dev-workbench dev test test-backend test-web check release-gate release-gate-full contracts smoke openapi format format-check lint typecheck offload-boundary-check coverage doctor seed clean package secrets manifest db-up db-down nats-up nats-down worker-image migrate migrate-status project operator-token workbench-validate workbench-package workbench-install service-install

help:
	@echo "Punty targets"
	@echo "  make bootstrap    Create venv/install Python and web dependencies"
	@echo "  make dev-api      Run the control-plane API on :8000"
	@echo "  make dev-workbench  Build and run the Electron workbench"
	@echo "  make test         Run backend and frontend tests"
	@echo "  make check        Run tests plus type/lint/build checks"
	@echo "  make coverage     Measure test coverage (informational; not gated)"
	@echo "  make release-gate Run every portable release and packaging gate"
	@echo "  make release-gate-full  Also require PostgreSQL, Podman, and local inference"
	@echo "  make doctor       Inspect local machine/runtime capabilities"
	@echo "  make seed         Reset and seed demo data"
	@echo "  make db-up        Start the harness rootless PostgreSQL container"
	@echo "  make nats-up      Start the harness rootless NATS JetStream container"
	@echo "  make worker-image Build the hardened Podman worker image"
	@echo "  make migrate      Apply Alembic migrations to PUNTY_DB_URL"
	@echo "  make operator-token  Display the local UI/API operator token"
	@echo "  make workbench-install  Build, stage, and install the Electron workbench"
	@echo "  make service-install    Render the native-host API systemd user unit"

bootstrap:
	./scripts/bootstrap-local.sh --dependencies-only

dev-api:
	PYTHONPATH=src $(PYTHON) -m uvicorn punty.api.app:create_app --factory --host $${PUNTY_HOST:-127.0.0.1} --port $${PUNTY_PORT:-8000} --reload --timeout-graceful-shutdown 2

dev-workbench:
	npm --workspace @punty/electron run dev

dev:
	./scripts/run-dev.sh

test: test-backend test-web

test-backend:
	PYTHONPATH=src $(PYTHON) -m pytest

# Measurement only -- deliberately not part of `check`/`release-gate` and not
# gated on a threshold. No coverage tool was declared anywhere in this project
# before this target existed, so "tests pass" and "the code they exercise" were
# never distinguishable claims. `-m 'not live'` matches what every routine run
# already excludes (see the `[tool.coverage.run]` comment in pyproject.toml).
coverage:
	PYTHONPATH=src $(PYTHON) -m coverage run -m pytest -q -m 'not live'
	PYTHONPATH=src $(PYTHON) -m coverage report

test-web:
	@if [ -d node_modules ]; then npm test; else echo "workspace dependencies not installed; skipping workbench/platform tests"; fi

contracts:
	PYTHONPATH=src $(PYTHON) scripts/validate-contracts.py

smoke:
	./scripts/smoke-test.sh

secrets:
	PYTHONPATH=src $(PYTHON) scripts/check-secrets.py

manifest:
	PYTHONPATH=src $(PYTHON) scripts/generate-manifest.py

openapi:
	PYTHONPATH=src $(PYTHON) scripts/export-openapi.py

lint:
	@if command -v $(RUFF) >/dev/null; then $(RUFF) check src tests; else echo "ruff not installed; skipped"; fi

# `ruff format --check` (as opposed to `make format`, below, which rewrites files)
# was never run by any gate in this repository -- src/ and tests/ carried a large,
# invisible formatting debt as a result. This target makes that a real, blocking
# check; see the commit that introduced it for how the existing debt was retired.
format-check:
	@if command -v $(RUFF) >/dev/null; then $(RUFF) format --check src tests; else echo "ruff not installed; skipped"; fi

typecheck:
	@if command -v $(MYPY) >/dev/null; then $(MYPY) src/punty; else echo "mypy not installed; skipped"; fi

# Structural regression barrier for the store/event-loop boundary: fails if a
# synchronous `<x>.store.<method>(...)` call appears directly inside `async def`
# and is not already in the accepted baseline. See the script's own docstring for
# why this exists and how the baseline works -- ruff and mypy both stay silent on
# this class of defect, which is exactly why it needed its own check.
offload-boundary-check:
	$(PYTHON) scripts/check_offload_boundary.py

check: contracts secrets test-backend smoke lint format-check typecheck offload-boundary-check
	@if [ -d node_modules ]; then npm run check && npm run build; else echo "workspace dependencies not installed; skipped"; fi

release-gate:
	./scripts/release-gate.sh

release-gate-full:
	./scripts/release-gate.sh --full

format:
	@if command -v $(RUFF) >/dev/null; then $(RUFF) format src tests; fi

doctor:
	PYTHONPATH=src $(PYTHON) -m punty.cli doctor

seed:
	PYTHONPATH=src $(PYTHON) scripts/seed-demo.py --reset

db-up:
	./scripts/postgres-up.sh

db-down:
	podman stop $${PUNTY_PG_CONTAINER:-punty-postgres}

nats-up:
	./scripts/nats-up.sh

nats-down:
	podman stop $${PUNTY_NATS_CONTAINER:-punty-nats}

worker-image:
	podman build -f deploy/containers/Containerfile.worker -t $${PUNTY_PODMAN_IMAGE:-localhost/punty-worker:dev} .

migrate:
	PYTHONPATH=src $(PYTHON) -m punty.cli db upgrade

migrate-status:
	PYTHONPATH=src $(PYTHON) -m punty.cli db current

project:
	PYTHONPATH=src $(PYTHON) -m punty.cli project $(ARGS)

operator-token:
	@PYTHONPATH=src $(PYTHON) scripts/operator-token.py

workbench-validate:
	./deploy/electron/validate.sh

workbench-package:
	npm --workspace @punty/electron run build
	rm -rf $(WORKBENCH_STAGE)
	./deploy/electron/bundle.sh --stage $(WORKBENCH_STAGE)

workbench-install: workbench-package
	./deploy/electron/install.sh --stage $(WORKBENCH_STAGE) \
	  --prefix $(WORKBENCH_PREFIX) --data-dir $(CURDIR)/$${PUNTY_DATA_DIR:-.local/data}

service-install:
	./deploy/systemd/install.sh

clean:
	rm -rf .local .pytest_cache .ruff_cache .mypy_cache apps/electron/dist

package:
	./scripts/package-handoff.sh
