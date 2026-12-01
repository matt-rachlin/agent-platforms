from pathlib import Path


def test_api_image_serves_the_zero_build_browser_surface_only() -> None:
    """The Electron workbench is the operator UI; the image ships no browser app build.

    The appliance keeps the zero-build workbench so a bare install still has a browser
    view, but it must not carry a Node build stage or a bundled single-page app.
    """
    containerfile = Path("deploy/containers/Containerfile.api").read_text()

    assert "FROM node:" not in containerfile
    assert "apps/web" not in containerfile
    assert "COPY apps/static-demo ./apps/static-demo" in containerfile
    assert "apt-get install --yes --no-install-recommends git" in containerfile
    assert "requirements-production.lock" in containerfile
    assert "--require-hashes" in containerfile
    assert "pip install --no-cache-dir '.[production,agents]'" not in containerfile
    assert "PYTHONPATH=/app/src" in containerfile
    assert "PUNTY_STATIC_APP_DIR=/app/apps/static-demo" in containerfile


def test_container_topologies_do_not_claim_unavailable_nested_podman() -> None:
    production = Path("deploy/compose.yaml").read_text()
    demo = Path("deploy/compose.demo.yaml").read_text()

    assert 'PUNTY_PODMAN_EXECUTOR_ENABLED: "false"' in production
    assert 'PUNTY_PODMAN_EXECUTOR_ENABLED: "false"' in demo
    assert "PUNTY_OPERATOR_TOKEN" in production
    assert "PUNTY_OPERATOR_TOKEN" in demo
    assert "POSTGRES_PASSWORD:?" in production
    assert "POSTGRES_PASSWORD:-harness" not in production
    assert "punty-api:dev" not in production
    assert "punty-api:dev" not in demo
