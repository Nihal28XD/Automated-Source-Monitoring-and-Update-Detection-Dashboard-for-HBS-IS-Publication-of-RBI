"""Shared Pydantic schema helpers."""

from __future__ import annotations

from typing import Any, Optional


def normalize_optional_keywords(v: Any) -> Optional[str]:
    """Accept null, empty string, string, or list (including empty list) for optional keywords."""
    if v is None:
        return None
    if isinstance(v, (list, tuple, set)):
        items = [str(x).strip() for x in v if x is not None and str(x).strip()]
        return ", ".join(items) if items else None
    s = str(v).strip()
    return s if s else None


def normalize_update_keywords(v: Any) -> Optional[str]:
    """For update requests, preserve '' (meaning explicitly cleared) while accepting [] as ''."""
    if v is None:
        return None
    if isinstance(v, (list, tuple, set)):
        items = [str(x).strip() for x in v if x is not None and str(x).strip()]
        return ", ".join(items)
    return str(v).strip()
