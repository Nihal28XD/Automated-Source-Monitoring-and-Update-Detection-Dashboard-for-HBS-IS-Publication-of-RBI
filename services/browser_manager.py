"""Centralized Playwright browser automation manager.

Provides robust, production-grade browser automation for JavaScript-rendered
government portals, SPAs (e.g. UDISE+, MOSPI, UPAg), dynamic dropdowns,
and interactive dashboards.

Features:
- Headless Chromium execution with safe container arguments.
- Browser executable discovery across environments (Windows, Linux/Docker, macOS).
- Root-cause error classification with actionable platform-specific remediation.
- Automatic installation fallback for missing browser binaries.
- Safe retry logic and guaranteed resource cleanup (pages, contexts, processes).
- Bounded concurrency and per-domain rate limiting.
- Network interception of Fetch/XHR requests and downloadable responses.
- Minimal headless browser launch verification test helper.
"""

from __future__ import annotations

import asyncio
import atexit
import glob
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Generator, List, Optional, Tuple, Union
from urllib.parse import urlparse

from config.settings import settings
from utils.constants import DEFAULT_MONITOR_USER_AGENT
from utils.exceptions import ScraperError

logger = logging.getLogger(__name__)


def ensure_windows_proactor_loop() -> None:
    """Ensure that WindowsProactorEventLoopPolicy is active on Windows for Playwright subprocess support.

    Tornado, Streamlit, and some legacy environments force WindowsSelectorEventLoopPolicy on Windows.
    However, Playwright requires asynchronous subprocess execution (asyncio.create_subprocess_exec),
    which is only implemented by WindowsProactorEventLoopPolicy on Windows.
    This helper establishes WindowsProactorEventLoopPolicy safely without altering non-Windows environments.
    """
    if sys.platform == "win32":
        try:
            if hasattr(asyncio, "WindowsProactorEventLoopPolicy"):
                curr_policy = asyncio.get_event_loop_policy()
                if not isinstance(curr_policy, asyncio.WindowsProactorEventLoopPolicy):
                    logger.debug(
                        "Setting WindowsProactorEventLoopPolicy (was %s) for Playwright subprocess support.",
                        type(curr_policy).__name__,
                    )
                    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        except Exception as e:
            logger.warning("Could not set WindowsProactorEventLoopPolicy: %s", e)


def get_event_loop_diagnostic_info() -> Tuple[str, str]:
    """Retrieve string descriptions of current asyncio policy and thread event loop type."""
    try:
        policy_name = type(asyncio.get_event_loop_policy()).__name__
    except Exception:
        policy_name = "UnknownPolicy"
    try:
        running_loop = asyncio.get_running_loop()
        loop_name = f"{type(running_loop).__name__} (running)"
    except RuntimeError:
        loop_name = "None (no running loop)"
    return policy_name, loop_name


def get_playwright_version() -> Optional[str]:
    """Retrieve installed Playwright version if available."""
    try:
        import importlib.metadata
        return importlib.metadata.version("playwright")
    except Exception:
        try:
            import playwright
            return getattr(playwright, "__version__", None)
        except Exception:
            return None


def is_chromium_installed() -> bool:
    """Check if Chromium or compatible browser binary exists on disk."""
    return discover_chromium_executable() is not None


def sanitize_diagnostic_text(text: Optional[str]) -> str:
    """Sanitize any passwords, tokens, or credentials from diagnostic text."""
    if not text:
        return ""
    sanitized = re.sub(r"://([^:]+):([^@]+)@", r"://\1:***@", text)
    sanitized = re.sub(r"(token|api[_-]?key|password|secret)=([^&\s]+)", r"\1=***", sanitized, flags=re.IGNORECASE)
    return sanitized


# Configure proactor policy immediately upon module load if running on Windows
ensure_windows_proactor_loop()

SAFE_LAUNCH_ARGS: List[str] = [
    "--disable-gpu",
    "--disable-dev-shm-usage",
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--no-zygote",
    "--no-first-run",
    "--disable-background-networking",
    "--disable-default-apps",
    "--disable-extensions",
    "--disable-sync",
    "--hide-scrollbars",
    "--mute-audio",
]


@dataclass
class BrowserLaunchDiagnostic:
    """Structured diagnostic representation of a browser launch failure."""

    category: str
    summary: str
    remediation: str
    platform: str
    executable_path: Optional[str]
    underlying_exception: str
    raw_error: str
    traceback: Optional[str] = None
    python_version: Optional[str] = None
    playwright_version: Optional[str] = None
    event_loop_policy: Optional[str] = None
    event_loop_type: Optional[str] = None
    browser_installed: Optional[bool] = None
    stages: List[Dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "category": self.category,
            "summary": self.summary,
            "remediation": self.remediation,
            "platform": self.platform,
            "executable_path": self.executable_path,
            "underlying_exception": self.underlying_exception,
            "raw_error": self.raw_error,
            "traceback": self.traceback,
            "python_version": self.python_version,
            "playwright_version": self.playwright_version,
            "event_loop_policy": self.event_loop_policy,
            "event_loop_type": self.event_loop_type,
            "browser_installed": self.browser_installed,
            "stages": self.stages,
        }


def classify_browser_launch_error(
    exc: Exception,
    executable_path: Optional[str] = None,
    traceback_str: Optional[str] = None,
    event_loop_policy: Optional[str] = None,
    event_loop_type: Optional[str] = None,
    stages: Optional[List[Dict[str, str]]] = None,
) -> BrowserLaunchDiagnostic:
    """Classify a browser launch error into actionable root causes with platform remediation."""
    err_str = str(exc)
    err_lower = err_str.lower()
    system_os = platform.system()
    py_exec = sys.executable

    pol_name = event_loop_policy or get_event_loop_diagnostic_info()[0]
    l_type = event_loop_type or get_event_loop_diagnostic_info()[1]
    pw_ver = get_playwright_version()
    is_installed = is_chromium_installed()
    tb_str = traceback_str or (traceback.format_exc() if sys.exc_info()[0] is not None else None)

    if isinstance(exc, NotImplementedError) or "notimplementederror" in err_lower or "subprocess_exec" in err_lower or "windowsselectoreventloop" in err_lower:
        category = "EVENT_LOOP_INCOMPATIBILITY"
        summary = (
            "Headless browser launch failed due to an incompatible asyncio event loop policy on Windows "
            "(WindowsSelectorEventLoop does not support subprocess transport)."
        )
        remediation = (
            "Ensure asyncio uses WindowsProactorEventLoopPolicy on Windows before initializing Playwright: "
            "asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())."
        )
    elif "playwright" in err_lower and ("not installed" in err_lower or "no module named" in err_lower):
        category = "MISSING_PLAYWRIGHT_PACKAGE"
        summary = "Playwright Python package is not installed in the runtime environment."
        remediation = f"Install Playwright in your Python environment: {py_exec} -m pip install playwright"
    elif any(
        k in err_lower
        for k in [
            "missing dependencies",
            "missing libraries",
            "install-deps",
            "libnss3",
            "libnspr4",
            "libatk",
            "libcups",
            "libdrm",
            "libgbm",
            "libasound",
            "libxkbcommon",
            "error while loading shared libraries",
        ]
    ):
        category = "MISSING_SYSTEM_DEPENDENCIES"
        summary = "Chromium binary is present, but host OS is missing required shared system libraries."
        remediation = (
            "Install system OS dependencies by running: "
            "python -m playwright install-deps chromium (as root/sudo). "
            "On Debian/Ubuntu: apt-get update && apt-get install -y libnss3 libatk1.0-0 libasound2 libgbm1 libxkbcommon0"
        )
    elif any(
        k in err_lower
        for k in [
            "executable doesn't exist",
            "please run the following command to download",
            "playwright install",
            "browsertype.launch: executable doesn't exist",
        ]
    ):
        category = "MISSING_CHROMIUM_BINARY"
        summary = "Playwright Chromium browser binary was not found or has not been downloaded."
        if system_os == "Linux":
            remediation = (
                "Install Chromium and required system packages: "
                "python -m playwright install --with-deps chromium (or run scripts/install_browser_dependencies.sh). "
                "Alternatively, set PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH to a system browser binary."
            )
        else:
            remediation = (
                "Install Chromium binary by running: python -m playwright install chromium "
                "(or run scripts/install_browser_dependencies.ps1). "
                "Alternatively, configure PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH to your Chrome or Edge path."
            )
    elif any(k in err_lower for k in ["sandbox", "permission denied", "eacces", "zygote"]):
        category = "SANDBOX_OR_PERMISSION_ERROR"
        summary = "Chromium process failed to start due to OS sandboxing or filesystem permissions."
        remediation = (
            "Ensure container flags '--no-sandbox' and '--disable-setuid-sandbox' are configured. "
            "Verify process user has execution permissions on the Chromium executable."
        )
    elif isinstance(exc, TimeoutError) or any(k in err_lower for k in ["timeout", "timed out"]):
        category = "LAUNCH_TIMEOUT"
        summary = "Chromium launch process timed out before becoming ready."
        remediation = (
            "Increase BROWSER_LAUNCH_TIMEOUT_MS in application configuration (default is 30000ms). "
            "Check host system resource constraints (CPU/memory) and container limits."
        )
    else:
        category = "GENERAL_LAUNCH_FAILURE"
        summary = f"Headless browser launch failed: {type(exc).__name__}: {exc}"
        remediation = (
            "Verify browser installation with 'python -m playwright install chromium'. "
            "Check system logs, disk space, and verify no conflicting browser processes are hanging."
        )

    return BrowserLaunchDiagnostic(
        category=category,
        summary=summary,
        remediation=remediation,
        platform=f"{system_os} ({platform.machine()})",
        executable_path=executable_path,
        underlying_exception=f"{type(exc).__name__}: {exc}",
        raw_error=err_str,
        traceback=tb_str,
        python_version=platform.python_version(),
        playwright_version=pw_ver,
        event_loop_policy=pol_name,
        event_loop_type=l_type,
        browser_installed=is_installed,
        stages=stages or [],
    )


def discover_chromium_executable(explicit_path: Optional[str] = None) -> Optional[str]:
    """Discover a valid Chromium or Chrome executable path across hosting platforms.

    Priority:
    1. Explicit caller-provided path (if valid file).
    2. settings.browser_executable_path (if set and valid file).
    3. Environment variables:
       - PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH
       - CHROME_PATH
       - CHROMIUM_PATH
       - BROWSER_EXECUTABLE_PATH
    4. Platform-specific well-known paths.
    5. PATH lookup via shutil.which.
    """
    if explicit_path and os.path.isfile(explicit_path):
        return os.path.abspath(explicit_path)

    setting_path = getattr(settings, "browser_executable_path", None)
    if setting_path and os.path.isfile(setting_path):
        return os.path.abspath(setting_path)

    for env_var in (
        "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH",
        "CHROME_PATH",
        "CHROMIUM_PATH",
        "BROWSER_EXECUTABLE_PATH",
    ):
        val = os.getenv(env_var)
        if val and os.path.isfile(val):
            return os.path.abspath(val)

    system_os = platform.system()
    candidates: List[str] = []

    if system_os == "Windows":
        prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        prog_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local_app_data = os.environ.get("LOCALAPPDATA", "")

        candidates.extend([
            os.path.join(prog_files, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(prog_files_x86, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(prog_files_x86, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(prog_files, "Microsoft", "Edge", "Application", "msedge.exe"),
        ])
        if local_app_data:
            pw_cache = os.path.join(local_app_data, "ms-playwright")
            if os.path.isdir(pw_cache):
                candidates.extend(glob.glob(os.path.join(pw_cache, "chromium-*", "chrome-win", "chrome.exe")))

    elif system_os == "Linux":
        candidates.extend([
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/snap/bin/chromium",
            "/ms-playwright/chromium-*/chrome-linux/chrome",
        ])
        home = os.path.expanduser("~")
        candidates.extend(glob.glob(f"{home}/.cache/ms-playwright/chromium-*/chrome-linux/chrome"))
        candidates.extend(glob.glob("/ms-playwright/chromium-*/chrome-linux/chrome"))

    elif system_os == "Darwin":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ])
        home = os.path.expanduser("~")
        candidates.extend(glob.glob(f"{home}/Library/Caches/ms-playwright/chromium-*/chrome-mac/Chromium.app/Contents/MacOS/Chromium"))

    for c in candidates:
        if c and os.path.isfile(c):
            return os.path.abspath(c)

    for binary_name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome", "msedge"):
        which_path = shutil.which(binary_name)
        if which_path and os.path.isfile(which_path):
            return os.path.abspath(which_path)

    return None


def attempt_auto_install_chromium() -> bool:
    """Attempt automatic installation of Chromium binary if configured."""
    try:
        logger.info("Attempting auto-installation of Playwright Chromium binary...")
        cmd = [sys.executable, "-m", "playwright", "install", "chromium"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode == 0:
            logger.info("Successfully auto-installed Playwright Chromium.")
            return True
        else:
            logger.warning("Auto-install failed (exit code %d): %s", res.returncode, res.stderr or res.stdout)
            return False
    except Exception as exc:
        logger.warning("Auto-install subprocess error: %s", exc)
        return False


@dataclass
class InterceptedNetworkResponse:
    """Captured Fetch/XHR or download response from browser network observation."""

    url: str
    status: int
    content_type: str
    content_disposition: str = ""
    content: Optional[bytes] = None
    filename: Optional[str] = None
    artifact_type: Optional[str] = None
    headers: Dict[str, str] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class InterceptedNetworkRequest:
    """Captured Fetch/XHR request from browser network observation."""

    url: str
    method: str
    headers: Dict[str, str] = field(default_factory=dict)
    post_data: Optional[str] = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


_thread_playwright_registry: Dict[int, Any] = {}
_thread_pw_lock = threading.Lock()


def get_thread_playwright(create: bool = True) -> Optional[Any]:
    """Retrieve or initialize the single SyncPlaywright instance for the calling thread."""
    tid = threading.get_ident()
    with _thread_pw_lock:
        if tid in _thread_playwright_registry:
            return _thread_playwright_registry[tid]
        if create:
            ensure_windows_proactor_loop()
            from playwright.sync_api import sync_playwright
            pw = sync_playwright().start()
            _thread_playwright_registry[tid] = pw
            return pw
        return None


def stop_thread_playwright(tid: Optional[int] = None) -> None:
    """Stop and unregister the SyncPlaywright instance for a specific or current thread."""
    target_tid = tid if tid is not None else threading.get_ident()
    pw = None
    with _thread_pw_lock:
        pw = _thread_playwright_registry.pop(target_tid, None)
    if pw:
        try:
            pw.stop()
        except Exception:
            pass
    mgr = getattr(BrowserManager, "_instance", None)
    if mgr is not None:
        try:
            with mgr._browser_lock:
                if target_tid in mgr._thread_instances:
                    _, br = mgr._thread_instances.pop(target_tid)
                    if br:
                        try:
                            br.close()
                        except Exception:
                            pass
        except Exception:
            pass


class PageSession(tuple):
    """Backwards-compatible tuple subclass representing (page, context).

    Permits both standard tuple unpacking:
        with bm.page_session(url) as (page, context):
            ...
    and direct page attribute delegation:
        with bm.page_session(url) as page:
            page.goto(...)
            page.wait_for_load_state(...)
    """

    def __new__(cls, page: Any, context: Any) -> "PageSession":
        return super().__new__(cls, (page, context))

    @property
    def page(self) -> Any:
        return self[0]

    @property
    def context(self) -> Any:
        return self[1]

    def __getattr__(self, name: str) -> Any:
        return getattr(self[0], name)


class BrowserManager:
    """Thread-safe manager for Playwright headless Chromium instances and contexts."""

    _instance: Optional["BrowserManager"] = None
    _lock = threading.Lock()

    def __init__(
        self,
        max_concurrency: int = 2,
        min_domain_interval_sec: float = 1.0,
        default_timeout_ms: int = 30000,
    ) -> None:
        self.max_concurrency = max_concurrency
        self.min_domain_interval_sec = min_domain_interval_sec
        self.default_timeout_ms = default_timeout_ms

        self._semaphore = threading.Semaphore(max_concurrency)
        self._domain_lock = threading.Lock()
        self._domain_last_request: Dict[str, float] = {}

        self._active_contexts: List[Any] = []
        self._thread_instances: Dict[int, Tuple[Any, Any]] = {}
        self._browser_lock = threading.RLock()
        self._is_closed = False

    @property
    def _playwright_instance(self) -> Optional[Any]:
        tid = threading.get_ident()
        with self._browser_lock:
            if tid in self._thread_instances:
                return self._thread_instances[tid][0]
            if self._thread_instances:
                return next(iter(self._thread_instances.values()))[0]
            return None

    @_playwright_instance.setter
    def _playwright_instance(self, value: Optional[Any]) -> None:
        tid = threading.get_ident()
        with self._browser_lock:
            curr_b = self._thread_instances.get(tid, (None, None))[1]
            if value is None and curr_b is None:
                self._thread_instances.pop(tid, None)
            else:
                self._thread_instances[tid] = (value, curr_b)

    @property
    def _browser_instance(self) -> Optional[Any]:
        tid = threading.get_ident()
        with self._browser_lock:
            if tid in self._thread_instances:
                return self._thread_instances[tid][1]
            if self._thread_instances:
                return next(iter(self._thread_instances.values()))[1]
            return None

    @_browser_instance.setter
    def _browser_instance(self, value: Optional[Any]) -> None:
        tid = threading.get_ident()
        with self._browser_lock:
            curr_p = self._thread_instances.get(tid, (None, None))[0]
            if value is None and curr_p is None:
                self._thread_instances.pop(tid, None)
            else:
                self._thread_instances[tid] = (curr_p, value)

    @classmethod
    def get_instance(cls) -> "BrowserManager":
        """Obtain the global BrowserManager singleton instance."""
        if cls._instance is None or cls._instance._is_closed:
            with cls._lock:
                if cls._instance is None or cls._instance._is_closed:
                    max_conc = getattr(settings, "max_browser_concurrency", 2)
                    timeout_ms = getattr(settings, "browser_timeout_ms", 30000)
                    cls._instance = cls(
                        max_concurrency=max_conc,
                        default_timeout_ms=timeout_ms,
                    )
                    atexit.register(cls._instance.shutdown)
        return cls._instance

    @staticmethod
    def extract_domain(url: str) -> str:
        """Extract canonical netloc hostname from URL for rate limiting."""
        if not url:
            return ""
        try:
            parsed = urlparse(url)
            return (parsed.netloc or parsed.path).lower().split(":")[0]
        except Exception:
            return ""

    @staticmethod
    def discover_chromium_executable(explicit_path: Optional[str] = None) -> Optional[str]:
        """Discover a valid Chromium or Chrome executable path across hosting platforms."""
        return discover_chromium_executable(explicit_path)

    @staticmethod
    def attempt_auto_install_chromium() -> bool:
        """Attempt automatic installation of Chromium binary if configured."""
        return attempt_auto_install_chromium()

    def _throttle_domain(self, domain: str) -> None:
        """Enforce domain-level rate limiting between successive browser accesses."""
        if not domain:
            return
        with self._domain_lock:
            now = time.time()
            last_ts = self._domain_last_request.get(domain, 0.0)
            elapsed = now - last_ts
            if elapsed < self.min_domain_interval_sec:
                sleep_needed = self.min_domain_interval_sec - elapsed
                time.sleep(sleep_needed)
            self._domain_last_request[domain] = time.time()

    def _ensure_browser(self) -> Any:
        """Ensure the headless Chromium browser process is running with retry and safe diagnostics."""
        tid = threading.get_ident()
        ensure_windows_proactor_loop()

        with self._browser_lock:
            if self._is_closed:
                raise ScraperError("BrowserManager has already been shut down.")

            inst = self._thread_instances.get(tid)
            if inst and inst[1] is not None:
                try:
                    if inst[1].is_connected():
                        return inst[1]
                except Exception:
                    pass
                # Stale or disconnected instance - clean up before relaunching
                self._cleanup_thread_unlocked(tid)

            try:
                from playwright.sync_api import sync_playwright
            except ImportError as exc:
                pol_name, loop_name = get_event_loop_diagnostic_info()
                diag = classify_browser_launch_error(
                    exc,
                    event_loop_policy=pol_name,
                    event_loop_type=loop_name,
                    stages=[{"stage": "PLAYWRIGHT_IMPORT", "status": "FAILED", "error": str(exc)}],
                )
                formatted_msg = (
                    f"BROWSER_LAUNCH_FAILED [{diag.category}]: {diag.summary}\n"
                    f"Platform: {diag.platform} | Python: {sys.executable}\n"
                    f"Remediation: {diag.remediation}"
                )
                raise ScraperError(formatted_msg) from exc

            launch_timeout = getattr(settings, "browser_launch_timeout_ms", 30000)
            auto_install = getattr(settings, "browser_auto_install", True)

            explicit_path = getattr(settings, "browser_executable_path", None)
            env_path = (
                os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
                or os.getenv("CHROME_PATH")
                or os.getenv("CHROMIUM_PATH")
                or os.getenv("BROWSER_EXECUTABLE_PATH")
            )
            configured_path = explicit_path or env_path
            target_executable = discover_chromium_executable(configured_path) if configured_path else None

            max_launch_attempts = 2
            last_diagnostic: Optional[BrowserLaunchDiagnostic] = None
            stages: List[Dict[str, str]] = []

            for attempt in range(1, max_launch_attempts + 1):
                stages.clear()
                try:
                    ensure_windows_proactor_loop()
                    pol_name, loop_name = get_event_loop_diagnostic_info()
                    stages.append({"stage": "EVENT_LOOP_POLICY_CHECK", "status": "SUCCESS", "detail": f"{pol_name} ({loop_name})"})

                    pw_inst = get_thread_playwright(create=True)
                    stages.append({"stage": "PLAYWRIGHT_START", "status": "SUCCESS"})
                    self._thread_instances[tid] = (pw_inst, None)

                    launch_kwargs: Dict[str, Any] = {
                        "headless": getattr(settings, "headless_browser", True),
                        "args": SAFE_LAUNCH_ARGS,
                        "timeout": launch_timeout,
                    }
                    if target_executable:
                        launch_kwargs["executable_path"] = target_executable

                    logger.info(
                        "Launching headless Chromium browser process (attempt %d/%d, thread=%d, executable=%s)...",
                        attempt,
                        max_launch_attempts,
                        tid,
                        target_executable or "Playwright bundled",
                    )
                    br_inst = pw_inst.chromium.launch(**launch_kwargs)
                    stages.append({
                        "stage": "CHROMIUM_LAUNCH",
                        "status": "SUCCESS",
                        "detail": f"Version={getattr(br_inst, 'version', 'unknown')}",
                    })
                    self._thread_instances[tid] = (pw_inst, br_inst)
                    logger.info(
                        "Headless Chromium successfully initialized on thread %d (version: %s).",
                        tid,
                        getattr(br_inst, "version", "unknown"),
                    )
                    return br_inst

                except Exception as exc:
                    self._cleanup_thread_unlocked(tid)
                    pol_name, loop_name = get_event_loop_diagnostic_info()
                    stages.append({
                        "stage": "CHROMIUM_LAUNCH",
                        "status": "FAILED",
                        "error": f"{type(exc).__name__}: {exc}",
                    })
                    tb_str = traceback.format_exc()
                    last_diagnostic = classify_browser_launch_error(
                        exc,
                        executable_path=target_executable,
                        traceback_str=tb_str,
                        event_loop_policy=pol_name,
                        event_loop_type=loop_name,
                        stages=list(stages),
                    )
                    logger.warning(
                        "Chromium launch attempt %d/%d failed on thread %d [%s]: %s",
                        attempt,
                        max_launch_attempts,
                        tid,
                        last_diagnostic.category,
                        exc,
                    )

                    # Check if missing binary and fallback to discovered system browser or auto-install
                    if last_diagnostic.category == "MISSING_CHROMIUM_BINARY":
                        if not target_executable:
                            discovered = discover_chromium_executable()
                            if discovered:
                                logger.info("Discovered system Chromium at %s. Retrying launch...", discovered)
                                target_executable = discovered
                                continue

                        if auto_install and attempt < max_launch_attempts:
                            installed_ok = attempt_auto_install_chromium()
                            if installed_ok:
                                continue

                    if attempt < max_launch_attempts:
                        time.sleep(1.0)

            # All attempts exhausted
            with _thread_pw_lock:
                failed_pw = _thread_playwright_registry.pop(tid, None)
            if failed_pw:
                try:
                    failed_pw.stop()
                except Exception:
                    pass
            self._thread_instances.pop(tid, None)

            assert last_diagnostic is not None
            formatted_msg = (
                f"BROWSER_LAUNCH_FAILED [{last_diagnostic.category}]: {last_diagnostic.summary}\n"
                f"Platform: {last_diagnostic.platform} | Python: {sys.executable}\n"
                f"Playwright Version: {last_diagnostic.playwright_version or 'unknown'}\n"
                f"Event Loop Policy: {last_diagnostic.event_loop_policy} (thread loop: {last_diagnostic.event_loop_type})\n"
                f"Searched Executable: {last_diagnostic.executable_path or 'Playwright default cache'}\n"
                f"Browser Installed: {last_diagnostic.browser_installed}\n"
                f"Underlying Error: {last_diagnostic.underlying_exception}\n"
                f"Remediation: {last_diagnostic.remediation}"
            )
            sanitized_msg = sanitize_diagnostic_text(formatted_msg)
            logger.error(
                "All Chromium launch attempts failed on thread %d:\n%s\nDiagnostic Traceback:\n%s",
                tid,
                sanitized_msg,
                sanitize_diagnostic_text(last_diagnostic.traceback or "No traceback recorded"),
            )
            raise ScraperError(sanitized_msg)

    def _cleanup_thread_unlocked(self, tid: int) -> None:
        """Internal cleanup helper for a specific thread without re-acquiring browser lock."""
        if tid in self._thread_instances:
            pw, br = self._thread_instances.pop(tid)
            if br:
                try:
                    br.close()
                except Exception:
                    pass

    def _cleanup_browser_unlocked(self) -> None:
        """Internal cleanup helper without re-acquiring browser lock across all threads."""
        for ctx in list(self._active_contexts):
            try:
                ctx.close()
            except Exception:
                pass
        self._active_contexts.clear()

        for tid in list(self._thread_instances.keys()):
            self._cleanup_thread_unlocked(tid)

    def shutdown(self) -> None:
        """Terminate all active browser sessions, contexts, and processes across all threads."""
        with self._browser_lock:
            if self._is_closed:
                return
            self._is_closed = True
            logger.info("Shutting down BrowserManager and closing Chromium...")
            self._cleanup_browser_unlocked()
            logger.info("BrowserManager shutdown complete.")
        with _thread_pw_lock:
            all_pw = list(_thread_playwright_registry.values())
            _thread_playwright_registry.clear()
        for pw in all_pw:
            if pw:
                try:
                    pw.stop()
                except Exception:
                    pass

    @classmethod
    def verify_headless_browser(cls, timeout_ms: int = 15000) -> Tuple[bool, str, Dict[str, Any]]:
        """Verify browser launchability with a minimal headless Chromium test.

        Launches Chromium, opens a blank page, executes a JavaScript expression,
        validates the result, and tears down all resources cleanly.

        Returns:
            (success: bool, message: str, details: Dict[str, Any])
        """
        ensure_windows_proactor_loop()
        pol_name, loop_name = get_event_loop_diagnostic_info()
        pw_ver = get_playwright_version()
        target_executable = discover_chromium_executable()
        is_installed = target_executable is not None or is_chromium_installed()

        stages: List[Dict[str, str]] = [
            {"stage": "EVENT_LOOP_POLICY_CHECK", "status": "SUCCESS", "detail": f"{pol_name} ({loop_name})"}
        ]

        details: Dict[str, Any] = {
            "platform": f"{platform.system()} ({platform.machine()})",
            "python_executable": sys.executable,
            "python_version": platform.python_version(),
            "playwright_version": pw_ver,
            "event_loop_policy": pol_name,
            "event_loop_type": loop_name,
            "browser_installed": is_installed,
            "executable_path": target_executable,
            "timeout_ms": timeout_ms,
            "browser_version": None,
            "user_agent": None,
            "error_category": None,
            "remediation": None,
            "stages": stages,
        }

        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            diag = classify_browser_launch_error(exc, event_loop_policy=pol_name, event_loop_type=loop_name)
            details["error_category"] = diag.category
            details["remediation"] = diag.remediation
            msg = f"VERIFICATION_FAILED [{diag.category}]: {diag.summary}. Remediation: {diag.remediation}"
            return False, msg, details

        tid = threading.get_ident()
        existing_pw = get_thread_playwright(create=False)
        p = None
        browser = None
        created_p = False
        try:
            if existing_pw is not None:
                p = existing_pw
                created_p = False
                stages.append({"stage": "PLAYWRIGHT_START", "status": "REUSED"})
            else:
                stages.append({"stage": "PLAYWRIGHT_START", "status": "ATTEMPTING"})
                p = get_thread_playwright(create=True)
                created_p = True
                stages[-1]["status"] = "SUCCESS"

            launch_kwargs: Dict[str, Any] = {
                "headless": True,
                "args": SAFE_LAUNCH_ARGS,
                "timeout": timeout_ms,
            }
            if target_executable:
                launch_kwargs["executable_path"] = target_executable

            stages.append({"stage": "CHROMIUM_LAUNCH", "status": "ATTEMPTING"})
            browser = p.chromium.launch(**launch_kwargs)
            browser_version = getattr(browser, "version", "unknown")
            details["browser_version"] = browser_version
            stages[-1]["status"] = "SUCCESS"
            stages[-1]["detail"] = f"Version={browser_version}"

            stages.append({"stage": "PAGE_OPEN", "status": "ATTEMPTING"})
            page = browser.new_page()
            ua = page.evaluate("() => navigator.userAgent")
            details["user_agent"] = ua
            page.close()
            stages[-1]["status"] = "SUCCESS"

            msg = f"Headless Chromium verified successfully (version: {browser_version})."
            return True, msg, details
        except Exception as exc:
            tb_str = traceback.format_exc()
            diag = classify_browser_launch_error(
                exc,
                details.get("executable_path"),
                traceback_str=tb_str,
                event_loop_policy=pol_name,
                event_loop_type=loop_name,
                stages=list(stages),
            )
            details["error_category"] = diag.category
            details["remediation"] = diag.remediation
            details["raw_error"] = str(exc)
            details["traceback"] = tb_str
            msg = (
                f"VERIFICATION_FAILED [{diag.category}]: {diag.summary}\n"
                f"Platform: {diag.platform} | Python: {sys.executable}\n"
                f"Event Loop: {pol_name} ({loop_name})\n"
                f"Underlying Error: {diag.underlying_exception}\n"
                f"Remediation: {diag.remediation}"
            )
            return False, sanitize_diagnostic_text(msg), details
        finally:
            if browser:
                try:
                    browser.close()
                except Exception:
                    pass
            if p and created_p:
                stop_thread_playwright(tid)

    @contextmanager
    def page_session(
        self,
        target_url: str,
        domain: Optional[str] = None,
        timeout_ms: Optional[int] = None,
        user_agent: Optional[str] = None,
        viewport_width: int = 1920,
        viewport_height: int = 1080,
    ) -> Generator[PageSession, None, None]:
        """Managed context yielding an isolated (page, context) pair with guaranteed cleanup.

        Args:
            target_url: Primary target URL to be accessed.
            domain: Domain name for rate limiting (inferred from target_url if omitted).
            timeout_ms: Page default timeout in milliseconds.
            user_agent: Custom User-Agent header (falls back to configured monitor UA).
            viewport_width: Browser viewport width.
            viewport_height: Browser viewport height.

        Yields:
            (page, context) Playwright Page and BrowserContext objects (wrapped as PageSession).
        """
        dom = domain or self.extract_domain(target_url)
        eff_timeout = timeout_ms if timeout_ms is not None else self.default_timeout_ms
        ua = user_agent or getattr(settings, "monitor_user_agent", DEFAULT_MONITOR_USER_AGENT)

        self._semaphore.acquire()
        try:
            self._throttle_domain(dom)
            browser = self._ensure_browser()

            context = browser.new_context(
                user_agent=ua,
                viewport={"width": viewport_width, "height": viewport_height},
                accept_downloads=True,
                ignore_https_errors=False,  # Strict TLS enforcement
            )
            with self._browser_lock:
                self._active_contexts.append(context)

            page = context.new_page()
            page.set_default_timeout(eff_timeout)
            page.set_default_navigation_timeout(eff_timeout)

            try:
                yield PageSession(page, context)
            finally:
                try:
                    page.close()
                except Exception:
                    pass
                try:
                    context.close()
                except Exception:
                    pass
                with self._browser_lock:
                    if context in self._active_contexts:
                        self._active_contexts.remove(context)
        finally:
            self._semaphore.release()

    @staticmethod
    def setup_network_interceptors(
        page: Any,
        captured_requests: List[InterceptedNetworkRequest],
        captured_responses: List[InterceptedNetworkResponse],
        allow_json_data: bool = True,
    ) -> None:
        """Attach request and response listeners to observe and capture Fetch/XHR traffic."""
        from scrapers.dashboard_scraper import validate_artifact_bytes

        def on_request(request: Any) -> None:
            try:
                req_url = request.url
                method = request.method.upper()
                headers = dict(request.headers)
                post_data = request.post_data

                is_data_req = (
                    request.resource_type in ("fetch", "xhr")
                    or any(k in req_url.lower() for k in ["api", "catalog", "search", "export", "download", "report", "data"])
                )
                if is_data_req:
                    captured_requests.append(
                        InterceptedNetworkRequest(
                            url=req_url,
                            method=method,
                            headers=headers,
                            post_data=post_data,
                        )
                    )
            except Exception:
                pass

        def on_response(response: Any) -> None:
            try:
                resp_url = response.url
                status = response.status
                headers = dict(response.headers)
                ct = headers.get("content-type", "").lower()
                cd = headers.get("content-disposition", "")

                is_attachment = "attachment" in cd.lower()
                is_binary_doc = any(t in ct for t in ["pdf", "spreadsheet", "excel", "octet-stream", "csv", "zip"])
                is_json_api = allow_json_data and any(t in ct for t in ["json", "javascript"]) and status == 200
                has_doc_ext = any(resp_url.lower().endswith(ext) for ext in [".pdf", ".xlsx", ".xls", ".csv", ".zip"])

                if (is_attachment or is_binary_doc or is_json_api or has_doc_ext) and status == 200:
                    try:
                        body = response.body()
                    except Exception:
                        body = None

                    if body and len(body) > 0:
                        fn = None
                        if "filename=" in cd:
                            parts = cd.split("filename=")
                            if len(parts) > 1:
                                fn = parts[1].split(";")[0].strip("\"' ")
                        if not fn:
                            parsed_path = urlparse(resp_url).path
                            base = os.path.basename(parsed_path)
                            if "." in base:
                                fn = base

                        is_valid, art_type, _ = validate_artifact_bytes(
                            body,
                            filename=fn,
                            mime_type=ct,
                            allow_json=allow_json_data,
                        )
                        if is_valid or is_json_api:
                            captured_responses.append(
                                InterceptedNetworkResponse(
                                    url=resp_url,
                                    status=status,
                                    content_type=ct,
                                    content_disposition=cd,
                                    content=body,
                                    filename=fn,
                                    artifact_type=art_type,
                                    headers=headers,
                                )
                            )
            except Exception:
                pass

        page.on("request", on_request)
        page.on("response", on_response)

    @staticmethod
    def capture_download_event(
        page: Any,
        click_callable: Callable[[], None],
        timeout_ms: int = 15000,
    ) -> Tuple[Optional[bytes], Optional[str], Optional[str]]:
        """Trigger an action expected to prompt a browser file download and retrieve content.

        Returns:
            (content_bytes, suggested_filename, download_url)
        """
        temp_file: Optional[str] = None
        try:
            with page.expect_download(timeout=timeout_ms) as download_info:
                click_callable()

            download = download_info.value
            fn = download.suggested_filename
            dl_url = download.url

            suffix = os.path.splitext(fn)[1] if fn else ".dat"
            fd, temp_file = tempfile.mkstemp(prefix="rbi_browser_dl_", suffix=suffix)
            os.close(fd)
            download.save_as(temp_file)

            with open(temp_file, "rb") as f:
                content = f.read()

            return content, fn, dl_url
        except Exception as exc:
            logger.debug("Browser download capture did not complete via expect_download: %s", exc)
            return None, None, None
        finally:
            if temp_file and os.path.exists(temp_file):
                try:
                    os.remove(temp_file)
                except Exception:
                    pass


def get_browser_manager() -> BrowserManager:
    """Convenience accessor for the global BrowserManager singleton."""
    return BrowserManager.get_instance()
