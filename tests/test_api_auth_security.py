"""Security tests for API authentication, signed CSRF, Origin/Host checks, proxy IP, rate limiting, and revocation."""

from __future__ import annotations

import json
import logging
import time

import pytest
from fastapi.testclient import TestClient

from backend.app import app
from backend.auth import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    create_session_token,
    hash_password,
    reset_auth_runtime_state,
    validate_auth_config,
)


@pytest.fixture
def auth_env(monkeypatch: pytest.MonkeyPatch):
    """Enable auth with a scrypt-hashed manager account and clean rate-limiter state."""
    reset_auth_runtime_state()
    pw = "CorrectHorseBatteryStaple!99"
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_USERNAME", "manager")
    monkeypatch.setenv("AUTH_PASSWORD_HASH", hash_password(pw))
    monkeypatch.setenv("AUTH_SESSION_SECRET", "unit-test-secret-do-not-use-in-prod-0123456789")
    monkeypatch.setenv("AUTH_LOGIN_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_SECONDS", "60")
    monkeypatch.delenv("TRUSTED_PROXY_IPS", raising=False)
    monkeypatch.delenv("ALLOWED_HOSTS", raising=False)
    yield {"username": "manager", "password": pw}
    reset_auth_runtime_state()


def test_protected_endpoints_reject_unauthenticated_requests(auth_env):
    """All operational endpoints must return 401 when unauthenticated."""
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        sess = client.get("/api/auth/session")
        assert sess.json()["authenticated"] is False
        assert sess.headers.get("cache-control") == "no-store"

        protected_calls = [
            ("GET", "/api/settings"),
            ("GET", "/api/tables"),
            ("POST", "/api/monitoring/run"),
            ("POST", "/api/onboarding/inspect"),
            ("PUT", "/api/tables/001"),
            ("DELETE", "/api/tables/001"),
        ]
        for method, path in protected_calls:
            resp = client.request(method, path, json={})
            assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}, expected 401"


def test_login_cookie_csrf_and_logout_revocation(auth_env, caplog):
    """Cookie login sets HttpOnly+SameSite=Lax, enforces signed CSRF on writes, and logout revokes token."""
    caplog.set_level(logging.DEBUG)
    with TestClient(app) as client:
        bad = client.post(
            "/api/auth/login",
            json={"username": auth_env["username"], "password": "wrong-password"},
        )
        assert bad.status_code == 401

        ok = client.post(
            "/api/auth/login",
            json={"username": auth_env["username"], "password": auth_env["password"]},
        )
        assert ok.status_code == 200
        data = ok.json()
        assert data["authenticated"] is True
        assert data["username"] == "manager"
        assert data["csrf_token"] and "." in data["csrf_token"]
        set_cookie_headers = ok.headers.get_list("set-cookie")
        session_hdr = next(h for h in set_cookie_headers if h.startswith(f"{SESSION_COOKIE_NAME}="))
        assert "httponly" in session_hdr.lower()
        assert "samesite=lax" in session_hdr.lower()

        # Authenticated GET works and returns security headers
        settings_resp = client.get("/api/settings")
        assert settings_resp.status_code == 200
        assert settings_resp.headers.get("x-content-type-options") == "nosniff"
        assert settings_resp.headers.get("x-frame-options") == "DENY"

        # Cookie-based write WITHOUT CSRF header is rejected (403)
        no_csrf = client.post("/api/monitoring/run", json={"force_all": False, "table_ids": []})
        assert no_csrf.status_code == 403

        # Cookie-injection bypass attempt: attacker sets matching forged cookie + header
        forged_csrf = "attacker-injected-value.fakesig"
        orig_csrf = client.cookies.get(CSRF_COOKIE_NAME)
        client.cookies.set(CSRF_COOKIE_NAME, forged_csrf)
        injected = client.post(
            "/api/monitoring/run",
            json={"force_all": False, "table_ids": []},
            headers={"X-CSRF-Token": forged_csrf},
        )
        assert injected.status_code == 403
        client.cookies.set(CSRF_COOKIE_NAME, orig_csrf)

        # Cookie-based write WITH valid signed session-bound CSRF passes auth/CSRF (hits 400 validation)
        with_csrf = client.post(
            "/api/monitoring/run",
            json={"force_all": False, "table_ids": []},
            headers={"X-CSRF-Token": data["csrf_token"]},
        )
        assert with_csrf.status_code == 400

        # Cross-origin write WITH valid CSRF token is rejected (403)
        bad_origin = client.post(
            "/api/monitoring/run",
            json={"force_all": False, "table_ids": []},
            headers={
                "X-CSRF-Token": data["csrf_token"],
                "Origin": "https://evil.example.com",
            },
        )
        assert bad_origin.status_code == 403

        # Null origin write is rejected (403)
        null_origin = client.post(
            "/api/monitoring/run",
            json={"force_all": False, "table_ids": []},
            headers={
                "X-CSRF-Token": data["csrf_token"],
                "Origin": "null",
            },
        )
        assert null_origin.status_code == 403

        # Logout revokes token
        old_token = client.cookies.get(SESSION_COOKIE_NAME)
        assert client.post("/api/auth/logout").status_code == 200
        assert client.get("/api/settings").status_code == 401

        # Replaying revoked cookie must still fail
        client.cookies.set(SESSION_COOKIE_NAME, old_token)
        assert client.get("/api/settings").status_code == 401

    assert auth_env["password"] not in caplog.text
    assert "wrong-password" not in caplog.text


def test_bearer_token_and_tamper_and_expiry_rejection(auth_env, monkeypatch: pytest.MonkeyPatch):
    """Valid Bearer token works without CSRF header; tampered and expired tokens are rejected."""
    token, _jti, _exp = create_session_token("manager", "admin")
    with TestClient(app) as client:
        assert client.get("/api/settings", headers={"Authorization": f"Bearer {token}"}).status_code == 200
        assert client.get("/api/settings", headers={"Authorization": f"Bearer {token}x"}).status_code == 401
        assert client.get("/api/settings", headers={"Authorization": "Bearer not-a-token"}).status_code == 401

        # Simulate expiration past token TTL
        future_ts = int(time.time()) + 30000
        monkeypatch.setattr(time, "time", lambda: future_ts)
        assert client.get("/api/settings", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_login_rate_limiting_and_spoofed_forwarded_ip(auth_env):
    """Spoofed X-Forwarded-For from untrusted peer cannot bypass rate limiting."""
    with TestClient(app) as client:
        for i in range(5):
            r = client.post(
                "/api/auth/login",
                json={"username": "manager", "password": "bad"},
                headers={"X-Forwarded-For": f"203.0.113.{i + 1}"},
            )
            assert r.status_code == 401
        blocked = client.post(
            "/api/auth/login",
            json={"username": "manager", "password": "bad"},
            headers={"X-Forwarded-For": "203.0.113.250"},
        )
        assert blocked.status_code == 429
        assert "Retry-After" in blocked.headers


def test_trusted_proxy_uses_forwarded_ip(auth_env, monkeypatch: pytest.MonkeyPatch):
    """When peer is in TRUSTED_PROXY_IPS, rate limiting tracks distinct forwarded client IPs."""
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.1,testclient")
    # TestClient reports peer host as 'testclient' (not an IP), so test get_client_ip directly with IP
    from backend.auth import get_client_ip
    from starlette.requests import Request

    def _req(peer: str, xff: str = "") -> Request:
        headers = [(b"x-forwarded-for", xff.encode())] if xff else []
        return Request({"type": "http", "client": (peer, 12345), "headers": headers})

    monkeypatch.setenv("TRUSTED_PROXY_IPS", "10.0.0.1")
    # Untrusted peer cannot spoof
    assert get_client_ip(_req("198.51.100.5", "203.0.113.9")) == "198.51.100.5"
    # Trusted proxy reveals real client IP
    assert get_client_ip(_req("10.0.0.1", "203.0.113.9, 10.0.0.1")) == "203.0.113.9"


def test_allowed_hosts_validation(auth_env, monkeypatch: pytest.MonkeyPatch):
    """When ALLOWED_HOSTS is configured, unexpected Host headers are rejected with 400."""
    monkeypatch.setenv("ALLOWED_HOSTS", "monitor.example.org")
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 400
        assert client.get("/api/health", headers={"Host": "monitor.example.org"}).status_code == 200


def test_multi_user_json_support(monkeypatch: pytest.MonkeyPatch):
    """AUTH_USERS_JSON supports adding additional employee accounts cleanly."""
    reset_auth_runtime_state()
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SESSION_SECRET", "multi-user-secret-0123456789abcdef012345")
    monkeypatch.setenv(
        "AUTH_USERS_JSON",
        json.dumps({"analyst1": {"password_hash": hash_password("EmpPass!42"), "role": "employee"}}),
    )
    try:
        with TestClient(app) as client:
            res = client.post("/api/auth/login", json={"username": "analyst1", "password": "EmpPass!42"})
            assert res.status_code == 200
            assert res.json()["role"] == "employee"
            assert res.json()["username"] == "analyst1"
    finally:
        reset_auth_runtime_state()


def test_production_fails_closed_without_required_secrets(monkeypatch: pytest.MonkeyPatch):
    """Production mode fails closed if secret is missing/short, plaintext password used, or no users exist."""
    monkeypatch.delenv("AUTH_ENABLED", raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("AUTH_SESSION_SECRET", raising=False)
    monkeypatch.delenv("AUTH_USERNAME", raising=False)
    monkeypatch.delenv("AUTH_PASSWORD_HASH", raising=False)
    monkeypatch.delenv("AUTH_PASSWORD", raising=False)
    monkeypatch.delenv("AUTH_USERS_JSON", raising=False)

    with pytest.raises(RuntimeError, match="AUTH_SESSION_SECRET"):
        validate_auth_config()

    monkeypatch.setenv("AUTH_SESSION_SECRET", "short-secret")
    with pytest.raises(RuntimeError, match="32 characters"):
        validate_auth_config()

    monkeypatch.setenv("AUTH_SESSION_SECRET", "a" * 40)
    with pytest.raises(RuntimeError, match="No valid authentication users"):
        validate_auth_config()

    monkeypatch.setenv("AUTH_USERNAME", "admin")
    monkeypatch.setenv("AUTH_PASSWORD", "plaintext-not-allowed")
    with pytest.raises(RuntimeError, match="Plaintext AUTH_PASSWORD"):
        validate_auth_config()

    monkeypatch.delenv("AUTH_PASSWORD", raising=False)
    monkeypatch.setenv("AUTH_PASSWORD_HASH", hash_password("ValidStrongPass!123"))
    validate_auth_config()
    with TestClient(app) as client:
        assert client.get("/api/tables").status_code == 401
        assert client.get("/docs").status_code == 401
        assert client.get("/openapi.json").status_code == 401


def test_login_origin_validation_blocks_cross_site_login_csrf(auth_env):
    """Cross-origin POST /api/auth/login is blocked with 403."""
    with TestClient(app) as client:
        r = client.post(
            "/api/auth/login",
            json={"username": auth_env["username"], "password": auth_env["password"]},
            headers={"Origin": "https://attacker.example.com"},
        )
        assert r.status_code == 403
