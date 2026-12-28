"""Shared FastAPI request dependencies and CORS origin helper."""

from __future__ import annotations

import os
from typing import Generator, List

from sqlalchemy.orm import Session

from database.database import get_session

_DEFAULT_DEV_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
    "http://localhost:4173",
    "http://127.0.0.1:4173",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]


def get_allowed_origins() -> List[str]:
    """Return configured CORS allowed origins (no wildcards; empty in prod when unset)."""
    app_env = (os.getenv("APP_ENV") or os.getenv("ENVIRONMENT") or "development").strip().lower()
    cors_env = os.getenv("CORS_ALLOWED_ORIGINS", "")
    if cors_env.strip():
        return list(
            dict.fromkeys(
                o.strip().rstrip("/")
                for o in cors_env.split(",")
                if o.strip() and o.strip() != "*"
            )
        )
    if app_env in ("production", "prod"):
        return []
    return list(_DEFAULT_DEV_ORIGINS)


def get_db() -> Generator[Session, None, None]:
    """Yield a database session per request and ensure cleanup."""
    db = get_session()
    try:
        yield db
    finally:
        db.close()
