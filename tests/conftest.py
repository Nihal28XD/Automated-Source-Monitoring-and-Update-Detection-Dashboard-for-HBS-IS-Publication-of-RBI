"""Shared pytest fixtures and offline isolation guard for the test suite.

External network access (Python sockets/DNS) and unmocked live Playwright
navigations are blocked by default for every test not marked ``@pytest.mark.live``.
Loopback traffic (127.0.0.1, localhost, ::1) and Playwright pages that register
controlled local route handlers (``page.route`` / ``context.route`` /
``route_handlers=...``) continue to work cleanly.
"""

from __future__ import annotations

import ipaddress
import os
import socket
from typing import Any, Generator
from urllib.parse import urlparse

import starlette.routing

_orig_router_init = starlette.routing.Router.__init__


def _compat_router_init(self, *args, on_startup=None, on_shutdown=None, **kwargs):
    _orig_router_init(self, *args, **kwargs)


starlette.routing.Router.__init__ = _compat_router_init

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from config.settings import settings
from database.models import Base, PublicationType, Source, UpdateFrequency

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0", "testserver", ""})


def _is_loopback_host(host: Any) -> bool:
    if host is None:
        return True
    h = str(host).strip().lower().strip("[]")
    if h in _LOOPBACK_HOSTS or h.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _is_loopback_url(url: str) -> bool:
    raw = (url or "").strip().lower()
    if raw.startswith(("about:", "data:", "blob:", "file:")):
        return True
    try:
        parsed = urlparse(raw)
        return _is_loopback_host(parsed.hostname)
    except Exception:
        return False


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    """Provide an in-memory SQLite session for fast, isolated tests."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture
def sample_source(db_session: Session) -> Source:
    """Create and persist a sample Source record in the test database."""
    source = Source(
        source_name="Test RBI Source",
        organization="RBI",
        source_url="https://example.com/test-source",
        publication_name="Test Publication 2026",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)
    return source


@pytest.fixture(autouse=True)
def offline_isolation_guard(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Block unintended external network calls and unmocked live Playwright navigations."""
    if request.node.get_closest_marker("live") or os.getenv("ALLOW_LIVE_NETWORK") == "1":
        return

    nodeid = request.node.nodeid
    orig_connect = socket.socket.connect
    orig_getaddrinfo = socket.getaddrinfo

    def _guarded_connect(sock_self: socket.socket, address: Any) -> Any:
        if not isinstance(address, tuple) or len(address) < 1:
            return orig_connect(sock_self, address)
        host = address[0]
        if _is_loopback_host(host):
            return orig_connect(sock_self, address)
        raise RuntimeError(
            f"Offline test guard blocked outbound socket connection to '{host}' "
            f"in {nodeid}. Mock HTTP or mark the test @pytest.mark.live."
        )

    def _guarded_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if _is_loopback_host(host):
            return orig_getaddrinfo(host, port, *args, **kwargs)
        # For SSRF validation calls inside utils.security.validate_safe_url on public
        # hostnames (already imported by value in many modules), return an IANA
        # documentation IP (93.184.216.34) so offline mocked tests don't hit live DNS.
        # Actual outbound connections are still strictly blocked by _guarded_connect.
        import inspect

        caller = inspect.currentframe()
        try:
            parent = caller.f_back if caller else None
            if parent and (
                (parent.f_code.co_name == "validate_safe_url" and parent.f_code.co_filename.replace("\\", "/").endswith("utils/security.py"))
                or (parent.f_code.co_name == "validate_official_api_url" and parent.f_code.co_filename.replace("\\", "/").endswith("services/dashboard_service.py"))
            ):
                return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", int(port or 443)))]
        finally:
            del caller
        raise RuntimeError(
            f"Offline test guard blocked external DNS lookup for '{host}' "
            f"in {nodeid}. Mock HTTP/DNS or mark the test @pytest.mark.live."
        )

    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", _guarded_getaddrinfo)

    # Guard InteractiveBrowserManager.start_session against unmocked live-URL launches
    # (skip SSRF-blocked URLs so the app's own SSRF AccessDeniedError check runs normally)
    try:
        from services.interactive_browser_service import InteractiveBrowserManager
        from utils.security import validate_safe_url as _vsu

        orig_start = InteractiveBrowserManager.start_session

        def _guarded_start_session(self: Any, url: str, *args: Any, **kwargs: Any) -> Any:
            route_handlers = kwargs.get("route_handlers")
            is_safe_literal, _ = _vsu(url, resolve_dns=False)
            if is_safe_literal and not _is_loopback_url(url) and not route_handlers:
                raise RuntimeError(
                    f"Offline test guard blocked live Playwright launch to '{url}' "
                    f"in {nodeid}. Supply local route_handlers, mock start_session, "
                    "or mark the test @pytest.mark.live."
                )
            return orig_start(self, url, *args, **kwargs)

        monkeypatch.setattr(InteractiveBrowserManager, "start_session", _guarded_start_session)
    except Exception:
        pass

    # Guard direct sync_playwright / async_playwright Page.goto against external URLs
    # unless local route interception was registered via page.route / context.route.
    try:
        from playwright.sync_api import BrowserContext as SyncCtx, Page as SyncPage

        routed_sync_ids: set[int] = set()
        orig_sync_ctx_route = SyncCtx.route
        orig_sync_page_route = SyncPage.route
        orig_sync_goto = SyncPage.goto

        def _sync_ctx_route(self: Any, url: Any, handler: Any, **kw: Any) -> Any:
            routed_sync_ids.add(id(self))
            return orig_sync_ctx_route(self, url, handler, **kw)

        def _sync_page_route(self: Any, url: Any, handler: Any, **kw: Any) -> Any:
            routed_sync_ids.add(id(self))
            return orig_sync_page_route(self, url, handler, **kw)

        def _sync_goto(self: Any, url: str, *args: Any, **kw: Any) -> Any:
            if not _is_loopback_url(url) and id(self) not in routed_sync_ids and id(self.context) not in routed_sync_ids:
                raise RuntimeError(
                    f"Offline test guard blocked sync Playwright navigation to '{url}' "
                    f"in {nodeid}. Register route handlers or mark the test @pytest.mark.live."
                )
            return orig_sync_goto(self, url, *args, **kw)

        monkeypatch.setattr(SyncCtx, "route", _sync_ctx_route)
        monkeypatch.setattr(SyncPage, "route", _sync_page_route)
        monkeypatch.setattr(SyncPage, "goto", _sync_goto)
    except Exception:
        pass

    try:
        from playwright.async_api import BrowserContext as AsyncCtx, Page as AsyncPage

        routed_async_ids: set[int] = set()
        orig_async_ctx_route = AsyncCtx.route
        orig_async_page_route = AsyncPage.route
        orig_async_goto = AsyncPage.goto

        async def _async_ctx_route(self: Any, url: Any, handler: Any, **kw: Any) -> Any:
            routed_async_ids.add(id(self))
            return await orig_async_ctx_route(self, url, handler, **kw)

        async def _async_page_route(self: Any, url: Any, handler: Any, **kw: Any) -> Any:
            routed_async_ids.add(id(self))
            return await orig_async_page_route(self, url, handler, **kw)

        async def _async_goto(self: Any, url: str, *args: Any, **kw: Any) -> Any:
            if not _is_loopback_url(url) and id(self) not in routed_async_ids and id(self.context) not in routed_async_ids:
                raise RuntimeError(
                    f"Offline test guard blocked async Playwright navigation to '{url}' "
                    f"in {nodeid}. Register route handlers or mark the test @pytest.mark.live."
                )
            return await orig_async_goto(self, url, *args, **kw)

        monkeypatch.setattr(AsyncCtx, "route", _async_ctx_route)
        monkeypatch.setattr(AsyncPage, "route", _async_page_route)
        monkeypatch.setattr(AsyncPage, "goto", _async_goto)
    except Exception:
        pass


@pytest.fixture(autouse=True)
def test_environment_setup(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Allow monitor execution and bypass sleep delays during test runs unless a test explicitly tests it."""
    if (
        "test_consecutive_requests_to_same_source_have_at_least_30s_interval" not in request.node.nodeid
        and "test_throttling" not in request.node.nodeid
    ):
        monkeypatch.setattr(settings, "scheduler_min_source_interval_seconds", 0)

    if "test_same_request_acquisition_grouping" not in request.node.nodeid:
        monkeypatch.setattr("utils.schedule_helper.is_within_monitoring_window", lambda dt=None: True)

    if "test_email" not in request.node.nodeid:
        monkeypatch.setattr("email_notifications.email_service.EmailService.send_html_email", lambda *args, **kwargs: True)
        monkeypatch.setattr("email_notifications.email_service.EmailService.send_email", lambda *args, **kwargs: True)

    try:
        from services.shared_acquisition_service import SharedAcquisitionService

        SharedAcquisitionService.get_instance().clear_cycle_cache()
    except Exception:
        pass
