"""Interactive JavaScript dashboard scraper with semantic download button discovery.

This module adds capability to monitor JavaScript-driven interactive dashboards (such as
UPAg, Ministry agricultural statistics portals, Highcharts, Plotly, etc.) that do not expose
static <a href> download links.

Execution Pipeline:
1. Direct configured API (if table has official_api_endpoint)
2. Direct discovered API/XHR (reproducing deterministic export request via HTTP without browser)
3. Direct document URL / static HTML scraper
4. Browser-assisted discovery/download (Playwright headless Chromium fallback)
"""

from __future__ import annotations

import copy
import csv
import io
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from config.settings import settings
from database.models import Source
from scrapers.base_scraper import BaseScraper, PublicationMetadata
from utils.constants import DEFAULT_BACKOFF_FACTOR, DEFAULT_USER_AGENT
from utils.exceptions import ConfigurationError, ScraperError
from utils.helpers import calculate_sha256

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Artifact Validation
# ─────────────────────────────────────────────────────────────────────────────

def validate_artifact_bytes(
    content: Optional[bytes],
    filename: Optional[str] = None,
    mime_type: Optional[str] = None,
    allow_json: bool = False,
) -> Tuple[bool, str, Optional[str]]:
    """Validate whether downloaded bytes constitute a legitimate publication artifact.

    Accepts:
    - PDF (%PDF-)
    - XLSX / ZIP (PK\x03\x04 signature)
    - XLS (OLE2 compound binary \xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1)
    - CSV (valid tabular text structure with consistent delimiters)
    - JSON (valid JSON structured data when explicitly configured as dataset)

    Rejects:
    - Empty bytes
    - Generic HTML landing pages (<!DOCTYPE, <html, <body, etc.)
    - HTML error pages

    Returns:
        (is_valid, detected_artifact_type, error_reason)
    """
    if not content or len(content) == 0:
        return False, "EMPTY", "Downloaded artifact is empty (0 bytes)."

    mime = (mime_type or "").lower()
    fn = (filename or "").lower()
    stripped = content.lstrip()

    # 1. Check actual binary signatures FIRST so stale 'text/html' wrapper headers never
    #    misclassify a genuine PDF or Office workbook.
    if stripped.startswith(b"%PDF-"):
        return True, "PDF", None

    if stripped.startswith(b"PK\x03\x04"):
        if fn.endswith(".xlsx") or "spreadsheetml" in mime or "excel" in mime:
            return True, "XLSX", None
        return True, "ZIP", None

    if stripped.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return True, "XLS", None

    # 2. Reject HTML landing/error pages
    is_html_markup = (
        stripped.startswith(b"<!doctype")
        or stripped.startswith(b"<!DOCTYPE")
        or stripped.startswith(b"<html")
        or stripped.startswith(b"<HTML")
        or stripped.startswith(b"<body")
        or stripped.startswith(b"<head")
        or "text/html" in mime
    )
    if is_html_markup:
        return False, "HTML", "Artifact is an HTML page rather than a downloadable data document."

    # 4. JSON validation
    if allow_json or fn.endswith(".json") or "json" in mime or stripped.startswith(b"{") or stripped.startswith(b"["):
        try:
            parsed = json.loads(content.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict) and any(err_k in parsed for err_k in ["error", "status_code", "errors"]) and "data" not in parsed:
                return False, "JSON_ERROR", f"JSON contains error response: {parsed.get('error') or parsed.get('message')}"
            return True, "JSON", None
        except Exception:
            if fn.endswith(".json") or "json" in mime:
                return False, "INVALID_JSON", "Failed to parse JSON artifact."

    # 5. CSV validation
    try:
        sample_text = content[:16384].decode("utf-8", errors="replace")
        if "\n" in sample_text or "\r" in sample_text:
            lines = [ln.strip() for ln in sample_text.splitlines() if ln.strip()]
            if lines and not any(ln.lower().startswith(("<html", "<!doc", "<?xml", "<body")) for ln in lines[:3]):
                # Test CSV delimiter sniffing
                delimiters = [",", "\t", ";", "|"]
                found_delim = None
                for d in delimiters:
                    if d in lines[0]:
                        found_delim = d
                        break
                if found_delim:
                    reader = csv.reader(io.StringIO(sample_text), delimiter=found_delim)
                    rows = list(reader)
                    if len(rows) >= 1 and len(rows[0]) >= 1:
                        return True, "CSV", None
                elif len(lines) >= 2:
                    return True, "CSV", None
    except Exception:
        pass

    # Generic non-empty binary fallback if not HTML
    if not is_html_markup and len(content) > 10:
        return True, "BINARY", None

    return False, "UNKNOWN", "Artifact content could not be identified as valid PDF, XLSX, CSV, or dataset."


# ─────────────────────────────────────────────────────────────────────────────
# Semantic Parameter Resolver
# ─────────────────────────────────────────────────────────────────────────────

class SemanticParameterResolver:
    """Generic semantic parameter resolution system for interactive dashboards.

    Resolves:
    1. FIXED: Literal parameters (e.g. crop="Wheat", season="Total", metric="Yield", uom="Lakh (Ha/Tonnes)")
    2. LATEST: Dynamically parses reporting periods (e.g. 2025-26, 2026-27, FY 2025-26, 2025-26 (Latest), 2025-26*)
       without hardcoding or assuming position in dropdowns. Rejects placeholders like "Select Year", "All", "All Years".
    3. ALL: Resolves to all available non-placeholder values or selecting "All" if available.
    """

    PLACEHOLDER_LABELS = {
        "select",
        "select year",
        "select_year",
        "select crop",
        "select season",
        "select metric",
        "select uom",
        "choose",
        "choose year",
        "choose...",
        "--select--",
        "--select year--",
        "all",
        "all years",
        "all_years",
        "all crops",
        "none",
        "default",
        "--",
        "---",
        "n/a",
        "",
    }

    # Matches periods like:
    # 2025-26, 2025-2026, FY 2025-26, FY2025-26, 2025-26 (Latest), 2025-26*, 2026/27, etc.
    PERIOD_RANGE_PATTERN = re.compile(
        r"(?:FY\s*)?(\b\d{4})\s*[-/]\s*(\d{2,4})\b",
        re.IGNORECASE,
    )
    SINGLE_YEAR_PATTERN = re.compile(
        r"\b(19\d{2}|20\d{2})\b"
    )

    @classmethod
    def is_placeholder_option(cls, label: Optional[str]) -> bool:
        """Check if an option label is a generic placeholder or invalid choice."""
        if not label:
            return True
        clean = str(label).strip().lower()
        if clean in cls.PLACEHOLDER_LABELS:
            return True
        if clean.startswith("select ") or clean.startswith("--") or clean.startswith("choose"):
            return True
        return False

    @classmethod
    def parse_period_year(cls, label: Optional[str]) -> Optional[Tuple[int, int]]:
        """Parse reporting period or year into a comparable (start_year, end_year) tuple.

        Handles:
        - 2025-26 -> (2025, 2026)
        - 2024-25 -> (2024, 2025)
        - 2026-27 -> (2026, 2027)
        - 2025-2026 -> (2025, 2026)
        - '2025-26 (Latest)' -> (2025, 2026)
        - 'FY 2025-26' -> (2025, 2026)
        - '2025-26*' -> (2025, 2026)
        - '2025' -> (2025, 2025)

        Rejects:
        - 'Select Year', 'All', 'All Years', etc. -> None
        """
        if not label or cls.is_placeholder_option(label):
            return None

        clean = str(label).strip()

        # Check for range: YYYY-YY or YYYY-YYYY or FY YYYY-YY
        range_match = cls.PERIOD_RANGE_PATTERN.search(clean)
        if range_match:
            start_yr = int(range_match.group(1))
            end_str = range_match.group(2)
            if len(end_str) == 2:
                century = (start_yr // 100) * 100
                yy = int(end_str)
                # handle century rollover if yy < (start_yr % 100)
                if yy < (start_yr % 100):
                    end_yr = century + 100 + yy
                else:
                    end_yr = century + yy
            else:
                end_yr = int(end_str)
            return (start_yr, end_yr)

        # Check for single calendar year: YYYY
        single_match = cls.SINGLE_YEAR_PATTERN.search(clean)
        if single_match:
            yr = int(single_match.group(1))
            return (yr, yr)

        return None

    @classmethod
    def resolve_latest_period(cls, options: List[str]) -> Optional[str]:
        """Dynamically evaluate candidate period strings and select the latest valid one.

        Never assumes the latest year is the first dropdown option.
        Handles unsorted, descending, or ascending lists.
        Filters out invalid placeholders like 'Select Year', 'All', 'All Years'.
        """
        if not options:
            return None

        valid_candidates: List[Tuple[Tuple[int, int], bool, str]] = []

        for opt in options:
            if not opt or cls.is_placeholder_option(opt):
                continue
            period = cls.parse_period_year(opt)
            if period is not None:
                # Rank: (end_year, start_year), prioritize explicit "(latest)" tag in tie-breaks
                has_latest_tag = "(latest)" in str(opt).lower()
                valid_candidates.append((period, has_latest_tag, str(opt).strip()))

        if not valid_candidates:
            return None

        # Sort by (end_year, start_year), then has_latest_tag
        valid_candidates.sort(key=lambda x: (x[0][1], x[0][0], x[1]))
        return valid_candidates[-1][2]

    @classmethod
    def is_semantic_latest(cls, val: Any) -> bool:
        """Check if parameter value specifies dynamic latest resolution."""
        if val is None:
            return False
        v = str(val).strip().upper()
        return (
            v in ("LATEST", "LATEST AVAILABLE YEAR", "LATEST YEAR", "LATEST_YEAR", "LATEST PERIOD", "LATEST_PERIOD")
            or v.startswith("LATEST")
        )

    @classmethod
    def is_semantic_all(cls, val: Any) -> bool:
        """Check if parameter value specifies all available items."""
        if val is None:
            return False
        v = str(val).strip().upper()
        return (
            v in ("ALL", "ALL AVAILABLE", "ALL CROPS", "ALL_CROPS", "ALL_AVAILABLE", "ALL AVAILABLE CROPS")
            or v.startswith("ALL ")
        )

    @classmethod
    def is_semantic_fixed(cls, val: Any) -> bool:
        """Check if parameter is a fixed literal value."""
        return not cls.is_semantic_latest(val) and not cls.is_semantic_all(val)

    @classmethod
    def resolve_parameters(
        cls,
        raw_params: Dict[str, Any],
        available_options: Optional[Dict[str, List[str]]] = None,
    ) -> Dict[str, Any]:
        """Resolve a full dictionary of semantic parameters (FIXED, LATEST, ALL) against available options."""
        resolved: Dict[str, Any] = {}
        available_options = available_options or {}

        # Case-insensitive lookup for available options
        options_lookup: Dict[str, List[str]] = {}
        for k, v in available_options.items():
            options_lookup[str(k).strip().lower()] = v

        for key, val in raw_params.items():
            key_lower = str(key).strip().lower()
            val_str = str(val).strip()

            if cls.is_semantic_latest(val):
                opts = options_lookup.get(key_lower, [])
                if not opts:
                    # Check common aliases like 'year', 'period', 'reporting_period'
                    for alias in ("year", "period", "reporting_period", "reporting_year"):
                        if alias in options_lookup:
                            opts = options_lookup[alias]
                            break
                latest = cls.resolve_latest_period(opts)
                resolved[key] = latest if latest is not None else val_str
            elif cls.is_semantic_all(val):
                resolved[key] = val_str
            else:
                # FIXED
                resolved[key] = val_str

        return resolved


# ─────────────────────────────────────────────────────────────────────────────
# Discovered Request Store and Request Templates
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class DiscoveredRequest:
    """Captures deterministic underlying API/export request details for reproduction."""

    url: str
    method: str = "GET"
    headers: Dict[str, str] = field(default_factory=dict)
    params: Optional[Dict[str, Any]] = None
    data: Optional[Any] = None
    json_payload: Optional[Any] = None
    artifact_type: Optional[str] = None
    discovered_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    success_count: int = 0


@dataclass
class DiscoveredRequestTemplate:
    """Captured deterministic API/XHR export request template capable of instantiating requests for different table parameters."""

    url: str
    method: str = "GET"
    headers: Dict[str, str] = field(default_factory=dict)
    query_params: Dict[str, Any] = field(default_factory=dict)
    json_payload: Optional[Dict[str, Any]] = None
    data_payload: Optional[str] = None
    artifact_type: Optional[str] = None
    discovered_options: Dict[str, List[str]] = field(default_factory=dict)
    discovered_latest_year: Optional[str] = None
    discovered_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def instantiate(self, table_parameters: Dict[str, Any]) -> DiscoveredRequest:
        """Create a tailored DiscoveredRequest substituting table_parameters."""
        # 1. Resolve semantic parameters against template's discovered options or latest year
        opts = dict(self.discovered_options)
        if self.discovered_latest_year and "year" not in opts:
            opts["year"] = [self.discovered_latest_year]

        resolved_params = SemanticParameterResolver.resolve_parameters(
            table_parameters,
            available_options=opts,
        )
        if SemanticParameterResolver.is_semantic_latest(resolved_params.get("year")) and self.discovered_latest_year:
            resolved_params["year"] = self.discovered_latest_year

        # 2. Build updated query parameters
        new_query_params = dict(self.query_params)
        parsed_url = urlparse(self.url)

        # Merge URL query string if present
        if parsed_url.query:
            for qk, qv in parse_qs(parsed_url.query).items():
                if qk not in new_query_params:
                    new_query_params[qk] = qv[0] if len(qv) == 1 else qv

        for k, v in resolved_params.items():
            matched = False
            for qk in list(new_query_params.keys()):
                if qk.lower() == k.lower():
                    new_query_params[qk] = str(v)
                    matched = True
                    break
            if not matched and k.lower() in ("crop", "year", "season", "metric", "uom", "category", "state"):
                new_query_params[k] = str(v)

        # 3. Base URL without query string if we pass new_query_params as params
        clean_url = urlunparse((parsed_url.scheme, parsed_url.netloc, parsed_url.path, parsed_url.params, "", parsed_url.fragment))
        for k, v in resolved_params.items():
            clean_url = clean_url.replace(f"{{{k}}}", str(v))

        # 4. Build updated JSON payload if applicable
        new_json = None
        if self.json_payload and isinstance(self.json_payload, dict):
            new_json = copy.deepcopy(self.json_payload)
            for k, v in resolved_params.items():
                for jk in list(new_json.keys()):
                    if jk.lower() == k.lower():
                        new_json[jk] = v

        return DiscoveredRequest(
            url=clean_url,
            method=self.method,
            headers=dict(self.headers),
            params=new_query_params if new_query_params else None,
            json_payload=new_json,
            data=self.data_payload,
            artifact_type=self.artifact_type,
        )


class DiscoveredRequestStore:
    """Thread-safe store for discovered deterministic dashboard export requests and request templates."""

    _store: Dict[str, DiscoveredRequest] = {}
    _templates: Dict[str, DiscoveredRequestTemplate] = {}
    _discovered_options: Dict[str, Dict[str, List[str]]] = {}

    @classmethod
    def clean_base_url(cls, endpoint_url: str) -> str:
        clean = (endpoint_url or "").strip().lower()
        if "?" in clean:
            clean = clean.split("?")[0]
        return clean

    @classmethod
    def make_key(cls, endpoint_url: str, params: Optional[Dict[str, Any]] = None) -> str:
        """Create a deterministic cache key for an endpoint and parameter set."""
        clean_url = (endpoint_url or "").strip().lower()
        if not params:
            return clean_url
        sorted_items = sorted(f"{str(k).strip().lower()}={str(v).strip()}" for k, v in params.items())
        return f"{clean_url}|{'&'.join(sorted_items)}"

    @classmethod
    def get(cls, endpoint_url: str, params: Optional[Dict[str, Any]] = None) -> Optional[DiscoveredRequest]:
        key = cls.make_key(endpoint_url, params)
        return cls._store.get(key)

    @classmethod
    def put(cls, endpoint_url: str, request: DiscoveredRequest, params: Optional[Dict[str, Any]] = None) -> None:
        key = cls.make_key(endpoint_url, params)
        cls._store[key] = request
        logger.info("DiscoveredRequestStore: Cached deterministic request for %s (method=%s)", key, request.method)

    @classmethod
    def get_template(cls, endpoint_url: str) -> Optional[DiscoveredRequestTemplate]:
        base_url = cls.clean_base_url(endpoint_url)
        return cls._templates.get(base_url)

    @classmethod
    def put_template(cls, endpoint_url: str, template: DiscoveredRequestTemplate) -> None:
        base_url = cls.clean_base_url(endpoint_url)
        cls._templates[base_url] = template
        logger.info("DiscoveredRequestStore: Cached deterministic template for %s", base_url)

    @classmethod
    def put_discovered_options(cls, endpoint_url: str, options_by_field: Dict[str, List[str]]) -> None:
        base_url = cls.clean_base_url(endpoint_url)
        if base_url not in cls._discovered_options:
            cls._discovered_options[base_url] = {}
        for k, v in options_by_field.items():
            cls._discovered_options[base_url][k.lower()] = list(v)

    @classmethod
    def get_discovered_options(cls, endpoint_url: str) -> Dict[str, List[str]]:
        base_url = cls.clean_base_url(endpoint_url)
        return dict(cls._discovered_options.get(base_url, {}))

    @classmethod
    def invalidate(cls, endpoint_url: str, params: Optional[Dict[str, Any]] = None) -> None:
        key = cls.make_key(endpoint_url, params)
        cls._store.pop(key, None)
        base_url = cls.clean_base_url(endpoint_url)
        cls._templates.pop(base_url, None)

    @classmethod
    def clear(cls) -> None:
        cls._store.clear()
        cls._templates.clear()
        cls._discovered_options.clear()


# ─────────────────────────────────────────────────────────────────────────────
# Sentinel Release Detector
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class SentinelReleaseResult:
    """Result of a sentinel release detection cycle."""

    new_release_detected: bool
    sentinel_table_number: str
    sentinel_changed: bool
    resolved_year: Optional[str] = None
    affected_tables_checked: int = 0
    tables_updated: List[str] = field(default_factory=list)
    tables_unchanged: List[str] = field(default_factory=list)
    details: Dict[str, Any] = field(default_factory=dict)


class SentinelReleaseDetector:
    """Detects new dashboard releases via lightweight sentinel table checks without mass re-scraping."""

    @classmethod
    def check_sentinel_release(
        cls,
        sentinel_table: Any,
        sibling_tables: List[Any],
        source: Source,
        scraper_runner: Callable[[Any, Source], Tuple[bytes, PublicationMetadata]],
    ) -> SentinelReleaseResult:
        """Execute sentinel-based release detection.

        Step 1: Check sentinel table (e.g. Wheat).
        Step 2: If sentinel has no change (hash matches previous baseline and resolved year unchanged):
                Return new_release_detected=False. Do NOT scrape sibling tables.
        Step 3: If sentinel has changed:
                new_release_detected=True.
                Extract resolved latest year.
                Check each affected sibling table individually.
                CRITICAL: Verify each sibling table against its own baseline hash.
                Only add to tables_updated if that sibling's own data hash changed.
        """
        tbl_num = getattr(sentinel_table, "table_number", "SENTINEL")
        sentinel_bytes, sentinel_meta = scraper_runner(sentinel_table, source)
        sentinel_hash = sentinel_meta.file_hash or calculate_sha256(sentinel_bytes)
        sentinel_prev_hash = getattr(sentinel_table, "last_hash", None)

        sentinel_changed = bool(sentinel_hash and sentinel_hash != sentinel_prev_hash)
        resolved_year = None
        if sentinel_meta.effective_dashboard_state:
            resolved_year = sentinel_meta.effective_dashboard_state.get("year")

        res = SentinelReleaseResult(
            new_release_detected=sentinel_changed,
            sentinel_table_number=tbl_num,
            sentinel_changed=sentinel_changed,
            resolved_year=resolved_year,
        )

        if not sentinel_changed:
            logger.info("Sentinel %s unchanged. No new release detected across dashboard.", tbl_num)
            res.tables_unchanged.append(tbl_num)
            return res

        # Sentinel changed -> new release detected!
        logger.info(
            "New release detected on sentinel %s (hash: %s -> %s). Verifying sibling tables individually...",
            tbl_num,
            sentinel_prev_hash,
            sentinel_hash,
        )
        res.tables_updated.append(tbl_num)

        for sibling in sibling_tables:
            sib_id = getattr(sibling, "id", None)
            if sib_id == getattr(sentinel_table, "id", None):
                continue
            sib_num = getattr(sibling, "table_number", f"Table_{sib_id}")
            res.affected_tables_checked += 1

            sib_bytes, sib_meta = scraper_runner(sibling, source)
            sib_hash = sib_meta.file_hash or calculate_sha256(sib_bytes)
            sib_prev_hash = getattr(sibling, "last_hash", None)

            # Individual verification: Do NOT assume sibling changed just because sentinel changed!
            if sib_hash and sib_hash != sib_prev_hash:
                res.tables_updated.append(sib_num)
                logger.info("Sibling table %s data verified CHANGED (%s -> %s)", sib_num, sib_prev_hash, sib_hash)
            else:
                res.tables_unchanged.append(sib_num)
                logger.info("Sibling table %s data verified UNCHANGED (hash=%s)", sib_num, sib_hash)

        return res


# ─────────────────────────────────────────────────────────────────────────────
# Dashboard Scraper Implementation
# ─────────────────────────────────────────────────────────────────────────────

class DashboardScraper(BaseScraper):
    """Scraper implementation for JavaScript-rendered interactive dashboards.

    Employs direct request reproduction first if previously discovered, with Playwright
    headless Chromium fallback when browser interaction is required.
    """

    def __init__(
        self,
        source: Source,
        target_url: Optional[str] = None,
        hbs_table: Optional[Any] = None,
        dashboard_parameters: Optional[Dict[str, Any]] = None,
        timeout_seconds: Optional[int] = None,
        browser_timeout_ms: int = 30000,
        allow_browser: bool = True,
        dry_run: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(source, target_url=target_url, hbs_table=hbs_table, timeout_seconds=timeout_seconds, **kwargs)
        self.browser_timeout_ms = browser_timeout_ms
        self.allow_browser = allow_browser
        self.dry_run = dry_run

        # Strict table-level isolation: resolve parameters specifically for this HBS table
        self.dashboard_parameters: Dict[str, Any] = {}
        if dashboard_parameters:
            self.dashboard_parameters = copy.deepcopy(dashboard_parameters)
        elif self.hbs_table:
            raw_p = (
                self.hbs_table.get_dashboard_parameters()
                if hasattr(self.hbs_table, "get_dashboard_parameters")
                else getattr(self.hbs_table, "dashboard_parameters", None)
            )
            if not raw_p:
                raw_p = getattr(self.hbs_table, "api_parameters", None)
            if raw_p:
                self.dashboard_parameters = self._parse_param_string(raw_p)

        self.resolved_parameters: Dict[str, Any] = {}
        self._acquired_content: Optional[bytes] = None
        self._acquired_metadata: Optional[PublicationMetadata] = None

    def _parse_param_string(self, raw: Any) -> Dict[str, Any]:
        """Safely parse key-value parameter string, dict, or JSON."""
        if isinstance(raw, dict):
            return copy.deepcopy(raw)
        if not raw or not isinstance(raw, str):
            return {}
        raw = raw.strip()
        if raw.startswith("{") and raw.endswith("}"):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return {str(k).strip(): v for k, v in parsed.items()}
            except Exception:
                pass
        result = {}
        for line in re.split(r"[&\n]+", raw):
            line = line.strip()
            if not line:
                continue
            if "=" in line:
                k, v = line.split("=", 1)
                result[k.strip()] = v.strip()
            elif ":" in line:
                k, v = line.split(":", 1)
                result[k.strip()] = v.strip()
        return result

    def try_reproduce_discovered_request(self) -> Optional[Tuple[bytes, PublicationMetadata]]:
        """Attempt direct HTTP reproduction of a previously discovered export/API request or request template."""
        target_url = self.target_url or (self.hbs_table.monitoring_endpoint_url if self.hbs_table else self.source.source_url)
        if not target_url:
            return None

        # 1. Gather known options from store or template to resolve semantic parameters
        discovered_options = DiscoveredRequestStore.get_discovered_options(target_url)
        template = DiscoveredRequestStore.get_template(target_url)
        if template and template.discovered_options:
            for k, v in template.discovered_options.items():
                if k not in discovered_options:
                    discovered_options[k] = v

        if template and template.discovered_latest_year and "year" not in discovered_options:
            discovered_options["year"] = [template.discovered_latest_year]

        # Resolve parameters for this specific table (Table A, B, C...)
        resolved_params = SemanticParameterResolver.resolve_parameters(
            self.dashboard_parameters,
            available_options=discovered_options,
        )
        if SemanticParameterResolver.is_semantic_latest(resolved_params.get("year")) and template and template.discovered_latest_year:
            resolved_params["year"] = template.discovered_latest_year

        self.resolved_parameters = dict(resolved_params)

        # 2. Check exact cached request first
        discovered = DiscoveredRequestStore.get(target_url, resolved_params)
        if not discovered and template:
            # Multi-table optimization: instantiate from captured template!
            discovered = template.instantiate(resolved_params)

        if not discovered:
            return None

        self.logger.info(
            "Attempting direct HTTP reproduction of discovered request for %s (resolved=%s): %s %s",
            self.source.source_name,
            resolved_params,
            discovered.method,
            discovered.url,
        )

        try:
            req_headers = {
                "User-Agent": self.user_agent,
                "Accept": "text/csv, application/vnd.openxmlformats-officedocument.spreadsheetml.sheet, application/json, */*",
                **discovered.headers,
            }
            # Remove Playwright host/cookie specific headers that may be stale
            req_headers.pop("Host", None)
            req_headers.pop("Content-Length", None)

            response = self.safe_request(
                url=discovered.url,
                method=discovered.method,
                headers=req_headers,
                params=discovered.params,
                data=discovered.data or (json.dumps(discovered.json_payload) if discovered.json_payload else None),
            )

            if response and response.status_code == 200 and response.content:
                content_disp = response.headers.get("Content-Disposition", "")
                content_type = response.headers.get("Content-Type", "")
                fn = self._extract_filename(response.url, content_disp)

                is_valid, art_type, err = validate_artifact_bytes(
                    response.content,
                    filename=fn,
                    mime_type=content_type,
                    allow_json=True,
                )

                if is_valid:
                    sha256_hash = self.calculate_hash(response.content)
                    discovered.success_count += 1
                    # Also cache this specific instantiated request for fast future lookups
                    DiscoveredRequestStore.put(target_url, discovered, resolved_params)
                    self.logger.info(
                        "DIRECT HTTP REPRODUCTION SUCCESS: Acquired %s (%d bytes) with SHA-256=%s",
                        art_type,
                        len(response.content),
                        sha256_hash,
                    )
                    meta = PublicationMetadata(
                        source_name=self.source.source_name,
                        publication_title=getattr(self.hbs_table, "table_name", None) or self.source.publication_name,
                        publication_url=self.target_url,
                        document_url=discovered.url,
                        file_name=fn,
                        content_type=content_type or f"application/{art_type.lower()}",
                        file_size=len(response.content),
                        file_hash=sha256_hash,
                        http_status=200,
                        response_time_ms=int(response.elapsed.total_seconds() * 1000) if hasattr(response, "elapsed") else 0,
                        acquisition_mode="HTTP",
                        dashboard_detected=True,
                        download_control_found=True,
                        download_method="DIRECT REQUEST",
                        artifact_type=art_type,
                        dashboard_parameters=self.dashboard_parameters,
                        effective_dashboard_state={str(k): str(v) for k, v in resolved_params.items()},
                        resolved_parameters=resolved_params,
                        is_dry_run=self.dry_run,
                        discovered_request_reproducible=True,
                        remarks="Direct HTTP reproduction of discovered export request succeeded.",
                    )
                    return response.content, meta
                else:
                    self.logger.warning("Direct HTTP reproduction returned non-artifact content: %s", err)
        except Exception as exc:
            self.logger.warning("Direct HTTP reproduction failed for %s (%s): %s", self.source.source_name, discovered.url, exc)

        # Invalidate stale request if direct reproduction failed
        DiscoveredRequestStore.invalidate(target_url, resolved_params)
        return None

    def acquire_via_browser(self) -> Tuple[bytes, PublicationMetadata]:
        """Launch headless Chromium, set filters, semantically locate download button, and capture artifact."""
        if not self.allow_browser:
            raise ScraperError("Browser automation is disabled and direct HTTP acquisition was unsuccessful.")

        target_url = self.target_url or (self.hbs_table.monitoring_endpoint_url if self.hbs_table else self.source.source_url)
        if not target_url:
            raise ConfigurationError(f"Missing target URL for {getattr(self.hbs_table, 'table_number', self.source.source_name)}")

        self.logger.info(
            "Launching browser-assisted acquisition for %s (URL: %s)...",
            getattr(self.hbs_table, "table_number", self.source.source_name),
            target_url,
        )

        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise ScraperError(f"Playwright is required for browser fallback but not installed: {exc}") from exc

        effective_state: Dict[str, str] = {}
        intercepted_responses: List[Dict[str, Any]] = []
        captured_export_requests: List[DiscoveredRequest] = []
        download_bytes: Optional[bytes] = None
        download_filename: Optional[str] = None
        download_url: Optional[str] = None
        control_found = False
        dashboard_detected = False
        temp_file_path: Optional[str] = None
        start_time = datetime.now(timezone.utc)

        from services.browser_manager import get_browser_manager
        browser_mgr = get_browser_manager()

        try:
            with browser_mgr.page_session(
                target_url=target_url,
                timeout_ms=self.browser_timeout_ms,
                user_agent=self.user_agent,
            ) as (page, context):

                # Set up network listeners to intercept API / export requests & downloads
                def on_request(request: Any) -> None:
                    try:
                        req_url = request.url
                        # Check if request looks like an export or data call with dashboard parameters
                        if any(term in req_url.lower() for term in ["export", "download", "getdata", "report", "csv", "excel", "data"]):
                            post_data = request.post_data
                            json_payload = None
                            if post_data:
                                try:
                                    json_payload = json.loads(post_data)
                                except Exception:
                                    pass
                            captured_export_requests.append(
                                DiscoveredRequest(
                                    url=req_url,
                                    method=request.method,
                                    headers=dict(request.headers),
                                    data=post_data,
                                    json_payload=json_payload,
                                )
                            )
                    except Exception:
                        pass

                def on_response(response: Any) -> None:
                    try:
                        resp_url = response.url
                        ct = response.headers.get("content-type", "").lower()
                        cd = response.headers.get("content-disposition", "")
                        is_downloadable = (
                            "attachment" in cd.lower()
                            or any(t in ct for t in ["csv", "spreadsheet", "excel", "octet-stream", "pdf"])
                            or any(resp_url.lower().endswith(ext) for ext in [".csv", ".xlsx", ".xls", ".pdf", ".zip"])
                        )
                        if is_downloadable and response.status == 200:
                            body = response.body()
                            if body and len(body) > 0:
                                fn = self._extract_filename(resp_url, cd)
                                is_valid, art_t, _ = validate_artifact_bytes(body, filename=fn, mime_type=ct, allow_json=True)
                                if is_valid:
                                    intercepted_responses.append({
                                        "url": resp_url,
                                        "content": body,
                                        "filename": fn,
                                        "content_type": ct,
                                        "artifact_type": art_t,
                                    })
                    except Exception:
                        pass

                page.on("request", on_request)
                page.on("response", on_response)

                # 1. Navigate to target URL
                page.goto(target_url, wait_until="domcontentloaded", timeout=self.browser_timeout_ms)
                try:
                    page.wait_for_load_state("networkidle", timeout=5000)
                except Exception:
                    pass

                # 2. Verify dashboard detection
                dashboard_detected = self._detect_dashboard_elements(page)

                # 3. Apply configured dashboard parameters
                if self.dashboard_parameters:
                    effective_state = self._apply_dashboard_parameters(page, self.dashboard_parameters)
                else:
                    effective_state = self._extract_current_dashboard_state(page)

                # Allow dynamic charts/data to refresh after filter changes
                page.wait_for_timeout(1000)

                # 4. Semantic download control discovery (never coordinate-based!)
                control, control_desc = self._find_download_control(page)
                if control is not None:
                    control_found = True
                    self.logger.info("Found download control semantically: %s", control_desc)

                    # 5. Click control and capture download
                    download_captured = False
                    try:
                        with page.expect_download(timeout=15000) as download_info:
                            control.click(timeout=5000)
                            # If clicking opened a menu (e.g. Highcharts hamburger menu), click the CSV/Excel item
                            menu_item = self._find_export_menu_item(page)
                            if menu_item is not None:
                                menu_item.click(timeout=5000)

                        download = download_info.value
                        download_filename = download.suggested_filename
                        download_url = download.url

                        # Save temporarily, read bytes, and calculate hash
                        fd, temp_file_path = tempfile.mkstemp(prefix="rbi_download_", suffix=os.path.splitext(download_filename or ".dat")[1])
                        os.close(fd)
                        download.save_as(temp_file_path)

                        with open(temp_file_path, "rb") as f:
                            download_bytes = f.read()

                        download_captured = True
                        self.logger.info("Successfully captured browser download: %s (%d bytes)", download_filename, len(download_bytes))
                    except Exception as dl_err:
                        self.logger.debug("page.expect_download did not capture download directly: %s. Checking network responses...", dl_err)

                    # If expect_download did not capture, check if an intercepted network response returned data
                    if not download_captured and intercepted_responses:
                        latest_resp = intercepted_responses[-1]
                        download_bytes = latest_resp["content"]
                        download_filename = latest_resp["filename"]
                        download_url = latest_resp["url"]
                        download_captured = True
                        self.logger.info("Captured download from intercepted network response: %s (%d bytes)", download_filename, len(download_bytes))


        finally:
            # Guarantees cleanup: delete temporary downloaded files immediately
            if temp_file_path and os.path.exists(temp_file_path):
                try:
                    os.unlink(temp_file_path)
                    self.logger.debug("Cleaned up temporary download file: %s", temp_file_path)
                except Exception as del_err:
                    self.logger.warning("Failed to remove temporary file %s: %s", temp_file_path, del_err)

        elapsed_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)

        # 6. Validate downloaded artifact
        if download_bytes and len(download_bytes) > 0:
            is_valid, art_type, val_err = validate_artifact_bytes(
                download_bytes,
                filename=download_filename,
                allow_json=True,
            )

            if not is_valid:
                remarks = f"DOWNLOAD_ARTIFACT_INVALID: {val_err}"
                self.logger.warning(remarks)
                meta = PublicationMetadata(
                    source_name=self.source.source_name,
                    publication_title=getattr(self.hbs_table, "table_name", None) or self.source.publication_name,
                    publication_url=target_url,
                    document_url=download_url or target_url,
                    file_name=download_filename,
                    http_status=200,
                    response_time_ms=elapsed_ms,
                    acquisition_mode="BROWSER",
                    dashboard_detected=dashboard_detected,
                    download_control_found=control_found,
                    download_method="BUTTON CLICK",
                    dashboard_parameters=self.dashboard_parameters,
                    effective_dashboard_state=effective_state,
                    remarks=remarks,
                )
                return download_bytes, meta

            # Valid artifact obtained! Compute SHA-256 over actual downloaded bytes
            sha256_hash = self.calculate_hash(download_bytes)

            # Check if a deterministic export request was captured for future direct HTTP reproduction
            if captured_export_requests:
                last_export_req = captured_export_requests[-1]
                last_export_req.artifact_type = art_type
                DiscoveredRequestStore.put(target_url, last_export_req, effective_state)

                # Multi-table optimization: store template for other tables to reuse
                discovered_opts = DiscoveredRequestStore.get_discovered_options(target_url)
                template = DiscoveredRequestTemplate(
                    url=last_export_req.url,
                    method=last_export_req.method,
                    headers=dict(last_export_req.headers),
                    query_params=dict(last_export_req.params or {}),
                    json_payload=copy.deepcopy(last_export_req.json_payload) if last_export_req.json_payload else None,
                    data_payload=last_export_req.data,
                    artifact_type=art_type,
                    discovered_options=discovered_opts,
                    discovered_latest_year=effective_state.get("year"),
                )
                DiscoveredRequestStore.put_template(target_url, template)
                reproducible = True
            else:
                reproducible = False

            meta = PublicationMetadata(
                source_name=self.source.source_name,
                publication_title=getattr(self.hbs_table, "table_name", None) or self.source.publication_name,
                publication_url=target_url,
                document_url=download_url or target_url,
                file_name=download_filename,
                content_type=f"application/{art_type.lower()}" if art_type != "CSV" else "text/csv",
                file_size=len(download_bytes),
                file_hash=sha256_hash,
                http_status=200,
                response_time_ms=elapsed_ms,
                acquisition_mode="BROWSER",
                dashboard_detected=dashboard_detected,
                download_control_found=control_found,
                download_method="BUTTON CLICK" if temp_file_path else "NETWORK RESPONSE",
                artifact_type=art_type,
                dashboard_parameters=self.dashboard_parameters,
                effective_dashboard_state=effective_state,
                resolved_parameters=self.resolved_parameters or effective_state,
                is_dry_run=self.dry_run,
                discovered_request_reproducible=reproducible,
                remarks="Dashboard download artifact acquired successfully via browser automation.",
            )
            return download_bytes, meta

        # Download button or artifact could not be obtained
        remarks = "DOWNLOAD_CONTROL_NOT_FOUND: Could not detect download control semantically." if not control_found else "DOWNLOAD_FAILED: Download action did not yield an artifact file."
        meta = PublicationMetadata(
            source_name=self.source.source_name,
            publication_title=None,
            publication_url=target_url,
            document_url=None,
            file_hash=None,
            http_status=200,
            response_time_ms=elapsed_ms,
            acquisition_mode="BROWSER",
            dashboard_detected=dashboard_detected,
            download_control_found=control_found,
            download_method="NONE",
            dashboard_parameters=self.dashboard_parameters,
            effective_dashboard_state=effective_state,
            resolved_parameters=self.resolved_parameters or effective_state,
            is_dry_run=self.dry_run,
            remarks=remarks,
        )
        return b"", meta

    def _detect_dashboard_elements(self, page: Any) -> bool:
        """Check if current page features dynamic dashboard indicators."""
        selectors = [
            "#root",
            "#app",
            ".dashboard",
            "#dashboard",
            ".chart-container",
            "canvas",
            ".highcharts-container",
            ".js-plotly-plot",
            ".echarts-container",
            ".apexcharts-canvas",
            "svg.highcharts-root",
            "select",
            "[role='combobox']",
        ]
        for sel in selectors:
            try:
                if page.locator(sel).count() > 0:
                    return True
            except Exception:
                pass
        return False

    def _apply_dashboard_parameters(self, page: Any, params: Dict[str, Any]) -> Dict[str, str]:
        """Dynamically apply configured parameter filters to dashboard UI, resolving semantic values."""
        effective: Dict[str, str] = {}
        target_url = self.target_url or (self.hbs_table.monitoring_endpoint_url if self.hbs_table else self.source.source_url) or ""
        discovered_options_by_field: Dict[str, List[str]] = {}

        for key, val in params.items():
            key_str = str(key).strip()
            val_str = str(val).strip()
            is_latest = SemanticParameterResolver.is_semantic_latest(val)
            is_all = SemanticParameterResolver.is_semantic_all(val)
            applied = False

            # Pattern A: Standard <select> elements
            select_locators = [
                page.locator(f"select[name*='{key_str}' i]"),
                page.locator(f"select[id*='{key_str}' i]"),
                page.locator(f"label:has-text('{key_str}') >> xpath=.. >> select"),
                page.locator(f"//label[contains(translate(text(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{key_str.lower()}')]/following::select[1]"),
            ]
            for loc in select_locators:
                try:
                    if loc.count() > 0 and loc.first.is_visible():
                        # Extract all available options from this select
                        opt_elements = loc.first.locator("option")
                        opt_count = opt_elements.count()
                        available_options: List[str] = []
                        for i in range(opt_count):
                            txt = opt_elements.nth(i).inner_text().strip()
                            v = opt_elements.nth(i).get_attribute("value") or ""
                            if txt:
                                available_options.append(txt)
                            elif v:
                                available_options.append(v)

                        if available_options:
                            discovered_options_by_field[key_str] = available_options

                        # Resolve target value
                        if is_latest:
                            target_val = SemanticParameterResolver.resolve_latest_period(available_options) or val_str
                        elif is_all:
                            all_matches = [o for o in available_options if o.lower() in ("all", "all years", "all crops", "all seasons")]
                            target_val = all_matches[0] if all_matches else "ALL"
                        else:
                            target_val = val_str

                        # Try selecting by label, value, or option text
                        try:
                            loc.first.select_option(label=target_val)
                            applied = True
                        except Exception:
                            try:
                                loc.first.select_option(value=target_val)
                                applied = True
                            except Exception:
                                opt = loc.first.locator(f"option:has-text('{target_val}')")
                                if opt.count() > 0:
                                    val_attr = opt.first.get_attribute("value") or target_val
                                    loc.first.select_option(val_attr)
                                    applied = True
                        if applied:
                            effective[key_str] = target_val
                            break
                except Exception:
                    pass

            if applied:
                continue

            # Pattern B: Custom Dropdowns / Comboboxes
            dropdown_triggers = [
                page.locator(f"[role='combobox'][aria-label*='{key_str}' i]"),
                page.locator(f"[data-testid*='{key_str}' i]"),
                page.locator(f"button:has-text('{key_str}')"),
                page.locator(f"div[class*='select']:has-text('{key_str}')"),
            ]
            for d_loc in dropdown_triggers:
                try:
                    if d_loc.count() > 0 and d_loc.first.is_visible():
                        d_loc.first.click()
                        page.wait_for_timeout(300)

                        opt_nodes = page.locator(f"[role='option'], li, div.select-option")
                        opt_count = min(opt_nodes.count(), 50)
                        available_options = [opt_nodes.nth(i).inner_text().strip() for i in range(opt_count) if opt_nodes.nth(i).inner_text().strip()]
                        if available_options:
                            discovered_options_by_field[key_str] = available_options

                        if is_latest:
                            target_val = SemanticParameterResolver.resolve_latest_period(available_options) or val_str
                        elif is_all:
                            target_val = "ALL"
                        else:
                            target_val = val_str

                        opt = page.locator(f"[role='option']:has-text('{target_val}'), li:has-text('{target_val}'), div:has-text('{target_val}')")
                        if opt.count() > 0:
                            opt.first.click()
                            effective[key_str] = target_val
                            applied = True
                            break
                except Exception:
                    pass

            if not applied:
                if is_latest:
                    effective[key_str] = SemanticParameterResolver.resolve_latest_period(discovered_options_by_field.get(key_str, [])) or val_str
                else:
                    effective[key_str] = val_str

        if discovered_options_by_field and target_url:
            DiscoveredRequestStore.put_discovered_options(target_url, discovered_options_by_field)

        self.resolved_parameters = dict(effective)
        return effective

    def _extract_current_dashboard_state(self, page: Any) -> Dict[str, str]:
        """Extract current filter selection state from the live dashboard."""
        state: Dict[str, str] = {}
        try:
            selects = page.locator("select")
            count = selects.count()
            for i in range(min(count, 10)):
                sel = selects.nth(i)
                name = sel.get_attribute("name") or sel.get_attribute("id") or f"filter_{i+1}"
                val = sel.input_value()
                if val:
                    state[name] = val
        except Exception:
            pass
        return state

    def _find_download_control(self, page: Any) -> Tuple[Optional[Any], str]:
        """Semantically discover download/export controls without relying on screen coordinates."""
        # 1. Known chart library toolbars & buttons
        chart_selectors = [
            (".highcharts-exporting-group", "Highcharts Exporting Group"),
            ("button.highcharts-a11y-element[aria-label*='chart menu' i]", "Highcharts Chart Menu"),
            ("button.highcharts-a11y-element", "Highcharts A11y Button"),
            (".highcharts-button", "Highcharts Toolbar Button"),
            (".modebar-btn[data-title*='Download' i]", "Plotly Modebar Download"),
            (".modebar-btn[data-title*='plot as a png' i]", "Plotly Modebar Export"),
            (".modebar-btn", "Plotly Modebar Button"),
            (".apexcharts-menu-icon", "ApexCharts Menu Icon"),
            (".apexcharts-menu-item.exportCSV", "ApexCharts CSV Export"),
            (".echarts-toolbox", "ECharts Toolbox"),
        ]
        for sel, desc in chart_selectors:
            try:
                loc = page.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    return loc.first, desc
            except Exception:
                pass

        # 2. Accessible role and name
        regex_terms = r"download|export|csv|excel|xlsx|data"
        roles = ["button", "link", "menuitem"]
        for role in roles:
            try:
                loc = page.get_by_role(role, name=re.compile(regex_terms, re.I))
                if loc.count() > 0 and loc.first.is_visible():
                    return loc.first, f"Role '{role}' matching /{regex_terms}/i"
            except Exception:
                pass

        # 3. Explicit button text
        text_phrases = [
            "Download data",
            "Download Data",
            "Download CSV",
            "Download Excel",
            "Download",
            "Export data",
            "Export Data",
            "Export CSV",
            "Export Excel",
            "Export",
            "CSV",
            "Excel",
            "XLSX",
        ]
        for phrase in text_phrases:
            try:
                loc = page.locator(f"button:has-text('{phrase}'), a:has-text('{phrase}')")
                if loc.count() > 0 and loc.first.is_visible():
                    return loc.first, f"Element with text '{phrase}'"
            except Exception:
                pass

        # 4. Attributes: aria-label, title, data-action, data-testid, class, id
        attr_selectors = [
            ("[aria-label*='download' i]", "aria-label contains 'download'"),
            ("[aria-label*='export' i]", "aria-label contains 'export'"),
            ("[aria-label*='csv' i]", "aria-label contains 'csv'"),
            ("[title*='download' i]", "title contains 'download'"),
            ("[title*='export' i]", "title contains 'export'"),
            ("[title*='csv' i]", "title contains 'csv'"),
            ("[data-action*='download' i]", "data-action contains 'download'"),
            ("[data-action*='export' i]", "data-action contains 'export'"),
            ("[data-testid*='download' i]", "data-testid contains 'download'"),
            ("[data-testid*='export' i]", "data-testid contains 'export'"),
            ("[download]", "Element with [download] attribute"),
            ("button[id*='download' i]", "button with id contains 'download'"),
            ("button[id*='export' i]", "button with id contains 'export'"),
            ("button[class*='download' i]", "button with class contains 'download'"),
            ("button[class*='export' i]", "button with class contains 'export'"),
            (".download-btn, .export-btn, .btn-download, .btn-export", "Download/Export CSS Class"),
            ("button:has(svg[data-icon*='download' i])", "button with download SVG icon"),
            ("button:has(i.fa-download)", "button with FontAwesome download icon"),
            ("button:has(i.fa-file-excel)", "button with FontAwesome excel icon"),
            ("button:has(svg)", "toolbar button with SVG icon"),
        ]
        for sel, desc in attr_selectors:
            try:
                loc = page.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    return loc.first, desc
            except Exception:
                pass

        return None, "Not Found"

    def _find_export_menu_item(self, page: Any) -> Optional[Any]:
        """If clicking download opened a menu (e.g. Highcharts context menu), find the CSV/Excel item."""
        menu_selectors = [
            ".highcharts-menu-item:has-text('CSV')",
            ".highcharts-menu-item:has-text('Excel')",
            ".highcharts-menu-item:has-text('Download')",
            "[role='menuitem']:has-text('CSV')",
            "[role='menuitem']:has-text('Excel')",
            "[role='menuitem']:has-text('Download')",
            ".dropdown-item:has-text('CSV')",
            ".dropdown-item:has-text('Excel')",
            "li:has-text('CSV')",
            "li:has-text('Excel')",
            "li:has-text('Download')",
        ]
        for sel in menu_selectors:
            try:
                loc = page.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    return loc.first
            except Exception:
                pass
        return None

    def _extract_filename(self, url: str, content_disp: Optional[str]) -> str:
        """Extract clean filename from content-disposition header or URL."""
        if content_disp:
            m = re.search(r'filename\*?=(?:UTF-8\'\')?["\']?([^"\';\r\n]+)', content_disp, re.I)
            if m:
                return m.group(1).strip()
        from urllib.parse import urlparse
        path = urlparse(url).path
        base = os.path.basename(path)
        if base and "." in base:
            return base
        return "dataset_artifact.csv"

    def fetch(self) -> bytes:
        """Acquire artifact bytes using preferred order: Direct HTTP reproduction -> Browser automation."""
        # Step 1: Try direct HTTP reproduction of previously discovered request
        direct_result = self.try_reproduce_discovered_request()
        if direct_result is not None:
            content, meta = direct_result
            self._acquired_content = content
            self._acquired_metadata = meta
            return content

        # Step 2: Fallback to browser automation
        content, meta = self.acquire_via_browser()
        self._acquired_content = content
        self._acquired_metadata = meta
        return content

    def extract_metadata(self, raw_content: bytes) -> PublicationMetadata:
        """Extract metadata from raw acquired content."""
        if self._acquired_metadata is not None:
            return self._acquired_metadata

        if not raw_content:
            return PublicationMetadata(
                source_name=self.source.source_name,
                remarks="No content acquired.",
                http_status=500,
                is_dry_run=self.dry_run,
            )

        sha256 = self.calculate_hash(raw_content)
        is_valid, art_t, err = validate_artifact_bytes(raw_content, allow_json=True)
        return PublicationMetadata(
            source_name=self.source.source_name,
            publication_title=getattr(self.hbs_table, "table_name", None) or self.source.publication_name,
            publication_url=self.target_url,
            file_hash=sha256 if is_valid else None,
            file_size=len(raw_content),
            artifact_type=art_t,
            dashboard_parameters=self.dashboard_parameters,
            effective_dashboard_state={str(k): str(v) for k, v in (self.resolved_parameters or self.dashboard_parameters).items()},
            resolved_parameters=self.resolved_parameters or self.dashboard_parameters,
            is_dry_run=self.dry_run,
            remarks=err if not is_valid else "Artifact acquired.",
        )

    def validate(self, metadata: PublicationMetadata) -> bool:
        """Validate whether acquired metadata represents a valid dataset."""
        if not metadata or not metadata.file_hash:
            return False
        if metadata.remarks and ("INVALID" in metadata.remarks or "FAILED" in metadata.remarks or "NOT_FOUND" in metadata.remarks):
            return False
        return True


__all__ = [
    "DashboardScraper",
    "DiscoveredRequest",
    "DiscoveredRequestStore",
    "DiscoveredRequestTemplate",
    "SemanticParameterResolver",
    "SentinelReleaseDetector",
    "SentinelReleaseResult",
    "validate_artifact_bytes",
]
