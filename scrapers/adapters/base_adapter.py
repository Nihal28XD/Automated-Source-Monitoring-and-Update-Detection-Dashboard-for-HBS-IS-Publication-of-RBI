"""Base architecture for source-specific publication discovery adapters."""

from __future__ import annotations

import html
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

from database.models import Source
from scrapers.http_client import ProductionHTTPClient
from utils.constants import DEFAULT_USER_AGENT

logger = logging.getLogger(__name__)


@dataclass
class DiscoveryDiagnostics:
    """Structured diagnostics collected during publication discovery."""

    requests_attempted: List[Dict[str, Any]] = field(default_factory=list)
    pages_examined: int = 0
    candidates_found: int = 0
    selected_candidate: Optional[Dict[str, Any]] = None
    resolved_document_url: Optional[str] = None
    failure_reason: Optional[str] = None
    discovered_categories: List[str] = field(default_factory=list)
    discovered_subcategories: List[str] = field(default_factory=list)
    candidate_titles: List[str] = field(default_factory=list)
    accepted_candidates: List[Any] = field(default_factory=list)
    rejected_candidates: List[Any] = field(default_factory=list)

    def record_request(
        self,
        url: str,
        method: str = "GET",
        status_code: Optional[int] = None,
        payload: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> None:
        """Log and record an HTTP request attempt."""
        entry: Dict[str, Any] = {
            "url": url,
            "method": method.upper(),
            "status_code": status_code,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if payload is not None:
            entry["payload"] = payload
        if error is not None:
            entry["error"] = error
        self.requests_attempted.append(entry)

    def to_dict(self) -> Dict[str, Any]:
        """Convert diagnostics to serializable dictionary."""
        return {
            "requests_attempted": self.requests_attempted,
            "pages_examined": self.pages_examined,
            "candidates_found": self.candidates_found,
            "selected_candidate": self.selected_candidate,
            "resolved_document_url": self.resolved_document_url,
            "failure_reason": self.failure_reason,
            "discovered_categories": self.discovered_categories,
            "discovered_subcategories": self.discovered_subcategories,
            "candidate_titles": self.candidate_titles,
            "accepted_candidates": self.accepted_candidates,
            "rejected_candidates": self.rejected_candidates,
        }


@dataclass
class DiscoveryResult:
    """Standardized outcome of publication discovery."""

    success: bool
    status: str  # "SUCCESS", "DYNAMIC_PAGE_UNRESOLVED", "BROWSER_REQUIRED", "SECTION_NOT_FOUND", "TARGET_NOT_FOUND", "EMPTY_RESULTS", "ERROR"
    candidates: List[Dict[str, Any]] = field(default_factory=list)
    selected_candidate: Optional[Dict[str, Any]] = None
    document_url: Optional[str] = None
    raw_content: Optional[bytes] = None
    diagnostics: DiscoveryDiagnostics = field(default_factory=DiscoveryDiagnostics)
    remarks: Optional[str] = None
    discovery_method: Optional[str] = None


class BaseDiscoveryAdapter(ABC):
    """Abstract interface for site-specific publication discovery adapters."""

    def __init__(
        self,
        source: Source,
        hbs_table: Optional[Any] = None,
        target_url: Optional[str] = None,
        http_client: Optional[ProductionHTTPClient] = None,
        **kwargs: Any,
    ) -> None:
        self.source = source
        self.hbs_table = hbs_table
        self.target_url = target_url or getattr(hbs_table, "monitoring_endpoint_url", None) or getattr(source, "source_url", "")
        self.http_client = http_client or ProductionHTTPClient(
            user_agent=getattr(source, "user_agent", DEFAULT_USER_AGENT) or DEFAULT_USER_AGENT,
        )
        self.diagnostics = DiscoveryDiagnostics()
        self.logger = logging.getLogger(self.__class__.__name__)

    @classmethod
    @abstractmethod
    def can_handle(cls, url_or_source: Any) -> bool:
        """Return True if this adapter supports the given URL or Source ORM object."""
        pass

    @abstractmethod
    def discover(self) -> DiscoveryResult:
        """Execute discovery workflow and return structured DiscoveryResult."""
        pass

    @staticmethod
    def clean_text(raw_text: Optional[str]) -> str:
        """Strip HTML tags, unescape HTML entities, and collapse whitespace."""
        if not raw_text or not isinstance(raw_text, str):
            return ""
        # Strip HTML tags
        no_html = re.sub(r"<[^>]+>", " ", raw_text)
        # Unescape entities like &amp;, &nbsp;
        unescaped = html.unescape(no_html)
        # Collapse multiple whitespace
        return re.sub(r"\s+", " ", unescaped).strip()

    @staticmethod
    def resolve_url(base_url: str, path: str) -> str:
        """Safely resolve an absolute URL from a base URL and relative path."""
        if not path:
            return ""
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return urljoin(base_url, path)

    def is_strict_target_match(
        self,
        candidate_title: str,
        target: Optional[str],
        keywords: Optional[str] = None,
        exclude_keywords: Optional[str] = None,
    ) -> bool:
        """Check if a candidate title matches the target string strictly.
        
        Strict rules:
        - Never select a different publication simply because its title is similar.
        - If target contains differentiating tokens (e.g., 'Volume I', 'Summary Results', 'Manual', 'Factsheet'),
          the candidate must contain that token and NOT conflicting tokens.
        - Negative keywords / exclude_keywords are strictly honored.
        """
        c_title_norm = self._normalize_matching_text(self.clean_text(candidate_title))
        if not c_title_norm:
            return False

        # Check negative/exclude keywords first
        if exclude_keywords:
            for ex in [k.strip().lower() for k in exclude_keywords.split(",") if k.strip()]:
                if ex in c_title_norm or ex in candidate_title.lower():
                    return False

        if not target and not keywords:
            # If no target or keywords specified, match all valid titles
            return True

        target_norm = self._normalize_matching_text(target or "")

        # Differentiating conflict pairs to reject similar but distinct publications
        differentiating_pairs = [
            ("summary results", "volume 1"),
            ("volume 1", "summary results"),
            ("volume 1", "factsheet"),
            ("summary results", "factsheet"),
            ("volume 1", "manual"),
            ("summary results", "manual"),
            ("volume 1", "schedule"),
            ("volume 1", "press release"),
            ("volume 1", "press note"),
            ("volume 1", "write up"),
            ("volume 2", "volume 1"),
            ("volume 1", "volume 2"),
            ("environment accounts", "environment statistics"),
            ("environment statistics", "environment accounts"),
            ("frequently asked question", "environment statistics"),
            ("environment statistics", "frequently asked question"),
            ("environment statistics", "faq"),
            ("environment statistics", "glossary"),
            ("glossary", "environment statistics"),
            ("environment statistics", "explainer"),
            ("environment statistics", "strategy for"),
        ]

        if target_norm:
            # Reject auxiliary/companion documents unless explicitly requested in target
            for aux_tok in ("glossary", "frequently asked question", "faq", "explainer", "strategy for", "corrigendum", "errata", "volume 2"):
                if aux_tok in c_title_norm and aux_tok not in target_norm:
                    return False

            # Check for conflicting tokens that make it a different publication
            for tgt_tok, conflict_tok in differentiating_pairs:
                if tgt_tok in target_norm and conflict_tok not in target_norm:
                    if conflict_tok in c_title_norm:
                        return False

            # 1. Exact contiguous substring match
            if target_norm in c_title_norm:
                return True

            # 2. All target tokens present in candidate title (allowing intervening dates/years e.g. 'ASI 2024-2025 Volume I')
            target_words = [w for w in re.split(r"[\s\-_/:—–]+", target_norm) if len(w) > 0]
            target_words_filtered = [
                w for w in target_words
                if not re.match(r"^(?:\d{4}|\d{2})$", w)
            ]
            if target_words_filtered and all(re.search(r"\b" + re.escape(w) + r"\b", c_title_norm) for w in target_words_filtered):
                return True

        # Check keywords if target not matched
        if keywords:
            kw_list = [self._normalize_matching_text(k) for k in keywords.split(",") if k.strip()]
            if kw_list and all(kw in c_title_norm for kw in kw_list):
                return True

        return False

    @staticmethod
    def _normalize_matching_text(text: str) -> str:
        """Normalize volume numerals, abbreviations, and punctuation for uniform matching."""
        s = (text or "").lower().strip()
        if not s:
            return ""
        s = re.sub(r"[—–\-_/:,()]+", " ", s)
        s = re.sub(r"\bannual\s+survey\s+of\s+industries\b", "asi", s)
        s = re.sub(r"\bvol\.?\s+", "volume ", s)
        # Normalize Roman volume numbers (volume i/ii/iii/iv/v -> volume 1/2/3/4/5)
        roman_map = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5"}
        s = re.sub(
            r"\bvolume\s+(i{1,3}|iv|v)\b",
            lambda m: f"volume {roman_map.get(m.group(1), m.group(1))}",
            s,
        )
        return re.sub(r"\s+", " ", s).strip()


__all__ = [
    "BaseDiscoveryAdapter",
    "DiscoveryDiagnostics",
    "DiscoveryResult",
]
