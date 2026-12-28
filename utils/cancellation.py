"""Thread-safe cooperative cancellation context for background monitoring runs."""

from __future__ import annotations

import threading
import time
from typing import Optional

from utils.exceptions import MonitoringCancelledError

_tls = threading.local()


def set_current_cancel_event(event: Optional[threading.Event]) -> Optional[threading.Event]:
    """Bind a threading.Event to the current worker thread and return the previous event."""
    prev = getattr(_tls, "cancel_event", None)
    _tls.cancel_event = event
    return prev


def get_current_cancel_event() -> Optional[threading.Event]:
    """Return the threading.Event bound to the current worker thread, if any."""
    return getattr(_tls, "cancel_event", None)


def set_current_deadline(deadline_mono: Optional[float]) -> Optional[float]:
    """Bind a monotonic deadline timestamp to the current worker thread and return the previous one."""
    prev = getattr(_tls, "deadline_mono", None)
    _tls.deadline_mono = deadline_mono
    return prev


def get_current_deadline() -> Optional[float]:
    """Return the monotonic deadline timestamp bound to the current worker thread, if any."""
    return getattr(_tls, "deadline_mono", None)


def get_remaining_seconds() -> Optional[float]:
    """Return remaining seconds until the current thread's monotonic deadline, or None if unbounded."""
    dl = get_current_deadline()
    if dl is None:
        return None
    return max(0.0, dl - time.monotonic())


def bounded_timeout_ms(default_ms: int, min_ms: int = 1000) -> int:
    """Cap a Playwright/operation millisecond timeout to the remaining thread deadline budget."""
    rem = get_remaining_seconds()
    if rem is None:
        return default_ms
    rem_ms = int(rem * 1000)
    if rem_ms <= 0:
        return min_ms
    return min(default_ms, max(min_ms, rem_ms))


def is_cancelled(cancel_event: Optional[threading.Event] = None) -> bool:
    """Check whether cancellation or deadline expiration has occurred for the current thread."""
    ev = cancel_event if cancel_event is not None else get_current_cancel_event()
    if ev is not None and ev.is_set():
        return True
    dl = get_current_deadline()
    if dl is not None and time.monotonic() >= dl:
        return True
    return False


def check_cancelled(stage: str = "", cancel_event: Optional[threading.Event] = None) -> None:
    """Raise MonitoringCancelledError immediately if cancellation or deadline expiration has occurred."""
    ev = cancel_event if cancel_event is not None else get_current_cancel_event()
    if ev is not None and ev.is_set():
        detail = f" during {stage}" if stage else ""
        raise MonitoringCancelledError(f"Monitoring run cancelled{detail}.")
    dl = get_current_deadline()
    if dl is not None and time.monotonic() >= dl:
        detail = f" during {stage}" if stage else ""
        raise MonitoringCancelledError(f"Table processing deadline exceeded{detail}.")


def cancellable_sleep(
    seconds: float,
    cancel_event: Optional[threading.Event] = None,
    stage: str = "backoff wait",
) -> None:
    """Sleep up to `seconds`, waking up immediately if the cancellation event is set or deadline expires."""
    if seconds <= 0:
        check_cancelled(stage, cancel_event)
        return
    rem = get_remaining_seconds()
    wait_sec = min(seconds, rem) if rem is not None else seconds
    if wait_sec <= 0:
        check_cancelled(stage, cancel_event)
        return
    ev = cancel_event if cancel_event is not None else get_current_cancel_event()
    if ev is not None:
        if ev.wait(timeout=wait_sec):
            raise MonitoringCancelledError(f"Monitoring run cancelled during {stage}.")
        check_cancelled(stage, cancel_event)
        return
    time.sleep(wait_sec)
    check_cancelled(stage, cancel_event)


__all__ = [
    "MonitoringCancelledError",
    "set_current_cancel_event",
    "get_current_cancel_event",
    "set_current_deadline",
    "get_current_deadline",
    "get_remaining_seconds",
    "bounded_timeout_ms",
    "is_cancelled",
    "check_cancelled",
    "cancellable_sleep",
]
