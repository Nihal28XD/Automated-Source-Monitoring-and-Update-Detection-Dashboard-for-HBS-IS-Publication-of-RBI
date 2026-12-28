"""Server entry point for RBI Monitor FastAPI backend."""

from __future__ import annotations

import uvicorn
from config.settings import settings


def run_server() -> None:
    """Run uvicorn ASGI server hosting the FastAPI application."""
    port = getattr(settings, "api_port", 8000)
    host = getattr(settings, "api_host", "0.0.0.0")
    uvicorn.run(
        "backend.app:app",
        host=host,
        port=port,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    run_server()
