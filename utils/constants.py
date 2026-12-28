"""Shared constants for the RBI source monitoring application."""

from __future__ import annotations

from typing import Optional

DEFAULT_USER_AGENT = "Source-Monitor/1.0 (RBI-Source-Monitor; +https://github.com/rbi-monitor)"
DEFAULT_MONITOR_USER_AGENT = "Source-Monitor/1.0 (RBI-Source-Monitor; +https://github.com/rbi-monitor)"
DEFAULT_BACKOFF_FACTOR = 0.5
APP_LOGGER_NAME = "rbi_monitor"

FORBIDDEN_USER_AGENT_TOKENS = (
    "chrome",
    "firefox",
    "safari",
    "edge",
    "edg/",
    "edga",
    "edgios",
    "msie",
    "trident",
    "googlebot",
    "bingbot",
    "slurp",
    "duckduckbot",
    "baiduspider",
    "yandex",
    "sogou",
    "mozilla/5.0",
)


def validate_user_agent(ua: Optional[str]) -> str:
    """Validate that the User-Agent is non-empty and does not impersonate browsers or bots."""
    if ua is None or not str(ua).strip():
        raise ValueError("User-Agent cannot be empty.")
    ua_str = str(ua).strip()
    ua_lower = ua_str.lower()
    for token in FORBIDDEN_USER_AGENT_TOKENS:
        if token in ua_lower:
            raise ValueError(
                f"User-Agent '{ua_str}' impermissibly impersonates browser/bot token '{token}'. "
                "Production HTTP client requires a descriptive identity (e.g. Source-Monitor/1.0)."
            )
    return ua_str


DEFAULT_ACCEPT_LANGUAGE = "en-IN,en;q=0.9"
DEFAULT_PREFERRED_LANGUAGE = "English"
DEFAULT_LANGUAGE_HANDLING = "AUTO"


__all__ = [
    "APP_LOGGER_NAME",
    "DEFAULT_ACCEPT_LANGUAGE",
    "DEFAULT_BACKOFF_FACTOR",
    "DEFAULT_LANGUAGE_HANDLING",
    "DEFAULT_MONITOR_USER_AGENT",
    "DEFAULT_PREFERRED_LANGUAGE",
    "DEFAULT_USER_AGENT",
    "FORBIDDEN_USER_AGENT_TOKENS",
    "validate_user_agent",
]

