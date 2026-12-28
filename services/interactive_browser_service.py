"""Interactive Browser Acquisition Mode Service for Universal Publication Onboarding.

Provides visible Chromium browser sessions (headed mode) allowing users to
interact normally with publication websites that reject automated HTTP clients,
while preserving SSRF protections, document validation, and strict lifecycle controls.
"""

from __future__ import annotations

import atexit
import logging
import os
import queue
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from scrapers.discovery import (
    PublicationFamilyMatcher,
    is_latest_target,
    parse_period_and_years,
    rank_latest_mode_candidates,
)
from scrapers.publication_listing_scraper import validate_document_artifact
from scrapers.universal_discovery import DiscoveredCandidate
from services.browser_manager import (
    SAFE_LAUNCH_ARGS,
    discover_chromium_executable,
    ensure_windows_proactor_loop,
)
from utils.constants import DEFAULT_MONITOR_USER_AGENT
from utils.exceptions import AccessDeniedError, ScraperError
from utils.helpers import calculate_sha256, collapse_whitespace, now_utc, sanitize_text
from utils.security import validate_safe_url

logger = logging.getLogger(__name__)

# Maximum document file size (100 MB)
from utils.security import get_max_download_size_bytes

MAX_DOCUMENT_SIZE_BYTES = get_max_download_size_bytes()

# Session inactivity timeout (10 minutes)
SESSION_INACTIVITY_TIMEOUT_SECONDS = 600

# Supported document extensions for publication discovery
SUPPORTED_DOCUMENT_EXTENSIONS = (".pdf", ".xlsx", ".xls", ".csv", ".docx", ".zip")


class InteractiveSessionState(str, Enum):
    """Explicit lifecycle states for an interactive browser session."""

    STARTING = "STARTING"
    CREATED = "CREATED"
    BROWSER_READY = "BROWSER_READY"
    NAVIGATING = "NAVIGATING"
    ACTIVE = "ACTIVE"
    INSPECTING = "INSPECTING"
    WAITING_FOR_USER = "WAITING_FOR_USER"
    ACQUIRING = "ACQUIRING"
    VALIDATING = "VALIDATING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    SESSION_EXPIRED = "SESSION_EXPIRED"
    EXPIRED = "EXPIRED"
    CLOSED = "CLOSED"


TERMINAL_SESSION_STATES = {
    InteractiveSessionState.COMPLETED.value,
    InteractiveSessionState.FAILED.value,
    InteractiveSessionState.CANCELLED.value,
    InteractiveSessionState.SESSION_EXPIRED.value,
    InteractiveSessionState.EXPIRED.value,
    InteractiveSessionState.CLOSED.value,
}


class InteractiveSessionError(ScraperError):
    """Structured interactive browser session error carrying HTTP status and session state."""

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        session_status: Optional[str] = None,
        failure_reason: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.http_status = status_code
        self.session_status = session_status
        self.failure_reason = failure_reason


@dataclass
class InteractiveBrowserSession:
    """Represents an active interactive browser onboarding session."""

    session_id: str
    initial_url: str
    target_publication: Optional[str]
    mode: str  # "discover_all" or "monitor_specific"
    headless: bool = False
    status: str = InteractiveSessionState.CREATED.value
    current_url: str = ""
    page_title: str = ""
    http_status: Optional[int] = None
    created_at: datetime = field(default_factory=now_utc)
    last_activity_at: datetime = field(default_factory=now_utc)
    closed_at: Optional[datetime] = None
    expired_at: Optional[datetime] = None
    temp_dir: str = ""
    discovered_candidates: List[DiscoveredCandidate] = field(default_factory=list)
    captured_downloads: List[Dict[str, Any]] = field(default_factory=list)
    captured_network_responses: List[Dict[str, Any]] = field(default_factory=list)
    captured_json_responses: List[Dict[str, Any]] = field(default_factory=list)
    diagnostics: List[Dict[str, Any]] = field(default_factory=list)
    last_error: Optional[str] = None
    failure_reason: Optional[str] = None
    matching_explanation: Optional[str] = None
    rejection_reasons: List[str] = field(default_factory=list)
    route_handlers: Optional[Dict[str, Callable[[Any], None]]] = None
    resolve_dns: bool = True
    inspection_count: int = 0
    inactivity_timeout_seconds: float = SESSION_INACTIVITY_TIMEOUT_SECONDS
    browser_execution_location: str = "BACKEND_HOST"
    table_id: Optional[int] = None
    table_number: Optional[str] = None
    monitoring_endpoint_url: Optional[str] = None
    execution_id: Optional[str] = None
    table_name: Optional[str] = None
    organization: Optional[str] = None
    publication_keywords: Optional[str] = None
    dashboard_parameters: Optional[Any] = None
    reporting_period: Optional[str] = None
    expected_format: Optional[str] = None
    navigation_epoch: int = 0
    last_inspected_epoch: int = -1
    last_inspected_url: str = ""
    last_inspection_at: Optional[datetime] = None
    inspection_diagnostic: Optional[str] = None
    captured_response_artifacts: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    pending_auto_inspect: bool = False
    workflow_stage: str = "FALLBACK_INITIALIZATION"
    requires_user_selection: bool = False
    proposed_configuration: Optional[Dict[str, Any]] = None
    challenge_detected: bool = False
    challenge_marker: Optional[str] = None
    verification_cleared: bool = False
    waiting_reason: Optional[str] = None
    waiting_instruction: Optional[str] = None
    waiting_since: Optional[datetime] = None
    last_navigation_url: str = ""
    last_inspection_status: Optional[str] = None
    resume_requested: bool = False
    language_diagnostics: Optional[Dict[str, Any]] = None
    target_scope: Optional[Any] = None
    navigation_decisions: List[Dict[str, Any]] = field(default_factory=list)
    _language_switch_attempted: bool = False
    _ready_for_nav_events: bool = False
    _inspect_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    _cleanup_done: bool = field(default=False, repr=False, compare=False)

    def touch(self) -> None:
        """Update last activity timestamp to prevent premature inactivity expiration."""
        self.last_activity_at = now_utc()

    def set_waiting_for_user(self, reason: str, instruction: str) -> None:
        """Transition session to WAITING_FOR_USER with a mandatory structured reason and instruction."""
        self.status = InteractiveSessionState.WAITING_FOR_USER.value
        self.waiting_reason = reason
        self.waiting_instruction = instruction
        if self.waiting_since is None:
            self.waiting_since = now_utc()
        self.touch()

    def clear_waiting_state(self) -> None:
        """Clear WAITING_FOR_USER metadata when resuming automatic inspection or acquisition."""
        self.waiting_reason = None
        self.waiting_instruction = None
        self.waiting_since = None

    def record_stage(
        self,
        stage_name: str,
        *,
        worker_id: Optional[str] = None,
        elapsed_ms: int = 0,
        candidate_count: Optional[int] = None,
        error_classification: Optional[str] = None,
        remarks: Optional[str] = None,
    ) -> None:
        """Emit timestamped structured lifecycle diagnostics without sensitive payload data."""
        cand_cnt = len(self.discovered_candidates) if candidate_count is None else candidate_count
        logger.info(
            "InteractiveStage [%s] session=%s worker=%s state=%s url=%s elapsed_ms=%d candidates=%d err=%s%s",
            stage_name,
            self.session_id,
            worker_id or "none",
            self.status,
            self.current_url or self.initial_url,
            elapsed_ms,
            cand_cnt,
            error_classification or "NONE",
            f" remarks={remarks}" if remarks else "",
        )


class InteractiveSessionWorker(threading.Thread):
    """Dedicated worker thread managing Playwright instance and headed browser for a session.

    Guarantees that all Playwright/greenlet calls occur on the thread that started Playwright.
    """

    def __init__(self, session: InteractiveBrowserSession):
        super().__init__(name=f"InteractiveWorker-{session.session_id}", daemon=True)
        self.session = session
        self.queue: queue.Queue = queue.Queue()
        self.playwright: Any = None
        self.browser: Any = None
        self.context: Any = None
        self.page: Any = None
        self.ready_event = threading.Event()
        self.init_error: Optional[Exception] = None
        self._closing_intentionally = False
        self.browser_crashed = False
        self.page_closed_unexpectedly = False

    def run(self) -> None:
        """Worker thread entry point: starts Playwright, launches browser, and services commands."""
        ensure_windows_proactor_loop()

        try:
            from playwright.sync_api import sync_playwright

            self.playwright = sync_playwright().start()

            exec_path = discover_chromium_executable()
            launch_args = [
                arg for arg in SAFE_LAUNCH_ARGS
                if arg not in ("--hide-scrollbars", "--mute-audio")
            ]

            launch_kwargs: Dict[str, Any] = {
                "headless": self.session.headless,
                "args": launch_args,
            }
            if exec_path:
                launch_kwargs["executable_path"] = exec_path

            logger.info(
                "Launching interactive Chromium (session=%s, headless=%s, exec=%s)...",
                self.session.session_id,
                self.session.headless,
                exec_path or "bundled",
            )
            self.browser = self.playwright.chromium.launch(**launch_kwargs)
            self.session.workflow_stage = InteractiveSessionState.BROWSER_READY.value
            self.session.record_stage("BROWSER_LAUNCHED", worker_id=str(self.ident))

            # Viewport suitable for headed user interaction
            # Use English locale & Accept-Language as initial preference without assuming the site honors it
            viewport = {"width": 1280, "height": 800} if not self.session.headless else {"width": 1920, "height": 1080}
            self.context = self.browser.new_context(
                accept_downloads=True,
                viewport=viewport,
                locale="en-US",
                extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
            )
            try:
                from services.universal_discovery_engine import DocumentExportHandler
                DocumentExportHandler.install_blob_hook(self.context)
            except Exception:
                pass

            # Register route interceptors if configured
            if self.session.route_handlers:
                for pattern, handler in self.session.route_handlers.items():
                    self.context.route(pattern, handler)

            self.page = self.context.new_page()
            self._setup_listeners()
            self.session.record_stage("LISTENERS_ATTACHED", worker_id=str(self.ident))

            # Navigate to initial URL
            logger.info("Interactive session %s navigating to: %s", self.session.session_id, self.session.initial_url)
            start_t = time.perf_counter()
            self.session.workflow_stage = InteractiveSessionState.NAVIGATING.value
            resp = None
            try:
                resp = self.page.goto(self.session.initial_url, timeout=45000, wait_until="domcontentloaded")
                try:
                    self.page.wait_for_load_state("networkidle", timeout=1000)
                except Exception:
                    pass
            except Exception as goto_err:
                if "ERR_ABORTED" in str(goto_err):
                    logger.info(
                        "Interactive session %s navigation triggered ERR_ABORTED (likely browser download); waiting for download/response capture...",
                        self.session.session_id,
                    )
                    dl_wait_deadline = time.perf_counter() + 2.5
                    while time.perf_counter() < dl_wait_deadline:
                        if self.session.captured_downloads or self.session.captured_response_artifacts:
                            break
                        time.sleep(0.2)
                    if not self.session.captured_downloads and not self.session.captured_response_artifacts:
                        raise
                else:
                    raise
            dur_ms = int((time.perf_counter() - start_t) * 1000)

            self.session.current_url = self.page.url
            try:
                self.session.page_title = self.page.title() or ""
            except Exception:
                self.session.page_title = ""
            self.session._ready_for_nav_events = True
            self.session.record_stage("INITIAL_NAVIGATION_COMPLETED", worker_id=str(self.ident), elapsed_ms=dur_ms)

            if resp:
                self.session.http_status = resp.status
                if resp.status == 403:
                    self.session.status = InteractiveSessionState.FAILED.value
                    self.session.failure_reason = "ACCESS_RESTRICTED"
                    self.session.workflow_stage = "FAILED"
                    self.session.last_error = "Destination returned HTTP 403 Forbidden in visible browser."
                    self.session.diagnostics.append({
                        "stage": "PLAYWRIGHT_HEADED_BROWSER",
                        "status": "FAILED",
                        "duration_ms": dur_ms,
                        "category": "BROWSER_ACCESS_DENIED",
                        "classification": "ACCESS_RESTRICTED",
                        "url": self.session.current_url,
                        "http_status": 403,
                        "remarks": "Destination returned HTTP 403 Forbidden in visible browser.",
                        "details": {"http_status": 403, "current_url": self.session.current_url},
                    })
                else:
                    self.session.status = InteractiveSessionState.ACTIVE.value
                    self.session.workflow_stage = "BROWSER_ACTIVE"
                    self.session.diagnostics.append({
                        "stage": "PLAYWRIGHT_HEADED_BROWSER",
                        "status": "SUCCESS",
                        "duration_ms": dur_ms,
                        "category": "SUCCESS",
                        "classification": "SUCCESS",
                        "url": self.session.current_url,
                        "http_status": resp.status,
                        "remarks": f"Visible browser session opened successfully (HTTP {resp.status}).",
                        "details": {"http_status": resp.status, "current_url": self.session.current_url},
                    })
            else:
                self.session.status = InteractiveSessionState.ACTIVE.value
                self.session.workflow_stage = "BROWSER_ACTIVE"
                self.session.diagnostics.append({
                    "stage": "PLAYWRIGHT_HEADED_BROWSER",
                    "status": "SUCCESS",
                    "duration_ms": dur_ms,
                    "category": "SUCCESS",
                    "classification": "SUCCESS",
                    "url": self.session.current_url,
                    "remarks": "Visible browser loaded initial page.",
                    "details": {"current_url": self.session.current_url},
                })

        except Exception as exc:
            logger.error("Failed to initialize interactive browser session %s: %s", self.session.session_id, exc)
            self.init_error = exc
            self.session.status = InteractiveSessionState.FAILED.value
            self.session.last_error = str(exc)
            if self.browser is None:
                self.session.failure_reason = "BROWSER_LAUNCH_FAILED"
                diag_cat = "BROWSER_LAUNCH_FAILURE"
                diag_cls = "BROWSER_LAUNCH_FAILED"
            elif any(k in str(exc).lower() for k in ("err_cert_", "certificate verify failed", "ssl", "sec_e_untrusted_root")):
                self.session.failure_reason = "SSL_CERTIFICATE_FAILURE"
                diag_cat = "SSL_CERTIFICATE_FAILURE"
                diag_cls = "SSL_CERTIFICATE_FAILURE"
            else:
                self.session.failure_reason = "NAVIGATION_FAILED"
                diag_cat = "SOURCE_UNAVAILABLE"
                diag_cls = "SOURCE_UNAVAILABLE"
            self.session.diagnostics.append({
                "stage": "PLAYWRIGHT_HEADED_BROWSER",
                "status": "FAILED",
                "duration_ms": 0,
                "category": diag_cat,
                "classification": diag_cls,
                "url": self.session.initial_url,
                "remarks": f"Browser launch or initial navigation failed: {exc}",
            })
        finally:
            self.ready_event.set()

        # Command loop
        while True:
            try:
                task = self.queue.get()
                if task is None:
                    break
                fn, res_q = task
                try:
                    res = fn(self)
                    res_q.put((True, res))
                except Exception as task_exc:
                    res_q.put((False, task_exc))
            except Exception as loop_exc:
                logger.debug("Worker loop exception for session %s: %s", self.session.session_id, loop_exc)

        # Teardown
        self._teardown()

    def _setup_listeners(self) -> None:
        """Attach download, response, crash, and close listeners to page and context."""
        def on_download(download: Any) -> None:
            try:
                fn = download.suggested_filename
                dl_url = download.url
                url_to_validate = dl_url[5:] if dl_url.lower().startswith("blob:") else dl_url
                is_safe, sec_err = validate_safe_url(url_to_validate, resolve_dns=self.session.resolve_dns)
                if not is_safe:
                    logger.warning("SSRF blocked download URL %s: %s", dl_url, sec_err)
                    return

                save_path = os.path.join(self.session.temp_dir, f"{uuid.uuid4().hex}_{fn}")
                content_bytes: Optional[bytes] = None
                try:
                    try:
                        download.save_as(save_path)
                    except Exception as save_err:
                        logger.debug("download.save_as failed (%s), attempting page evaluate fetch fallback: %s", save_err, dl_url)
                        if self.page:
                            raw_b64 = self.page.evaluate(
                                """async (url) => {
                                    const resp = await fetch(url);
                                    const buf = await resp.arrayBuffer();
                                    const bytes = new Uint8Array(buf);
                                    let binary = '';
                                    for (let i = 0; i < bytes.byteLength; i++) {
                                        binary += String.fromCharCode(bytes[i]);
                                    }
                                    return btoa(binary);
                                }""",
                                dl_url,
                            )
                            import base64
                            content_bytes = base64.b64decode(raw_b64)
                        else:
                            raise save_err

                    if content_bytes is None and os.path.exists(save_path):
                        file_size = os.path.getsize(save_path)
                        if file_size > MAX_DOCUMENT_SIZE_BYTES:
                            logger.warning("Captured download exceeded max size (%d bytes): %s", file_size, dl_url)
                            return
                        with open(save_path, "rb") as f:
                            content_bytes = f.read()
                finally:
                    # Enforce zero permanent document files on disk: delete temporary file immediately after in-memory read
                    if save_path and os.path.exists(save_path):
                        try:
                            os.remove(save_path)
                        except Exception:
                            pass

                if not content_bytes:
                    return
                file_size = len(content_bytes)
                if file_size > MAX_DOCUMENT_SIZE_BYTES:
                    logger.warning("Captured download exceeded max size (%d bytes): %s", file_size, dl_url)
                    return

                sha = calculate_sha256(content_bytes)
                is_valid, art_t, err_msg = validate_document_artifact(content_bytes, filename=fn)

                if len(self.session.captured_downloads) >= 10:
                    self.session.captured_downloads.pop(0)
                self.session.captured_downloads.append({
                    "id": str(uuid.uuid4()),
                    "file_path": None,
                    "filename": fn,
                    "url": dl_url,
                    "file_size": file_size,
                    "sha256": sha,
                    "artifact_type": art_t,
                    "is_valid": is_valid,
                    "error": err_msg,
                    "content_bytes": content_bytes if is_valid else None,
                    "timestamp": now_utc().isoformat(),
                })
                self.session.pending_auto_inspect = True
                if is_valid:
                    self.session.workflow_stage = "ARTIFACT_VALIDATION"
                self.session.touch()
                logger.info(
                    "Captured browser download event for session %s: %s (%s, %d bytes)",
                    self.session.session_id,
                    fn,
                    art_t,
                    file_size,
                )
            except Exception as dl_exc:
                logger.debug("Error capturing download in session %s: %s", self.session.session_id, dl_exc)

        def on_response(response: Any) -> None:
            try:
                resp_url = response.url
                status = response.status
                headers = dict(response.headers)
                ct = headers.get("content-type", "").lower()
                cd = headers.get("content-disposition", "")

                is_doc = (
                    any(t in ct for t in ["pdf", "spreadsheet", "excel", "csv", "word", "zip", "octet-stream"])
                    or any(urlparse(resp_url).path.lower().endswith(ext) for ext in SUPPORTED_DOCUMENT_EXTENSIONS)
                    or ("attachment" in cd.lower() and any(ext in cd.lower() for ext in SUPPORTED_DOCUMENT_EXTENSIONS))
                )
                is_json = "json" in ct and status == 200

                if (is_doc or is_json) and status == 200:
                    is_safe, _ = validate_safe_url(resp_url, resolve_dns=self.session.resolve_dns)
                    if not is_safe:
                        return

                    # Record response metadata without capturing sensitive headers/tokens
                    resp_entry: Dict[str, Any] = {
                        "url": resp_url,
                        "status": status,
                        "content_type": ct,
                        "content_disposition": cd,
                        "is_doc": is_doc,
                        "is_json": is_json,
                        "timestamp": now_utc().isoformat(),
                    }

                    if is_doc:
                        if (
                            resp_url in self.session.captured_response_artifacts
                            and self.session.captured_response_artifacts[resp_url].get("is_valid")
                        ):
                            return
                        logger.info(
                            "Interactive browser document response: status=%s url=%s ct=%s cd=%s",
                            status,
                            resp_url,
                            ct,
                            cd or "None",
                        )
                        try:
                            cl_hdr = int(headers.get("content-length") or 0)
                        except Exception:
                            cl_hdr = 0
                        if cl_hdr <= MAX_DOCUMENT_SIZE_BYTES:
                            try:
                                body_bytes = None
                                try:
                                    body_bytes = response.body()
                                except Exception as rb_err:
                                    logger.debug("response.body() failed for %s (%s); will fallback to context.request", resp_url, rb_err)

                                fn_hint = ""
                                if "filename=" in cd:
                                    m_fn = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd, re.IGNORECASE)
                                    if m_fn:
                                        fn_hint = m_fn.group(1).strip()
                                if not fn_hint:
                                    fn_hint = os.path.basename(urlparse(resp_url).path) or "document"

                                is_valid, art_t, err_msg = (
                                    validate_document_artifact(body_bytes, mime_type=ct, filename=fn_hint)
                                    if body_bytes and len(body_bytes) <= MAX_DOCUMENT_SIZE_BYTES
                                    else (False, "UNKNOWN", "Empty or unavailable response.body()")
                                )

                                # Chrome's built-in PDF viewer intercepts inline PDF navigations and returns
                                # a ~601-byte HTML shell from response.body(). Re-fetch via browser context.request
                                # using the live browser session so we capture the actual PDF bytes before close.
                                if not is_valid and self.context is not None:
                                    try:
                                        ctx_resp = self.context.request.get(resp_url, timeout=30000)
                                        if ctx_resp.status == 200:
                                            ctx_bytes = ctx_resp.body()
                                            if ctx_bytes and len(ctx_bytes) <= MAX_DOCUMENT_SIZE_BYTES:
                                                is_valid_ctx, art_t_ctx, err_msg_ctx = validate_document_artifact(
                                                    ctx_bytes, mime_type=ct, filename=fn_hint
                                                )
                                                if is_valid_ctx:
                                                    body_bytes = ctx_bytes
                                                    is_valid = True
                                                    art_t = art_t_ctx
                                                    err_msg = err_msg_ctx
                                    except Exception as ctx_err:
                                        logger.debug("context.request.get fallback failed for %s: %s", resp_url, ctx_err)

                                if body_bytes and len(body_bytes) <= MAX_DOCUMENT_SIZE_BYTES:
                                    sha = calculate_sha256(body_bytes) if is_valid else None
                                    fsize = len(body_bytes)
                                    if is_valid and sha:
                                        if len(self.session.captured_response_artifacts) >= 25:
                                            oldest_k = next(iter(self.session.captured_response_artifacts))
                                            self.session.captured_response_artifacts.pop(oldest_k, None)
                                        self.session.captured_response_artifacts[resp_url] = {
                                            "id": f"resp-{sha[:10]}",
                                            "url": resp_url,
                                            "filename": fn_hint,
                                            "content_type": ct,
                                            "content_disposition": cd,
                                            "http_status": status,
                                            "file_size": fsize,
                                            "sha256": sha,
                                            "artifact_type": art_t,
                                            "is_valid": True,
                                            "error": None,
                                            "content_bytes": body_bytes,
                                            "timestamp": now_utc().isoformat(),
                                        }
                                        self.session.pending_auto_inspect = True
                                        self.session.touch()
                                        logger.info(
                                            "Captured valid inline/network %s artifact (%d bytes, sha256=%s...) from %s",
                                            art_t,
                                            fsize,
                                            sha[:12],
                                            resp_url,
                                        )
                                    del body_bytes
                            except Exception:
                                pass
                    elif is_json:
                        try:
                            cl_hdr = int(headers.get("content-length") or 0)
                        except Exception:
                            cl_hdr = 0
                        if cl_hdr <= 5 * 1024 * 1024:
                            try:
                                raw_text = response.text()
                                if raw_text and len(raw_text) <= 5 * 1024 * 1024:
                                    import html as _html
                                    decoded = raw_text.strip()
                                    if decoded.startswith(("&#", "&quot;", "&lt;")):
                                        decoded = _html.unescape(decoded)
                                    resp_entry["json_preview_len"] = len(decoded)
                                    # Extract embedded document URLs or report catalog titles from JSON
                                    if any(ext in decoded.lower() for ext in (".pdf", ".xlsx", ".xls", ".csv", "opendocument")):
                                        resp_entry["has_document_refs"] = True
                                        self.session.pending_auto_inspect = True
                                    # Store non-telemetry JSON payloads for dataset/API discovery
                                    low_u = resp_url.lower()
                                    if not any(
                                        skip_t in low_u
                                        for skip_t in ("google-analytics", "gtag", "telemetry", "sentry", "beacon", "favicon", "manifest.json")
                                    ):
                                        try:
                                            import json as _json
                                            parsed_j = _json.loads(decoded)
                                            if len(self.session.captured_json_responses) >= 30:
                                                self.session.captured_json_responses.pop(0)
                                            self.session.captured_json_responses.append({
                                                "url": resp_url,
                                                "status": status,
                                                "content_type": ct,
                                                "size": len(decoded),
                                                "payload": parsed_j,
                                                "timestamp": now_utc().isoformat(),
                                            })
                                        except Exception:
                                            pass
                            except Exception:
                                pass

                    if len(self.session.captured_network_responses) >= 100:
                        self.session.captured_network_responses.pop(0)
                    self.session.captured_network_responses.append(resp_entry)
            except Exception:
                pass

        def _record_closure_diag(
            page_identity: str,
            reason: str,
            closed_page: Any = None,
            remaining_pages: Optional[List[Any]] = None,
            exc: Optional[BaseException] = None,
        ) -> None:
            import traceback as _tb
            try:
                p_url = getattr(closed_page, "url", None) or self.session.current_url or ""
            except Exception:
                p_url = self.session.current_url or ""
            try:
                p_title = closed_page.title() if (closed_page is not None and not closed_page.is_closed()) else (self.session.page_title or "")
            except Exception:
                p_title = self.session.page_title or ""
            try:
                b_conn = bool(self.browser and self.browser.is_connected())
            except Exception:
                b_conn = False
            rem_list = remaining_pages if remaining_pages is not None else []
            rem_urls = []
            for rp in rem_list:
                try:
                    rem_urls.append(getattr(rp, "url", "") or "")
                except Exception:
                    pass
            has_dl = bool(self.session.captured_downloads or self.session.captured_response_artifacts)
            diag_entry = {
                "event": "CLOSURE_LIFECYCLE",
                "page_identity": page_identity,
                "reason": reason,
                "closed_page_url": p_url,
                "closed_page_title": p_title,
                "browser_connected": b_conn,
                "remaining_pages_count": len(rem_list),
                "remaining_page_urls": rem_urls,
                "download_already_captured": has_dl,
                "exception": f"{type(exc).__name__}: {exc}" if exc else None,
                "stack_trace": "".join(_tb.format_stack(limit=6)),
                "elapsed_ms_before_closure": int((time.monotonic() - getattr(self, "_worker_t0", time.monotonic())) * 1000),
            }
            if hasattr(self.session, "diagnostics") and isinstance(self.session.diagnostics, list):
                self.session.diagnostics.append(diag_entry)

        if not hasattr(self, "_worker_t0"):
            self._worker_t0 = time.monotonic()
        if not hasattr(self, "_initial_page"):
            self._initial_page = self.page

        def on_close(closed_page: Any = None) -> None:
            if self._closing_intentionally:
                return
            has_dl = bool(self.session.captured_downloads or self.session.captured_response_artifacts)
            if has_dl and self.session.status == InteractiveSessionState.COMPLETED.value:
                return
            try:
                remaining = [
                    p for p in (self.context.pages if self.context else [])
                    if p and not p.is_closed() and p is not closed_page
                ]
            except Exception:
                remaining = []
            p_id = "initial_page" if (closed_page is None or closed_page is getattr(self, "_initial_page", None)) else "popup_or_new_tab"
            if remaining:
                _record_closure_diag(p_id, "TAB_CLOSED_WITH_REMAINING_PAGE", closed_page=closed_page, remaining_pages=remaining)
                self.page = remaining[-1]
                try:
                    rem_url = self.page.url or ""
                    if rem_url and not rem_url.startswith("about:"):
                        self.session.current_url = rem_url
                except Exception:
                    pass
                self.session.navigation_epoch += 1
                self.session.pending_auto_inspect = True
                self.session.touch()
                logger.info(
                    "Tab closed (%s) in session %s; switched active page to remaining tab (%s)",
                    p_id,
                    self.session.session_id,
                    self.session.current_url,
                )
                return
            if has_dl:
                _record_closure_diag(p_id, "PAGE_CLOSED_AFTER_DOWNLOAD", closed_page=closed_page, remaining_pages=[])
                return
            if self.session.status in (
                InteractiveSessionState.CREATED.value,
                InteractiveSessionState.ACTIVE.value,
                InteractiveSessionState.INSPECTING.value,
                InteractiveSessionState.WAITING_FOR_USER.value,
            ):
                fail_code = "POPUP_CLOSED_BEFORE_DOWNLOAD" if p_id == "popup_or_new_tab" else "PAGE_CLOSED_BEFORE_DOWNLOAD"
                _record_closure_diag(p_id, fail_code, closed_page=closed_page, remaining_pages=[])
                logger.info("Interactive page closed (%s) for session %s", fail_code, self.session.session_id)
                self.page_closed_unexpectedly = True
                self.session.status = InteractiveSessionState.CLOSED.value
                self.session.failure_reason = self.session.failure_reason or fail_code
                self.session.last_error = self.session.last_error or f"The browser page/window closed before download ({fail_code})."
                self.session.closed_at = now_utc()

        def on_crash() -> None:
            logger.warning("Interactive browser page crashed for session %s", self.session.session_id)
            _record_closure_diag("page", "BROWSER_CRASHED", closed_page=self.page, remaining_pages=[])
            self.browser_crashed = True
            self.session.status = InteractiveSessionState.FAILED.value
            self.session.failure_reason = "BROWSER_CRASHED"
            self.session.last_error = "The browser window crashed unexpectedly."

        def on_disconnected(*_args: Any) -> None:
            if self._closing_intentionally:
                return
            if self.session.status not in TERMINAL_SESSION_STATES:
                logger.warning("Interactive browser disconnected unexpectedly for session %s", self.session.session_id)
                _record_closure_diag("browser", "BROWSER_DISCONNECTED", closed_page=self.page, remaining_pages=[])
                self.browser_crashed = True
                self.session.status = InteractiveSessionState.FAILED.value
                self.session.failure_reason = "BROWSER_DISCONNECTED"
                self.session.last_error = "The browser process disconnected unexpectedly."

        def on_context_close(*_args: Any) -> None:
            if self._closing_intentionally:
                return
            has_dl = bool(self.session.captured_downloads or self.session.captured_response_artifacts)
            if has_dl and self.session.status == InteractiveSessionState.COMPLETED.value:
                return
            if self.session.status not in TERMINAL_SESSION_STATES and not self.browser_crashed:
                logger.info("Interactive browser context closed for session %s", self.session.session_id)
                _record_closure_diag("context", "CONTEXT_CLOSED", closed_page=self.page, remaining_pages=[])
                self.page_closed_unexpectedly = True
                self.session.status = InteractiveSessionState.CLOSED.value
                self.session.failure_reason = self.session.failure_reason or "CONTEXT_CLOSED"
                self.session.last_error = self.session.last_error or "The browser context was closed."
                self.session.closed_at = now_utc()

        def on_frame_navigated(frame: Any) -> None:
            try:
                if not self.session._ready_for_nav_events or not self.page:
                    return
                if frame != self.page.main_frame:
                    return
                nav_url = frame.url or self.page.url or ""
                if not nav_url or nav_url.startswith("about:"):
                    return
                if self.session.status not in TERMINAL_SESSION_STATES and nav_url != self.session.last_inspected_url:
                    self.session.current_url = nav_url
                    self.session.navigation_epoch += 1
                    self.session.pending_auto_inspect = True
                    self.session.workflow_stage = "PAGE_LOADING"
            except Exception:
                pass

        def on_page_load(*_args: Any) -> None:
            try:
                if not self.session._ready_for_nav_events or not self.page:
                    return
                cur = self.page.url or ""
                if not cur or cur.startswith("about:"):
                    return
                if self.session.status not in TERMINAL_SESSION_STATES and cur != self.session.last_inspected_url:
                    self.session.current_url = cur
                    self.session.page_title = self.page.title() or ""
                    self.session.navigation_epoch += 1
                    self.session.pending_auto_inspect = True
                    self.session.workflow_stage = "PAGE_LOADING"
            except Exception:
                pass

        self.page.on("download", on_download)
        self.page.on("response", on_response)
        self.page.on("framenavigated", on_frame_navigated)
        self.page.on("load", on_page_load)
        _init_pg = self.page
        self.page.on("close", lambda *_a, _p=_init_pg: on_close(_p))
        self.page.on("crash", on_crash)

        def on_new_page(new_page: Any) -> None:
            try:
                self.page = new_page
                new_page.on("download", on_download)
                new_page.on("response", on_response)
                new_page.on("framenavigated", on_frame_navigated)
                new_page.on("load", on_page_load)
                new_page.on("popup", on_new_page)
                new_page.on("close", lambda *_a, _p=new_page: on_close(_p))
                new_page.on("crash", on_crash)
                new_url = getattr(new_page, "url", "") or ""
                if new_url and not new_url.startswith("about:"):
                    self.session.current_url = new_url
                self.session.navigation_epoch += 1
                self.session.pending_auto_inspect = True
                self.session.workflow_stage = "PAGE_LOADING"
                self.session.touch()
            except Exception as np_err:
                logger.debug("Error attaching listeners to new browser tab/popup: %s", np_err)

        self.page.on("popup", on_new_page)

        try:
            self.context.on("page", on_new_page)
        except Exception:
            pass
        try:
            self.context.on("close", on_context_close)
        except Exception:
            pass
        try:
            self.browser.on("disconnected", on_disconnected)
        except Exception:
            pass

    def submit(self, fn: Callable[[InteractiveSessionWorker], Any], timeout: float = 35.0) -> Any:
        """Submit a task to be executed on the worker thread and await its result."""
        from utils.cancellation import check_cancelled, get_current_cancel_event, is_cancelled
        from utils.exceptions import MonitoringCancelledError

        check_cancelled("interactive_browser_submit")
        cancel_ev = get_current_cancel_event()
        if not self.is_alive():
            raise InteractiveSessionError(
                f"Browser session worker '{self.session.session_id}' is no longer running (status: {self.session.status}).",
                status_code=409,
                session_status=self.session.status,
                failure_reason=self.session.failure_reason,
            )
        res_q: queue.Queue = queue.Queue()
        self.queue.put((fn, res_q))
        deadline = time.monotonic() + max(0.25, float(timeout))
        while True:
            if is_cancelled(cancel_ev):
                self._closing_intentionally = True
                try:
                    self.queue.put(None)
                except Exception:
                    pass
                raise MonitoringCancelledError("Monitoring run cancelled during interactive browser operation.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise queue.Empty()
            try:
                ok, res = res_q.get(timeout=min(0.25, remaining))
                break
            except queue.Empty:
                continue
        if not ok:
            raise res
        return res

    def close(self) -> None:
        """Signal the worker to terminate and wait for thread exit (idempotent)."""
        self._closing_intentionally = True
        if self.is_alive():
            self.queue.put(None)
            self.join(timeout=10.0)

    def _teardown(self) -> None:
        """Clean up Playwright, context, and browser resources idempotently."""
        self._closing_intentionally = True
        for attr in ("page", "context", "browser"):
            obj = getattr(self, attr, None)
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
                setattr(self, attr, None)
        if self.playwright is not None:
            try:
                self.playwright.stop()
            except Exception:
                pass
            self.playwright = None


class InteractiveBrowserManager:
    """Thread-safe singleton manager for interactive browser acquisition sessions."""

    _instance: Optional[InteractiveBrowserManager] = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        self._sessions: Dict[str, InteractiveBrowserSession] = {}
        self._workers: Dict[str, InteractiveSessionWorker] = {}
        self._creation_lock = threading.Lock()
        self._sweeper_stop_event = threading.Event()
        self._sweeper_thread = threading.Thread(
            target=self._inactivity_sweeper_loop,
            name="InteractiveBrowserSweeper",
            daemon=True,
        )
        self._sweeper_thread.start()
        atexit.register(self.cleanup_all)

    @classmethod
    def get_instance(cls) -> InteractiveBrowserManager:
        """Retrieve the singleton instance."""
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @staticmethod
    def _is_worker_live(worker: Optional[InteractiveSessionWorker]) -> bool:
        """Return True if worker thread and Playwright browser are alive and connected."""
        if worker is None or not worker.is_alive() or worker.browser_crashed or worker.page_closed_unexpectedly:
            return False
        return True

    def _cleanup_resources_only(self, session_id: str) -> None:
        """Idempotently stop worker and clean up temp directory without overwriting terminal status."""
        with self._lock:
            session = self._sessions.get(session_id)
            worker = self._workers.pop(session_id, None)

        if worker:
            try:
                worker.close()
            except Exception as w_exc:
                logger.debug("Error closing worker for session %s: %s", session_id, w_exc)

        if session and not session._cleanup_done:
            session._cleanup_done = True
            session.record_stage("SESSION_CLEANUP_COMPLETED")
            if session.temp_dir and os.path.exists(session.temp_dir):
                try:
                    shutil.rmtree(session.temp_dir, ignore_errors=True)
                except Exception as rm_exc:
                    logger.debug("Error cleaning temp dir for session %s: %s", session_id, rm_exc)

    def _check_and_mark_expired(self, session: InteractiveBrowserSession) -> bool:
        """If an active/waiting session exceeded inactivity timeout, mark EXPIRED and clean up."""
        if session.status == InteractiveSessionState.EXPIRED.value:
            self._cleanup_resources_only(session.session_id)
            return True
        if session.status in (
            InteractiveSessionState.CREATED.value,
            InteractiveSessionState.ACTIVE.value,
            InteractiveSessionState.INSPECTING.value,
            InteractiveSessionState.WAITING_FOR_USER.value,
        ):
            elapsed = (now_utc() - session.last_activity_at).total_seconds()
            if elapsed > session.inactivity_timeout_seconds:
                logger.info("Interactive session %s expired after %ds inactivity.", session.session_id, int(elapsed))
                session.status = InteractiveSessionState.EXPIRED.value
                session.failure_reason = "BROWSER_SESSION_EXPIRED"
                session.expired_at = now_utc()
                session.last_error = (
                    f"Browser session expired after {int(session.inactivity_timeout_seconds)}s of inactivity. "
                    "Please start a new browser session."
                )
                self._cleanup_resources_only(session.session_id)
                return True
        return False

    def start_session(
        self,
        url: str,
        target_publication: Optional[str] = None,
        mode: str = "discover_all",
        headless: Optional[bool] = None,
        resolve_dns: bool = True,
        route_handlers: Optional[Dict[str, Callable[[Any], None]]] = None,
        force_new: bool = False,
        table_name: Optional[str] = None,
        organization: Optional[str] = None,
        publication_keywords: Optional[str] = None,
        auto_inspect_initial: bool = False,
        dashboard_parameters: Optional[Any] = None,
        reporting_period: Optional[str] = None,
        table_id: Optional[int] = None,
        table_number: Optional[str] = None,
        monitoring_endpoint_url: Optional[str] = None,
        execution_id: Optional[str] = None,
        expected_format: Optional[str] = None,
    ) -> InteractiveBrowserSession:
        """Start a new visible interactive browser session for publication onboarding."""
        raw_url = (url or "").strip()
        is_safe, sec_err = validate_safe_url(raw_url, resolve_dns=resolve_dns)
        if not is_safe:
            raise AccessDeniedError(f"Security validation rejected URL: {sec_err}", status_code=400)

        norm_target = (target_publication or "").strip() or None
        norm_mode = mode or "discover_all"
        is_headless = False if headless is None else bool(headless)

        with self._creation_lock:
            # Prevent duplicate sessions for repeated start requests on the same active URL/target
            with self._lock:
                existing_list = list(self._sessions.values())
            for existing in existing_list:
                same_table_scope = (
                    (existing.table_id == table_id and existing.table_number == ((table_number or "").strip() or None))
                    if (existing.table_id is None and table_id is None)
                    else (
                        existing.table_id is not None
                        and table_id is not None
                        and existing.table_id == table_id
                        and bool(existing.table_number)
                        and bool(table_number)
                        and existing.table_number == table_number
                    )
                )
                same_target = (
                    existing.initial_url == raw_url
                    and existing.target_publication == norm_target
                    and existing.mode == norm_mode
                    and existing.headless == is_headless
                    and same_table_scope
                    and (not execution_id or existing.execution_id == execution_id)
                )
                is_live_state = existing.status in (
                    InteractiveSessionState.CREATED.value,
                    InteractiveSessionState.ACTIVE.value,
                    InteractiveSessionState.INSPECTING.value,
                    InteractiveSessionState.WAITING_FOR_USER.value,
                )
                if same_target and is_live_state:
                    if force_new:
                        self.close_session(existing.session_id, reason="REPLACED_BY_NEW_SESSION")
                        continue
                    if route_handlers is None or (
                        existing.route_handlers is not None
                        and set(existing.route_handlers.keys()) == set(route_handlers.keys())
                    ):
                        if not self._check_and_mark_expired(existing):
                            w = self._workers.get(existing.session_id)
                            if self._is_worker_live(w):
                                existing.touch()
                                logger.info(
                                    "Reusing active interactive browser session %s for %s (prevented duplicate session).",
                                    existing.session_id,
                                    raw_url,
                                )
                                return existing

            session_id = uuid.uuid4().hex
            temp_dir = tempfile.mkdtemp(prefix=f"rbi_interactive_{session_id}_")

            session = InteractiveBrowserSession(
                session_id=session_id,
                initial_url=raw_url,
                target_publication=norm_target,
                mode=norm_mode,
                headless=is_headless,
                status=InteractiveSessionState.CREATED.value,
                temp_dir=temp_dir,
                route_handlers=route_handlers,
                resolve_dns=resolve_dns,
                browser_execution_location="BACKEND_HOST_HEADLESS" if is_headless else "BACKEND_HOST_DESKTOP",
                table_id=table_id,
                table_number=(table_number or "").strip() or None,
                monitoring_endpoint_url=(monitoring_endpoint_url or "").strip() or None,
                execution_id=(execution_id or "").strip() or None,
                table_name=(table_name or "").strip() or None,
                organization=(organization or "").strip() or None,
                publication_keywords=(publication_keywords or "").strip() or None,
                dashboard_parameters=dashboard_parameters,
                reporting_period=(reporting_period or "").strip() or None,
                expected_format=(expected_format or "").strip().upper() or None,
                workflow_stage="FALLBACK_INITIALIZATION",
            )

            # Record SSRF validation diagnostic
            session.diagnostics.append({
                "stage": "SSRF_VALIDATION",
                "status": "SUCCESS",
                "duration_ms": 1,
                "category": "SUCCESS",
                "classification": "SUCCESS",
                "url": raw_url,
                "remarks": "URL syntax and SSRF security validation passed.",
                "details": {"url": raw_url},
            })

            worker = InteractiveSessionWorker(session)
            with self._lock:
                self._sessions[session_id] = session
                self._workers[session_id] = worker
            worker.start()

            # Wait for worker initialization and initial navigation
            worker.ready_event.wait(timeout=50.0)
            if not worker.ready_event.is_set() and session.status == InteractiveSessionState.CREATED.value:
                session.status = InteractiveSessionState.FAILED.value
                session.failure_reason = "BROWSER_LAUNCH_FAILED"
                session.last_error = "Interactive browser startup timed out after 50s."
                self._cleanup_resources_only(session_id)

            if worker.init_error or session.status == InteractiveSessionState.FAILED.value:
                logger.warning("Interactive session %s initialized with failure (%s): %s", session_id, session.failure_reason, session.last_error)
            elif auto_inspect_initial and session.status == InteractiveSessionState.ACTIVE.value:
                try:
                    self.inspect_current_page(session_id, auto_acquire=True)
                except Exception as auto_exc:
                    logger.debug("Initial auto-inspect notice for session %s: %s", session_id, auto_exc)

            return session

    def get_session(self, session_id: str) -> Optional[InteractiveBrowserSession]:
        """Look up an active or recent session by session_id."""
        with self._lock:
            return self._sessions.get(session_id)

    def get_session_status(self, session_id: str) -> Dict[str, Any]:
        """Query live status of an interactive browser session without altering activity expiry."""
        session = self.get_session(session_id)
        if not session:
            return {
                "session_id": session_id,
                "status": "NOT_FOUND",
                "current_url": "",
                "page_title": "",
                "candidates_count": 0,
                "downloads_count": 0,
                "last_activity_at": now_utc().isoformat(),
                "error": f"Session '{session_id}' does not exist or has expired.",
                "failure_reason": "SESSION_NOT_FOUND",
            }

        # Check inactivity expiry first; do not reset last_activity_at on passive polling
        self._check_and_mark_expired(session)
        worker = self._workers.get(session_id)

        auto_inspected = False
        if session.status in (
            InteractiveSessionState.CREATED.value,
            InteractiveSessionState.ACTIVE.value,
            InteractiveSessionState.INSPECTING.value,
            InteractiveSessionState.WAITING_FOR_USER.value,
        ):
            if not self._is_worker_live(worker):
                if worker and worker.browser_crashed:
                    session.status = InteractiveSessionState.FAILED.value
                    session.failure_reason = "BROWSER_CRASHED"
                    session.workflow_stage = "FAILED"
                    session.last_error = session.last_error or "Browser crashed unexpectedly."
                elif worker and worker.page_closed_unexpectedly:
                    session.status = InteractiveSessionState.CLOSED.value
                    session.failure_reason = "PAGE_CLOSED"
                    session.workflow_stage = "FAILED"
                    session.closed_at = session.closed_at or now_utc()
                elif session.status != InteractiveSessionState.CREATED.value:
                    session.status = InteractiveSessionState.FAILED.value
                    session.failure_reason = session.failure_reason or "BROWSER_CRASHED"
                    session.workflow_stage = "FAILED"
                    session.last_error = session.last_error or "Browser worker terminated unexpectedly."
                self._cleanup_resources_only(session_id)
            elif worker and session.status != InteractiveSessionState.INSPECTING.value:
                try:
                    def probe(w: InteractiveSessionWorker) -> Tuple[str, str, str, bool, bool, bool]:
                        browser_ok = bool(w.browser and w.browser.is_connected())
                        if not browser_ok:
                            return session.current_url, session.page_title, "", True, True, False
                        if w.page and not w.page.is_closed():
                            try:
                                rstate = str(w.page.evaluate("() => document.readyState || 'loading'") or "complete")
                            except Exception:
                                rstate = "loading"
                            chal_active = False
                            if session.challenge_detected and rstate in ("complete", "interactive"):
                                try:
                                    chal_active = bool(self._check_page_challenge(w.page).get("challenge"))
                                except Exception:
                                    chal_active = session.challenge_detected
                            return w.page.url, w.page.title() or "", rstate, False, False, chal_active
                        return session.current_url, session.page_title, "", True, False, False

                    curr_url, title, ready_state, is_closed, is_crashed, chal_still_active = worker.submit(probe, timeout=5.0)
                    session.current_url = curr_url
                    session.page_title = title
                    if session.challenge_detected and not chal_still_active and ready_state in ("complete", "interactive") and not is_closed and not is_crashed:
                        session.challenge_detected = False
                        session.verification_cleared = True
                        session.pending_auto_inspect = True
                        session.workflow_stage = "VERIFICATION_CLEARED"
                        session.diagnostics.append({
                            "stage": "VERIFICATION_CLEARED",
                            "status": "SUCCESS",
                            "duration_ms": 0,
                            "category": "SUCCESS",
                            "remarks": "Anti-bot verification challenge cleared; resuming automatic page inspection.",
                        })
                    if is_crashed:
                        session.status = InteractiveSessionState.FAILED.value
                        session.failure_reason = "BROWSER_CRASHED"
                        session.workflow_stage = "FAILED"
                        session.last_error = session.last_error or "Browser process disconnected unexpectedly."
                        self._cleanup_resources_only(session_id)
                    elif is_closed:
                        session.status = InteractiveSessionState.CLOSED.value
                        session.failure_reason = session.failure_reason or "PAGE_CLOSED"
                        session.workflow_stage = "FAILED"
                        session.closed_at = session.closed_at or now_utc()
                        self._cleanup_resources_only(session_id)
                    else:
                        is_waiting = session.status == InteractiveSessionState.WAITING_FOR_USER.value
                        url_changed_since_inspect = (
                            bool(curr_url)
                            and bool(session.last_inspected_url)
                            and curr_url != session.last_inspected_url
                        )
                        url_changed_while_waiting = (
                            bool(curr_url)
                            and bool(session.last_navigation_url)
                            and curr_url != session.last_navigation_url
                        )
                        epoch_changed = (
                            session.navigation_epoch > max(0, session.last_inspected_epoch)
                            if is_waiting
                            else (
                                (session.last_inspected_epoch >= 0 and session.navigation_epoch != session.last_inspected_epoch)
                                or session.navigation_epoch > 0
                            )
                        )
                        navigated_after_inspect = url_changed_since_inspect or url_changed_while_waiting or epoch_changed
                        has_unmerged_artifacts = bool(
                            (session.captured_downloads or session.captured_response_artifacts or session.captured_json_responses)
                            and not any(c.sha256 for c in session.discovered_candidates)
                        )
                        if navigated_after_inspect or has_unmerged_artifacts or session.resume_requested:
                            session.pending_auto_inspect = True
                        if (
                            session.pending_auto_inspect
                            and ready_state in ("complete", "interactive")
                            and (not is_waiting or navigated_after_inspect or has_unmerged_artifacts or session.verification_cleared or session.resume_requested)
                        ):
                            session.workflow_stage = "AUTOMATIC_PAGE_INSPECTION"
                            try:
                                self.inspect_current_page(session_id, auto_acquire=True)
                                auto_inspected = True
                            except InteractiveSessionError as auto_err:
                                logger.debug("Auto-inspect during status poll notice for %s: %s", session_id, auto_err)
                except Exception as probe_err:
                    logger.debug("Failed to probe page state in session %s: %s", session_id, probe_err)
                    if worker.browser_crashed or not worker.is_alive():
                        session.status = InteractiveSessionState.FAILED.value
                        session.failure_reason = "BROWSER_CRASHED"
                        session.workflow_stage = "FAILED"
                        session.last_error = session.last_error or f"Browser probe failed: {probe_err}"
                        self._cleanup_resources_only(session_id)

        selected_cand = next((c for c in session.discovered_candidates if c.is_selected), None)
        if not selected_cand and session.discovered_candidates and not session.requires_user_selection:
            selected_cand = session.discovered_candidates[0]

        return {
            "session_id": session.session_id,
            "status": session.status,
            "current_url": session.current_url,
            "page_title": session.page_title,
            "http_status": session.http_status,
            "candidates_count": len(session.discovered_candidates),
            "downloads_count": len(session.captured_downloads),
            "created_at": session.created_at.isoformat(),
            "last_activity_at": session.last_activity_at.isoformat(),
            "last_inspection_at": session.last_inspection_at.isoformat() if session.last_inspection_at else None,
            "inspection_diagnostic": session.inspection_diagnostic,
            "inspection_count": session.inspection_count,
            "workflow_stage": session.workflow_stage,
            "auto_inspected": auto_inspected,
            "requires_user_selection": session.requires_user_selection,
            "candidates": [c.to_dict() for c in session.discovered_candidates],
            "selected_candidate": selected_cand.to_dict() if selected_cand else None,
            "proposed_configuration": session.proposed_configuration,
            "matching_explanation": session.matching_explanation,
            "rejection_reasons": session.rejection_reasons,
            "diagnostics": session.diagnostics,
            "failure_reason": session.failure_reason,
            "waiting_reason": session.waiting_reason,
            "waiting_instruction": session.waiting_instruction,
            "waiting_since": session.waiting_since.isoformat() if session.waiting_since else None,
            "last_navigation_url": session.last_navigation_url or session.current_url,
            "last_inspection_status": session.last_inspection_status or session.inspection_diagnostic,
            "resume_requested": session.resume_requested,
            "worker_id": str(worker.ident) if worker and worker.ident else None,
            "worker_alive": self._is_worker_live(worker),
            "browser_execution_location": session.browser_execution_location,
            "error": session.last_error,
        }

    def resume_session(self, session_id: str) -> Dict[str, Any]:
        """Signal an active/waiting browser session to resume automatic inspection without creating a new worker."""
        session = self.get_session(session_id)
        if not session:
            raise InteractiveSessionError(
                f"Browser session '{session_id}' was not found.",
                status_code=404,
                session_status="NOT_FOUND",
                failure_reason="SESSION_NOT_FOUND",
            )
        if session.status in TERMINAL_SESSION_STATES:
            raise InteractiveSessionError(
                f"Browser session '{session_id}' is {session.status} and cannot be resumed.",
                status_code=409,
                session_status=session.status,
                failure_reason=session.failure_reason or "SESSION_TERMINAL",
            )
        session.resume_requested = True
        session.pending_auto_inspect = True
        session.touch()
        return self.get_session_status(session_id)

    def close_sessions_for_table(
        self,
        table_id: Optional[int] = None,
        table_number: Optional[str] = None,
        execution_id: Optional[str] = None,
        reason: str = "USER_SKIPPED",
    ) -> int:
        """Close only active interactive browser page/context sessions belonging to a specific table/run."""
        with self._lock:
            sids = [
                sid
                for sid, s in self._sessions.items()
                if s.status not in TERMINAL_SESSION_STATES
                and (execution_id is None or not s.execution_id or s.execution_id == execution_id)
                and (
                    (table_id is not None and s.table_id == table_id)
                    or (table_number is not None and str(s.table_number or "").strip() == str(table_number).strip())
                )
            ]
        closed = 0
        for sid in sids:
            try:
                if self.close_session(sid, reason=reason):
                    closed += 1
            except Exception:
                pass
        return closed

    def close_session(
        self,
        session_id: str,
        reason: str = "EXPLICIT_CLOSURE",
        mark_completed: bool = False,
    ) -> bool:
        """Idempotently close an interactive browser session and release browser, context, and temp dir."""
        session = self.get_session(session_id)
        if not session and session_id not in self._workers:
            return False

        if session:
            if mark_completed:
                session.status = InteractiveSessionState.COMPLETED.value
                session.failure_reason = None
            elif session.status not in (
                InteractiveSessionState.EXPIRED.value,
                InteractiveSessionState.FAILED.value,
                InteractiveSessionState.COMPLETED.value,
                InteractiveSessionState.CLOSED.value,
            ):
                session.status = InteractiveSessionState.CLOSED.value
                session.failure_reason = session.failure_reason or reason
                session.closed_at = session.closed_at or now_utc()

        self._cleanup_resources_only(session_id)
        return True

    @staticmethod
    def _check_page_challenge(page: Any) -> Dict[str, Any]:
        """Inspect page DOM/title for genuine anti-bot / CAPTCHA verification challenges."""
        if not page or page.is_closed():
            return {"challenge": False}
        title = (page.title() or "").lower()
        js_check = """() => {
            const text = (document.body ? document.body.innerText : '').toLowerCase();
            const challenges = [
                'verify you are human',
                'security check to access',
                'checking your browser before accessing',
                'attention required! | cloudflare',
                'cf-turnstile-wrapper',
                'g-recaptcha-response'
            ];
            for (const phrase of challenges) {
                if (text.includes(phrase)) return phrase;
            }
            if (document.querySelector('.cf-turnstile, #cf-turnstile, .g-recaptcha, #g-recaptcha, iframe[src*="cloudflare.com"]')) {
                return 'cf_widget';
            }
            return null;
        }"""
        found_marker = None
        try:
            found_marker = page.evaluate(js_check)
        except Exception:
            pass
        is_chal = bool(found_marker) or "just a moment..." in title or "attention required" in title
        return {"challenge": is_chal, "marker": found_marker or title}

    def inspect_current_page(
        self,
        session_id: str,
        auto_acquire: bool = True,
        target_publication: Optional[str] = None,
        publication_keywords: Optional[str] = None,
        table_name: Optional[str] = None,
        reporting_period: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Inspect the current loaded page in the visible browser and discover publication candidates.

        Waits for rendered DOM settlement, extracts anchors, JS-rendered document links, headings,
        descriptions, dates, reporting periods, and pagination context, matches candidates against the
        configured target publication and keywords, and when an unambiguous candidate is identified
        with `auto_acquire=True`, acquires the actual document bytes, validates it, and calculates SHA-256.
        """
        session = self.get_session(session_id)
        if not session:
            raise InteractiveSessionError(
                f"Browser session '{session_id}' was not found. Start a new browser session.",
                status_code=404,
                session_status="NOT_FOUND",
                failure_reason="SESSION_NOT_FOUND",
            )

        # Check inactivity timeout before attempting inspection
        if self._check_and_mark_expired(session):
            raise InteractiveSessionError(
                session.last_error or f"Browser session '{session_id}' has EXPIRED. Please start a new browser session.",
                status_code=410,
                session_status=InteractiveSessionState.EXPIRED.value,
                failure_reason="SESSION_EXPIRED",
            )

        if session.status == InteractiveSessionState.EXPIRED.value:
            raise InteractiveSessionError(
                session.last_error or f"Browser session '{session_id}' has EXPIRED. Please start a new browser session.",
                status_code=410,
                session_status=InteractiveSessionState.EXPIRED.value,
                failure_reason=session.failure_reason or "SESSION_EXPIRED",
            )

        if session.status == InteractiveSessionState.CLOSED.value:
            raise InteractiveSessionError(
                f"Browser session '{session_id}' is CLOSED ({session.failure_reason or 'explicitly closed'}). Start a new browser session to continue.",
                status_code=409,
                session_status=InteractiveSessionState.CLOSED.value,
                failure_reason=session.failure_reason or "EXPLICIT_CLOSURE",
            )

        if session.status == InteractiveSessionState.COMPLETED.value:
            raise InteractiveSessionError(
                f"Browser session '{session_id}' is already COMPLETED. Start a new browser session for another inspection.",
                status_code=409,
                session_status=InteractiveSessionState.COMPLETED.value,
                failure_reason="SESSION_COMPLETED",
            )

        if session.status == InteractiveSessionState.FAILED.value:
            raise InteractiveSessionError(
                f"Browser session '{session_id}' FAILED ({session.failure_reason or 'error'}): {session.last_error or 'Session is no longer usable.'}",
                status_code=422,
                session_status=InteractiveSessionState.FAILED.value,
                failure_reason=session.failure_reason or "SESSION_FAILED",
            )

        # Refresh target configuration when caller supplies updated table/publication fields
        config_changed = False
        if target_publication is not None and target_publication.strip() != (session.target_publication or ""):
            session.target_publication = target_publication.strip() or None
            config_changed = True
        if publication_keywords is not None and publication_keywords.strip() != (session.publication_keywords or ""):
            session.publication_keywords = publication_keywords.strip() or None
            config_changed = True
        if table_name is not None and table_name.strip() != (session.table_name or ""):
            session.table_name = table_name.strip() or None
            config_changed = True
        if reporting_period is not None and reporting_period.strip() != (session.reporting_period or ""):
            session.reporting_period = reporting_period.strip() or None
            config_changed = True
        if config_changed:
            session.mode = "monitor_specific" if (session.target_publication or session.publication_keywords or session.table_name) else "discover_all"
            session.discovered_candidates.clear()
            session.rejection_reasons.clear()
            session.proposed_configuration = None
            session.matching_explanation = None

        worker = self._workers.get(session_id)
        if not self._is_worker_live(worker):
            if worker and worker.page_closed_unexpectedly:
                session.status = InteractiveSessionState.CLOSED.value
                session.failure_reason = session.failure_reason or "PAGE_CLOSED"
                session.closed_at = session.closed_at or now_utc()
                self._cleanup_resources_only(session_id)
                raise InteractiveSessionError(
                    f"Browser page for session '{session_id}' was closed. Start a new browser session.",
                    status_code=409,
                    session_status=InteractiveSessionState.CLOSED.value,
                    failure_reason=session.failure_reason,
                )
            session.status = InteractiveSessionState.FAILED.value
            session.failure_reason = session.failure_reason or "BROWSER_CRASHED"
            session.last_error = session.last_error or "Browser process is no longer active."
            self._cleanup_resources_only(session_id)
            raise InteractiveSessionError(
                f"Browser session '{session_id}' crashed or disconnected ({session.failure_reason}). Please start a new browser session.",
                status_code=409,
                session_status=InteractiveSessionState.FAILED.value,
                failure_reason=session.failure_reason,
            )

        # Prevent concurrent inspections on the same session
        acquired = session._inspect_lock.acquire(blocking=False)
        if not acquired or session.status == InteractiveSessionState.INSPECTING.value:
            if acquired:
                session._inspect_lock.release()
            raise InteractiveSessionError(
                f"Inspection is already in progress for browser session '{session_id}'. Please wait for it to complete.",
                status_code=409,
                session_status=InteractiveSessionState.INSPECTING.value,
                failure_reason="CONCURRENT_INSPECTION",
            )

        try:
            session.touch()
            prev_status = session.status
            session.status = InteractiveSessionState.INSPECTING.value
            session.workflow_stage = "AUTOMATIC_PAGE_INSPECTION"
            session.pending_auto_inspect = False
            start_t = time.perf_counter()

            def extract_dom_candidates(w: InteractiveSessionWorker) -> Dict[str, Any]:
                """Extract candidate links, headings, JS links, and pagination from currently rendered DOM."""
                if not w.browser or not w.browser.is_connected():
                    return {"closed": True, "crashed": True, "elements": [], "has_challenge": False}
                if not w.context or not w.page or w.page.is_closed():
                    return {"closed": True, "crashed": False, "elements": [], "has_challenge": False}

                try:
                    w.page.wait_for_load_state("domcontentloaded", timeout=5000)
                    w.page.wait_for_load_state("networkidle", timeout=1500)
                except Exception:
                    pass

                session.current_url = w.page.url
                session.page_title = w.page.title() or ""

                # Language-aware discovery: detect language and attempt official English option once per session
                # Isolated exception handling so a failed switch never stops remaining acquisition methods
                try:
                    from scrapers.language_resolver import get_language_resolver
                    lang_resolver = get_language_resolver()
                    lang_res = lang_resolver.resolve_page_to_english(
                        w.page,
                        url=session.current_url,
                        preferred_language="English",
                        already_attempted=session._language_switch_attempted,
                    )
                    if lang_res.switch_attempted:
                        session._language_switch_attempted = True
                    session.language_diagnostics = dict(lang_res.diagnostics or {})
                    if lang_res.switched and lang_res.english_verified:
                        session.current_url = w.page.url
                        session.page_title = w.page.title() or ""
                    session.diagnostics.append({
                        "stage": "LANGUAGE_RESOLUTION",
                        "status": "VERIFIED" if lang_res.english_verified else "FALLBACK_REQUIRED",
                        "duration_ms": int(lang_res.detection_duration_ms + lang_res.switch_duration_ms),
                        "category": "LANGUAGE_SWITCH_FAILED" if not lang_res.english_verified and lang_res.switch_attempted else ("ENGLISH" if lang_res.english_verified else "NON_ENGLISH"),
                        "detected_language": lang_res.detected_language,
                        "page_category": lang_res.page_category,
                        "english_option_found": lang_res.english_option_found,
                        "switch_attempted": lang_res.switch_attempted,
                        "english_verified": lang_res.english_verified,
                        "multilingual_fallback_used": False,
                        "pagination_preserved": lang_res.pagination_preserved,
                        "remarks": lang_res.error_message or f"Detected {lang_res.detected_language} ({lang_res.page_category}); english_verified={lang_res.english_verified}",
                    })
                except Exception as lang_exc:
                    logger.warning("Language resolution notice in session %s (continuing discovery): %s", session_id, lang_exc)
                    session.language_diagnostics = {
                        "detected_language": "unknown",
                        "english_option_found": False,
                        "switch_attempted": session._language_switch_attempted,
                        "english_verified": False,
                        "multilingual_fallback_used": False,
                        "error": str(lang_exc),
                    }

                try:
                    page_html_snapshot = w.page.content() or ""
                except Exception:
                    page_html_snapshot = ""

                js_script = """
                () => {
                    const results = [];
                    const headings = Array.from(document.querySelectorAll('h1, h2, h3, h4'))
                        .map(h => (h.innerText || h.textContent || '').replace(/\\s+/g, ' ').trim())
                        .filter(Boolean)
                        .slice(0, 20);
                    const anchors = Array.from(document.querySelectorAll('a[href]'));
                    for (const a of anchors) {
                        const href = a.getAttribute('href');
                        if (!href || href.startsWith('javascript:') || href.startsWith('#')) continue;

                        const text = (a.innerText || a.textContent || '').trim();
                        const title = a.getAttribute('title') || '';
                        const aria = a.getAttribute('aria-label') || '';

                        let parentText = '';
                        const tr = a.closest('tr');
                        if (tr) {
                            const ownCell = a.closest('td, th');
                            const rowCells = Array.from(tr.querySelectorAll('td, th'));
                            const descTexts = [];
                            for (const cell of rowCells) {
                                if (cell === ownCell) continue;
                                const ct = (cell.innerText || cell.textContent || '').replace(/\\s+/g, ' ').trim();
                                if (ct && !/^(?:download|view|pdf|excel|file|\\d+(?:\\.\\d+)?\\s*(?:kb|mb|gb))$/i.test(ct)) {
                                    descTexts.push(ct);
                                }
                            }
                            if (descTexts.length > 0) {
                                parentText = descTexts.join(' ');
                            } else {
                                const cloneTr = tr.cloneNode(true);
                                cloneTr.querySelectorAll('a').forEach(elA => elA.remove());
                                parentText = (cloneTr.innerText || cloneTr.textContent || '').replace(/\\s+/g, ' ').trim();
                            }
                        } else {
                            const card = a.closest('[role="row"], .announcementbox, article, li, .card, .publication-item, .views-row, .document-item') || a.closest('div');
                            if (card) {
                                const heading = card.querySelector('.report-p, h1, h2, h3, h4, h5, .card-title');
                                const hText = heading ? (heading.innerText || heading.textContent || '').replace(/\\s+/g, ' ').trim() : '';
                                const cardText = (card.innerText || card.textContent || '').replace(/\\s+/g, ' ').trim();
                                parentText = (hText && hText.length >= 10 && !hText.endsWith(':')) ? hText : cardText;
                            }
                        }

                        results.push({
                            href: href,
                            text: text,
                            title: title,
                            aria: aria,
                            parent_text: parentText.slice(0, 350)
                        });
                    }

                    // Extract JS-rendered document triggers ([data-href], [data-url], [data-download], [data-file], [onclick])
                    const jsNodes = Array.from(document.querySelectorAll('[data-href], [data-url], [data-download], [data-file], [onclick]'));
                    for (const node of jsNodes) {
                        const rawVal =
                            node.getAttribute('data-href') ||
                            node.getAttribute('data-url') ||
                            node.getAttribute('data-download') ||
                            node.getAttribute('data-file') ||
                            '';
                        let targetUrl = rawVal.trim();
                        if (!targetUrl) {
                            const oc = node.getAttribute('onclick') || '';
                            const m = oc.match(/['"](https?:\\/\\/[^'"]+|\\/[^'"]+\\.(?:pdf|xlsx|xls|csv|zip|docx?))['"]/i);
                            if (m) targetUrl = m[1];
                        }
                        if (!targetUrl || targetUrl.startsWith('javascript:') || targetUrl.startsWith('#')) continue;
                        const text = (node.innerText || node.textContent || '').trim();
                        const title = node.getAttribute('title') || '';
                        const row = node.closest('tr, article, li, .card, .views-row');
                        const parentText = row ? (row.innerText || row.textContent || '').replace(/\\s+/g, ' ').trim() : '';
                        results.push({
                            href: targetUrl,
                            text: text || parentText.slice(0, 120),
                            title: title,
                            aria: node.getAttribute('aria-label') || '',
                            parent_text: parentText.slice(0, 350),
                            js_rendered: true
                        });
                    }

                    const embeds = Array.from(document.querySelectorAll('iframe[src], embed[src], object[data]'));
                    for (const em of embeds) {
                        const src = em.getAttribute('src') || em.getAttribute('data');
                        if (src && !src.startsWith('javascript:')) {
                            results.push({
                                href: src,
                                text: em.getAttribute('title') || 'Embedded Document',
                                title: '',
                                aria: '',
                                parent_text: ''
                            });
                        }
                    }

                    const paginationLinks = Array.from(document.querySelectorAll('a[href]'))
                        .filter(a => {
                            const t = (a.innerText || '').toLowerCase();
                            const h = (a.getAttribute('href') || '').toLowerCase();
                            return h.includes('publication') || h.includes('page=') || t.includes('next') || t.includes('publications');
                        })
                        .map(a => a.getAttribute('href'))
                        .slice(0, 10);

                    const bodyText = (document.body ? document.body.innerText : '').toLowerCase();
                    const pageTitle = (document.title || '').toLowerCase();
                    const challenges = [
                        'verify you are human',
                        'security check to access',
                        'checking your browser before accessing',
                        'attention required! | cloudflare',
                        'cf-turnstile-wrapper',
                        'g-recaptcha-response'
                    ];
                    const hasChallenge = challenges.some(p => bodyText.includes(p))
                        || pageTitle.includes('just a moment...')
                        || pageTitle.includes('attention required')
                        || Boolean(document.querySelector('.cf-turnstile, #cf-turnstile, .g-recaptcha, #g-recaptcha, iframe[src*="cloudflare.com"]'));

                    const hasPdfViewer = Boolean(
                        document.querySelector('embed[type="application/pdf"], object[type="application/pdf"], #pdf-viewer, viewer-pdf-sidenav')
                    );

                    // Extract clickable SPA elements without href (Angular/React/Vue rows, buttons, links)
                    const spaClickables = [];
                    const spaNodes = Array.from(document.querySelectorAll('a:not([href]), button, [role="link"], [role="button"]'));
                    for (const node of spaNodes) {
                        const txt = (node.innerText || node.textContent || '').replace(/\\s+/g, ' ').trim();
                        if (!txt || txt.length < 3 || txt.length > 220) continue;
                        const row = node.closest('tr, [role="row"], article, li, .card');
                        const rowTxt = row ? (row.innerText || row.textContent || '').replace(/\\s+/g, ' ').trim() : '';
                        spaClickables.push({
                            text: txt,
                            tag: node.tagName,
                            aria: node.getAttribute('aria-label') || '',
                            title: node.getAttribute('title') || '',
                            parent_text: rowTxt.slice(0, 350)
                        });
                        if (spaClickables.length >= 100) break;
                    }

                    return {
                        closed: false,
                        crashed: false,
                        elements: results,
                        spa_clickables: spaClickables,
                        headings: headings,
                        pagination_links: paginationLinks,
                        has_challenge: hasChallenge,
                        has_pdf_viewer: hasPdfViewer
                    };
                }
                """
                main_res = w.page.evaluate(js_script)
                if isinstance(main_res, dict):
                    main_res["page_html"] = page_html_snapshot
                try:
                    main_frame = w.page.main_frame
                    all_frames = list(getattr(w.page, "frames", []) or [])
                    for fr in all_frames:
                        if fr == main_frame:
                            continue
                        fr_url = getattr(fr, "url", "") or ""
                        if not fr_url or fr_url.startswith(("about:", "javascript:", "data:")):
                            continue
                        try:
                            fr_res = fr.evaluate(js_script)
                            if isinstance(fr_res, dict):
                                for el in fr_res.get("elements") or []:
                                    el["frame_url"] = fr_url
                                    main_res["elements"].append(el)
                                for sp in fr_res.get("spa_clickables") or []:
                                    sp["frame_url"] = fr_url
                                    main_res.setdefault("spa_clickables", []).append(sp)
                                if fr_res.get("has_pdf_viewer"):
                                    main_res["has_pdf_viewer"] = True
                                if fr_res.get("has_challenge"):
                                    main_res["has_challenge"] = True
                        except Exception:
                            pass
                except Exception:
                    pass
                return main_res

            try:
                dom_res = worker.submit(extract_dom_candidates, timeout=30.0)
            except Exception as exc:
                err_str = str(exc).lower()
                if worker.browser_crashed or any(k in err_str for k in ("crashed", "browser has been closed", "connection closed", "target crashed")):
                    session.status = InteractiveSessionState.FAILED.value
                    session.failure_reason = "BROWSER_CRASHED"
                    session.last_error = f"Browser crashed during page inspection: {exc}"
                    self._cleanup_resources_only(session_id)
                    raise InteractiveSessionError(
                        session.last_error,
                        status_code=409,
                        session_status=InteractiveSessionState.FAILED.value,
                        failure_reason="BROWSER_CRASHED",
                    ) from exc
                if worker.page_closed_unexpectedly or "target page, context or browser has been closed" in err_str or "target closed" in err_str:
                    session.status = InteractiveSessionState.CLOSED.value
                    session.failure_reason = "PAGE_CLOSED"
                    session.closed_at = session.closed_at or now_utc()
                    session.last_error = f"Browser page was closed before inspection completed: {exc}"
                    self._cleanup_resources_only(session_id)
                    raise InteractiveSessionError(
                        session.last_error,
                        status_code=409,
                        session_status=InteractiveSessionState.CLOSED.value,
                        failure_reason="PAGE_CLOSED",
                    ) from exc

                session.status = prev_status if prev_status not in TERMINAL_SESSION_STATES else InteractiveSessionState.ACTIVE.value
                session.last_error = f"DOM inspection failed: {exc}"
                session.inspection_diagnostic = "INSPECTION_TIMED_OUT" if "timeout" in err_str else "DOM_EXTRACTION_FAILED"
                session.diagnostics.append({
                    "stage": "DOM_EXTRACTION",
                    "status": "FAILED",
                    "duration_ms": 0,
                    "category": session.inspection_diagnostic,
                    "remarks": f"DOM extraction error (session preserved): {exc}",
                })
                logger.warning("DOM extraction error in session %s (preserving session): %s", session_id, exc)
                dom_res = {
                    "closed": False,
                    "crashed": False,
                    "elements": [],
                    "spa_clickables": [],
                    "headings": [],
                    "pagination_links": [],
                    "has_challenge": False,
                    "has_pdf_viewer": False,
                    "dom_error": str(exc),
                }

            if dom_res.get("crashed"):
                session.status = InteractiveSessionState.FAILED.value
                session.failure_reason = "BROWSER_CRASHED"
                session.last_error = "Browser disconnected unexpectedly before DOM inspection."
                self._cleanup_resources_only(session_id)
                raise InteractiveSessionError(
                    session.last_error,
                    status_code=409,
                    session_status=InteractiveSessionState.FAILED.value,
                    failure_reason="BROWSER_CRASHED",
                )

            if dom_res.get("closed"):
                session.status = InteractiveSessionState.CLOSED.value
                session.failure_reason = "PAGE_CLOSED"
                session.closed_at = session.closed_at or now_utc()
                session.last_error = "Browser page or context is already closed."
                self._cleanup_resources_only(session_id)
                raise InteractiveSessionError(
                    session.last_error,
                    status_code=409,
                    session_status=InteractiveSessionState.CLOSED.value,
                    failure_reason="PAGE_CLOSED",
                )

            raw_elements = dom_res.get("elements") or []
            has_challenge = bool(dom_res.get("has_challenge"))

            # Process and validate discovered candidates
            from scrapers.universal_discovery import (
                CandidateType,
                UniversalDiscoveryEngine,
                is_generic_container_title,
            )

            candidates_map: Dict[str, DiscoveredCandidate] = {}
            base_url = session.current_url or session.initial_url

            # Track structured traversal diagnostics
            trav_diag: Dict[str, Any] = {
                "source_pages_inspected": [base_url],
                "publication_sections_identified": [],
                "report_rows_extracted": 0,
                "relevant_links_followed": [],
                "detail_pages_visited": [],
                "document_links_found": [],
            }

            # Step 0: Extract sectioned HTML report table rows (e.g. NITI Aayog MPI section -> /node/<id> detail links)
            page_html_snap = dom_res.get("page_html") or ""
            if (
                page_html_snap
                and not dom_res.get("has_pdf_viewer")
                and session.mode == "monitor_specific"
                and (session.target_publication or session.table_name)
            ):
                eff_sec_target = session.target_publication or session.table_name or ""
                matched_sec_lbl, sec_rows, sec_st = UniversalDiscoveryEngine.extract_section_report_rows(
                    base_url,
                    page_html_snap,
                    target_publication=eff_sec_target,
                )
                if matched_sec_lbl:
                    trav_diag["publication_sections_identified"].append(matched_sec_lbl)
                if sec_st == "SECTION_FOUND" and sec_rows:
                    trav_diag["report_rows_extracted"] += len(sec_rows)
                    for r in sec_rows:
                        r_url = (r.get("url") or "").strip()
                        if not r_url:
                            continue
                        is_safe_r, _ = validate_safe_url(r_url, resolve_dns=session.resolve_dns)
                        if not is_safe_r:
                            continue
                        r_title = sanitize_text(r.get("title") or "") or os.path.basename(urlparse(r_url).path)
                        r_is_doc = bool(r.get("is_direct_document"))
                        r_ext = os.path.splitext(urlparse(r_url).path.lower())[1]
                        r_fmt = (
                            (r_ext.lstrip(".").upper() if r_ext in SUPPORTED_DOCUMENT_EXTENSIONS else "PDF")
                            if r_is_doc
                            else "DETAIL_PAGE"
                        )
                        r_ctype = (
                            CandidateType.DOCUMENT_ARTIFACT.value
                            if r_is_doc
                            else CandidateType.PUBLICATION_DETAIL.value
                        )
                        if r_is_doc:
                            trav_diag["document_links_found"].append(r_url)
                        else:
                            trav_diag["relevant_links_followed"].append(r_url)
                        candidates_map[r_url] = DiscoveredCandidate(
                            id=f"cand-sec-{abs(hash(r_url)) % 1000000:06d}",
                            title=r_title,
                            document_url=r_url,
                            source_page_url=base_url,
                            format=r_fmt,
                            candidate_type=r_ctype,
                            publication_date=(
                                r["publication_date"].isoformat()
                                if hasattr(r.get("publication_date"), "isoformat")
                                else r.get("publication_date")
                            ),
                            publication_year=r.get("publication_year"),
                            publication_period=str(r.get("publication_year")) if r.get("publication_year") else None,
                            reporting_period=str(r.get("publication_year")) if r.get("publication_year") else None,
                            confidence_score=0.88 if r_is_doc else 0.84,
                            discovery_method="INTERACTIVE_BROWSER_SECTION_TABLE",
                            raw_metadata={
                                "section": matched_sec_lbl,
                                "candidate_type": r_ctype,
                                "is_detail_page": not r_is_doc,
                                "detail_page_url": r.get("detail_page_url"),
                                "publication_date_text": r.get("publication_date_text"),
                                "row_metadata": r.get("row_metadata") or {},
                            },
                        )
            if isinstance(session.diagnostics, list):
                session.diagnostics.append({"stage": "TRAVERSAL_SUMMARY", **trav_diag})

            generic_link_labels = {
                "view", "visibility view", "visibility", "download", "click here",
                "pdf", "excel", "xlsx", "csv", "zip", "open", "link", "read more",
            }

            for el in raw_elements:
                raw_href = el.get("href", "").strip()
                if not raw_href:
                    continue

                abs_url = urljoin(el.get("frame_url") or base_url, raw_href)
                parsed_path = urlparse(abs_url).path.lower()

                doc_format: Optional[str] = None
                for ext in SUPPORTED_DOCUMENT_EXTENSIONS:
                    if parsed_path.endswith(ext):
                        doc_format = ext.lstrip(".").upper()
                        break

                if not doc_format:
                    lower_text = (el.get("text") or "").lower()
                    if "pdf" in lower_text or ".pdf" in lower_text:
                        doc_format = "PDF"
                    elif "excel" in lower_text or "xlsx" in lower_text or ".xlsx" in lower_text:
                        doc_format = "XLSX"
                    elif "csv" in lower_text or ".csv" in lower_text:
                        doc_format = "CSV"
                    elif "zip" in lower_text or ".zip" in lower_text:
                        doc_format = "ZIP"

                # Allow same-site publication detail pages when targeting a specific publication.
                # NEVER classify generic site/logo/navigation container links (e.g. 'NITI Aayog', 'Home', '/')
                # as publication candidates merely because an enclosing <div> mentions the target.
                is_detail_page_link = False
                if not doc_format and session.mode == "monitor_specific" and (session.target_publication or session.table_name):
                    base_host = (urlparse(base_url).netloc or "").lower()
                    cand_host = (urlparse(abs_url).netloc or "").lower()
                    cand_path_l = (urlparse(abs_url).path or "").lower()
                    own_link_text = collapse_whitespace(
                        f"{el.get('text') or ''} {el.get('title') or ''} {el.get('aria') or ''}"
                    )
                    is_container_url = (
                        not cand_path_l.strip("/")
                        or cand_path_l.rstrip("/") == (urlparse(base_url).path or "").rstrip("/").lower()
                        or bool(re.match(r"^/(?:en|hi)?/?$", cand_path_l))
                    )
                    is_container_label = is_generic_container_title(
                        own_link_text,
                        url=abs_url,
                    )
                    if (
                        base_host
                        and cand_host == base_host
                        and abs_url.rstrip("/") != base_url.rstrip("/")
                        and not is_container_url
                        and not is_container_label
                    ):
                        eff_tgt_chk = session.target_publication or session.table_name or ""
                        if eff_tgt_chk and PublicationFamilyMatcher.match_candidate(eff_tgt_chk, own_link_text, abs_url).is_match:
                            doc_format = "DETAIL_PAGE"
                            is_detail_page_link = True

                if not doc_format:
                    continue

                is_safe, sec_err = validate_safe_url(abs_url, resolve_dns=session.resolve_dns)
                if not is_safe:
                    logger.warning("SSRF blocked candidate URL %s: %s", abs_url, sec_err)
                    continue

                raw_text = collapse_whitespace(el.get("text") or "")
                raw_text = re.sub(r"^visibility\s+", "", raw_text, flags=re.IGNORECASE).strip()
                raw_title_attr = collapse_whitespace(el.get("title") or "")
                raw_aria = collapse_whitespace(el.get("aria") or "")
                raw_parent = collapse_whitespace(el.get("parent_text") or "")
                lang_m = re.search(r"\b(english|hindi)\b", f"{raw_text} {raw_title_attr} {raw_aria}", re.IGNORECASE)
                cand_lang = lang_m.group(1).title() if lang_m else None
                cand_file_name = os.path.basename(urlparse(abs_url).path)

                from scrapers.discovery import is_generic_download_label
                if is_generic_download_label(raw_text) or len(raw_text) < 3:
                    usable_parent = "" if is_generic_download_label(raw_parent) else raw_parent
                    cand_title = usable_parent or raw_title_attr or raw_aria or raw_text or cand_file_name
                    # Clean noisy portal aria labels like "View <Title>, undefined, published PDF, opens in new tab"
                    if cand_title.lower().startswith("view ") and ("opens in new tab" in cand_title.lower() or ", undefined," in cand_title.lower()):
                        cand_title = re.sub(r"^view\s+", "", cand_title, flags=re.IGNORECASE)
                        cand_title = re.sub(r",\s*(?:undefined|\d+)\s*,\s*published\s+\w+,\s*opens in new tab$", "", cand_title, flags=re.IGNORECASE).strip()
                else:
                    cand_title = raw_text

                if cand_lang and f"({cand_lang.lower()})" not in cand_title.lower() and cand_lang.lower() not in cand_title.lower():
                    cand_title = f"{cand_title} ({cand_lang})"

                cand_title = sanitize_text(cand_title) or cand_file_name
                if not cand_title or len(cand_title) < 2:
                    cand_title = cand_file_name
                if len(cand_title) > 250:
                    cand_title = cand_title[:247] + "..."

                cand_period, start_year, end_year = parse_period_and_years(cand_title, abs_url)
                cand_year = end_year or start_year

                cand_id = f"cand-{abs(hash(abs_url)) % 1000000:06d}"
                cand_raw_meta: Dict[str, Any] = {}
                if is_detail_page_link:
                    cand_raw_meta["is_detail_page"] = True
                if cand_lang:
                    cand_raw_meta["language"] = cand_lang
                if cand_file_name:
                    cand_raw_meta["file_name"] = cand_file_name
                cand_ctype = (
                    CandidateType.PUBLICATION_DETAIL.value
                    if is_detail_page_link
                    else CandidateType.DOCUMENT_ARTIFACT.value
                )
                cand_raw_meta["candidate_type"] = cand_ctype
                if is_detail_page_link:
                    trav_diag["relevant_links_followed"].append(abs_url)
                else:
                    trav_diag["document_links_found"].append(abs_url)
                if abs_url not in candidates_map:
                    candidates_map[abs_url] = DiscoveredCandidate(
                        id=cand_id,
                        title=cand_title,
                        document_url=abs_url,
                        source_page_url=session.current_url,
                        format=doc_format,
                        candidate_type=cand_ctype,
                        publication_year=cand_year,
                        publication_period=cand_period,
                        reporting_period=cand_period,
                        confidence_score=0.7,
                        discovery_method="INTERACTIVE_BROWSER_DETAIL_PAGE" if is_detail_page_link else "INTERACTIVE_BROWSER",
                        raw_metadata=cand_raw_meta,
                    )

            # Merge captured downloads into candidates
            for dl in session.captured_downloads:
                dl_url = dl.get("url") or ""
                fn = dl.get("filename") or "downloaded_file"
                if dl_url not in candidates_map:
                    cand_period, dl_start, dl_end = parse_period_and_years(fn, dl_url)
                    cand_year = dl_end or dl_start
                    cand_id = f"cand-dl-{abs(hash(dl_url)) % 1000000:06d}"
                    candidates_map[dl_url] = DiscoveredCandidate(
                        id=cand_id,
                        title=fn,
                        document_url=dl_url,
                        source_page_url=session.current_url,
                        format=dl.get("artifact_type") or "PDF",
                        publication_year=cand_year,
                        publication_period=cand_period,
                        reporting_period=cand_period,
                        file_size=dl.get("file_size"),
                        sha256=dl.get("sha256"),
                        validation_status="VALID" if dl.get("is_valid") else "INVALID",
                        validation_message=dl.get("error") or f"Validated {dl.get('artifact_type')} download",
                        confidence_score=0.92,
                        discovery_method="INTERACTIVE_BROWSER_DOWNLOAD",
                    )
                else:
                    existing = candidates_map[dl_url]
                    existing.file_size = dl.get("file_size")
                    existing.sha256 = dl.get("sha256")
                    existing.validation_status = "VALID" if dl.get("is_valid") else "INVALID"
                    existing.validation_message = dl.get("error") or f"Validated {dl.get('artifact_type')} download"

            # Merge captured network document artifacts (e.g. inline PDF/XLSX/CSV responses)
            for resp_url, art_info in session.captured_response_artifacts.items():
                fn = art_info.get("filename") or os.path.basename(urlparse(resp_url).path) or "network_document"
                if resp_url not in candidates_map:
                    cand_period, r_start, r_end = parse_period_and_years(fn, resp_url)
                    cand_year = r_end or r_start
                    raw_resp_title = (
                        fn
                        if is_generic_container_title(session.page_title)
                        else (sanitize_text(session.page_title or fn) or fn)
                    )
                    candidates_map[resp_url] = DiscoveredCandidate(
                        id=art_info.get("id") or f"cand-resp-{abs(hash(resp_url)) % 1000000:06d}",
                        title=raw_resp_title,
                        document_url=resp_url,
                        source_page_url=session.current_url,
                        format=art_info.get("artifact_type") or "PDF",
                        candidate_type=CandidateType.DOCUMENT_ARTIFACT.value,
                        publication_year=cand_year,
                        publication_period=cand_period,
                        reporting_period=cand_period,
                        file_size=art_info.get("file_size"),
                        sha256=art_info.get("sha256"),
                        validation_status="VALID" if art_info.get("is_valid") else "INVALID",
                        validation_message=art_info.get("error") or f"Validated {art_info.get('artifact_type')} network response",
                        confidence_score=0.90,
                        discovery_method="INTERACTIVE_BROWSER_NETWORK",
                    )
                else:
                    existing = candidates_map[resp_url]
                    if not existing.sha256 and art_info.get("sha256"):
                        existing.file_size = art_info.get("file_size")
                        existing.sha256 = art_info.get("sha256")
                        existing.validation_status = "VALID" if art_info.get("is_valid") else "INVALID"
                        existing.validation_message = art_info.get("error") or f"Validated {art_info.get('artifact_type')} network response"

            # Handle direct inline PDF viewer page where no <a> links exist
            has_pdf_viewer = bool(dom_res.get("has_pdf_viewer"))
            if (
                has_pdf_viewer
                and session.current_url
                and session.current_url not in candidates_map
                and not session.captured_response_artifacts
                and not session.captured_downloads
            ):
                cur_u = session.current_url
                is_safe_cur, _ = validate_safe_url(cur_u, resolve_dns=session.resolve_dns)
                if is_safe_cur:
                    cand_period, p_start, p_end = parse_period_and_years(session.page_title or "", cur_u)
                    candidates_map[cur_u] = DiscoveredCandidate(
                        id=f"cand-pdfview-{abs(hash(cur_u)) % 1000000:06d}",
                        title=sanitize_text(session.page_title) or os.path.basename(urlparse(cur_u).path) or "Embedded PDF Document",
                        document_url=cur_u,
                        source_page_url=cur_u,
                        format="PDF",
                        publication_year=p_end or p_start,
                        publication_period=cand_period,
                        reporting_period=cand_period,
                        confidence_score=0.88,
                        discovery_method="INTERACTIVE_BROWSER_PDF_VIEWER",
                    )

            # Evaluate captured JSON/API responses as dashboard datasets when no file links were found.
            # NEVER promote internal JSON dashboard API responses (e.g. GetPendingUnawarded) when the
            # configured table expects a concrete document/Excel/CSV artifact.
            _expects_binary_doc = (session.expected_format or "").upper() in (
                "EXCEL", "XLSX", "XLS", "PDF", "CSV", "DOCX", "DOC", "ZIP",
            )
            if (
                not _expects_binary_doc
                and session.captured_json_responses
                and not any(
                    (c.format or "").upper() in ("PDF", "XLSX", "XLS", "CSV", "ZIP") for c in candidates_map.values()
                )
            ):
                try:
                    from services.dynamic_dashboard_service import (
                        BrowserNetworkResponseCollector,
                        CapturedNetworkResponse,
                        DashboardAcquisitionOrchestrator,
                    )
                    import json as _json

                    _GENERIC_SITE_JSON_PATTERNS = (
                        "get-home-main-site-data",
                        "main-site",
                        "/navbar",
                        "/menu",
                        "/footer",
                        "/header",
                        "/translations",
                        "/i18n",
                    )
                    collector = BrowserNetworkResponseCollector(session.current_url or session.initial_url)
                    for jr in session.captured_json_responses:
                        jr_url_low = (jr.get("url") or "").lower()
                        if any(p in jr_url_low for p in _GENERIC_SITE_JSON_PATTERNS):
                            continue
                        collector.responses.append(
                            CapturedNetworkResponse(
                                request_url=jr.get("url", ""),
                                http_method="GET",
                                status_code=jr.get("status", 200),
                                content_type=jr.get("content_type", "application/json"),
                                response_size=jr.get("size", 0),
                                resource_type="fetch",
                                initiating_page_url=session.current_url or session.initial_url,
                                json_payload=jr.get("payload"),
                            )
                        )
                    eff_dash_target = session.target_publication or session.table_name or "Dashboard Dataset"
                    dash_res = (
                        DashboardAcquisitionOrchestrator.evaluate_captured_state(
                            page_url=session.current_url or session.initial_url,
                            target_title=eff_dash_target,
                            html_text="",
                            dom_text="",
                            collector=collector,
                        )
                        if collector.responses
                        else None
                    )
                    if dash_res and dash_res.success and dash_res.canonical_sha256 and dash_res.dataset is not None:
                        ds_url = (
                            getattr(dash_res.dataset, "endpoint_url", None)
                            or getattr(dash_res.dataset, "source_api_url", None)
                            or (session.captured_json_responses[-1].get("url") if session.captured_json_responses else None)
                            or session.current_url
                        )
                        ds_title_str = str(getattr(dash_res.dataset, "title", None) or session.page_title or session.table_name or "Dashboard Dataset")
                        # In monitor_specific mode, verify the captured JSON dataset is actually relevant to the target
                        dash_relevant = True
                        if session.mode == "monitor_specific" and (session.target_publication or session.table_name):
                            tgt_check = session.target_publication or session.table_name or ""
                            m_dash = PublicationFamilyMatcher.match_candidate(tgt_check, ds_title_str, ds_url)
                            if not m_dash.is_match:
                                kw_check = [
                                    k.strip().lower()
                                    for k in re.split(r"[,;]+", session.publication_keywords or "")
                                    if k.strip() and len(k.strip()) >= 3
                                ]
                                ds_blob = f"{ds_title_str} {ds_url}".lower()
                                if not any(k in ds_blob for k in kw_check):
                                    dash_relevant = False
                        if dash_relevant:
                            ds_payload = {
                                "title": getattr(dash_res.dataset, "title", None),
                                "endpoint_url": ds_url,
                                "reporting_period": getattr(dash_res.dataset, "reporting_period", None),
                                "publication_year": getattr(dash_res.dataset, "publication_year", None),
                                "record_count": getattr(dash_res.dataset, "record_count", 0),
                                "records": getattr(dash_res.dataset, "records", []),
                            }
                            ds_bytes = _json.dumps(ds_payload, sort_keys=True, default=str).encode("utf-8")
                            session.captured_response_artifacts[ds_url] = {
                                "id": f"dash-{dash_res.canonical_sha256[:10]}",
                                "url": ds_url,
                                "filename": "dashboard_dataset.json",
                                "content_type": "application/json",
                                "file_size": len(ds_bytes),
                                "sha256": dash_res.canonical_sha256,
                                "artifact_type": "DYNAMIC_DASHBOARD_DATASET",
                                "is_valid": True,
                                "error": None,
                                "content_bytes": ds_bytes,
                                "timestamp": now_utc().isoformat(),
                            }
                            candidates_map[ds_url] = DiscoveredCandidate(
                                id=f"cand-dash-{dash_res.canonical_sha256[:10]}",
                                title=sanitize_text(ds_title_str) or "Dashboard Dataset",
                                document_url=ds_url,
                                source_page_url=session.current_url,
                                format="JSON",
                                file_size=len(ds_bytes),
                                sha256=dash_res.canonical_sha256,
                                validation_status="VALID",
                                acquisition_state="VALIDATED",
                                confidence_score=0.92,
                                discovery_method="INTERACTIVE_BROWSER_API",
                                raw_metadata={"artifact_type": "DYNAMIC_DASHBOARD_DATASET", "record_count": dash_res.dataset.record_count},
                            )
                except Exception as dash_err:
                    logger.debug("Dashboard JSON evaluation notice in session %s: %s", session_id, dash_err)

            unfiltered_count = len(candidates_map)

            candidates = list(candidates_map.values())
            session.record_stage(
                "PAGE_INSPECTED",
                worker_id=str(worker.ident) if worker else None,
                candidate_count=unfiltered_count,
            )
            if unfiltered_count > 0:
                session.record_stage(
                    "CANDIDATES_DISCOVERED",
                    worker_id=str(worker.ident) if worker else None,
                    candidate_count=unfiltered_count,
                )
            matching_explanation: Optional[str] = None
            rejection_reasons: List[str] = []
            requires_user_selection = False

            effective_target = session.target_publication or session.table_name
            kw_terms = [
                k.strip().lower()
                for k in re.split(r"[,;]+", session.publication_keywords or "")
                if k.strip() and len(k.strip()) >= 2
            ]

            if session.mode == "monitor_specific" and effective_target:
                scored_candidates: List[Tuple[float, DiscoveredCandidate]] = []
                _ml_fallback_allowed = bool(
                    session.target_publication
                    and isinstance(session.language_diagnostics, dict)
                    and not session.language_diagnostics.get("english_verified", True)
                )

                for cand in candidates:
                    cand_blob = f"{cand.title} {cand.document_url}".lower()
                    match_res = PublicationFamilyMatcher.match_candidate(
                        effective_target,
                        cand.title,
                        cand.document_url,
                        allow_multilingual_fallback=_ml_fallback_allowed and bool(session.target_publication) and effective_target == session.target_publication,
                        publication_keywords=session.publication_keywords,
                    )
                    if match_res.is_match and match_res.match_type == "MULTILINGUAL_MATCH":
                        if isinstance(session.language_diagnostics, dict):
                            session.language_diagnostics["multilingual_fallback_used"] = True
                    kw_hits = [kw for kw in kw_terms if kw in cand_blob] if kw_terms else []

                    if match_res.is_match:
                        score = match_res.confidence_score
                        if kw_hits:
                            score = min(1.0, score + 0.06 * min(len(kw_hits), 2))
                        if session.organization and session.organization.lower() in cand_blob:
                            score = min(1.0, score + 0.03)
                        cand.confidence_score = score
                        cand.match_reason = match_res.match_reason or f"Matched keywords: {', '.join(kw_hits)}"
                        scored_candidates.append((score, cand))
                    elif not session.target_publication and kw_hits:
                        score = min(1.0, 0.72 + 0.06 * min(len(kw_hits), 2))
                        cand.confidence_score = score
                        cand.match_reason = f"Matched keywords: {', '.join(kw_hits)}"
                        scored_candidates.append((score, cand))
                    else:
                        # Before rejecting a captured document whose title/filename is opaque (e.g. inline PDF
                        # viewer displaying a hash filename like '627af9e2...pdf'), inspect its actual metadata
                        # and extracted document text for the configured publication title.
                        _content_matched = False
                        try:
                            from services.source_destination_service import is_opaque_document_title
                            if is_opaque_document_title(cand.title, cand.document_url):
                                _cap_bytes: Optional[bytes] = None
                                _art_info = session.captured_response_artifacts.get(cand.document_url)
                                if _art_info and _art_info.get("is_valid") and _art_info.get("content_bytes"):
                                    _cap_bytes = _art_info["content_bytes"]
                                else:
                                    for _dl in session.captured_downloads:
                                        if _dl.get("url") == cand.document_url and _dl.get("is_valid") and _dl.get("content_bytes"):
                                            _cap_bytes = _dl["content_bytes"]
                                            break
                                if _cap_bytes:
                                    from services.artifact_validation_service import ArtifactValidationService
                                    _doc_match = ArtifactValidationService.match_document_content_to_target(
                                        _cap_bytes,
                                        cand.format,
                                        expected_publication=effective_target,
                                        target_table=session.table_name,
                                        source_url=cand.document_url or "",
                                    )
                                    if _doc_match.get("publication_matched"):
                                        _content_matched = True
                                        if _doc_match.get("detected_title"):
                                            cand.title = _doc_match["detected_title"]
                                        if _doc_match.get("detected_period") and not cand.publication_period:
                                            cand.publication_period = _doc_match["detected_period"]
                                            cand.reporting_period = _doc_match["detected_period"]
                                        if _doc_match.get("detected_year") and not cand.publication_year:
                                            cand.publication_year = _doc_match["detected_year"]
                                        cand.confidence_score = 0.91 if _doc_match.get("target_matched") else 0.85
                                        cand.match_reason = _doc_match.get("reason") or "Matched publication title inside document content."
                                        scored_candidates.append((cand.confidence_score, cand))
                        except Exception as _cm_err:
                            logger.debug("Captured document content match notice for %s: %s", cand.document_url, _cm_err)
                        if not _content_matched:
                            rejection_reasons.append(f"Rejected '{cand.title}': {match_res.match_reason}")

                if scored_candidates:
                    if is_latest_target(effective_target):
                        cand_dicts = []
                        cand_by_idx = {}
                        for idx, (_, c_obj) in enumerate(scored_candidates):
                            rm = c_obj.raw_metadata if isinstance(getattr(c_obj, "raw_metadata", None), dict) else {}
                            cand_by_idx[idx] = c_obj
                            cand_dicts.append({
                                "_idx": idx,
                                "title": c_obj.title,
                                "url": c_obj.document_url,
                                "document_url": c_obj.document_url,
                                "publication_date": c_obj.publication_date,
                                "date": c_obj.publication_date,
                                "last_updated": rm.get("last_updated") or rm.get("updated_at") or rm.get("as_of_date"),
                                "observation_date": rm.get("observation_date"),
                                "reporting_period": c_obj.reporting_period or c_obj.publication_period,
                                "publication_period": c_obj.publication_period,
                                "publication_year": c_obj.publication_year,
                                "page_order_index": idx,
                            })
                        l_rank = rank_latest_mode_candidates(
                            cand_dicts,
                            publication_keywords=session.publication_keywords,
                        )
                        candidates = [cand_by_idx[item["_idx"]] for item in l_rank["ranked"]] if l_rank["ranked"] else [c for _, c in scored_candidates]
                        if l_rank["selected"] and not l_rank["ambiguous"]:
                            candidates[0].is_selected = True
                            candidates[0].is_latest = True
                            requires_user_selection = False
                            matching_explanation = l_rank["reason"]
                        else:
                            requires_user_selection = True
                            matching_explanation = l_rank["reason"]
                    else:
                        from scrapers.discovery import deduplicate_candidates, select_best_candidate_with_ambiguity

                        scored_candidates.sort(
                            key=lambda x: (x[0], x[1].publication_year or 0),
                            reverse=True,
                        )
                        candidates = deduplicate_candidates([c for _, c in scored_candidates])
                        sel_cand, req_sel, sel_expl = select_best_candidate_with_ambiguity(
                            candidates, target_publication=effective_target
                        )
                        requires_user_selection = req_sel
                        matching_explanation = sel_expl
                        if sel_cand is not None:
                            sel_cand.is_selected = True
                            sel_cand.is_latest = True
                else:
                    # Fallback: compute domain-keyword overlap before giving up on unfiltered candidates
                    _qual_stop = {
                        "state", "wise", "statewise", "revised", "estimates", "estimate",
                        "provisional", "final", "actual", "actuals", "budget", "budgets",
                        "data", "table", "tables", "statement", "appendix", "report",
                        "reports", "annual", "monthly", "quarterly", "weekly", "daily",
                        "and", "of", "the", "for", "in", "on", "to", "by", "with", "from",
                    }
                    _target_clean = re.sub(r"\([^)]*\)", " ", effective_target.lower())
                    _target_clean = re.sub(r"[^a-z0-9]+", " ", _target_clean)
                    _domain_tokens = [
                        w for w in _target_clean.split()
                        if len(w) >= 3 and not w.isdigit() and w not in _qual_stop
                    ]
                    domain_scored: List[Tuple[float, DiscoveredCandidate]] = []
                    non_rejected: List[DiscoveredCandidate] = []
                    for cand in candidates:
                        m_chk = PublicationFamilyMatcher.match_candidate(effective_target, cand.title, cand.document_url)
                        if m_chk.match_type in ("ADMINISTRATIVE", "LANGUAGE_MISMATCH", "CONFLICT"):
                            continue
                        non_rejected.append(cand)
                        if _domain_tokens:
                            blob = re.sub(r"[^a-z0-9]+", " ", f"{cand.title} {cand.document_url}".lower())
                            blob_words = set(blob.split())
                            hits = [tk for tk in _domain_tokens if tk in blob_words]
                            if hits and (len(hits) == len(_domain_tokens) or len(hits) >= 2):
                                ratio = len(hits) / max(1, len(_domain_tokens))
                                fmt_bonus = 0.03 if (cand.format or "").upper() in ("XLSX", "CSV") else 0.0
                                sc = min(0.95, 0.72 + 0.18 * ratio + fmt_bonus)
                                cand.confidence_score = sc
                                cand.match_reason = f"Matched core domain keywords: {', '.join(hits)}"
                                domain_scored.append((sc, cand))

                    if domain_scored:
                        domain_scored.sort(
                            key=lambda x: (x[0], x[1].publication_year or 0),
                            reverse=True,
                        )
                        candidates = [c for _, c in domain_scored]
                        distinct_titles = {
                            re.sub(r"\b\d+\s*kb\b", "", c.title.lower()).strip()
                            for c in candidates
                        }
                        if len(distinct_titles) == 1 or (
                            len(candidates) >= 2 and candidates[0].confidence_score - candidates[1].confidence_score >= 0.03
                        ):
                            candidates[0].is_selected = True
                            candidates[0].is_latest = True
                            requires_user_selection = False
                            matching_explanation = (
                                f"Matched '{candidates[0].title}' via core domain keywords for '{effective_target}'."
                            )
                        else:
                            requires_user_selection = True
                            matching_explanation = (
                                f"Found {len(candidates)} candidate documents matching core keywords for '{effective_target}'. Select one to acquire."
                            )
                    elif non_rejected and not (session.target_publication and not is_latest_target(session.target_publication)):
                        candidates = non_rejected[:25]
                        requires_user_selection = True
                        matching_explanation = (
                            f"No automatic match for '{effective_target}', but {len(non_rejected)} document(s) were discovered on this page. Select a candidate or navigate in the visible browser."
                        )
                    else:
                        candidates = []
                        matching_explanation = (
                            f"NO_VALID_CANDIDATE: No candidate document on current page matched '{effective_target}'."
                        )
            elif candidates:
                if len(candidates) == 1:
                    candidates[0].is_selected = True
                    candidates[0].is_latest = True
                    requires_user_selection = False
                    matching_explanation = f"Found single publication document '{candidates[0].title}'."
                else:
                    requires_user_selection = True
                    matching_explanation = f"Discovered {len(candidates)} publication documents. Select one to acquire and validate."
            else:
                matching_explanation = "No downloadable publication links discovered on the current page yet. Navigate to a publications or reports listing page in the visible browser."

            dur_ms = int((time.perf_counter() - start_t) * 1000)
            session.inspection_count += 1
            session.last_inspected_url = session.current_url
            session.last_navigation_url = session.current_url
            session.last_inspected_epoch = session.navigation_epoch
            session.last_inspection_at = now_utc()
            session.resume_requested = False
            session.requires_user_selection = requires_user_selection
            if has_challenge:
                session.set_waiting_for_user(
                    "VERIFICATION_REQUIRED",
                    "Complete the verification challenge in the visible browser; inspection will resume automatically.",
                )
            else:
                session.clear_waiting_state()
                session.status = InteractiveSessionState.ACTIVE.value
            session.last_error = None
            session.discovered_candidates = candidates
            session.matching_explanation = matching_explanation
            session.rejection_reasons = rejection_reasons

            if candidates:
                session.inspection_diagnostic = (
                    "ARTIFACT_VALIDATED"
                    if (candidates[0].validation_status == "VALID" and candidates[0].sha256)
                    else "CANDIDATE_FOUND"
                )
            elif (
                has_pdf_viewer
                or any(
                    "opendocument" in (r.get("url") or "").lower() or "webiview" in (r.get("url") or "").lower()
                    for r in session.captured_network_responses
                )
                or (
                    auto_acquire
                    and (session.target_publication or session.table_name)
                    and (
                        "data.rbi.org.in/dbie" in (session.current_url or session.initial_url or "").lower()
                        or "data.rbi.org.in/boe" in (session.current_url or session.initial_url or "").lower()
                    )
                )
            ):
                # Attempt automated Export-button acquisition (navigating report hierarchy if needed)
                exported_cand: Optional[DiscoveredCandidate] = None
                if auto_acquire:
                    try:
                        from types import SimpleNamespace
                        from scrapers.adapters.report_viewer_adapter import (
                            InteractiveReportViewerAdapter,
                            ReportViewerExportHelper,
                        )

                        def try_viewer_export(w: InteractiveSessionWorker) -> Dict[str, Any]:
                            if not w.page or w.page.is_closed():
                                return {"success": False}

                            pages_to_check = list(w.context.pages) if w.context else [w.page]
                            viewer_pg = None
                            v_fr = None
                            for pg_c in reversed(pages_to_check):
                                if pg_c.is_closed():
                                    continue
                                fr_c = ReportViewerExportHelper.detect_viewer_frame(pg_c)
                                if fr_c is not None:
                                    viewer_pg = pg_c
                                    v_fr = fr_c
                                    break

                            if v_fr is None and session.target_publication:
                                eff_t = (session.target_publication or "").strip()
                                kw_s = (session.publication_keywords or "").strip()
                                cur_u = session.current_url or session.initial_url or ""
                                d_src = SimpleNamespace(source_url=cur_u, organization=session.organization or "Reserve Bank of India")
                                d_tbl = SimpleNamespace(
                                    table_name="",
                                    publication_target=eff_t,
                                    publication_title=eff_t,
                                    publication_keywords=kw_s,
                                    monitoring_endpoint_url=cur_u,
                                )
                                rv_adapter = InteractiveReportViewerAdapter(d_src, hbs_table=d_tbl, target_url=cur_u)
                                if "data.rbi.org.in/dbie" in cur_u.lower():
                                    try:
                                        w.page.locator("span.repNameLink, table a, [role='link']").first.wait_for(state="visible", timeout=15000)
                                    except Exception:
                                        pass
                                pre_count = len(w.context.pages) if w.context else 1
                                sel_rep, _ = rv_adapter._select_matching_report(w.page, eff_t)
                                visited_rv: set = set()
                                for _d in range(4):
                                    if sel_rep:
                                        break
                                    clicked = rv_adapter._navigate_dbie_hierarchy_step(
                                        page=w.page,
                                        target_title=eff_t,
                                        table_name="",
                                        keywords=kw_s,
                                        visited_labels=visited_rv,
                                    )
                                    if not clicked:
                                        break
                                    sel_rep, _ = rv_adapter._select_matching_report(w.page, eff_t)

                                if not sel_rep:
                                    if getattr(rv_adapter, "_ambiguous_candidates", None):
                                        amb_list = ", ".join(rv_adapter._ambiguous_candidates[:4])
                                        return {
                                            "success": False,
                                            "error": f"Multiple plausible publications matched '{eff_t}': {amb_list}.",
                                            "reason": "AMBIGUOUS_CANDIDATES",
                                        }
                                    return {
                                        "success": False,
                                        "error": f"No matching report found for '{eff_t}' on the source page.",
                                        "reason": "TARGET_NOT_FOUND",
                                    }

                                if sel_rep:
                                    target_pg = w.page
                                    for _ in range(25):
                                        cur_pages = [p for p in (w.context.pages if w.context else [w.page]) if not p.is_closed()]
                                        if len(cur_pages) > pre_count:
                                            target_pg = cur_pages[-1]
                                            break
                                        w.page.wait_for_timeout(500)
                                    v_fr = ReportViewerExportHelper.wait_for_viewer_ready(target_pg, timeout_seconds=25.0)
                                    if v_fr is not None:
                                        viewer_pg = target_pg
                                    else:
                                        return {
                                            "success": False,
                                            "error": f"Timed out waiting for the report viewer to load for '{sel_rep}'.",
                                            "reason": "VIEWER_NOT_READY",
                                        }

                            if v_fr is None or viewer_pg is None:
                                return {
                                    "success": False,
                                    "error": "Timed out waiting for the report viewer to load.",
                                    "reason": "VIEWER_NOT_READY",
                                }
                            ReportViewerExportHelper.inspect_and_select_latest_period_filter(v_fr, viewer_pg)
                            exp_out = ReportViewerExportHelper.execute_export_and_capture(
                                page=viewer_pg,
                                viewer_frame=v_fr,
                                preferred_format="XLSX",
                                timeout_ms=30000,
                            )
                            if not exp_out.get("success"):
                                v_fr_retry, _ = ReportViewerExportHelper.wait_for_viewer_ready_with_status(viewer_pg, timeout_seconds=10.0)
                                if v_fr_retry is not None:
                                    exp_out = ReportViewerExportHelper.execute_export_and_capture(
                                        page=viewer_pg,
                                        viewer_frame=v_fr_retry,
                                        preferred_format="XLSX",
                                        timeout_ms=30000,
                                    )
                            return exp_out

                        exp_res = worker.submit(try_viewer_export, timeout=90.0)
                        if exp_res and not exp_res.get("success"):
                            rv_err = str(exp_res.get("error") or "")
                            rv_reason = str(exp_res.get("reason") or "")
                            if rv_reason:
                                session.failure_reason = rv_reason
                            if rv_err:
                                session.last_error = rv_err
                                if not session.failure_reason:
                                    session.failure_reason = rv_err
                        if exp_res and exp_res.get("success") and exp_res.get("sha256"):
                            from services.artifact_validation_service import ArtifactValidationService
                            sha_v = exp_res["sha256"]
                            fn_v = exp_res.get("filename") or "exported_report.xlsx"
                            art_v = exp_res.get("artifact_type") or "XLSX"
                            fsize_v = exp_res.get("file_size") or 0
                            raw_b_v = exp_res.get("raw_bytes")
                            ds_v = (
                                ArtifactValidationService.inspect_tabular_dataset(raw_b_v, art_v)
                                if raw_b_v
                                else None
                            )
                            dl_u_v = str(exp_res.get("download_url") or "")
                            persisted_u = (
                                session.initial_url or session.current_url
                                if (not dl_u_v or dl_u_v.startswith("blob:") or "token=" in dl_u_v.lower())
                                else dl_u_v
                            )
                            p_per, p_sy, p_ey = parse_period_and_years(fn_v, persisted_u)
                            if ds_v and ds_v.is_complete and ds_v.max_period:
                                p_per = ds_v.max_period
                            eff_yr_v = (ds_v.latest_year if ds_v and ds_v.latest_year else None) or p_ey or p_sy
                            if ds_v is not None and not ds_v.is_complete:
                                exported_cand = None
                            else:
                                if raw_b_v:
                                    session.captured_response_artifacts[persisted_u] = {
                                        "id": f"rv-{sha_v[:10]}",
                                        "url": persisted_u,
                                        "filename": fn_v,
                                        "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if art_v == "XLSX" else "application/pdf",
                                        "file_size": fsize_v,
                                        "sha256": sha_v,
                                        "artifact_type": art_v,
                                        "is_valid": True,
                                        "error": None,
                                        "content_bytes": raw_b_v,
                                        "timestamp": now_utc().isoformat(),
                                    }
                                exported_cand = DiscoveredCandidate(
                                    id=f"cand-rv-{sha_v[:10]}",
                                    title=sanitize_text(session.target_publication or session.page_title or fn_v) or fn_v,
                                    document_url=persisted_u,
                                    source_page_url=session.current_url,
                                    format=art_v,
                                    publication_year=eff_yr_v,
                                    publication_period=p_per,
                                    reporting_period=p_per,
                                    file_size=fsize_v,
                                    sha256=sha_v,
                                    is_selected=True,
                                    is_latest=True,
                                    validation_status="VALID",
                                    validation_message=f"Exported and validated {art_v} ({fsize_v} bytes, SHA-256 computed)",
                                    confidence_score=0.96,
                                    discovery_method="INTERACTIVE_REPORT_VIEWER",
                                    acquisition_method="INTERACTIVE_BROWSER",
                                )
                    except Exception as rv_err:
                        logger.debug("Report viewer auto-export notice: %s", rv_err)

                if exported_cand is not None:
                    candidates = [exported_cand]
                    session.discovered_candidates = candidates
                    requires_user_selection = False
                    session.inspection_diagnostic = "ARTIFACT_VALIDATED"
                    matching_explanation = (
                        f"Automatically exported and validated '{exported_cand.title}' ({exported_cand.format}, SHA-256 ready)."
                    )
                    session.matching_explanation = matching_explanation
                else:
                    session.inspection_diagnostic = "VIEWER_DETECTED_ARTIFACT_UNAVAILABLE"
                    matching_explanation = (
                        "Document viewer detected, but downloadable artifact is not yet available. "
                        "Use the viewer's Export / Download button (PDF/Excel/CSV) in the visible browser; "
                        "automatic inspection will capture and validate the download."
                    )
                    session.matching_explanation = matching_explanation
            elif unfiltered_count > 0:
                session.inspection_diagnostic = "CANDIDATE_MISMATCH"
            else:
                if not dom_res.get("dom_error"):
                    session.inspection_diagnostic = "NO_PUBLICATION_LINK"

            session.workflow_stage = (
                "CANDIDATE_SELECTED"
                if (candidates and not requires_user_selection)
                else ("CANDIDATES_DISCOVERED" if candidates else "WAITING_FOR_NAVIGATION")
            )
            session.touch()

            session.diagnostics.append({
                "stage": "PAGE_INSPECTION",
                "status": "SUCCESS" if candidates else "UNRESOLVED",
                "duration_ms": dur_ms,
                "category": "SUCCESS" if candidates else "NO_PUBLICATIONS_FOUND",
                "classification": "SUCCESS" if candidates else "DISCOVERY_FAILED",
                "url": session.current_url,
                "remarks": matching_explanation or f"Discovered {len(candidates)} document candidate(s) on current page.",
                "details": {
                    "current_url": session.current_url,
                    "candidates_count": len(candidates),
                    "downloads_count": len(session.captured_downloads),
                    "inspection_count": session.inspection_count,
                    "requires_user_selection": requires_user_selection,
                },
            })

            proposed_config: Optional[Dict[str, Any]] = None
            top_cand = candidates[0] if candidates else None

            if top_cand:
                num = "PUB-" + str(abs(hash(session.current_url + top_cand.title)) % 90000 + 10000)
                proposed_config = {
                    "table_number": num,
                    "table_name": session.table_name or session.target_publication or top_cand.title,
                    "organization": session.organization or session.page_title or urlparse(session.current_url).netloc,
                    "source_url": session.initial_url or session.current_url,
                    "monitoring_endpoint_url": top_cand.document_url,
                    "publication_target": session.target_publication or top_cand.title,
                    "publication_keywords": session.publication_keywords or "",
                    "publication_section": top_cand.section or None,
                    "access_method": "INTERACTIVE_BROWSER",
                    "publication_type": top_cand.format,
                    "frequency": "MONTHLY",
                    "active": True,
                    "confidence_score": top_cand.confidence_score,
                }
            session.proposed_configuration = proposed_config
            session.record_stage(
                "CANDIDATES_RANKED",
                worker_id=str(worker.ident) if worker else None,
                candidate_count=len(candidates),
            )
            if top_cand and not requires_user_selection:
                session.record_stage(
                    "CANDIDATE_SELECTED",
                    worker_id=str(worker.ident) if worker else None,
                    candidate_count=len(candidates),
                    remarks=top_cand.document_url,
                )
        finally:
            session._inspect_lock.release()

        # Automatically acquire, validate, and hash unambiguous selected candidate(s) AFTER releasing _inspect_lock
        if auto_acquire and candidates and not requires_user_selection:
            # If top candidates include DETAIL_PAGE links, resolve the first reachable detail page
            detail_cands = [c for c in candidates[:3] if (c.format or "").upper() == "DETAIL_PAGE"]
            if detail_cands and worker and self._is_worker_live(worker):
                for dc in detail_cands:
                    try:
                        def _goto_det(w: InteractiveSessionWorker, _u: str = dc.document_url) -> bool:
                            if not w.page or w.page.is_closed():
                                return False
                            w.page.goto(_u, wait_until="domcontentloaded", timeout=20000)
                            try:
                                w.page.wait_for_selector("a[href*='.pdf'], a[href*='.xlsx'], a[href*='.csv']", timeout=8000)
                            except Exception:
                                w.page.wait_for_timeout(1500)
                            return True

                        if worker.submit(_goto_det, timeout=28.0):
                            parent_cands = list(candidates)
                            orig_mode = session.mode
                            session.mode = "discover_all"
                            try:
                                det_insp = self.inspect_current_page(session_id, auto_acquire=False)
                            finally:
                                session.mode = orig_mode
                            resolved = [
                                c for c in session.discovered_candidates
                                if (c.format or "").upper() != "DETAIL_PAGE"
                            ]
                            if resolved:
                                candidates = resolved
                                top_cand = candidates[0]
                                session.discovered_candidates = candidates
                                break
                            else:
                                session.discovered_candidates = parent_cands
                    except Exception as det_exc:
                        logger.debug("Detail-page auto-follow notice (%s): %s", dc.document_url, det_exc)

            # Bounded acquisition across top 3 ranked non-DETAIL_PAGE candidates
            acquired_any = False
            for cand_try in [c for c in candidates if (c.format or "").upper() != "DETAIL_PAGE"][:3]:
                if cand_try.validation_status == "VALID" and cand_try.sha256:
                    cand_try.is_selected = True
                    top_cand = cand_try
                    acquired_any = True
                    break
                try:
                    session.workflow_stage = "ACQUISITION_STARTED"
                    session.record_stage(
                        "ACQUISITION_STARTED",
                        worker_id=str(worker.ident) if worker else None,
                        candidate_count=len(candidates),
                        remarks=cand_try.document_url,
                    )
                    val_res = self.validate_candidate(session_id, cand_try.document_url, cand_try.title)
                    if val_res.get("file_size"):
                        session.record_stage(
                            "ARTIFACT_ACQUIRED",
                            worker_id=str(worker.ident) if worker else None,
                            candidate_count=len(candidates),
                            remarks=f"bytes={val_res.get('file_size')}",
                        )
                    if val_res.get("valid") and val_res.get("sha256"):
                        session.record_stage(
                            "ARTIFACT_VALIDATED",
                            worker_id=str(worker.ident) if worker else None,
                            candidate_count=len(candidates),
                        )
                        session.record_stage(
                            "SHA256_GENERATED",
                            worker_id=str(worker.ident) if worker else None,
                            candidate_count=len(candidates),
                            remarks=f"sha256={val_res.get('sha256')[:12]}...",
                        )
                        for c_all in candidates:
                            c_all.is_selected = (c_all is cand_try)
                        top_cand = cand_try
                        cand_try.is_selected = True
                        cand_try.file_size = val_res.get("file_size")
                        cand_try.sha256 = val_res.get("sha256")
                        if val_res.get("artifact_type") and val_res.get("artifact_type") != "UNKNOWN":
                            cand_try.format = val_res["artifact_type"]
                        if val_res.get("reporting_period") and not cand_try.reporting_period:
                            cand_try.reporting_period = val_res["reporting_period"]
                            cand_try.publication_period = cand_try.publication_period or val_res["reporting_period"]
                        if val_res.get("publication_year") and not cand_try.publication_year:
                            cand_try.publication_year = val_res["publication_year"]
                        cand_try.acquisition_method = "INTERACTIVE_BROWSER"
                        cand_try.validation_status = "VALID"
                        cand_try.validation_message = (
                            f"Validated {cand_try.format} artifact ({cand_try.file_size} bytes, SHA-256 computed)"
                        )
                        session.inspection_diagnostic = "ARTIFACT_VALIDATED"
                        session.last_inspection_status = "ARTIFACT_VALIDATED"
                        session.workflow_stage = "RESULT_RETURNED"
                        session.record_stage(
                            "RESULT_RETURNED",
                            worker_id=str(worker.ident) if worker else None,
                            candidate_count=len(candidates),
                        )
                        acquired_any = True
                        break
                    else:
                        cand_try.validation_status = (
                            "ACCESS_RESTRICTED" if val_res.get("http_status") == 403 else "INVALID"
                        )
                        cand_try.sha256 = None
                        cand_try.validation_message = val_res.get("error") or "Document validation failed."
                except Exception as val_exc:
                    logger.debug("Auto-acquire notice for candidate %s in session %s: %s", cand_try.document_url, session_id, val_exc)
            if not acquired_any:
                session.workflow_stage = "CANDIDATES_DISCOVERED"
        elif candidates and top_cand and not requires_user_selection and top_cand.validation_status == "VALID" and top_cand.sha256:
            session.workflow_stage = "WAITING_FOR_CONFIRMATION"

        return {
            "session_id": session.session_id,
            "status": session.status,
            "current_url": session.current_url,
            "page_title": session.page_title,
            "candidates_found": len(candidates),
            "candidates": [c.to_dict() for c in candidates],
            "selected_candidate": (top_cand.to_dict() if (top_cand and not requires_user_selection) else None),
            "requires_user_selection": requires_user_selection,
            "workflow_stage": session.workflow_stage,
            "proposed_configuration": session.proposed_configuration,
            "diagnostics": session.diagnostics,
            "matching_explanation": matching_explanation,
            "rejection_reasons": rejection_reasons,
            "last_activity_at": session.last_activity_at.isoformat(),
            "last_inspection_at": session.last_inspection_at.isoformat() if session.last_inspection_at else None,
            "inspection_diagnostic": session.inspection_diagnostic,
            "inspection_count": session.inspection_count,
        }

    def validate_candidate(
        self,
        session_id: str,
        candidate_url: str,
        candidate_title: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Validate candidate document artifact using browser session context or HTTP fallback."""
        session = self.get_session(session_id)
        if not session:
            raise InteractiveSessionError(
                f"Session '{session_id}' not found.",
                status_code=404,
                session_status="NOT_FOUND",
                failure_reason="SESSION_NOT_FOUND",
            )

        if self._check_and_mark_expired(session):
            raise InteractiveSessionError(
                session.last_error or f"Session '{session_id}' has expired.",
                status_code=410,
                session_status=InteractiveSessionState.EXPIRED.value,
                failure_reason="SESSION_EXPIRED",
            )

        if session.status in (
            InteractiveSessionState.CLOSED.value,
            InteractiveSessionState.EXPIRED.value,
            InteractiveSessionState.FAILED.value,
        ):
            raise InteractiveSessionError(
                f"Browser session '{session_id}' is {session.status} ({session.failure_reason or 'inactive'}). Please start a new session or use direct URL validation.",
                status_code=409 if session.status == InteractiveSessionState.CLOSED.value else (410 if session.status == InteractiveSessionState.EXPIRED.value else 422),
                session_status=session.status,
                failure_reason=session.failure_reason,
            )

        session.touch()

        url_to_validate = candidate_url[5:] if candidate_url.lower().startswith("blob:") else candidate_url
        is_safe, sec_err = validate_safe_url(url_to_validate, resolve_dns=session.resolve_dns)
        if not is_safe:
            return {
                "valid": False,
                "error": f"Security validation rejected URL: {sec_err}",
                "file_size": 0,
                "sha256": None,
                "artifact_type": "UNKNOWN",
            }

        cand_period, cand_sy, cand_ey = parse_period_and_years(candidate_title or "", candidate_url)
        cand_year = cand_ey or cand_sy

        # Check if already captured & validated in memory from browser downloads
        for dl in session.captured_downloads:
            if dl.get("url") == candidate_url and dl.get("sha256"):
                return {
                    "valid": dl.get("is_valid", False),
                    "candidate_id": dl.get("id"),
                    "error": dl.get("error"),
                    "acquisition_state": "VALIDATED" if dl.get("is_valid") else "FAILED",
                    "acquisition_status": "BROWSER_FALLBACK_SUCCESS" if dl.get("is_valid") else "VALIDATION_FAILED",
                    "file_size": dl.get("file_size", 0),
                    "sha256": dl.get("sha256"),
                    "artifact_type": dl.get("artifact_type", "UNKNOWN"),
                    "reporting_period": cand_period,
                    "publication_year": cand_year,
                    "successful_method": "INTERACTIVE_BROWSER_DOWNLOAD",
                    "content_bytes": dl.get("content_bytes"),
                }

        # Check if already captured & validated in memory from browser network response
        art_resp = session.captured_response_artifacts.get(candidate_url)
        if art_resp and art_resp.get("sha256") and art_resp.get("is_valid"):
            return {
                "valid": True,
                "candidate_id": art_resp.get("id"),
                "error": None,
                "acquisition_state": "VALIDATED",
                "acquisition_status": "BROWSER_FALLBACK_SUCCESS",
                "file_size": art_resp.get("file_size", 0),
                "sha256": art_resp.get("sha256"),
                "artifact_type": art_resp.get("artifact_type", "UNKNOWN"),
                "content_type": art_resp.get("content_type"),
                "reporting_period": cand_period,
                "publication_year": cand_year,
                "successful_method": "INTERACTIVE_BROWSER_NETWORK",
                "content_bytes": art_resp.get("content_bytes"),
            }

        # Fetch artifact using the browser's context ONLY when worker, browser, context, and page are open
        worker = self._workers.get(session_id)
        if (
            self._is_worker_live(worker)
            and session.status in (
                InteractiveSessionState.ACTIVE.value,
                InteractiveSessionState.INSPECTING.value,
                InteractiveSessionState.WAITING_FOR_USER.value,
            )
        ):
            def fetch_via_browser_context(w: InteractiveSessionWorker) -> Tuple[Optional[bytes], Optional[str], Optional[int]]:
                if not w.browser or not w.browser.is_connected() or not w.context:
                    return None, None, None
                # 1. First attempt context.request.get which natively streams binary without JS bridge serialization overhead
                try:
                    resp = w.context.request.get(candidate_url, timeout=30000)
                    if resp.status == 200:
                        ct = resp.headers.get("content-type", "")
                        return resp.body(), ct, 200
                    if resp.status == 403:
                        return None, None, 403
                except Exception as req_err:
                    logger.debug("w.context.request.get failed for %s: %s", candidate_url, req_err)

                # 2. In-page fetch fallback with base64 chunking (only if page is open)
                if w.page and not w.page.is_closed():
                    js_fetch = """
                    async (targetUrl) => {
                        try {
                            const resp = await fetch(targetUrl);
                            const ct = resp.headers.get('content-type') || '';
                            if (!resp.ok) {
                                return { status: resp.status, content_type: ct, b64: null };
                            }
                            const buf = await resp.arrayBuffer();
                            const bytes = new Uint8Array(buf);
                            let binary = '';
                            const chunk = 32768;
                            for (let i = 0; i < bytes.length; i += chunk) {
                                binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
                            }
                            return {
                                status: resp.status,
                                content_type: ct,
                                b64: btoa(binary)
                            };
                        } catch (e) {
                            return { status: 0, content_type: '', b64: null, error: String(e) };
                        }
                    }
                    """
                    try:
                        res = w.page.evaluate(js_fetch, candidate_url)
                        if res and res.get("status") == 200 and res.get("b64"):
                            import base64
                            return base64.b64decode(res["b64"]), res.get("content_type", ""), 200
                    except Exception as eval_err:
                        logger.debug("w.page.evaluate fetch failed for %s: %s", candidate_url, eval_err)

                # 3. Chromium native browser download fallback (handles large PDFs and OS-trusted AIA certs)
                if w.page and not w.page.is_closed():
                    try:
                        import tempfile
                        with w.page.expect_download(timeout=85000) as dl_info:
                            w.page.evaluate(
                                """(u) => {
                                    const a = document.createElement('a');
                                    a.href = u;
                                    a.setAttribute('download', '');
                                    a.style.display = 'none';
                                    document.body.appendChild(a);
                                    a.click();
                                    setTimeout(() => a.remove(), 500);
                                }""",
                                candidate_url,
                            )
                        dl = dl_info.value
                        with tempfile.TemporaryDirectory() as tmp_dl_dir:
                            tmp_path = os.path.join(tmp_dl_dir, dl.suggested_filename or "downloaded_artifact")
                            dl.save_as(tmp_path)
                            with open(tmp_path, "rb") as f_dl:
                                dl_bytes = f_dl.read()
                        if dl_bytes:
                            fn_low = (dl.suggested_filename or candidate_url).lower()
                            ct_guess = (
                                "application/pdf"
                                if fn_low.endswith(".pdf") or dl_bytes.lstrip()[:16].startswith(b"%PDF-")
                                else "application/octet-stream"
                            )
                            return dl_bytes, ct_guess, 200
                    except Exception as dl_err:
                        logger.debug("Chromium expect_download failed for %s: %s", candidate_url, dl_err)

                return None, None, None

            try:
                content_bytes, ct, st = worker.submit(fetch_via_browser_context, timeout=95.0)
                if st == 403:
                    return {
                        "valid": False,
                        "error": f"HTTP 403 Access Restricted for document URL {candidate_url}. Use browser download or manual file upload.",
                        "http_status": 403,
                        "classification": "ACCESS_RESTRICTED",
                        "file_size": 0,
                        "sha256": None,
                        "artifact_type": "UNKNOWN",
                    }
                if content_bytes and len(content_bytes) > 0:
                    if len(content_bytes) > MAX_DOCUMENT_SIZE_BYTES:
                        return {
                            "valid": False,
                            "error": f"Document file size ({len(content_bytes)} bytes) exceeds maximum limit (100 MB).",
                            "file_size": len(content_bytes),
                            "sha256": None,
                            "artifact_type": "UNKNOWN",
                        }

                    fn = os.path.basename(urlparse(candidate_url).path)
                    from services.artifact_validation_service import ArtifactValidationService

                    integrity_res = ArtifactValidationService.verify_acquisition_integrity(
                        content_bytes,
                        mime_type=ct,
                        filename=fn,
                        http_status=st or 200,
                        expected_title=session.target_publication or session.table_name,
                        candidate_title=candidate_title,
                        source_url=candidate_url,
                        acquisition_method="INTERACTIVE_BROWSER",
                    )
                    is_valid = integrity_res.valid
                    art_t = integrity_res.detected_format
                    err_msg = integrity_res.error
                    sha = integrity_res.sha256 if is_valid else None

                    # Update session candidate if present
                    new_acq_state = "VALIDATED" if is_valid else "INVALID_ARTIFACT"
                    session.workflow_stage = "READY_FOR_BASELINE" if is_valid else "INVALID_ARTIFACT"
                    for c in session.discovered_candidates:
                        if c.document_url == candidate_url:
                            c.file_size = len(content_bytes)
                            c.sha256 = sha
                            c.acquisition_state = new_acq_state
                            c.validation_status = "VALID" if is_valid else "INVALID"
                            c.validation_message = err_msg or f"Validated {art_t} artifact"

                    return {
                        "valid": is_valid,
                        "error": err_msg,
                        "classification": "SUCCESS" if is_valid else "VALIDATION_FAILED",
                        "acquisition_status": "BROWSER_FALLBACK_SUCCESS" if is_valid else "VALIDATION_FAILED",
                        "acquisition_state": new_acq_state,
                        "attempted_methods": ["INTERACTIVE_BROWSER_CONTEXT"],
                        "successful_method": "INTERACTIVE_BROWSER" if is_valid else None,
                        "file_size": len(content_bytes),
                        "sha256": sha,
                        "artifact_type": art_t,
                        "content_type": ct,
                        "reporting_period": cand_period,
                        "publication_year": cand_year,
                        "content_bytes": content_bytes if is_valid else None,
                    }
            except Exception as b_exc:
                logger.debug("Browser context download failed in session %s: %s", session_id, b_exc)

        # Fallback to OnboardingService HTTP streaming download (no recursive browser fallback)
        from services.onboarding_service import OnboardingService

        res = OnboardingService.validate_candidate_document(
            candidate_url=candidate_url,
            candidate_title=candidate_title,
            timeout_seconds=20,
            resolve_dns=session.resolve_dns,
            allow_browser_fallback=False,
            retain_bytes=True,
        )
        if "reporting_period" not in res:
            res["reporting_period"] = cand_period
        if "publication_year" not in res:
            res["publication_year"] = cand_year

        for c in session.discovered_candidates:
            if c.document_url == candidate_url:
                c.file_size = res.get("file_size")
                c.sha256 = res.get("sha256")
                val_cls = res.get("classification")
                if res.get("valid"):
                    c.validation_status = "VALID"
                    c.acquisition_state = "VALIDATED"
                elif val_cls in ("SSL_CERTIFICATE_FAILURE", "ACCESS_RESTRICTED"):
                    c.validation_status = val_cls
                    c.acquisition_state = "FAILED"
                else:
                    c.validation_status = "INVALID"
                    c.acquisition_state = "FAILED"
                c.validation_message = res.get("error") or f"Validated {res.get('artifact_type')} artifact"

        return res

    def _try_upag_browser_acquisition(
        self,
        session: InteractiveBrowserSession,
        worker: Optional[InteractiveSessionWorker],
        url: str,
        keep_session_open: bool,
        keep_session_open_on_success: bool,
    ) -> Optional[Dict[str, Any]]:
        """Execute UPAg filter-driven browser acquisition inside an active interactive session."""
        from types import SimpleNamespace
        from database.models import DiscoveryStageStatus
        from scrapers.adapters.upag_adapter import UPAgDiscoveryAdapter, is_supported_upag_crop

        target_url = session.current_url or url
        if not UPAgDiscoveryAdapter.can_handle(target_url) or not worker:
            return None

        session_id = session.session_id
        dummy_src = SimpleNamespace(
            source_url=target_url,
            organization=session.organization or "Unified Portal for Agricultural Statistics",
        )
        dummy_tbl = SimpleNamespace(
            table_name=session.table_name or session.target_publication or "",
            publication_target=session.target_publication or "",
            monitoring_endpoint_url=target_url,
            dashboard_parameters=session.dashboard_parameters,
            reporting_period=session.reporting_period,
            publication_keywords=session.publication_keywords,
        )
        adapter = UPAgDiscoveryAdapter(dummy_src, hbs_table=dummy_tbl, target_url=target_url)
        filters = adapter.resolve_filters()

        if not is_supported_upag_crop(filters.crop):
            err_msg = (
                f"UNSUPPORTED_DATASET: Crop/dataset {filters.crop!r} is not available in the "
                "UPAg Area & Productivity dashboard crop selector."
            )
            session.diagnostics.append({
                "stage": "UPAG_BROWSER_FILTER_VALIDATION",
                "status": "FAILED",
                "duration_ms": 0,
                "category": "UNSUPPORTED_FILTER_COMBINATION",
                "remarks": err_msg,
            })
            if keep_session_open and session_id in self._workers:
                session.status = InteractiveSessionState.ACTIVE.value
                return None
            session.status = InteractiveSessionState.FAILED.value
            session.failure_reason = "UNSUPPORTED_FILTER_COMBINATION"
            session.last_error = err_msg
            self.close_session(session_id)
            returned_sid = None
            return {
                "success": False,
                "status": DiscoveryStageStatus.MONITORING_FAILED.value,
                "error": err_msg,
                "session_id": returned_sid,
                "session_status": session.status,
                "failure_reason": session.failure_reason,
                "last_activity_at": session.last_activity_at.isoformat(),
                "selected_candidate": None,
                "candidates": [],
                "raw_content": None,
                "sha256": None,
                "reporting_period": None,
                "source_date": None,
                "diagnostics": session.diagnostics,
            }

        start_t = time.perf_counter()
        session.status = InteractiveSessionState.INSPECTING.value
        session.workflow_stage = "UPAG_DASHBOARD_ACQUISITION"

        def run_upag_dl(w: InteractiveSessionWorker) -> Tuple[Optional[bytes], str, Optional[str], Optional[str]]:
            if not w.page or w.page.is_closed():
                return None, "Area_Productivity_map.csv", "PAGE_CLOSED", "Browser page was closed."
            return UPAgDiscoveryAdapter.acquire_from_playwright_page(w.page, filters=filters, target_url=target_url)

        try:
            raw_bytes, filename, err_status, err_remark = worker.submit(run_upag_dl, timeout=75.0)
        except Exception as exc:
            raw_bytes, filename, err_status, err_remark = None, "Area_Productivity_map.csv", "BROWSER_REQUIRED", str(exc)

        dur_ms = int((time.perf_counter() - start_t) * 1000)

        if raw_bytes and not err_status:
            try:
                disc_res = adapter._build_success_result(
                    raw_bytes=raw_bytes,
                    filters=filters,
                    method_name="DASHBOARD_DOWNLOAD_CONTROL",
                    content_format="CSV",
                    filename=filename,
                    source_url=target_url,
                )
            except ValueError as val_err:
                err_status = "VALIDATION_FAILED"
                err_remark = f"UPAg browser dataset validation failed: {val_err}"
                disc_res = None
        else:
            disc_res = None

        if disc_res and disc_res.success and disc_res.selected_candidate:
            sel = disc_res.selected_candidate
            cand = DiscoveredCandidate(
                id="upag_browser_1",
                title=sel.get("title") or f"UPAg Area & Productivity - {filters.crop}",
                document_url=sel.get("document_url") or target_url,
                source_page_url=target_url,
                format="CSV",
                publication_year=sel.get("year"),
                publication_period=sel.get("period"),
                reporting_period=str(sel.get("period") or ""),
                file_size=sel.get("file_size") or len(raw_bytes or b""),
                sha256=sel.get("content_hash") or sel.get("file_hash"),
                validation_status="VALID",
                acquisition_state="VALIDATED",
                confidence_score=1.0,
                is_selected=True,
                is_latest=True,
                discovery_method="ADAPTER_DASHBOARD_DOWNLOAD_CONTROL",
                acquisition_method="BROWSER",
                validation_message=disc_res.remarks,
                raw_metadata={
                    "file_hash": sel.get("file_hash"),
                    "content_hash": sel.get("content_hash"),
                    "effective_filters": sel.get("effective_filters"),
                    "record_count": sel.get("record_count"),
                    "unique_states_count": sel.get("unique_states_count"),
                    "geographic_coverage": sel.get("geographic_coverage"),
                    "source_label": sel.get("source_label"),
                },
            )
            session.discovered_candidates = [cand]
            session.status = InteractiveSessionState.COMPLETED.value
            session.workflow_stage = "COMPLETED"
            session.diagnostics.append({
                "stage": "UPAG_BROWSER_ACQUISITION",
                "status": "SUCCESS",
                "duration_ms": dur_ms,
                "category": "SUCCESS",
                "remarks": disc_res.remarks,
            })
            if not (keep_session_open or keep_session_open_on_success):
                self.close_session(session_id)
                returned_sid = None
            else:
                returned_sid = session_id

            return {
                "success": True,
                "status": DiscoveryStageStatus.INTERACTIVE_BROWSER_SUCCESS.value,
                "error": None,
                "session_id": returned_sid,
                "session_status": session.status,
                "last_activity_at": session.last_activity_at.isoformat(),
                "selected_candidate": cand.to_dict(),
                "candidates": [cand.to_dict()],
                "raw_content": raw_bytes,
                "sha256": sel.get("file_hash") or cand.sha256,
                "content_hash": sel.get("content_hash"),
                "effective_filters": sel.get("effective_filters"),
                "reporting_period": cand.reporting_period,
                "source_date": None,
                "diagnostics": session.diagnostics,
            }

        session.status = InteractiveSessionState.FAILED.value
        session.failure_reason = err_status or "BROWSER_ACQUISITION_FAILED"
        session.last_error = err_remark or "UPAg interactive browser acquisition did not retrieve a valid dataset."
        session.diagnostics.append({
            "stage": "UPAG_BROWSER_ACQUISITION",
            "status": "FAILED",
            "duration_ms": dur_ms,
            "category": session.failure_reason,
            "remarks": session.last_error,
        })
        if not keep_session_open:
            self.close_session(session_id)
            returned_sid = None
        else:
            returned_sid = session_id

        return {
            "success": False,
            "status": DiscoveryStageStatus.MONITORING_FAILED.value,
            "error": session.last_error,
            "session_id": returned_sid,
            "session_status": session.status,
            "failure_reason": session.failure_reason,
            "last_activity_at": session.last_activity_at.isoformat(),
            "selected_candidate": None,
            "candidates": [],
            "raw_content": None,
            "sha256": None,
            "reporting_period": None,
            "source_date": None,
            "diagnostics": session.diagnostics,
        }

    def auto_discover_and_acquire(
        self,
        url: str,
        target_publication: Optional[str] = None,
        target_section: Optional[str] = None,
        publication_keywords: Optional[str] = None,
        publication_exclude_keywords: Optional[str] = None,
        expected_format: Optional[str] = None,
        headless: Optional[bool] = None,
        keep_session_open_on_success: bool = False,
        keep_session_open: bool = False,
        timeout_seconds: float = 60.0,
        resolve_dns: bool = True,
        route_handlers: Optional[Dict[str, Callable[[Any], None]]] = None,
        table_name: Optional[str] = None,
        organization: Optional[str] = None,
        dashboard_parameters: Optional[Any] = None,
        reporting_period: Optional[str] = None,
        table_id: Optional[int] = None,
        table_number: Optional[str] = None,
        monitoring_endpoint_url: Optional[str] = None,
        execution_id: Optional[str] = None,
        progress_callback: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """Automatically perform discovery and acquisition in an interactive visible browser session."""
        from database.models import DiscoveryStageStatus

        def _emit(stage: str) -> None:
            if progress_callback:
                try:
                    progress_callback(stage)
                except Exception:
                    pass

        _emit("BROWSER_LAUNCHING")

        logger.info(
            "Auto Interactive Browser | starting discovery for url=%s, target=%r, section=%r, keep_open=%s",
            url,
            target_publication,
            target_section,
            keep_session_open,
        )

        session = self.start_session(
            url=url,
            target_publication=target_publication,
            mode="monitor_specific" if (target_publication or publication_keywords or table_name) else "discover_all",
            headless=headless,
            resolve_dns=resolve_dns,
            route_handlers=route_handlers,
            table_name=table_name,
            organization=organization,
            publication_keywords=publication_keywords,
            dashboard_parameters=dashboard_parameters,
            reporting_period=reporting_period,
            table_id=table_id,
            table_number=table_number,
            monitoring_endpoint_url=monitoring_endpoint_url,
            execution_id=execution_id,
            expected_format=expected_format,
            auto_inspect_initial=False,
        )

        session_id = session.session_id

        # Check for immediate access denial (HTTP 403) or launch failure
        if (
            session.http_status == 403
            or session.failure_reason == "ACCESS_RESTRICTED"
            or session.status in ("ACCESS_DENIED",)
        ):
            logger.warning("Auto Interactive Browser | HTTP 403 Access Denied for session %s", session_id)
            if not keep_session_open:
                self.close_session(session_id)
                returned_sid = None
            else:
                session.status = InteractiveSessionState.ACTIVE.value if session_id in self._workers else InteractiveSessionState.FAILED.value
                session.clear_waiting_state()
                returned_sid = session_id if session.status not in TERMINAL_SESSION_STATES else None
            return {
                "success": False,
                "status": DiscoveryStageStatus.ACCESS_DENIED.value,
                "error": session.last_error or "HTTP 403 Forbidden in visible browser.",
                "session_id": returned_sid,
                "session_status": session.status,
                "failure_reason": session.failure_reason or "ACCESS_RESTRICTED",
                "last_activity_at": session.last_activity_at.isoformat(),
                "selected_candidate": None,
                "candidates": [],
                "raw_content": None,
                "sha256": None,
                "reporting_period": None,
                "source_date": None,
                "diagnostics": session.diagnostics,
            }

        if session.status in (InteractiveSessionState.FAILED.value, "ERROR"):
            logger.error("Auto Interactive Browser | Session initialization error: %s", session.last_error)
            self.close_session(session_id)
            return {
                "success": False,
                "status": DiscoveryStageStatus.MONITORING_FAILED.value,
                "error": session.last_error or "Interactive browser initialization failed.",
                "session_id": None,
                "session_status": session.status,
                "failure_reason": session.failure_reason or "BROWSER_LAUNCH_FAILED",
                "last_activity_at": session.last_activity_at.isoformat(),
                "selected_candidate": None,
                "candidates": [],
                "raw_content": None,
                "sha256": None,
                "reporting_period": None,
                "source_date": None,
                "diagnostics": session.diagnostics,
            }

        worker = self._workers.get(session_id)

        # 1. Anti-bot Challenge / CAPTCHA Detection
        if worker and session.status in (
            InteractiveSessionState.CREATED.value,
            InteractiveSessionState.ACTIVE.value,
            InteractiveSessionState.INSPECTING.value,
            InteractiveSessionState.WAITING_FOR_USER.value,
            "INSPECTED",
        ):
            def detect_challenge(w: InteractiveSessionWorker) -> Dict[str, Any]:
                if not w.page or w.page.is_closed():
                    return {"challenge": False}
                title = (w.page.title() or "").lower()
                js_check = """() => {
                    const text = (document.body ? document.body.innerText : '').toLowerCase();
                    const challenges = [
                        'verify you are human',
                        'security check to access',
                        'checking your browser before accessing',
                        'attention required! | cloudflare',
                        'cf-turnstile-wrapper',
                        'g-recaptcha-response'
                    ];
                    for (const phrase of challenges) {
                        if (text.includes(phrase)) return phrase;
                    }
                    if (document.querySelector('.cf-turnstile, #cf-turnstile, .g-recaptcha, #g-recaptcha, iframe[src*="cloudflare.com"]')) {
                        return 'cf_widget';
                    }
                    return null;
                }"""
                found_marker = None
                try:
                    found_marker = w.page.evaluate(js_check)
                except Exception:
                    pass

                is_chal = bool(found_marker) or "just a moment..." in title or "attention required" in title
                return {"challenge": is_chal, "marker": found_marker or title}

            try:
                chal_res = worker.submit(lambda w: self._check_page_challenge(w.page), timeout=10.0)
                if chal_res.get("challenge"):
                    logger.warning(
                        "Auto Interactive Browser | Anti-bot challenge detected (%s). User interaction required.",
                        chal_res.get("marker"),
                    )
                    session.challenge_detected = True
                    session.challenge_marker = chal_res.get("marker")
                    session.workflow_stage = "ANTI_BOT_CHALLENGE_DETECTED"
                    session.set_waiting_for_user(
                        "VERIFICATION_REQUIRED",
                        f"Complete the verification challenge ({chal_res.get('marker')}) in the visible browser; inspection will resume automatically.",
                    )
                    session.diagnostics.append({
                        "stage": "BOT_CHALLENGE_DETECTION",
                        "status": "WAITING_FOR_USER",
                        "duration_ms": 0,
                        "category": "WAITING_FOR_USER",
                        "remarks": f"Anti-bot verification challenge presented ({chal_res.get('marker')}); user interaction required.",
                    })
                    # Leave session open for user interaction!
                    return {
                        "success": False,
                        "status": DiscoveryStageStatus.WAITING_FOR_USER.value,
                        "waiting_for_user": True,
                        "waiting_reason": session.waiting_reason,
                        "waiting_instruction": session.waiting_instruction,
                        "challenge_detected": True,
                        "challenge_marker": chal_res.get("marker"),
                        "error": session.waiting_instruction,
                        "session_id": session_id,
                        "session_status": session.status,
                        "last_activity_at": session.last_activity_at.isoformat(),
                        "selected_candidate": None,
                        "candidates": [],
                        "raw_content": None,
                        "sha256": None,
                        "reporting_period": None,
                        "source_date": None,
                        "diagnostics": session.diagnostics,
                    }
            except Exception as chal_err:
                logger.debug("Error during challenge detection in session %s: %s", session_id, chal_err)

        # 1.5 UPAg Dynamic Dashboard Acquisition (uses identical resolved filters, iframe detection, and Download Data capture)
        upag_res = self._try_upag_browser_acquisition(
            session=session,
            worker=worker,
            url=url,
            keep_session_open=keep_session_open,
            keep_session_open_on_success=keep_session_open_on_success,
        )
        if upag_res is not None:
            return upag_res

        # 1b. Endpoint-First, Publication-Scoped Target-Heading Discovery
        # Always inspect the exact configured Website URL for the authoritative Publication Title
        # BEFORE clicking section tabs, pagination, search boxes, or any other navigation link.
        _is_direct_bin_url = any(
            (url or "").lower().split("?")[0].split("#")[0].endswith(ext)
            for ext in SUPPORTED_DOCUMENT_EXTENSIONS
        )
        _is_latest_mode = bool(target_publication and is_latest_target(target_publication))
        if (
            target_publication
            and not _is_latest_mode
            and not _is_direct_bin_url
            and worker
            and session.status not in TERMINAL_SESSION_STATES
        ):
            try:
                from services.endpoint_scoped_discovery import (
                    EndpointScopedDiscoveryRunner,
                    TARGET_HEADING_NOT_FOUND,
                    TargetPublicationScope,
                )

                ep_scope = TargetPublicationScope(
                    configured_endpoint_url=url,
                    publication_title=target_publication,
                    publication_keywords=publication_keywords,
                    table_id=table_id,
                    table_number=table_number,
                    execution_id=execution_id,
                )
                session.target_scope = ep_scope

                def _run_endpoint_scoped(w: InteractiveSessionWorker) -> Dict[str, Any]:
                    if not w.page or w.page.is_closed():
                        return {"skipped": True}
                    # Targeted wait for JS/SPA-rendered publication listing without navigating away
                    try:
                        w.page.wait_for_load_state("domcontentloaded", timeout=10000)
                        if "data.rbi.org.in/dbie" in (url or "").lower():
                            w.page.locator("table tbody tr, span.repNameLink, a[role='link'], h1, h2, h3").first.wait_for(
                                state="visible", timeout=18000
                            )
                            w.page.wait_for_timeout(1500)
                        else:
                            w.page.wait_for_load_state("networkidle", timeout=4000)
                    except Exception:
                        try:
                            w.page.wait_for_timeout(1500)
                        except Exception:
                            pass

                    # Run language resolution before heading matching on non-English portals
                    try:
                        from scrapers.language_resolver import get_language_resolver
                        lr = get_language_resolver()
                        lres = lr.resolve_page_to_english(
                            w.page,
                            url=w.page.url,
                            preferred_language="English",
                            already_attempted=session._language_switch_attempted,
                        )
                        if lres.switch_attempted:
                            session._language_switch_attempted = True
                        session.language_diagnostics = dict(lres.diagnostics or {})
                    except Exception as lr_exc:
                        logger.debug("Endpoint-first language check notice: %s", lr_exc)

                    allow_ml = bool(
                        isinstance(session.language_diagnostics, dict)
                        and not session.language_diagnostics.get("english_verified", True)
                    )
                    runner = EndpointScopedDiscoveryRunner()
                    out = runner.run_on_page(
                        w.page,
                        w.context,
                        ep_scope,
                        allow_multilingual=allow_ml,
                        network_responses=list(session.captured_json_responses),
                        progress_callback=progress_callback,
                    )
                    return {
                        "skipped": False,
                        "outcome": out,
                        "diagnostics": out.to_diagnostics(),
                    }

                ep_exec = worker.submit(_run_endpoint_scoped, timeout=160.0)
                if isinstance(ep_exec, dict) and not ep_exec.get("skipped") and ep_exec.get("outcome") is not None:
                    ep_out = ep_exec["outcome"]
                    ep_diag = ep_exec.get("diagnostics") or {}
                    session.navigation_decisions = [d.to_dict() for d in ep_scope.navigation_log]
                    session.diagnostics.append({"stage": "ENDPOINT_SCOPED_DISCOVERY", **ep_diag})
                    if ep_out.matched_heading and ep_out.matched_heading.is_multilingual_match:
                        if isinstance(session.language_diagnostics, dict):
                            session.language_diagnostics["multilingual_fallback_used"] = True

                    if ep_out.success and ep_out.raw_content and ep_out.sha256:
                        mh = ep_out.matched_heading
                        sc = ep_out.selected_control
                        rep_p, s_yr, e_yr = parse_period_and_years(
                            f"{mh.heading_text if mh else ''} {mh.sibling_metadata if mh else ''}",
                            ep_out.document_url or url,
                        )
                        if not (keep_session_open_on_success or keep_session_open):
                            self.close_session(session_id)
                        else:
                            session.status = InteractiveSessionState.ACTIVE.value
                            session.workflow_stage = InteractiveSessionState.COMPLETED.value
                        return {
                            "success": True,
                            "status": DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value,
                            "session_id": session_id,
                            "session_status": session.status,
                            "failure_reason": None,
                            "http_status": 200,
                            "last_activity_at": session.last_activity_at.isoformat(),
                            "selected_candidate": {
                                "title": mh.heading_text if mh else target_publication,
                                "document_url": ep_out.document_url or url,
                                "format": ep_out.artifact_type or "UNKNOWN",
                                "sha256": ep_out.sha256,
                                "file_size": ep_out.file_size or len(ep_out.raw_content),
                                "control": sc.to_dict() if sc else None,
                                "acquisition_method": "ENDPOINT_SCOPED_INTERACTIVE_BROWSER",
                            },
                            "candidates": [mh.to_dict()] if mh else [],
                            "raw_content": ep_out.raw_content,
                            "sha256": ep_out.sha256,
                            "file_size": ep_out.file_size or len(ep_out.raw_content),
                            "document_type": ep_out.artifact_type,
                            "artifact_type": ep_out.artifact_type,
                            "document_url": ep_out.document_url or url,
                            "reporting_period": rep_p,
                            "publication_year": e_yr or s_yr,
                            "source_date": None,
                            "workflow_stage": "WAITING_FOR_CONFIRMATION",
                            "requires_user_selection": False,
                            "target_scope_diagnostics": ep_diag,
                            "navigation_decisions": session.navigation_decisions,
                            "language_diagnostics": session.language_diagnostics,
                            "diagnostics": session.diagnostics,
                        }

                    # If the target heading WAS located and locked on the configured endpoint,
                    # NEVER fall back to unrelated documents, other sections, or site-wide search!
                    if ep_out.scope.locked and ep_out.status != TARGET_HEADING_NOT_FOUND:
                        if keep_session_open and session.status not in TERMINAL_SESSION_STATES and session_id in self._workers:
                            session.status = InteractiveSessionState.ACTIVE.value
                            returned_sid_ep: Optional[str] = session_id
                        else:
                            self.close_session(session_id, reason=ep_out.status)
                            returned_sid_ep = None
                        return {
                            "success": False,
                            "status": DiscoveryStageStatus.VALIDATION_FAILED.value if ep_out.status == "INVALID_ARTIFACT" else DiscoveryStageStatus.MONITORING_FAILED.value,
                            "error": ep_out.error_message,
                            "session_id": returned_sid_ep,
                            "session_status": session.status,
                            "failure_reason": ep_out.status,
                            "http_status": session.http_status if session.http_status not in (None, 401, 403) else 200,
                            "last_activity_at": session.last_activity_at.isoformat(),
                            "selected_candidate": ep_out.matched_heading.to_dict() if ep_out.matched_heading else None,
                            "candidates": [],
                            "raw_content": None,
                            "sha256": None,
                            "reporting_period": None,
                            "source_date": None,
                            "target_scope_diagnostics": ep_diag,
                            "navigation_decisions": session.navigation_decisions,
                            "language_diagnostics": session.language_diagnostics,
                            "diagnostics": session.diagnostics,
                        }
            except Exception as ep_err:
                logger.warning("Endpoint-first scoped discovery notice for table=%s: %s", table_number or table_id, ep_err)

        # 2. Section Navigation (if target_section specified and does not contradict target_publication)
        skip_unrelated_section = False
        if target_section and target_publication:
            _sec_l = target_section.strip().lower()
            _tgt_l = target_publication.strip().lower()
            if (
                ("multidimensional" in _tgt_l or "multidimentional" in _tgt_l or "poverty" in _tgt_l)
                and "sdg india index" in _sec_l
                and "poverty" not in _sec_l
            ):
                logger.warning(
                    "Auto Interactive Browser | Skipping unrelated configured section '%s' for target '%s'.",
                    target_section,
                    target_publication,
                )
                skip_unrelated_section = True
        if not skip_unrelated_section and target_section and worker and session.status in (
            InteractiveSessionState.CREATED.value,
            InteractiveSessionState.ACTIVE.value,
            InteractiveSessionState.INSPECTING.value,
            InteractiveSessionState.WAITING_FOR_USER.value,
            "INSPECTED",
        ):
            def click_section_tab(w: InteractiveSessionWorker) -> bool:
                if not w.page or w.page.is_closed():
                    return False
                # 1. Check <select> dropdowns first for an option matching target_section
                try:
                    select_match = w.page.evaluate(
                        """(secName) => {
                            const sec = secName.toLowerCase().trim();
                            const selects = Array.from(document.querySelectorAll('select'));
                            for (let i = 0; i < selects.length; i++) {
                                const s = selects[i];
                                const opts = Array.from(s.options || []);
                                for (const o of opts) {
                                    const txt = (o.text || '').toLowerCase().trim();
                                    if (txt && (txt === sec || txt.includes(sec))) {
                                        return { idx: i, value: o.value, text: (o.text || '').trim() };
                                    }
                                }
                            }
                            return null;
                        }""",
                        target_section,
                    )
                    if select_match is not None:
                        w.page.locator("select").nth(select_match["idx"]).select_option(select_match["value"])
                        try:
                            w.page.wait_for_load_state("networkidle", timeout=4000)
                        except Exception:
                            pass
                        w.page.wait_for_timeout(1500)
                        logger.info(
                            "Interactive dropdown selected option '%s' (select[%d]) for section '%s'",
                            select_match["text"],
                            select_match["idx"],
                            target_section,
                        )
                        return True
                except Exception as sel_err:
                    logger.debug("Dropdown section selection notice: %s", sel_err)

                # 2. Fall back to tabs, links, buttons
                js_click = """(secName) => {
                    const sec = secName.toLowerCase().trim();
                    const selectors = ['a', 'button', '[role="tab"]', 'li', 'span.tab'];
                    for (const sel of selectors) {
                        const els = Array.from(document.querySelectorAll(sel));
                        for (const el of els) {
                            const txt = (el.innerText || el.textContent || '').toLowerCase().trim();
                            if (txt && (txt === sec || txt.includes(sec))) {
                                el.click();
                                return true;
                            }
                        }
                    }
                    return false;
                }"""
                try:
                    clicked = w.page.evaluate(js_click, target_section)
                    if clicked:
                        w.page.wait_for_timeout(2000)
                    return bool(clicked)
                except Exception:
                    return False

            try:
                worker.submit(click_section_tab, timeout=12.0)
            except Exception as sec_err:
                logger.debug("Section tab navigation notice for session %s: %s", session_id, sec_err)

        # 3. Automatic DOM Inspection (avoid duplicate auto_acquire since ranked loop below acquires)
        _emit("OPENING_WEBSITE")
        _emit("INSPECTING_PAGE")
        try:
            inspection = self.inspect_current_page(session_id, auto_acquire=False)
        except Exception as insp_err:
            logger.error("Auto Interactive Browser | Inspection failed: %s", insp_err)
            if keep_session_open and session.status not in TERMINAL_SESSION_STATES and session_id in self._workers:
                session.status = InteractiveSessionState.ACTIVE.value
                returned_sid: Optional[str] = session_id
            else:
                self.close_session(session_id, reason=session.failure_reason or "ACQUISITION_FAILED")
                returned_sid = None
            return {
                "success": False,
                "status": DiscoveryStageStatus.MONITORING_FAILED.value,
                "error": f"DOM inspection failed: {insp_err}",
                "session_id": returned_sid,
                "session_status": session.status,
                "failure_reason": session.failure_reason,
                "last_activity_at": session.last_activity_at.isoformat(),
                "selected_candidate": None,
                "candidates": [],
                "raw_content": None,
                "sha256": None,
                "reporting_period": None,
                "source_date": None,
                "diagnostics": session.diagnostics,
            }

        candidates = session.discovered_candidates

        def _has_matching_target_candidate(cands: List[DiscoveredCandidate]) -> bool:
            if not cands:
                return False
            if not target_publication or (target_publication or "").strip().upper() == "LATEST_AVAILABLE":
                return True
            from scrapers.discovery import PublicationFamilyMatcher as _PFM
            for _c in cands:
                if _PFM.match_candidate(target_publication, _c.title, _c.document_url).is_match:
                    return True
            return False

        # 3b. Bounded items-per-page expansion & pagination fallback when NO candidate on the
        # current page matches the configured publication target (e.g. DoT Annual Report on Page 2).
        if not _has_matching_target_candidate(candidates) and worker and session.status not in TERMINAL_SESSION_STATES:
            def try_expand_per_page(w: InteractiveSessionWorker) -> bool:
                if not w.page or w.page.is_closed():
                    return False
                try:
                    info = w.page.evaluate("""() => {
                        const sels = Array.from(document.querySelectorAll('select'));
                        for (let i = 0; i < sels.length; i++) {
                            const s = sels[i];
                            const meta = ((s.id || '') + ' ' + (s.name || '') + ' ' + (s.getAttribute('aria-label') || '')).toLowerCase();
                            const opts = Array.from(s.options).map(o => ({v: o.value, t: (o.text || '').trim()}));
                            const hasPerPage = meta.includes('perpage') || meta.includes('page') || opts.some(o => /\\b(?:20|25|50)\\b.*page/i.test(o.t));
                            if (hasPerPage) {
                                const best = opts.find(o => o.v === '50' || o.t.includes('50')) || opts.find(o => o.v === '20' || o.t.includes('20'));
                                if (best && s.value !== best.v) {
                                    return { idx: i, val: best.v };
                                }
                            }
                        }
                        return null;
                    }""")
                    if info is not None:
                        w.page.locator("select").nth(info["idx"]).select_option(info["val"])
                        w.page.wait_for_timeout(3000)
                        return True
                except Exception:
                    pass
                return False

            try:
                if worker.submit(try_expand_per_page, timeout=12.0):
                    self.inspect_current_page(session_id, auto_acquire=False)
                    candidates = session.discovered_candidates
            except Exception as exp_err:
                logger.debug("Items-per-page expansion notice: %s", exp_err)

        if not _has_matching_target_candidate(candidates) and worker and session.status not in TERMINAL_SESSION_STATES:
            for _pg_hop in range(3):
                def try_next_page(w: InteractiveSessionWorker) -> bool:
                    if not w.page or w.page.is_closed():
                        return False
                    try:
                        nxt = w.page.locator("a[rel='next'], a:has-text('Next'), button:has-text('Next'), [aria-label='Next page'], [aria-label='Go to next page']").first
                        if nxt.count() > 0 and nxt.is_visible() and nxt.is_enabled():
                            nxt.click(timeout=3000)
                            w.page.wait_for_timeout(2500)
                            return True
                    except Exception:
                        pass
                    return False
                try:
                    if worker.submit(try_next_page, timeout=10.0):
                        self.inspect_current_page(session_id, auto_acquire=False)
                        candidates = session.discovered_candidates
                        if _has_matching_target_candidate(candidates):
                            break
                    else:
                        break
                except Exception:
                    break

        # 3c. Bounded detail-page traversal when listing links to an internal publication detail page
        from scrapers.discovery import PublicationFamilyMatcher
        detail_candidates = [
            c for c in candidates
            if (c.format or "").upper() == "DETAIL_PAGE"
            or getattr(c, "candidate_type", None) == "PUBLICATION_DETAIL"
        ]
        # Rank matching detail pages newest-first so latest MPI editions (e.g. 2024 Discussion Paper, 2023 Progress Review) are visited first
        detail_candidates.sort(
            key=lambda x: (
                int(x.publication_year or 0),
                float(x.confidence_score or 0.0),
            ),
            reverse=True,
        )
        visited_detail_urls: Set[str] = {url.rstrip("/")} if url else set()
        detail_pages_visited: List[str] = []
        if detail_candidates and worker and session.status not in TERMINAL_SESSION_STATES:
            resolved_from_any_detail = False
            for detail_cand in detail_candidates[:3]:
                parent_title = detail_cand.title
                parent_period = detail_cand.publication_period
                parent_year = detail_cand.publication_year
                detail_url = detail_cand.document_url
                if not detail_url or detail_url.rstrip("/") in visited_detail_urls:
                    continue
                visited_detail_urls.add(detail_url.rstrip("/"))
                detail_pages_visited.append(detail_url)
                try:
                    def goto_detail(w: InteractiveSessionWorker, _du: str = detail_url) -> bool:
                        if not w.page or w.page.is_closed():
                            return False
                        try:
                            w.page.goto(_du, wait_until="domcontentloaded", timeout=20000)
                        except Exception as det_goto_err:
                            if "ERR_ABORTED" in str(det_goto_err):
                                dl_wait_deadline = time.perf_counter() + 2.0
                                while time.perf_counter() < dl_wait_deadline:
                                    if w.session.captured_downloads or w.session.captured_response_artifacts:
                                        return True
                                    time.sleep(0.2)
                            raise
                        try:
                            w.page.wait_for_selector("a[href*='.pdf'], a[href*='.xlsx'], a[href*='.csv']", timeout=12000)
                            w.page.wait_for_timeout(1200)
                        except Exception:
                            w.page.wait_for_timeout(2500)
                        return True

                    if worker.submit(goto_detail, timeout=35.0):
                        orig_mode = session.mode
                        session.mode = "discover_all"
                        try:
                            self.inspect_current_page(session_id, auto_acquire=False)
                        finally:
                            session.mode = orig_mode
                        resolved_pdfs = [
                            c for c in session.discovered_candidates
                            if (c.format or "").upper() != "DETAIL_PAGE"
                        ]
                        if resolved_pdfs:
                            for rc in resolved_pdfs:
                                rc.raw_metadata = dict(rc.raw_metadata or {})
                                rc.raw_metadata["parent_publication_title"] = parent_title
                                rc.raw_metadata["detail_page_url"] = detail_url
                                if not rc.publication_period and parent_period:
                                    rc.publication_period = parent_period
                                    rc.reporting_period = parent_period
                                if not rc.publication_year and parent_year:
                                    rc.publication_year = parent_year
                                low_t = (rc.title or "").lower()
                                if "glossary" in low_t and "contents" not in low_t:
                                    rc.confidence_score = 0.45
                                elif any(k in low_t for k in ("complete", "full report", "overview")):
                                    rc.confidence_score = 0.96
                                elif "chapter 1" in low_t or "chapter-1" in low_t:
                                    rc.confidence_score = 0.93
                                elif "contents" in low_t:
                                    rc.confidence_score = 0.85
                                else:
                                    rc.confidence_score = 0.88
                                if parent_title and target_publication and not PublicationFamilyMatcher.match_candidate(target_publication, rc.title, rc.document_url).is_match:
                                    rc.title = f"{parent_title} - {rc.title}"
                            resolved_pdfs.sort(key=lambda x: (x.publication_year or 0, x.confidence_score), reverse=True)
                            candidates = resolved_pdfs
                            session.discovered_candidates = candidates
                            resolved_from_any_detail = True
                            break
                except Exception as det_err:
                    logger.warning("Detail-page traversal notice for %s: %s", detail_url, det_err)
            if not resolved_from_any_detail:
                candidates = [c for c in candidates if (c.format or "").upper() != "DETAIL_PAGE"]
                session.discovered_candidates = candidates

        if not candidates and worker and session.status not in TERMINAL_SESSION_STATES and session.inspection_diagnostic != "VIEWER_DETECTED_ARTIFACT_UNAVAILABLE":
            try:
                from services.universal_discovery_engine import InteractiveDiscoveryEngine
                pub_query = (target_publication or session.target_publication or "").strip()
                if pub_query:
                    _emit("SEARCHING_PUBLICATION_TITLE")

                    def _run_deep_discovery(w: InteractiveSessionWorker) -> Optional[Dict[str, Any]]:
                        if not w.page or w.page.is_closed():
                            return None
                        engine = InteractiveDiscoveryEngine()
                        trace = engine.discover_and_acquire(
                            w.page,
                            w.context,
                            url,
                            pub_query,
                            progress_callback=progress_callback,
                            endpoint_scoped=bool(pub_query),
                            target_scope=session.target_scope,
                        )
                        return {
                            "final_status": trace.final_status,
                            "raw_bytes": trace.raw_bytes,
                            "sha256": trace.sha256,
                            "format": trace.document_format,
                            "selected_candidate": trace.selected_candidate,
                            "selection_reason": trace.selection_reason,
                            "acquisition_method": trace.acquisition_method,
                            "failure_reason": trace.failure_reason,
                            "paths": trace.discovery_paths_inspected,
                        }

                    deep_res = worker.submit(_run_deep_discovery, timeout=120.0)
                    if isinstance(deep_res, dict) and deep_res.get("final_status") == "BASELINE_ESTABLISHED" and deep_res.get("raw_bytes"):
                        if keep_session_open and session_id in self._workers:
                            session.status = InteractiveSessionState.ACTIVE.value
                            returned_sid = session_id
                        else:
                            self.close_session(session_id, reason="COMPLETED")
                            returned_sid = None
                        diag_list = list(session.diagnostics) if isinstance(session.diagnostics, list) else []
                        diag_list.append({
                            "stage": "UNIVERSAL_DEEP_DISCOVERY",
                            "status": "SUCCESS",
                            "paths": deep_res.get("paths", []),
                        })
                        from services.source_destination_service import is_site_chrome_label as _is_chrome_lbl
                        _deep_title = deep_res.get("selected_candidate")
                        if not _deep_title or _is_chrome_lbl(str(_deep_title)):
                            _deep_title = pub_query
                        return {
                            "success": True,
                            "status": "SUCCESS",
                            "error": None,
                            "session_id": returned_sid,
                            "session_status": session.status,
                            "failure_reason": None,
                            "http_status": 200,
                            "last_activity_at": session.last_activity_at.isoformat(),
                            "selected_candidate": {"title": _deep_title, "format": deep_res.get("format"), "acquisition_method": deep_res.get("acquisition_method")},
                            "candidates": [],
                            "raw_content": deep_res["raw_bytes"],
                            "sha256": deep_res.get("sha256"),
                            "reporting_period": None,
                            "source_date": None,
                            "diagnostics": diag_list,
                        }
                    if isinstance(deep_res, dict) and deep_res.get("failure_reason"):
                        session.last_error = deep_res["failure_reason"]
                        _df_st = deep_res.get("final_status")
                        if _df_st in (
                            "CANDIDATE_NOT_FOUND",
                            "CANDIDATE_MISMATCH",
                            "EXPORT_FAILED",
                            "INVALID_ARTIFACT",
                            "BROWSER_NAVIGATION_FAILED",
                            "DISCOVERY_INCOMPLETE",
                            "TARGET_PUBLICATION_NOT_FOUND",
                        ):
                            session.failure_reason = _df_st
                        elif _df_st == "DISCOVERY_FAILED":
                            session.failure_reason = "TARGET_PUBLICATION_NOT_FOUND"
            except Exception as deep_exc:
                logger.warning("Universal deep discovery fallback notice: %s", deep_exc)

        if not candidates:
            logger.info("Auto Interactive Browser | No candidates found on page.")
            if keep_session_open and session.status not in TERMINAL_SESSION_STATES and session_id in self._workers:
                # Normal pages without anti-bot challenges stay ACTIVE (WAITING_FOR_USER is reserved for challenges)
                session.status = InteractiveSessionState.ACTIVE.value
                returned_sid = session_id
            else:
                self.close_session(session_id, reason=session.failure_reason or "ACQUISITION_FAILED")
                returned_sid = None
            err_msg_auto = (
                session.last_error
                or (session.matching_explanation if session.inspection_diagnostic == "VIEWER_DETECTED_ARTIFACT_UNAVAILABLE" else None)
                or session.failure_reason
                or "No downloadable publication links or candidate documents discovered on page."
            )
            fail_status_auto = (
                "EXPORT_CONTROL_NOT_READY"
                if "EXPORT_CONTROL" in err_msg_auto or "VIEWER_NOT_READY" in err_msg_auto or session.inspection_diagnostic == "VIEWER_DETECTED_ARTIFACT_UNAVAILABLE"
                else (
                    "DOWNLOAD_FAILED"
                    if "DOWNLOAD" in err_msg_auto or "EMPTY_EXPORT" in err_msg_auto
                    else DiscoveryStageStatus.NO_RELEVANT_PUBLICATION.value
                )
            )
            return {
                "success": False,
                "status": fail_status_auto,
                "error": err_msg_auto,
                "session_id": returned_sid,
                "session_status": session.status,
                "failure_reason": session.failure_reason,
                "http_status": session.http_status,
                "last_activity_at": session.last_activity_at.isoformat(),
                "selected_candidate": None,
                "candidates": [],
                "raw_content": None,
                "sha256": None,
                "reporting_period": None,
                "source_date": None,
                "language_diagnostics": session.language_diagnostics,
                "diagnostics": session.diagnostics,
            }

        # 4. Multi-tier Candidate Matching & Ranking
        from scrapers.discovery import PublicationFamilyMatcher
        from scrapers.universal_discovery import CandidateType, is_generic_container_title

        # Exclude SOURCE_CONTAINER / PUBLICATION_LISTING items from final publication matching & rejections
        eval_candidates: List[DiscoveredCandidate] = []
        skipped_containers: List[str] = []
        for c in candidates:
            c_type = getattr(c, "candidate_type", None) or (
                c.raw_metadata.get("candidate_type") if isinstance(getattr(c, "raw_metadata", None), dict) else None
            )
            if c_type in (CandidateType.SOURCE_CONTAINER.value, CandidateType.PUBLICATION_LISTING.value):
                skipped_containers.append(c.title)
                continue
            c_path_low = (urlparse(c.document_url or "").path or "").lower()
            is_doc_ext = any(c_path_low.endswith(ext) for ext in SUPPORTED_DOCUMENT_EXTENSIONS)
            if not is_doc_ext and is_generic_container_title(c.title, url=c.document_url):
                skipped_containers.append(c.title)
                continue
            eval_candidates.append(c)

        if skipped_containers:
            logger.info(
                "Auto Interactive Browser | Skipped %d SOURCE_CONTAINER/LISTING item(s) from publication matching: %s",
                len(skipped_containers),
                skipped_containers[:5],
            )

        # Keywords filtering — never allow an exclude keyword to contradict the authoritative target publication
        pos_keywords = [
            k.strip().lower() for k in re.split(r"[,;]+", publication_keywords or "") if k.strip()
        ]
        raw_excl_keywords = [
            k.strip().lower() for k in re.split(r"[,;]+", publication_exclude_keywords or "") if k.strip()
        ]
        target_norm_cmp = re.sub(r"[\s\-–—_]+", " ", (target_publication or "").strip().lower())
        excl_keywords: List[str] = []
        for ek in raw_excl_keywords:
            ek_norm = re.sub(r"[\s\-–—_]+", " ", ek)
            if target_norm_cmp and ek_norm and (ek_norm in target_norm_cmp or target_norm_cmp in ek_norm):
                logger.warning(
                    "Auto Interactive Browser | Ignoring self-contradicting exclude keyword '%s' because it overlaps authoritative publication target '%s'.",
                    ek,
                    target_publication,
                )
                continue
            excl_keywords.append(ek)

        scored_candidates: List[Tuple[float, DiscoveredCandidate]] = []
        rejected_diagnostics: List[Dict[str, Any]] = []
        for cand in eval_candidates:
            # Check exclusions first
            cand_text = f"{cand.title} {cand.document_url}".lower()
            is_excluded = False
            matched_excl = None
            for excl in excl_keywords:
                if re.search(r"\b" + re.escape(excl) + r"\b", cand_text):
                    is_excluded = True
                    matched_excl = excl
                    break
            if is_excluded:
                rejected_diagnostics.append({
                    "title": cand.title,
                    "url": cand.document_url,
                    "score": 0.0,
                    "reason": f"Excluded by keyword '{matched_excl}'",
                })
                continue

            # Base score from family matcher
            score = cand.confidence_score or 0.5
            is_latest_available_target = (target_publication or "").strip().upper() == "LATEST_AVAILABLE"
            is_direct_configured_doc = bool(
                (cand.document_url or "").rstrip("/") == (url or "").rstrip("/")
                and cand.discovery_method in (
                    "INTERACTIVE_BROWSER_NETWORK",
                    "INTERACTIVE_BROWSER_DOWNLOAD",
                    "INTERACTIVE_BROWSER_PDF_VIEWER",
                )
            )
            if target_publication and not is_direct_configured_doc and not is_latest_available_target:
                _ml_ok = bool(
                    isinstance(session.language_diagnostics, dict)
                    and not session.language_diagnostics.get("english_verified", True)
                )
                m_res = PublicationFamilyMatcher.match_candidate(
                    target_publication=target_publication,
                    candidate_title=cand.title,
                    candidate_url=cand.document_url,
                    allow_multilingual_fallback=_ml_ok,
                    publication_keywords=publication_keywords,
                )
                if m_res.is_match and m_res.match_type == "MULTILINGUAL_MATCH":
                    if isinstance(session.language_diagnostics, dict):
                        session.language_diagnostics["multilingual_fallback_used"] = True
                if not m_res.is_match:
                    rejected_diagnostics.append({
                        "title": cand.title,
                        "url": cand.document_url,
                        "score": round(float(m_res.confidence_score or 0.0), 3),
                        "reason": m_res.match_reason,
                    })
                    continue
                score = max(score, m_res.confidence_score)
                if m_res.extracted_year and not cand.publication_year:
                    cand.publication_year = m_res.extracted_year
                if m_res.extracted_period and not cand.publication_period:
                    cand.publication_period = m_res.extracted_period
            elif is_direct_configured_doc or is_latest_available_target:
                score = max(score, 0.90 if is_latest_available_target else 0.95)
                if is_latest_available_target and not cand.publication_period:
                    p_str, _, p_end = parse_period_and_years(cand.title or "", cand.document_url or "")
                    if p_str:
                        cand.publication_period = p_str
                    if p_end and not cand.publication_year:
                        cand.publication_year = p_end

            # Boost for positive keywords
            if pos_keywords:
                for kw in pos_keywords:
                    if re.search(r"\b" + re.escape(kw) + r"\b", cand_text):
                        score += 0.05

            # Boost for expected format match
            if expected_format and cand.format:
                if expected_format.upper() == cand.format.upper():
                    score += 0.05

            cand.confidence_score = min(score, 1.0)
            scored_candidates.append((score, cand))

        if not scored_candidates:
            inspected_count = len(eval_candidates)
            logger.info(
                "Auto Interactive Browser | All %d publication candidate(s) rejected against target '%s' (%d container/listing skipped). Sample rejections: %s",
                inspected_count,
                target_publication,
                len(skipped_containers),
                rejected_diagnostics[:5],
            )
            if keep_session_open and session.status not in TERMINAL_SESSION_STATES and session_id in self._workers:
                session.status = InteractiveSessionState.ACTIVE.value
                returned_sid = session_id
            else:
                self.close_session(session_id, reason="PUBLICATION_MATCH_FAILED" if inspected_count > 0 else "PUBLICATION_NOT_FOUND")
                returned_sid = None
            sample_rej = "; ".join(
                f"'{r['title']}' ({r['reason']})" for r in rejected_diagnostics[:3]
            )
            if inspected_count == 0:
                err_detail = (
                    f"PUBLICATION_NOT_FOUND: Only generic source container/listing item(s) were found "
                    f"(skipped: {', '.join(skipped_containers[:3]) or 'none'}); no publication entries extracted."
                )
                fail_code_out = "PUBLICATION_NOT_FOUND"
            else:
                err_detail = (
                    f"PUBLICATION_MATCH_FAILED: No discovered candidate met target publication matching criteria "
                    f"({inspected_count} candidate(s) inspected)."
                    + (f" Sample rejections: {sample_rej}" if sample_rej else "")
                )
                fail_code_out = "PUBLICATION_MATCH_FAILED"
            # Never carry a stale HTTP 401/403 from an earlier automated attempt when the browser actually loaded the page
            browser_http_status = session.http_status if session.http_status not in (None, 401, 403) else 200
            return {
                "success": False,
                "status": DiscoveryStageStatus.NO_RELEVANT_PUBLICATION.value,
                "error": err_detail,
                "session_id": returned_sid,
                "session_status": session.status,
                "failure_reason": fail_code_out,
                "http_status": browser_http_status,
                "last_activity_at": session.last_activity_at.isoformat(),
                "selected_candidate": None,
                "candidates": [],
                "rejected_candidates": rejected_diagnostics[:25],
                "candidates_discovered_count": inspected_count,
                "detail_pages_visited": detail_pages_visited,
                "skipped_containers": skipped_containers[:10],
                "raw_content": None,
                "sha256": None,
                "reporting_period": None,
                "source_date": None,
                "language_diagnostics": session.language_diagnostics,
                "diagnostics": session.diagnostics,
            }

        # Sort by edition recency
        def edition_rank_key(item: Tuple[float, DiscoveredCandidate]):
            score, c = item
            yr = c.publication_year or 0
            vm = re.search(r"\bvol(?:ume)?\s*(\d+(?:\.\d+)?)\b", c.title.lower())
            vol = float(vm.group(1)) if vm else 0.0
            dt_ts = c.publication_date.timestamp() if c.publication_date else 0.0
            return (yr, vol, dt_ts, score)

        scored_candidates.sort(key=edition_rank_key, reverse=True)
        ranked_candidates = [c for _, c in scored_candidates]

        # 5. Iterative Download & Validation
        acquired_cand: Optional[DiscoveredCandidate] = None
        acquired_bytes: Optional[bytes] = None
        acquired_sha: Optional[str] = None
        acquired_art_type: Optional[str] = None
        acquired_size: Optional[int] = None
        val_error: Optional[str] = None

        for cand in ranked_candidates[:3]:
            logger.info(
                "Auto Interactive Browser | run=%s table=%s session=%s Attempting download & validation of: %s (%s)",
                execution_id,
                table_number or table_id,
                session_id,
                cand.title,
                cand.document_url,
            )
            cand.acquisition_state = "ACQUISITION_IN_PROGRESS"
            val_res = self.validate_candidate(session_id, cand.document_url, cand.title)
            cand_bytes = val_res.get("content_bytes")
            if val_res.get("valid") and val_res.get("sha256") and cand_bytes:
                acquired_cand = cand
                acquired_bytes = cand_bytes
                acquired_sha = val_res.get("sha256")
                acquired_art_type = val_res.get("artifact_type") or cand.format
                acquired_size = val_res.get("file_size") or len(cand_bytes)
                cand.acquisition_state = "VALIDATED"
                cand.acquisition_method = val_res.get("successful_method") or "INTERACTIVE_BROWSER"
                break
            elif val_res.get("valid") and val_res.get("sha256") and not cand_bytes:
                # Validated hash without retained binary bytes is a DOWNLOAD_FAILED, NEVER INTERACTIVE_DISCOVERY_SUCCESS
                val_error = f"DOWNLOAD_FAILED: Document validated ({cand.document_url}) but binary bytes were not retained."
                cand.acquisition_state = "FAILED"
                session.failure_reason = "DOWNLOAD_FAILED"
                logger.warning("Binary bytes missing after validation for %s (run=%s table=%s)", cand.document_url, execution_id, table_number or table_id)
            else:
                val_error = val_res.get("error") or "Artifact signature validation failed"
                cand.acquisition_state = "FAILED"
                logger.warning("Validation failed for %s: %s", cand.document_url, val_error)

        if not acquired_cand or not acquired_sha or not acquired_bytes:
            logger.error(
                "Auto Interactive Browser | run=%s table=%s session=%s Candidate artifact acquisition/validation failed: %s",
                execution_id,
                table_number or table_id,
                session_id,
                val_error,
            )
            if keep_session_open and session.status not in TERMINAL_SESSION_STATES and session_id in self._workers:
                session.status = InteractiveSessionState.ACTIVE.value
                returned_sid = session_id
            else:
                self.close_session(session_id, reason=session.failure_reason or "DOWNLOAD_FAILED")
                returned_sid = None
            fail_is_dl = bool(val_error and ("DOWNLOAD_FAILED" in val_error or "bytes were not retained" in val_error))
            out_status = "DOWNLOAD_FAILED" if fail_is_dl else DiscoveryStageStatus.VALIDATION_FAILED.value
            out_reason = "DOWNLOAD_FAILED" if fail_is_dl else (
                session.failure_reason
                if session.failure_reason and session.failure_reason not in ("ACCESS_RESTRICTED", "INTERACTIVE_DISCOVERY_SUCCESS")
                else "VALIDATION_FAILED"
            )
            return {
                "success": False,
                "status": out_status,
                "error": val_error or "Candidate document download or validation failed.",
                "session_id": returned_sid,
                "session_status": session.status,
                "failure_reason": out_reason,
                "http_status": session.http_status if session.http_status not in (None, 401, 403) else 200,
                "last_activity_at": session.last_activity_at.isoformat(),
                "selected_candidate": ranked_candidates[0].to_dict() if ranked_candidates else None,
                "candidates": [c.to_dict() for c in ranked_candidates],
                "raw_content": None,
                "sha256": None,
                "reporting_period": None,
                "source_date": None,
                "language_diagnostics": session.language_diagnostics,
                "diagnostics": session.diagnostics,
            }

        # Mark selected candidate with validated metadata (no binary bytes written permanently to disk)
        acquired_cand.is_selected = True
        acquired_cand.is_latest = True
        acquired_cand.sha256 = acquired_sha
        acquired_cand.file_size = acquired_size or (len(acquired_bytes) if acquired_bytes else 0)
        if acquired_art_type and acquired_art_type != "UNKNOWN":
            acquired_cand.format = acquired_art_type
        acquired_cand.acquisition_method = "INTERACTIVE_BROWSER"
        acquired_cand.acquisition_state = "VALIDATED"
        acquired_cand.validation_status = "VALID"
        acquired_cand.validation_message = (
            f"Validated {acquired_art_type} artifact ({acquired_cand.file_size} bytes, SHA-256 computed)"
        )
        session.workflow_stage = "WAITING_FOR_CONFIRMATION"
        session.requires_user_selection = False

        # Extract reporting period and dates
        rep_period = acquired_cand.publication_period
        pub_year = acquired_cand.publication_year
        source_date = acquired_cand.publication_date

        if not rep_period:
            p, s_yr, e_yr = parse_period_and_years(acquired_cand.title, acquired_cand.document_url)
            rep_period = p
            if not pub_year:
                pub_year = s_yr or e_yr

        if not (keep_session_open_on_success or keep_session_open):
            self.close_session(session_id)
        else:
            session.status = InteractiveSessionState.ACTIVE.value
            session.workflow_stage = InteractiveSessionState.COMPLETED.value

        session.failure_reason = None
        logger.info(
            "Auto Interactive Browser | SUCCESS | run=%s table=%s worker=%s session=%s target=%r url=%s final_url=%s bytes=%d sha256=%s period=%s cleanup=%s",
            execution_id,
            table_number or table_id,
            threading.current_thread().name,
            session_id,
            target_publication,
            url,
            acquired_cand.document_url,
            acquired_cand.file_size or 0,
            acquired_sha[:12] if acquired_sha else "",
            rep_period,
            "kept_open" if (keep_session_open_on_success or keep_session_open) else "closed",
        )

        return {
            "success": True,
            "status": DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value,
            "session_id": session_id,
            "session_status": session.status,
            "failure_reason": None,
            "http_status": 200,
            "last_activity_at": session.last_activity_at.isoformat(),
            "selected_candidate": acquired_cand.to_dict(),
            "candidates": [c.to_dict() for c in ranked_candidates],
            "raw_content": acquired_bytes,
            "sha256": acquired_sha,
            "file_size": acquired_cand.file_size or 0,
            "document_type": acquired_art_type,
            "artifact_type": acquired_art_type,
            "document_url": acquired_cand.document_url,
            "reporting_period": rep_period,
            "publication_year": pub_year,
            "source_date": source_date,
            "workflow_stage": session.workflow_stage,
            "requires_user_selection": session.requires_user_selection,
            "language_diagnostics": session.language_diagnostics,
            "diagnostics": session.diagnostics,
        }

    def _inactivity_sweeper_loop(self) -> None:
        """Periodically expire and clean up idle interactive browser sessions."""
        while not self._sweeper_stop_event.is_set():
            try:
                now = now_utc()
                sessions_to_expire: List[str] = []

                with self._lock:
                    for sid, s in list(self._sessions.items()):
                        elapsed = (now - s.last_activity_at).total_seconds()
                        if (
                            s.status
                            in (
                                InteractiveSessionState.CREATED.value,
                                InteractiveSessionState.ACTIVE.value,
                                InteractiveSessionState.INSPECTING.value,
                                InteractiveSessionState.WAITING_FOR_USER.value,
                            )
                            and elapsed > s.inactivity_timeout_seconds
                        ):
                            logger.info(
                                "Interactive session %s reached inactivity timeout (%ds). Expiring...",
                                sid,
                                int(elapsed),
                            )
                            s.status = InteractiveSessionState.EXPIRED.value
                            s.failure_reason = "BROWSER_SESSION_EXPIRED"
                            s.last_error = f"Session expired after {int(elapsed)}s of inactivity."
                            sessions_to_expire.append(sid)

                for sid in sessions_to_expire:
                    self.close_session(sid, reason="BROWSER_SESSION_EXPIRED")

            except Exception as sweep_exc:
                logger.debug("Interactive browser sweeper exception: %s", sweep_exc)

            self._sweeper_stop_event.wait(timeout=30.0)

    def cleanup_all(self) -> None:
        """Shut down all active sessions and sweeper thread."""
        self._sweeper_stop_event.set()
        with self._lock:
            all_sids = list(self._sessions.keys())

        for sid in all_sids:
            try:
                self.close_session(sid)
            except Exception:
                pass


def get_interactive_browser_manager() -> InteractiveBrowserManager:
    """Access the global InteractiveBrowserManager singleton."""
    return InteractiveBrowserManager.get_instance()
