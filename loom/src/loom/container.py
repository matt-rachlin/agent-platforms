"""Podman build/run wrappers for Mode-B pipeline containers (ADR-065 §container).

The container packaging story: a base ``loom-runtime`` image
(:data:`RUNTIME_CONTAINERFILE`) + a per-pipeline image
(:data:`PIPELINE_CONTAINERFILE`, one pinned pipeline per image) that runs a
headless ``loom pipeline run <name>`` job — JSON on stdin, JSON on stdout. This
module is the thin CLI seam wrapping ``podman build`` / ``podman run`` so
``loom pipeline build`` / ``loom pipeline run-container`` work from the same CLI
as the interactive verbs.

Design invariants (ADR-065 §3, §governance):

- **Secrets/config are injected, never baked.** The image carries the pinned
  pipeline spec + agents + model routes; the Postgres DSN, Valkey URL, litellm
  route + key come from ``--env-file`` / ``--env`` at run (see
  ``containers/loom.env.example``).
- **The event store is the HOST's.** A container job points ``LOOM_PG_DSN`` /
  ``LOOM_REDIS_URL`` at the host over the tailnet, so its run lands in the same
  Postgres+Valkey the host ``loom dashboard`` reads — the ADR-065 unification
  across the container boundary.
- **Artifacts land on a host volume.** ``-v <host>:/outputs`` maps the in-image
  ``LOOM_ARTIFACT_ROOT=/outputs`` back to ``~/outputs/loom`` on the host.

The command-*builder* functions are pure (return an ``argv`` list) so they are
unit-testable without podman; the ``podman_*`` invokers run them, streaming
stdio through so a real headless job's stdin/stdout pass end-to-end.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import IO

#: Repo-relative Containerfiles (build context is the repo root).
RUNTIME_CONTAINERFILE = "containers/Containerfile.loom-runtime"
PIPELINE_CONTAINERFILE = "containers/Containerfile.pipeline"

#: Default image tags.
DEFAULT_RUNTIME_IMAGE = "loom-runtime:dev"
DEFAULT_PIPELINE = "context-package-gen"

#: In-image artifact root — bind-mounted back to the host (see run command).
CONTAINER_ARTIFACT_ROOT = "/outputs"


def pipeline_image_tag(pipeline: str, tag: str = "dev") -> str:
    """Canonical image tag for a per-pipeline image (``loom-pipeline-<name>:<tag>``)."""
    return f"loom-pipeline-{pipeline}:{tag}"


def build_runtime_command(
    *,
    image: str = DEFAULT_RUNTIME_IMAGE,
    containerfile: str = RUNTIME_CONTAINERFILE,
    context: str = ".",
) -> list[str]:
    """``podman build`` argv for the base runtime image."""
    return ["podman", "build", "-f", containerfile, "-t", image, context]


def build_pipeline_command(
    *,
    pipeline: str = DEFAULT_PIPELINE,
    tag: str = "dev",
    runtime_image: str = DEFAULT_RUNTIME_IMAGE,
    containerfile: str = PIPELINE_CONTAINERFILE,
    context: str = ".",
) -> list[str]:
    """``podman build`` argv for a per-pipeline image FROM the runtime image."""
    return [
        "podman",
        "build",
        "-f",
        containerfile,
        "--build-arg",
        f"LOOM_RUNTIME_IMAGE={runtime_image}",
        "--build-arg",
        f"LOOM_PIPELINE={pipeline}",
        "-t",
        pipeline_image_tag(pipeline, tag),
        context,
    ]


def run_container_command(
    image: str,
    *,
    env_file: str | Path | None = None,
    env: dict[str, str] | None = None,
    volume: str | None = None,
    network: str | None = None,
    userns: str | None = None,
    interactive: bool = True,
    remove: bool = True,
    security_opt: str | None = None,
    extra_args: list[str] | None = None,
) -> list[str]:
    """``podman run`` argv for a headless per-pipeline job.

    ``env_file`` / ``env`` inject the DSN/route/keys (never baked); ``volume``
    maps the host artifact dir onto ``/outputs``; ``userns`` lines the in-image
    non-root ``loom`` user up with the host owner of the bind mount (so the run's
    documents land writable on the host). ``extra_args`` are appended after the
    image (e.g. ``--stub`` / ``--version X``).
    """
    argv: list[str] = ["podman", "run"]
    if remove:
        argv.append("--rm")
    if interactive:
        argv.append("-i")
    if network:
        argv += ["--network", network]
    if userns:
        argv += ["--userns", userns]
    if security_opt:
        argv += ["--security-opt", security_opt]
    if env_file is not None:
        argv += ["--env-file", str(env_file)]
    for key, value in (env or {}).items():
        argv += ["--env", f"{key}={value}"]
    if volume:
        argv += ["-v", volume]
    argv.append(image)
    if extra_args:
        argv += extra_args
    return argv


def podman_build_runtime(
    *,
    image: str = DEFAULT_RUNTIME_IMAGE,
    context: str = ".",
) -> int:
    """Run ``podman build`` for the runtime image; return the exit code."""
    return _run(build_runtime_command(image=image, context=context))


def podman_build_pipeline(
    *,
    pipeline: str = DEFAULT_PIPELINE,
    tag: str = "dev",
    runtime_image: str = DEFAULT_RUNTIME_IMAGE,
    context: str = ".",
) -> int:
    """Run ``podman build`` for a per-pipeline image; return the exit code."""
    return _run(
        build_pipeline_command(
            pipeline=pipeline, tag=tag, runtime_image=runtime_image, context=context
        )
    )


def podman_run_pipeline(
    image: str,
    *,
    env_file: str | Path | None = None,
    env: dict[str, str] | None = None,
    volume: str | None = None,
    network: str | None = None,
    userns: str | None = None,
    extra_args: list[str] | None = None,
    stdin: IO[bytes] | int | None = None,
    stdout: IO[bytes] | int | None = None,
) -> int:
    """Run a headless per-pipeline job, streaming stdin/stdout through podman.

    Returns podman's exit code, which is the pipeline's exit-code taxonomy
    (0 ok / 2 bad-input / 1 failed / 3 budget-exceeded — ADR-065 §2) propagated
    across the container boundary.
    """
    cmd = run_container_command(
        image,
        env_file=env_file,
        env=env,
        volume=volume,
        network=network,
        userns=userns,
        extra_args=extra_args,
    )
    return _run(cmd, stdin=stdin, stdout=stdout)


def _run(
    argv: list[str],
    *,
    stdin: IO[bytes] | int | None = None,
    stdout: IO[bytes] | int | None = None,
) -> int:
    """Invoke ``argv``, inheriting stderr; return the process exit code."""
    proc = subprocess.run(argv, stdin=stdin, stdout=stdout, check=False)  # noqa: S603
    return proc.returncode
