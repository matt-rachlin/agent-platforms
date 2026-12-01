from __future__ import annotations

import stat

import pytest
from fastapi.testclient import TestClient

from punty.api.app import _contained_static_file
from punty.api.auth import OperatorAuth


def build_auth(tmp_path, **overrides):
    values = {
        "enabled": True,
        "host": "127.0.0.1",
        "public_base_url": "http://127.0.0.1:8000",
        "data_dir": tmp_path,
        "configured_token": None,
        "session_ttl_seconds": 3600,
        "cors_origins": ("http://127.0.0.1:5180",),
    }
    values.update(overrides)
    return OperatorAuth.build(**values)


def test_generated_operator_token_is_private_stable_and_never_returned(tmp_path) -> None:
    auth = build_auth(tmp_path)
    path = tmp_path / "operator-token"
    token = path.read_text().strip()

    assert len(token) >= 32
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert auth.authenticate_token(token)
    session = auth.create_session(token)
    assert auth.get_session(session.id) == session
    assert token not in repr(session)

    restarted = build_auth(tmp_path)
    assert restarted.authenticate_token(token)
    assert restarted.get_session(session.id) is None


def test_operator_token_rejects_weak_values_and_insecure_remote_bind(tmp_path) -> None:
    with pytest.raises(RuntimeError, match="at least 32"):
        build_auth(tmp_path, configured_token="too-short")
    with pytest.raises(RuntimeError, match="explicit PUNTY_OPERATOR_TOKEN"):
        build_auth(tmp_path, host="0.0.0.0", public_base_url="https://harness.example")
    with pytest.raises(RuntimeError, match="HTTPS"):
        build_auth(
            tmp_path,
            host="0.0.0.0",
            public_base_url="http://harness.example",
            configured_token="a" * 32,
        )
    with pytest.raises(RuntimeError, match="loopback"):
        build_auth(tmp_path, enabled=False, host="0.0.0.0")

    container_auth = build_auth(
        tmp_path,
        host="0.0.0.0",
        public_base_url="http://127.0.0.1:8000",
        configured_token="container-token-" + "z" * 32,
    )
    assert container_auth.enabled is True
    assert container_auth.secure_cookie is False


def test_environment_token_and_session_revocation(tmp_path) -> None:
    token = "operator-token-" + "x" * 32
    auth = build_auth(
        tmp_path,
        configured_token=token,
        public_base_url="https://127.0.0.1:8443",
    )
    assert auth.token_source == "environment"
    assert auth.secure_cookie is True
    assert not (tmp_path / "operator-token").exists()
    assert not auth.authenticate_token(token + "wrong")

    session = auth.create_session(token)
    auth.revoke_session(session.id)
    assert auth.get_session(session.id) is None


def test_world_readable_generated_token_is_rejected(tmp_path) -> None:
    path = tmp_path / "operator-token"
    path.write_text("x" * 40)
    path.chmod(0o644)
    with pytest.raises(RuntimeError, match="mode 0600"):
        build_auth(tmp_path)


def test_spa_static_resolution_rejects_traversal_and_escaping_symlinks(tmp_path) -> None:
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("safe shell")
    secret = tmp_path / "secret.txt"
    secret.write_text("must not escape")
    (static / "escape.txt").symlink_to(secret)

    assert _contained_static_file(static, "index.html") == static / "index.html"
    assert _contained_static_file(static, "../secret.txt") is None
    assert _contained_static_file(static, "%2e%2e/secret.txt") is None
    assert _contained_static_file(static, "escape.txt") is None


def test_spa_route_never_serves_file_behind_escaping_symlink(harness_env, monkeypatch) -> None:
    from punty.api.app import create_app
    from punty.config import get_settings

    static = harness_env / "static"
    static.mkdir()
    (static / "index.html").write_text("safe shell")
    secret = harness_env / "secret.txt"
    secret.write_text("must not escape")
    (static / "escape.txt").symlink_to(secret)
    monkeypatch.setenv("PUNTY_STATIC_APP_DIR", str(static))
    get_settings.cache_clear()

    with TestClient(create_app()) as client:
        response = client.get("/escape.txt")
        assert response.status_code == 200
        assert response.text == "safe shell"
        assert "must not escape" not in response.text


def test_api_requires_operator_session_and_csrf(harness_env, monkeypatch) -> None:
    from punty.api.app import create_app
    from punty.config import get_settings

    token = "integration-operator-" + "x" * 32
    monkeypatch.setenv("PUNTY_AUTH_REQUIRED", "true")
    monkeypatch.setenv("PUNTY_OPERATOR_TOKEN", token)
    get_settings.cache_clear()

    with TestClient(create_app()) as client:
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/api/v1/workspaces").status_code == 401
        assert client.post("/api/v1/auth/session", json={"token": "wrong" * 8}).status_code == 401

        login = client.post("/api/v1/auth/session", json={"token": token})
        assert login.status_code == 200
        assert login.cookies.get("harness_session")
        assert "HttpOnly" in login.headers["set-cookie"]
        assert "SameSite=strict" in login.headers["set-cookie"]
        csrf = login.json()["csrf_token"]

        assert client.get("/api/v1/workspaces").status_code == 200
        assert client.post("/api/v1/workspaces", json={"name": "blocked"}).status_code == 403
        created = client.post(
            "/api/v1/workspaces",
            json={"name": "session-authenticated"},
            headers={"X-Punty-CSRF": csrf},
        )
        assert created.status_code == 201
        assert (
            client.post(
                "/api/v1/workspaces",
                json={"name": "wrong-origin"},
                headers={"X-Punty-CSRF": csrf, "Origin": "https://attacker.example"},
            ).status_code
            == 403
        )

        logout = client.delete("/api/v1/auth/session", headers={"X-Punty-CSRF": csrf})
        assert logout.status_code == 204
        assert client.get("/api/v1/workspaces").status_code == 401


def test_bearer_operator_credential_supports_automation(harness_env, monkeypatch) -> None:
    from punty.api.app import create_app
    from punty.config import get_settings

    token = "automation-operator-" + "y" * 32
    monkeypatch.setenv("PUNTY_AUTH_REQUIRED", "true")
    monkeypatch.setenv("PUNTY_OPERATOR_TOKEN", token)
    get_settings.cache_clear()
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(create_app()) as client:
        assert client.get("/api/v1/workspaces", headers=headers).status_code == 200
        assert (
            client.post(
                "/api/v1/workspaces", json={"name": "bearer-authenticated"}, headers=headers
            ).status_code
            == 201
        )


def test_exact_electron_origin_is_allowed_without_admitting_opaque_origins(
    harness_env, monkeypatch
) -> None:
    from punty.api.app import create_app
    from punty.config import get_settings

    token = "electron-operator-" + "z" * 32
    monkeypatch.setenv("PUNTY_AUTH_REQUIRED", "true")
    monkeypatch.setenv("PUNTY_OPERATOR_TOKEN", token)
    monkeypatch.delenv("PUNTY_CORS_ORIGINS", raising=False)
    get_settings.cache_clear()

    settings = get_settings()
    assert "app://punty" in settings.cors_origins
    assert "null" not in settings.cors_origins
    assert "*" not in settings.cors_origins

    with TestClient(create_app()) as client:
        accepted = client.options(
            "/api/v1/workspaces",
            headers={
                "Origin": "app://punty",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        assert accepted.status_code == 200
        assert accepted.headers["access-control-allow-origin"] == "app://punty"

        opaque = client.options(
            "/api/v1/workspaces",
            headers={
                "Origin": "null",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert opaque.status_code == 400
        assert opaque.headers.get("access-control-allow-origin") is None
