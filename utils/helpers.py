"""General-purpose helper utilities used across the application."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import re
from typing import Optional

_WHITESPACE_PATTERN = re.compile(r"\s+")
_INVISIBLE_CHAR_PATTERN = re.compile(r"[\u200b\u200c\u200d\ufeff\u2060]")
_SHA256_PATTERN = re.compile(r"^[a-fA-F0-9]{64}$")
_KNOWN_PLACEHOLDERS = {
    "hash_once", "pending", "null", "undefined", "none", "n/a", "na", "—", "-", "", "dummy", "test"
}


def is_valid_sha256(hash_str: Optional[str]) -> bool:
    """Validate whether the provided string is a valid 64-hex SHA-256 hash.
    
    Rejects None, empty, non-string, placeholders ('hash_once', 'pending', etc.),
    and any string that is not exactly 64 hexadecimal characters.
    """
    if not hash_str or not isinstance(hash_str, str):
        return False
    trimmed = hash_str.strip().lower()
    if trimmed in _KNOWN_PLACEHOLDERS:
        return False
    return bool(_SHA256_PATTERN.match(trimmed))



def calculate_sha256(payload: bytes) -> str:
    """Compute a SHA-256 hash for the provided bytes."""
    if not isinstance(payload, (bytes, bytearray)):
        raise TypeError("Payload must be bytes-like.")
    return hashlib.sha256(bytes(payload)).hexdigest()


def collapse_whitespace(text: str) -> str:
    """Strip and collapse internal whitespace in plain text."""
    return _WHITESPACE_PATTERN.sub(" ", text or "").strip()


def sanitize_text(text: Optional[str]) -> Optional[str]:
    """Remove whitespace noise and hidden characters from text."""
    if text is None:
        return None

    if not isinstance(text, str):
        text = str(text)

    text = text.replace("\u00a0", " ")
    text = _INVISIBLE_CHAR_PATTERN.sub("", text)
    text = text.replace("\t", " ").replace("\n", " ").replace("\r", " ")
    return _WHITESPACE_PATTERN.sub(" ", text).strip()


def normalize_to_utc(dt: Any) -> Optional[datetime]:
    """Normalize a datetime object (or date string) to a timezone-aware UTC datetime.

    - If dt is None: returns None.
    - If dt is str: attempts dateutil parsing first.
    - If dt is timezone-naive: treats it as UTC and attaches timezone.utc.
    - If dt is timezone-aware: converts it to UTC using astimezone(timezone.utc).
    """
    if dt is None:
        return None
    if isinstance(dt, str):
        try:
            import dateutil.parser
            dt = dateutil.parser.parse(dt)
        except Exception:
            return None
    if not isinstance(dt, datetime):
        return None
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def now_utc() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


IST = timezone(timedelta(hours=5, minutes=30))


def get_current_ist(dt: Optional[datetime] = None) -> datetime:
    """Return the given datetime (or now) converted to IST (UTC+05:30)."""
    norm = normalize_to_utc(dt) or now_utc()
    return norm.astimezone(IST)


__all__ = [
    "calculate_sha256",
    "is_valid_sha256",
    "collapse_whitespace",
    "sanitize_text",
    "normalize_to_utc",
    "now_utc",
    "IST",
    "get_current_ist",
]


