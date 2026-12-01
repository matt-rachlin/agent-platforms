"""Container packaging (ADR-065 §container) — podman build/run argv builders.

The command *builders* are pure (return an ``argv`` list), so the packaging seam
is testable without podman: we assert the invariants the deploy story depends on
(secrets injected via ``--env-file``/``--env`` never baked, the ``/outputs``
bind mount, the per-pipeline tag convention, the userns map, extra-arg
passthrough for ``--stub``).
"""

from __future__ import annotations

from loom.container import (
    CONTAINER_ARTIFACT_ROOT,
    DEFAULT_RUNTIME_IMAGE,
    PIPELINE_CONTAINERFILE,
    RUNTIME_CONTAINERFILE,
    build_pipeline_command,
    build_runtime_command,
    pipeline_image_tag,
    run_container_command,
)


def test_pipeline_image_tag_convention() -> None:
    assert pipeline_image_tag("context-package-gen") == "loom-pipeline-context-package-gen:dev"
    assert pipeline_image_tag("survey", "v1") == "loom-pipeline-survey:v1"


def test_build_runtime_command() -> None:
    cmd = build_runtime_command()
    assert cmd[:2] == ["podman", "build"]
    assert "-f" in cmd
    assert RUNTIME_CONTAINERFILE in cmd
    assert "-t" in cmd
    assert DEFAULT_RUNTIME_IMAGE in cmd
    assert cmd[-1] == "."  # build context is the repo root


def test_build_pipeline_command_pins_pipeline_and_runtime() -> None:
    cmd = build_pipeline_command(pipeline="survey", tag="v2", runtime_image="loom-runtime:v2")
    assert PIPELINE_CONTAINERFILE in cmd
    assert "--build-arg" in cmd
    assert "LOOM_PIPELINE=survey" in cmd
    assert "LOOM_RUNTIME_IMAGE=loom-runtime:v2" in cmd
    assert "loom-pipeline-survey:v2" in cmd


def test_run_container_command_injects_config_never_bakes() -> None:
    cmd = run_container_command(
        "loom-pipeline-context-package-gen:dev",
        env_file="containers/loom.env",
        env={"LOOM_PG_DSN": "postgresql://m@100.64.0.10:5432/loom"},
        volume=f"/home/user/outputs/loom:{CONTAINER_ARTIFACT_ROOT}:z",
        userns="keep-id:uid=10001,gid=10001",
    )
    # Secrets/config arrive at RUN time, not in the image.
    assert "--env-file" in cmd
    assert "containers/loom.env" in cmd
    assert "--env" in cmd
    assert "LOOM_PG_DSN=postgresql://m@100.64.0.10:5432/loom" in cmd
    # Artifacts land on the host via the /outputs bind mount.
    assert "-v" in cmd
    assert f"/home/user/outputs/loom:{CONTAINER_ARTIFACT_ROOT}:z" in cmd
    # Non-root user maps onto the host owner of the bind mount.
    assert "--userns" in cmd
    assert "keep-id:uid=10001,gid=10001" in cmd
    # Headless stdin/stdout job: interactive, ephemeral.
    assert "-i" in cmd
    assert "--rm" in cmd
    # The image is the final positional before any extra args.
    assert cmd[-1] == "loom-pipeline-context-package-gen:dev"


def test_run_container_command_appends_extra_args_after_image() -> None:
    cmd = run_container_command(
        "loom-pipeline-context-package-gen:dev",
        extra_args=["--stub"],
    )
    assert cmd[-1] == "--stub"
    assert cmd[-2] == "loom-pipeline-context-package-gen:dev"


def test_run_container_command_network_and_defaults() -> None:
    cmd = run_container_command("img", network="host")
    assert "--network" in cmd
    assert "host" in cmd
    # No env/volume when unset — nothing spurious injected.
    assert "--env-file" not in cmd
    assert "-v" not in cmd
