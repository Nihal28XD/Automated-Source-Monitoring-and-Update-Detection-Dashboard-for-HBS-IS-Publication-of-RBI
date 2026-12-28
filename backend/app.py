"""FastAPI application entry point for RBI Source Monitor."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.exceptions import ResponseValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from backend.auth import (
    extract_request_user,
    is_auth_enabled,
    is_production_env,
    is_public_path,
    validate_auth_config,
    verify_csrf_for_cookie_request,
    verify_host_header,
)
from backend.dependencies import get_allowed_origins, get_db
from backend.routes import auth, monitoring, onboarding, system, tables
from config.settings import settings

logger = logging.getLogger("rbi_monitor.api")


@asynccontextmanager
async def _app_lifespan(_app: FastAPI):
    """Validate production auth config, check Alembic revision (read-only), and recover interrupted runs."""
    validate_auth_config()
    try:
        from database.database import get_migration_status, get_session
        from services.scheduler_status_service import SchedulerStatusService

        try:
            mig_status = get_migration_status()
            if not mig_status.get("is_up_to_date"):
                logger.warning(
                    "Database Alembic revision '%s' does not match head '%s'. Run 'alembic upgrade head' explicitly.",
                    mig_status.get("current_revision"),
                    mig_status.get("head_revision"),
                )
        except Exception as mig_exc:
            logger.warning("Could not verify Alembic migration status on startup: %s", mig_exc)

        with get_session() as startup_db:
            SchedulerStatusService.recover_interrupted_runs(startup_db)
    except Exception as startup_exc:
        logger.debug("Startup interrupted-run recovery notice: %s", startup_exc)
    yield


app = FastAPI(
    title=f"{settings.app_name} API",
    version=settings.app_version,
    description=(
        "Production REST API for RBI Source Monitor. "
        "Provides table management, dashboard metrics, scheduler observability, "
        "on-demand document checking, and minimal monitoring-state storage backed by PostgreSQL."
    ),
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=_app_lifespan,
)

# ─── CORS Middleware ────────────────────────────────────────────────────────
allowed_origins = get_allowed_origins()


@app.exception_handler(ResponseValidationError)
async def response_validation_exception_handler(request: Request, exc: ResponseValidationError):
    """Log response validation failures and return a structured 500 error."""
    logger.error("Response validation error on %s %s: %s", request.method, request.url.path, exc.errors())
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Internal server error: response validation failed."},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Catch unexpected errors and return safe JSON error payloads."""
    logger.exception("Unhandled error on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Internal server error."},
    )


@app.middleware("http")
async def auth_and_csrf_middleware(request: Request, call_next):
    """Enforce Host validation, session auth, CSRF protection, and security headers."""
    if not verify_host_header(request):
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": "Invalid Host header."},
        )

    path = request.url.path
    if request.method.upper() != "OPTIONS" and is_auth_enabled() and not is_public_path(path):
        user = extract_request_user(request)
        if user is None:
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Authentication required."},
                headers={"WWW-Authenticate": "Bearer"},
            )
        if user.auth_method == "cookie" and not verify_csrf_for_cookie_request(request, user=user):
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={"detail": "Invalid or missing CSRF token or origin."},
            )
        request.state.user = user

    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if path.startswith("/api/auth/"):
        response.headers["Cache-Control"] = "no-store"
    return response


# Register CORSMiddleware LAST so it wraps auth/CSRF middleware and adds CORS headers
# even on 400/401/403 short-circuit responses.
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-CSRF-Token", "Accept", "Origin"],
)


# ─── Route Registration ─────────────────────────────────────────────────────
app.include_router(auth.router)
app.include_router(system.router)
app.include_router(tables.router)
app.include_router(monitoring.router)
app.include_router(onboarding.router)

__all__ = ["app", "get_db", "_app_lifespan"]
