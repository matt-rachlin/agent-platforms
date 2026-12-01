"""Shared helpers for suites that start the real sandboxed executor."""

from __future__ import annotations

import shutil
import subprocess


def pinned_image_reference(image: str, podman: str | None = None) -> str:
    """Resolve a container image tag to its immutable repo digest.

    The sandbox preflight (ADR-020) refuses to start against a mutable tag, and it
    is right to: a tag can be repointed at different bytes without the reference
    changing. Tests therefore hand the control plane the same immutable reference a
    deployment would, rather than relaxing the check. An image with no repo digest
    is returned unchanged so the probe reports the real reason rather than this
    helper inventing one.
    """

    if "@sha256:" in image:
        return image
    binary = podman or shutil.which("podman")
    if binary is None:
        return image
    try:
        inspected = subprocess.run(
            [binary, "image", "inspect", image, "--format", "{{index .RepoDigests 0}}"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - host guard
        return image
    digest = inspected.stdout.strip()
    return digest if inspected.returncode == 0 and "@sha256:" in digest else image


def available_worker_image() -> str | None:
    """A locally present worker image, as an immutable reference.

    Suites that only need the sandboxed *code path* still pay for the startup
    preflight, which requires an image that exists on this host and is pinned by
    digest. Returns ``None`` when no such image exists so the caller can skip
    rather than fail for an environmental reason.
    """

    import os

    binary = shutil.which("podman")
    if binary is None:
        return None
    candidates = [
        os.getenv("PUNTY_PODMAN_TEST_IMAGE"),
        "localhost/punty-worker:dev",
        "localhost/punty-worker:deploy",
    ]
    for candidate in [item for item in candidates if item]:
        try:
            exists = subprocess.run(
                [binary, "image", "exists", candidate],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):  # pragma: no cover - host guard
            continue
        if exists.returncode == 0:
            pinned = pinned_image_reference(candidate, binary)
            if "@sha256:" in pinned:
                return pinned
    return None
