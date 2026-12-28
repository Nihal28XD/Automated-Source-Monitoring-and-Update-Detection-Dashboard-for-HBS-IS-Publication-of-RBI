"""Authentication endpoints: login, logout, and session status."""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from backend.auth import (
    CSRF_COOKIE_NAME,
    _is_secure_cookie,
    authenticate_credentials,
    check_login_rate_limit,
    clear_login_rate_limit,
    clear_session_cookies,
    create_session_token,
    extract_request_user,
    generate_csrf_token,
    get_client_ip,
    get_session_ttl_seconds,
    is_auth_enabled,
    revoke_token_jti,
    set_session_cookies,
    verify_csrf_token,
    verify_origin_header,
)

logger = logging.getLogger("rbi_monitor.auth")
router = APIRouter(prefix="/api/auth", tags=["Authentication"])


class LoginRequest(BaseModel):
    """Credentials payload for session login."""

    username: str = Field(..., min_length=1, max_length=128)
    password: str = Field(..., min_length=1, max_length=256)


class AuthSessionResponse(BaseModel):
    """Current authentication session metadata (never includes tokens or secrets)."""

    authenticated: bool
    auth_required: bool
    username: Optional[str] = None
    role: Optional[str] = None
    expires_at: Optional[int] = None
    csrf_token: Optional[str] = None


@router.post("/login", response_model=AuthSessionResponse)
def login(payload: LoginRequest, request: Request, response: Response) -> AuthSessionResponse:
    """Authenticate a user and establish an HttpOnly session + session-bound CSRF cookie."""
    if not verify_origin_header(request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid request origin.",
        )

    client_ip = get_client_ip(request)
    check_login_rate_limit(client_ip, username=payload.username)

    verified = authenticate_credentials(payload.username, payload.password)
    if verified is None:
        logger.warning("Failed login attempt from client %s", client_ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password.",
        )

    username, role = verified
    clear_login_rate_limit(client_ip, username=username)
    token, jti, expires_at = create_session_token(username, role)
    csrf_token = generate_csrf_token(jti)
    set_session_cookies(response, token, csrf_token, max_age=get_session_ttl_seconds())
    logger.info("User '%s' authenticated successfully (role=%s)", username, role)
    return AuthSessionResponse(
        authenticated=True,
        auth_required=is_auth_enabled(),
        username=username,
        role=role,
        expires_at=expires_at,
        csrf_token=csrf_token,
    )


@router.post("/logout")
def logout(request: Request, response: Response) -> dict:
    """Revoke the current session token and clear authentication cookies."""
    if not verify_origin_header(request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid request origin.",
        )
    user = extract_request_user(request)
    if user is not None:
        revoke_token_jti(user.jti, expires_at=user.expires_at)
        logger.info("User '%s' logged out.", user.username)
    clear_session_cookies(response)
    return {"authenticated": False, "message": "Logged out."}


@router.get("/session", response_model=AuthSessionResponse)
def get_session_status(request: Request, response: Response) -> AuthSessionResponse:
    """Return current session status without issuing new session credentials."""
    user = extract_request_user(request)
    if user is None:
        return AuthSessionResponse(
            authenticated=False,
            auth_required=is_auth_enabled(),
        )
    csrf_token: Optional[str] = None
    if user.auth_method == "cookie":
        cookie_csrf = request.cookies.get(CSRF_COOKIE_NAME, "")
        if verify_csrf_token(cookie_csrf, user.jti):
            csrf_token = cookie_csrf
        else:
            import time

            csrf_token = generate_csrf_token(user.jti)
            response.set_cookie(
                key=CSRF_COOKIE_NAME,
                value=csrf_token,
                max_age=max(1, user.expires_at - int(time.time())),
                httponly=False,
                samesite="lax",
                secure=_is_secure_cookie() or request.url.scheme.lower() == "https",
                path="/",
            )
    return AuthSessionResponse(
        authenticated=True,
        auth_required=is_auth_enabled(),
        username=user.username,
        role=user.role,
        expires_at=user.expires_at,
        csrf_token=csrf_token,
    )
