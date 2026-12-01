"""The pipeline scaffold generator (:mod:`loom.scaffold`) + ``loom pipeline new``.

Design gap #12: authoring a new pipeline from a template must stamp out a WORKING
minimal pipeline + its pre-registered eval, and the template itself must clear the
repo's own gates. This module proves three things:

* **working out of the box** — the rendered pipeline + eval import, register, and
  the stub recipe runs end-to-end producing a schema-valid output + a ``summary.md``
  artifact (all offline);
* **template is pristine** — ``ruff check`` and ``mypy --strict`` run as
  subprocesses over the generated pipeline file (in tmp) and both come back clean;
* **the CLI** — ``loom pipeline new`` writes the two files, prints the register
  line, and refuses to overwrite without ``--force``.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import jsonschema
import pytest
from typer.testing import CliRunner

from loom.scaffold import (
    InvalidPipelineName,
    derive_names,
    register_line,
    render_pipeline,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
VENV_BIN = Path(sys.executable).parent


# --------------------------------------------------------------------------- #
# Name derivation
# --------------------------------------------------------------------------- #


def test_derive_names_kebab_to_snake() -> None:
    assert derive_names("my-summarizer") == ("my-summarizer", "my_summarizer")


def test_derive_names_normalizes_spaces_and_case() -> None:
    assert derive_names("My Cool Pipeline") == ("my-cool-pipeline", "my_cool_pipeline")


def test_derive_names_snake_input_kept_as_kebab_pipeline_name() -> None:
    # snake input → kebab PIPELINE_NAME, snake module
    assert derive_names("already_snake") == ("already-snake", "already_snake")


def test_derive_names_rejects_empty() -> None:
    with pytest.raises(InvalidPipelineName):
        derive_names("   ")
    with pytest.raises(InvalidPipelineName):
        derive_names("!!!")


def test_derive_names_rejects_leading_digit() -> None:
    with pytest.raises(InvalidPipelineName):
        derive_names("3d-render")


def test_register_line_shape() -> None:
    assert (
        register_line("my-summarizer")
        == "from loom.pipelines import my_summarizer, my_summarizer_eval  # noqa: F401"
    )


def test_render_pipeline_returns_two_named_files() -> None:
    files = render_pipeline("demo-scaffold")
    assert set(files) == {"demo_scaffold.py", "demo_scaffold_eval.py"}
    assert 'PIPELINE_NAME = "demo-scaffold"' in files["demo_scaffold.py"]
    # the eval imports the sibling pipeline module by its package path
    assert "from loom.pipelines.demo_scaffold import" in files["demo_scaffold_eval.py"]


# --------------------------------------------------------------------------- #
# Working out of the box (import from tmp, register, run the stub recipe)
# --------------------------------------------------------------------------- #


def _load_module(qualname: str, path: Path) -> ModuleType:
    """Load ``path`` as a module registered under ``qualname`` in ``sys.modules``.

    Registering under the fully-qualified ``loom.pipelines.<name>`` name *before*
    executing the eval lets the eval's ``from loom.pipelines.<name> import …``
    resolve from ``sys.modules`` — so both files load from tmp without touching the
    committed package tree.
    """
    spec = importlib.util.spec_from_file_location(qualname, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[qualname] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def scaffolded(tmp_path: Path) -> Iterator[tuple[ModuleType, ModuleType]]:
    """Render ``demo-scaffold`` into tmp, import both modules, clean up globals."""
    files = render_pipeline("demo-scaffold")
    for fn, content in files.items():
        (tmp_path / fn).write_text(content)

    pipe_qual = "loom.pipelines.demo_scaffold"
    eval_qual = "loom.pipelines.demo_scaffold_eval"
    pipe_mod = _load_module(pipe_qual, tmp_path / "demo_scaffold.py")
    eval_mod = _load_module(eval_qual, tmp_path / "demo_scaffold_eval.py")
    try:
        yield pipe_mod, eval_mod
    finally:
        # Undo the global registrations so the throwaway pipeline never leaks into
        # another test's view of the registries.
        import loom.eval as _eval
        import loom.pipeline as _pipeline

        _pipeline.registry._specs.pop("demo-scaffold", None)
        _pipeline._RECIPES.pop("demo-scaffold", None)
        _eval._SUITES.pop("demo-scaffold", None)
        sys.modules.pop(pipe_qual, None)
        sys.modules.pop(eval_qual, None)


def test_generated_pipeline_registers(scaffolded: tuple[ModuleType, ModuleType]) -> None:
    from loom.eval import resolve_suite
    from loom.pipeline import registry

    spec = registry.get("demo-scaffold")
    assert spec.name == "demo-scaffold"
    assert spec.recipe == "demo-scaffold"
    suite = resolve_suite("demo-scaffold")
    assert suite.pipeline_name == "demo-scaffold"
    assert len(suite.cases) == 1


def test_generated_pipeline_runs_stub_end_to_end(
    scaffolded: tuple[ModuleType, ModuleType], tmp_path: Path
) -> None:
    from loom.bus import Bus
    from loom.pipeline import registry
    from loom.pipeline_run import run_pipeline
    from loom.worker import ListSink

    pipe_mod, _ = scaffolded
    spec = registry.get("demo-scaffold")
    result = run_pipeline(
        spec,
        {"text": "Loom ships event-sourced agents. Every run is watchable."},
        ListSink(),
        Bus(),
        stub=True,
        artifact_root=tmp_path / "artifacts",
    )
    assert result.status.value == "ok"
    # output validates against the generated OUTPUT_SCHEMA
    jsonschema.validate(result.output, pipe_mod.OUTPUT_SCHEMA)
    assert result.output["summary"].strip()
    # a pure-local/stub run never touched a cloud model
    assert result.trust == "local"
    # the summary.md artifact is a real file on disk
    names = {a.name for a in result.artifacts}
    assert "summary.md" in names
    ref = next(a for a in result.artifacts if a.name == "summary.md")
    body = Path(ref.path).read_text()
    assert body.startswith("# Summary")
    assert result.output["summary"] in body


# --------------------------------------------------------------------------- #
# Template is pristine (ruff + mypy over the generated pipeline file)
# --------------------------------------------------------------------------- #


def test_generated_pipeline_is_ruff_and_mypy_clean(tmp_path: Path) -> None:
    """The generated pipeline file passes the repo's own gates as a subprocess.

    This is the gate that proves the template won't stamp out code that fails
    ruff or ``mypy --strict`` — the pipeline file is checked in isolation in tmp.
    """
    files = render_pipeline("pristine-demo")
    pipe_file = tmp_path / "pristine_demo.py"
    pipe_file.write_text(files["pristine_demo.py"])

    ruff = subprocess.run(
        [str(VENV_BIN / "ruff"), "check", str(pipe_file)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ruff.returncode == 0, f"ruff check failed:\n{ruff.stdout}\n{ruff.stderr}"

    fmt = subprocess.run(
        [str(VENV_BIN / "ruff"), "format", "--check", str(pipe_file)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert fmt.returncode == 0, f"ruff format --check failed:\n{fmt.stdout}\n{fmt.stderr}"

    mypy = subprocess.run(
        [str(VENV_BIN / "mypy"), "--strict", str(pipe_file)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert mypy.returncode == 0, f"mypy --strict failed:\n{mypy.stdout}\n{mypy.stderr}"


# --------------------------------------------------------------------------- #
# The CLI
# --------------------------------------------------------------------------- #


def test_cli_pipeline_new_writes_files_and_prints_register_line(tmp_path: Path) -> None:
    from loom.cli import app

    runner = CliRunner()
    result = runner.invoke(app, ["pipeline", "new", "demo-scaffold2", "--dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "demo_scaffold2.py").exists()
    assert (tmp_path / "demo_scaffold2_eval.py").exists()
    assert (
        "from loom.pipelines import demo_scaffold2, demo_scaffold2_eval  # noqa: F401"
        in result.output
    )


def test_cli_pipeline_new_refuses_overwrite_without_force(tmp_path: Path) -> None:
    from loom.cli import app

    runner = CliRunner()
    first = runner.invoke(app, ["pipeline", "new", "dup-demo", "--dir", str(tmp_path)])
    assert first.exit_code == 0, first.output

    second = runner.invoke(app, ["pipeline", "new", "dup-demo", "--dir", str(tmp_path)])
    assert second.exit_code == 1
    assert "refusing to overwrite" in (second.output + str(second.stderr))

    forced = runner.invoke(app, ["pipeline", "new", "dup-demo", "--dir", str(tmp_path), "--force"])
    assert forced.exit_code == 0, forced.output


def test_cli_pipeline_new_register_appends_to_init(tmp_path: Path) -> None:
    from loom.cli import app

    (tmp_path / "__init__.py").write_text('"""pkg."""\n')
    runner = CliRunner()
    result = runner.invoke(
        app, ["pipeline", "new", "reg-demo", "--dir", str(tmp_path), "--register"]
    )
    assert result.exit_code == 0, result.output
    init_text = (tmp_path / "__init__.py").read_text()
    assert "from loom.pipelines import reg_demo, reg_demo_eval  # noqa: F401" in init_text
