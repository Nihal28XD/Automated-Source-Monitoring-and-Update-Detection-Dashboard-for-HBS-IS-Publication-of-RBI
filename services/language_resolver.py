"""Reusable Language Resolver Service for RBI Source Monitor.

Exposes language resolution services to services, schedulers, and workers.
"""

from __future__ import annotations

from scrapers.language_resolver import (
    EnglishSwitchAction,
    LanguageDetectionResult,
    LanguageResolutionResult,
    LanguageResolver,
    ensure_english_language,
    get_language_resolver,
    resolve_to_english,
)

__all__ = [
    "EnglishSwitchAction",
    "LanguageDetectionResult",
    "LanguageResolutionResult",
    "LanguageResolver",
    "ensure_english_language",
    "get_language_resolver",
    "resolve_to_english",
]
