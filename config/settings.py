"""Application configuration and environment settings.

This module is responsible only for loading environment variables, coercing
values into appropriate Python types, validating configuration, and exposing a
shared settings object for the application.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_dotenv() -> None:
    """Load environment variables from .env when python-dotenv is available."""
    try:
        dotenv = import_module("dotenv")
        load_dotenv = getattr(dotenv, "load_dotenv")
    except ImportError:  # pragma: no cover - defensive fallback for environments without python-dotenv
        return

    load_dotenv(PROJECT_ROOT / ".env", override=False)


_load_dotenv()


from utils.constants import validate_user_agent


def _get_env_str(name: str, default: str) -> str:
    """Read a string environment variable with a fallback default."""
    return os.getenv(name, default)


def _get_env_float(name: str, default: float) -> float:
    """Read a float environment variable with a fallback default."""
    raw_value = os.getenv(name)
    if raw_value is None or raw_value == "":
        return default
    try:
        return float(raw_value)
    except ValueError as exc:
        raise ValueError(f"Environment variable '{name}' must be a float.") from exc


def _get_env_int(name: str, default: int) -> int:
    """Read an integer environment variable with a fallback default."""
    raw_value = os.getenv(name)
    if raw_value is None or raw_value == "":
        return default

    try:
        return int(raw_value)
    except ValueError as exc:
        raise ValueError(f"Environment variable '{name}' must be an integer.") from exc


def _get_env_bool(name: str, default: bool) -> bool:
    """Read a boolean environment variable with a fallback default."""
    raw_value = os.getenv(name)
    if raw_value is None or raw_value == "":
        return default

    normalized_value = raw_value.strip().lower()
    if normalized_value in {"1", "true", "yes", "on"}:
        return True
    if normalized_value in {"0", "false", "no", "off"}:
        return False

    raise ValueError(f"Environment variable '{name}' must be a boolean.")


def _get_env_optional_int(name: str, default: Optional[int] = None) -> Optional[int]:
    """Read an optional integer environment variable with a fallback default."""
    raw_val = os.getenv(name)
    if raw_val is None or raw_val.strip() == "":
        return default
    if raw_val.strip().lower() in ("none", "0", "false", "disabled", "no"):
        return None
    try:
        return int(raw_val.strip())
    except ValueError:
        return default


@dataclass
class Settings:
    """Application settings container with validation and directory helpers."""

    app_name: str
    app_version: str
    database_url: str
    check_interval_minutes: int
    smtp_server: str
    smtp_port: int
    email_address: str
    email_password: str
    smtp_use_tls: bool = True
    smtp_timeout: int = 15
    smtp_fallback_port: Optional[int] = 465
    notification_recipient: str = ""
    notifications_enabled: bool = True
    log_level: str = "INFO"
    headless_browser: bool = True
    browser_executable_path: Optional[str] = None
    browser_launch_timeout_ms: int = 30000
    browser_timeout_ms: int = 30000
    max_browser_concurrency: int = 2
    allow_browser_fallback: bool = True
    browser_auto_install: bool = True
    table_execution_timeout_seconds: int = 60
    table_first_pass_timeout_seconds: int = 60
    table_final_pass_max_timeout_seconds: int = 600
    table_final_pass_stall_seconds: int = 90
    request_timeout: int = 30
    max_retries: int = 3
    enterprise_ca_bundle: Optional[str] = None
    user_agent: str = "Source-Monitor/1.0 (RBI-Source-Monitor; +https://github.com/rbi-monitor)"
    monitor_user_agent: str = "Source-Monitor/1.0 (RBI-Source-Monitor; +https://github.com/rbi-monitor)"
    http_connect_timeout: float = 10.0
    http_read_timeout: float = 30.0
    http_total_timeout: float = 40.0
    http_max_retries: int = 3
    http_backoff_factor: float = 1.0
    http_max_backoff_seconds: float = 30.0
    http_max_concurrent_per_source: int = 1
    http_min_request_interval_seconds: float = 1.0
    max_document_size_bytes: int = 150 * 1024 * 1024  # 150 MiB
    scheduler_time: str = "04:00"
    scheduler_timezone: str = "Asia/Kolkata"
    scheduler_enabled: bool = True
    scheduler_window_start: str = "08:00"
    scheduler_window_end: str = "20:00"
    scheduler_jitter_minutes: int = 30
    scheduler_jitter_enabled: bool = True
    scheduler_seed: str = "rbi_monitor_scheduler_salt"
    scheduler_daily_variation_minutes: int = 240
    scheduler_min_source_interval_seconds: int = 30
    scheduler_max_concurrent_requests_per_source: int = 1
    scheduler_max_concurrent_requests: int = 5
    scheduler_retry_delay_minutes: int = 15
    scheduler_max_retries: int = 2
    scheduler_job_lease_timeout_seconds: int = 300
    scheduler_job_heartbeat_interval_seconds: int = 30
    scheduler_worker_id: Optional[str] = None
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_timeout: int = 30
    db_pool_recycle: int = 1800
    base_dir: Path = field(init=False)
    data_dir: Path = field(init=False)
    database_dir: Path = field(init=False)
    log_dir: Path = field(init=False)
    report_dir: Path = field(init=False)

    def __post_init__(self) -> None:
        """Initialize runtime directories and ensure they exist."""
        self.base_dir = PROJECT_ROOT
        self.data_dir = self.base_dir / "data"
        self.database_dir = self.base_dir / "database"
        self.log_dir = self.base_dir / "logs"
        self.report_dir = self.base_dir / "reports"

        for directory in (
            self.data_dir,
            self.database_dir,
            self.log_dir,
            self.report_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    @property
    def database_url_masked(self) -> str:
        """Return database URL with password masked for safe logging."""
        import re
        return re.sub(r"://([^:]+):([^@]+)@", r"://\1:***@", self.database_url)

    def validate(self) -> None:
        """Validate configuration values and raise an error if invalid."""
        import re
        if self.db_pool_size < 1:
            raise ValueError("DB_POOL_SIZE must be at least 1.")
        if self.db_max_overflow < 0:
            raise ValueError("DB_MAX_OVERFLOW must be greater than or equal to 0.")
        if self.db_pool_timeout < 1:
            raise ValueError("DB_POOL_TIMEOUT must be at least 1.")
        if self.db_pool_recycle < 0:
            raise ValueError("DB_POOL_RECYCLE must be greater than or equal to 0.")
        if self.check_interval_minutes <= 0:
            raise ValueError("CHECK_INTERVAL_MINUTES must be greater than 0.")
        if self.smtp_port <= 0:
            raise ValueError("SMTP_PORT must be greater than 0.")
        if self.request_timeout <= 0:
            raise ValueError("REQUEST_TIMEOUT must be greater than 0.")
        if self.http_connect_timeout <= 0:
            raise ValueError("HTTP_CONNECT_TIMEOUT must be greater than 0.")
        if self.http_read_timeout <= 0:
            raise ValueError("HTTP_READ_TIMEOUT must be greater than 0.")
        if self.http_total_timeout <= 0:
            raise ValueError("HTTP_TOTAL_TIMEOUT must be greater than 0.")
        if self.http_max_retries < 0:
            raise ValueError("HTTP_MAX_RETRIES must be greater than or equal to 0.")
        if self.http_backoff_factor < 0:
            raise ValueError("HTTP_BACKOFF_FACTOR must be greater than or equal to 0.")
        if self.http_max_backoff_seconds < 0:
            raise ValueError("HTTP_MAX_BACKOFF_SECONDS must be greater than or equal to 0.")
        if self.http_max_concurrent_per_source < 1:
            raise ValueError("HTTP_MAX_CONCURRENT_PER_SOURCE must be at least 1.")
        if self.http_min_request_interval_seconds < 0:
            raise ValueError("HTTP_MIN_REQUEST_INTERVAL_SECONDS must be greater than or equal to 0.")
        if self.max_document_size_bytes <= 0:
            raise ValueError("MAX_DOCUMENT_SIZE_BYTES must be greater than 0.")
        if self.monitor_user_agent:
            validate_user_agent(self.monitor_user_agent)
        if self.max_retries < 0:
            raise ValueError("MAX_RETRIES must be greater than or equal to 0.")
        if self.scheduler_jitter_minutes < 0:
            raise ValueError("SCHEDULER_JITTER_MINUTES must be greater than or equal to 0.")
        if self.scheduler_min_source_interval_seconds < 0:
            raise ValueError("SCHEDULER_MIN_SOURCE_INTERVAL_SECONDS must be greater than or equal to 0.")
        if self.scheduler_max_concurrent_requests_per_source < 1:
            raise ValueError("SCHEDULER_MAX_CONCURRENT_REQUESTS_PER_SOURCE must be at least 1.")
        if self.scheduler_max_concurrent_requests < 1:
            raise ValueError("SCHEDULER_MAX_CONCURRENT_REQUESTS must be at least 1.")
        if self.scheduler_retry_delay_minutes < 0:
            raise ValueError("SCHEDULER_RETRY_DELAY_MINUTES must be greater than or equal to 0.")
        if self.scheduler_max_retries < 0:
            raise ValueError("SCHEDULER_MAX_RETRIES must be greater than or equal to 0.")
        time_pattern = r"^([01]?\d|2[0-3]):[0-5]\d$"
        if not re.match(time_pattern, str(self.scheduler_window_start).strip()):
            raise ValueError(f"SCHEDULER_WINDOW_START must be in 'HH:MM' 24-hour format (e.g. '08:00'), got '{self.scheduler_window_start}'.")
        if not re.match(time_pattern, str(self.scheduler_window_end).strip()):
            raise ValueError(f"SCHEDULER_WINDOW_END must be in 'HH:MM' 24-hour format (e.g. '20:00'), got '{self.scheduler_window_end}'.")
        if not re.match(time_pattern, str(self.scheduler_time).strip()):
            raise ValueError(f"SCHEDULER_TIME must be in 'HH:MM' 24-hour format (e.g. '04:00'), got '{self.scheduler_time}'.")

    def as_dict(self) -> dict[str, Any]:
        """Return a serializable dictionary of the current settings."""
        return {
            "app_name": self.app_name,
            "app_version": self.app_version,
            "database_url": self.database_url_masked,
            "db_pool_size": self.db_pool_size,
            "db_max_overflow": self.db_max_overflow,
            "db_pool_timeout": self.db_pool_timeout,
            "db_pool_recycle": self.db_pool_recycle,
            "check_interval_minutes": self.check_interval_minutes,
            "smtp_server": self.smtp_server,
            "smtp_port": self.smtp_port,
            "email_address": self.email_address,
            "email_password": "***" if self.email_password else "",
            "smtp_use_tls": self.smtp_use_tls,
            "smtp_timeout": self.smtp_timeout,
            "smtp_fallback_port": self.smtp_fallback_port,
            "notification_recipient": self.notification_recipient,
            "notifications_enabled": self.notifications_enabled,
            "log_level": self.log_level,
            "headless_browser": self.headless_browser,
            "browser_executable_path": self.browser_executable_path,
            "browser_launch_timeout_ms": self.browser_launch_timeout_ms,
            "browser_timeout_ms": self.browser_timeout_ms,
            "max_browser_concurrency": self.max_browser_concurrency,
            "allow_browser_fallback": self.allow_browser_fallback,
            "browser_auto_install": self.browser_auto_install,
            "table_execution_timeout_seconds": self.table_execution_timeout_seconds,
            "table_first_pass_timeout_seconds": self.table_first_pass_timeout_seconds,
            "table_final_pass_max_timeout_seconds": self.table_final_pass_max_timeout_seconds,
            "table_final_pass_stall_seconds": self.table_final_pass_stall_seconds,
            "request_timeout": self.request_timeout,
            "max_retries": self.max_retries,
            "enterprise_ca_bundle": self.enterprise_ca_bundle,
            "user_agent": self.user_agent,
            "monitor_user_agent": self.monitor_user_agent,
            "http_connect_timeout": self.http_connect_timeout,
            "http_read_timeout": self.http_read_timeout,
            "http_total_timeout": self.http_total_timeout,
            "http_max_retries": self.http_max_retries,
            "http_backoff_factor": self.http_backoff_factor,
            "http_max_backoff_seconds": self.http_max_backoff_seconds,
            "http_max_concurrent_per_source": self.http_max_concurrent_per_source,
            "http_min_request_interval_seconds": self.http_min_request_interval_seconds,
            "scheduler_time": self.scheduler_time,
            "scheduler_timezone": self.scheduler_timezone,
            "scheduler_enabled": self.scheduler_enabled,
            "scheduler_window_start": self.scheduler_window_start,
            "scheduler_window_end": self.scheduler_window_end,
            "scheduler_jitter_minutes": self.scheduler_jitter_minutes,
            "scheduler_jitter_enabled": self.scheduler_jitter_enabled,
            "scheduler_seed": self.scheduler_seed,
            "scheduler_daily_variation_minutes": self.scheduler_daily_variation_minutes,
            "scheduler_min_source_interval_seconds": self.scheduler_min_source_interval_seconds,
            "scheduler_max_concurrent_requests_per_source": self.scheduler_max_concurrent_requests_per_source,
            "scheduler_max_concurrent_requests": self.scheduler_max_concurrent_requests,
            "scheduler_retry_delay_minutes": self.scheduler_retry_delay_minutes,
            "scheduler_max_retries": self.scheduler_max_retries,
            "scheduler_job_lease_timeout_seconds": self.scheduler_job_lease_timeout_seconds,
            "scheduler_job_heartbeat_interval_seconds": self.scheduler_job_heartbeat_interval_seconds,
            "scheduler_worker_id": self.scheduler_worker_id,
            "base_dir": str(self.base_dir),
            "data_dir": str(self.data_dir),
            "database_dir": str(self.database_dir),
            "log_dir": str(self.log_dir),
            "report_dir": str(self.report_dir),
        }


def _resolve_database_url(raw_url: str) -> str:
    """Resolve relative SQLite database paths relative to PROJECT_ROOT."""
    if raw_url.startswith("sqlite:///"):
        db_path_str = raw_url[len("sqlite:///"):].strip()
        db_path = Path(db_path_str)
        if not db_path.is_absolute():
            abs_db_path = (PROJECT_ROOT / db_path).resolve()
            return f"sqlite:///{abs_db_path.as_posix()}"
    return raw_url


smtp_srv = os.getenv("SMTP_HOST") or os.getenv("SMTP_SERVER", "smtp.gmail.com")
email_usr = os.getenv("SMTP_USERNAME") or os.getenv("EMAIL_ADDRESS", "")
email_pwd = os.getenv("SMTP_PASSWORD") or os.getenv("EMAIL_PASSWORD", "")
recipient_cfg = os.getenv("NOTIFICATION_RECIPIENT") or email_usr

settings = Settings(
    app_name=_get_env_str("APP_NAME", "Automated Source Monitoring and Update Detection Dashboard for RBI"),
    app_version=_get_env_str("APP_VERSION", "1.0.0"),
    database_url=_resolve_database_url(_get_env_str("DATABASE_URL", "sqlite:///database/rbi_monitor.db")),
    check_interval_minutes=_get_env_int("CHECK_INTERVAL_MINUTES", 30),
    smtp_server=smtp_srv,
    smtp_port=_get_env_int("SMTP_PORT", 587),
    email_address=email_usr,
    email_password=email_pwd,
    smtp_use_tls=_get_env_bool("SMTP_USE_TLS", True),
    smtp_timeout=_get_env_int("SMTP_TIMEOUT", 15),
    smtp_fallback_port=_get_env_optional_int("SMTP_FALLBACK_PORT", 465 if _get_env_int("SMTP_PORT", 587) == 587 else None),
    notification_recipient=recipient_cfg,
    notifications_enabled=_get_env_bool("NOTIFICATIONS_ENABLED", True),
    log_level=_get_env_str("LOG_LEVEL", "INFO"),
    headless_browser=_get_env_bool("HEADLESS_BROWSER", True),
    browser_executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or os.getenv("CHROME_PATH") or os.getenv("CHROMIUM_PATH") or os.getenv("BROWSER_EXECUTABLE_PATH"),
    browser_launch_timeout_ms=_get_env_int("BROWSER_LAUNCH_TIMEOUT_MS", 30000),
    browser_timeout_ms=_get_env_int("BROWSER_TIMEOUT_MS", 30000),
    max_browser_concurrency=_get_env_int("MAX_BROWSER_CONCURRENCY", 2),
    allow_browser_fallback=_get_env_bool("ALLOW_BROWSER_FALLBACK", True),
    browser_auto_install=_get_env_bool("BROWSER_AUTO_INSTALL", True),
    table_execution_timeout_seconds=_get_env_int("TABLE_EXECUTION_TIMEOUT_SECONDS", 60),
    table_first_pass_timeout_seconds=_get_env_int(
        "TABLE_FIRST_PASS_TIMEOUT_SECONDS",
        _get_env_int("TABLE_EXECUTION_TIMEOUT_SECONDS", 60),
    ),
    table_final_pass_max_timeout_seconds=_get_env_int("TABLE_FINAL_PASS_MAX_TIMEOUT_SECONDS", 600),
    table_final_pass_stall_seconds=_get_env_int("TABLE_FINAL_PASS_STALL_SECONDS", 90),
    request_timeout=_get_env_int("REQUEST_TIMEOUT", 30),
    max_retries=_get_env_int("MAX_RETRIES", 3),
    enterprise_ca_bundle=os.getenv("ENTERPRISE_CA_BUNDLE") or os.getenv("CUSTOM_CA_BUNDLE") or None,
    user_agent=os.getenv("MONITOR_USER_AGENT") or _get_env_str("USER_AGENT", "Source-Monitor/1.0 (RBI-Source-Monitor; +https://github.com/rbi-monitor)"),
    monitor_user_agent=os.getenv("MONITOR_USER_AGENT") or _get_env_str("USER_AGENT", "Source-Monitor/1.0 (RBI-Source-Monitor; +https://github.com/rbi-monitor)"),
    http_connect_timeout=_get_env_float("MONITOR_CONNECT_TIMEOUT", _get_env_float("HTTP_CONNECT_TIMEOUT", 10.0)),
    http_read_timeout=_get_env_float("MONITOR_READ_TIMEOUT", _get_env_float("HTTP_READ_TIMEOUT", 30.0)),
    http_total_timeout=_get_env_float("MONITOR_TOTAL_TIMEOUT", _get_env_float("HTTP_TOTAL_TIMEOUT", 40.0)),
    http_max_retries=_get_env_int("MONITOR_MAX_RETRIES", _get_env_int("MAX_RETRIES", 3)),
    http_backoff_factor=_get_env_float("MONITOR_BACKOFF_FACTOR", _get_env_float("HTTP_BACKOFF_FACTOR", 1.0)),
    http_max_backoff_seconds=_get_env_float("MONITOR_MAX_BACKOFF_SECONDS", _get_env_float("HTTP_MAX_BACKOFF_SECONDS", 30.0)),
    http_max_concurrent_per_source=_get_env_int("MONITOR_MAX_CONCURRENT_PER_SOURCE", 1),
    http_min_request_interval_seconds=_get_env_float("MONITOR_MIN_REQUEST_INTERVAL", 1.0),
    max_document_size_bytes=_get_env_int(
        "MAX_DOCUMENT_SIZE_BYTES",
        _get_env_int("MAX_DOCUMENT_SIZE_MB", 150) * 1024 * 1024,
    ),
    scheduler_time=_get_env_str("SCHEDULER_TIME", "04:00"),
    scheduler_timezone=_get_env_str("SCHEDULER_TIMEZONE", "Asia/Kolkata"),
    scheduler_enabled=_get_env_bool("SCHEDULER_ENABLED", True),
    scheduler_window_start=_get_env_str("SCHEDULER_WINDOW_START", "08:00"),
    scheduler_window_end=_get_env_str("SCHEDULER_WINDOW_END", "20:00"),
    scheduler_jitter_minutes=_get_env_int("SCHEDULER_JITTER_MINUTES", 30),
    scheduler_jitter_enabled=_get_env_bool("SCHEDULER_JITTER_ENABLED", True),
    scheduler_seed=_get_env_str("SCHEDULER_SEED", "rbi_monitor_scheduler_salt"),
    scheduler_daily_variation_minutes=_get_env_int("SCHEDULER_DAILY_VARIATION_MINUTES", 240),
    scheduler_min_source_interval_seconds=_get_env_int("SCHEDULER_MIN_SOURCE_INTERVAL_SECONDS", 30),
    scheduler_max_concurrent_requests_per_source=_get_env_int("SCHEDULER_MAX_CONCURRENT_REQUESTS_PER_SOURCE", 1),
    scheduler_max_concurrent_requests=_get_env_int("SCHEDULER_MAX_CONCURRENT_REQUESTS", 5),
    scheduler_retry_delay_minutes=_get_env_int("SCHEDULER_RETRY_DELAY_MINUTES", 15),
    scheduler_max_retries=_get_env_int("SCHEDULER_MAX_RETRIES", 2),
    scheduler_job_lease_timeout_seconds=_get_env_int("SCHEDULER_JOB_LEASE_TIMEOUT_SECONDS", 300),
    scheduler_job_heartbeat_interval_seconds=_get_env_int("SCHEDULER_JOB_HEARTBEAT_INTERVAL_SECONDS", 30),
    scheduler_worker_id=os.getenv("SCHEDULER_WORKER_ID"),
    db_pool_size=_get_env_int("DB_POOL_SIZE", 10),
    db_max_overflow=_get_env_int("DB_MAX_OVERFLOW", 20),
    db_pool_timeout=_get_env_int("DB_POOL_TIMEOUT", 30),
    db_pool_recycle=_get_env_int("DB_POOL_RECYCLE", 1800),
)
settings.validate()

__all__ = ["Settings", "settings"]
