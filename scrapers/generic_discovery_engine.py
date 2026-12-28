"""Generic Interactive Website Discovery, Pagination and Publication Acquisition Engine.

Provides a reusable, config-driven discovery capability for any HBS table:
- Inspects static HTML, JS-rendered pages, SPAs, and observed JSON APIs
- Automatically detects and traverses pagination (?page=N, Next/Prev, numbered,
  Load More, infinite scroll, and API pagination) with configurable safety limits
- Supports search inputs and category/section dropdowns
- Extracts rich publication metadata with stable candidate IDs and deduplication
- Acquires actual documents (direct HTTP, browser download, popup/new tab,
  ERR_ABORTED download navigation) and validates PDF/XLSX/XLS/CSV + SHA-256
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup

from scrapers.discovery import (
    PublicationFamilyMatcher,
    parse_period_and_years,
)
from scrapers.http_client import ProductionHTTPClient
from scrapers.publication_listing_scraper import validate_document_artifact
from utils.constants import DEFAULT_USER_AGENT
from utils.helpers import calculate_sha256
from utils.security import get_max_download_size_bytes, validate_safe_url

logger = logging.getLogger(__name__)

_DOC_EXTENSIONS = (".pdf", ".xlsx", ".xls", ".csv", ".zip")
_SENSITIVE_PARAM_KEYS = {"token", "key", "apikey", "api_key", "secret", "password", "auth", "signature", "sig", "session"}


def sanitize_url_for_log(url: str) -> str:
    """Redact sensitive query parameters before logging a URL."""
    try:
        parsed = urlparse(url)
        if not parsed.query:
            return url
        qs = parse_qs(parsed.query, keep_blank_values=True)
        redacted = {
            k: (["***"] if k.lower() in _SENSITIVE_PARAM_KEYS else v)
            for k, v in qs.items()
        }
        return urlunparse(parsed._replace(query=urlencode(redacted, doseq=True)))
    except Exception:
        return url


def make_stable_candidate_id(document_url: str, title: str = "") -> str:
    """Create a deterministic candidate identifier stable across discovery and selection."""
    norm_url = (document_url or "").strip().lower()
    norm_title = re.sub(r"\s+", " ", (title or "").strip().lower())
    digest = hashlib.sha256(f"{norm_url}|{norm_title}".encode("utf-8")).hexdigest()[:16]
    return f"cand_{digest}"


@dataclass
class CrawlLimits:
    """Configurable safety limits for generic discovery and pagination."""

    max_pages: int = 10
    max_depth: int = 3
    max_requests: int = 50
    max_execution_seconds: float = 90.0
    max_candidates: int = 200


@dataclass
class GenericCandidate:
    """Normalized publication candidate extracted from any listing or API."""

    candidate_id: str
    title: str
    document_url: str
    listing_url: str
    page_number: int = 1
    organization: Optional[str] = None
    heading: Optional[str] = None
    section: Optional[str] = None
    listing_title: Optional[str] = None
    listing_description: Optional[str] = None
    link_text: Optional[str] = None
    period: Optional[str] = None
    start_year: Optional[int] = None
    end_year: Optional[int] = None
    published_date: Optional[str] = None
    edition: Optional[str] = None
    language: str = "English"
    document_format: str = "UNKNOWN"
    file_size: Optional[str] = None
    confidence_score: float = 0.0
    match_reason: str = ""
    raw_metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "title": self.title,
            "document_url": self.document_url,
            "url": self.document_url,
            "listing_url": self.listing_url,
            "page_number": self.page_number,
            "organization": self.organization,
            "heading": self.heading,
            "section": self.section,
            "period": self.period,
            "start_year": self.start_year,
            "end_year": self.end_year,
            "year": self.end_year or self.start_year,
            "published_date": self.published_date,
            "edition": self.edition,
            "language": self.language,
            "document_format": self.document_format,
            "file_size": self.file_size,
            "confidence_score": self.confidence_score,
            "match_reason": self.match_reason,
        }


@dataclass
class GenericDiscoveryDiagnostics:
    """Structured diagnostics for transparency and debugging."""

    initial_url: str
    website_type: str = "UNKNOWN"
    pagination_mechanism: str = "NONE"
    pages_discovered: int = 0
    pages_inspected: int = 0
    requests_made: int = 0
    candidate_count: int = 0
    candidates_summary: List[Dict[str, Any]] = field(default_factory=list)
    selected_candidate: Optional[Dict[str, Any]] = None
    selection_reason: Optional[str] = None
    document_url: Optional[str] = None
    download_status: Optional[int] = None
    file_size_bytes: int = 0
    detected_format: Optional[str] = None
    validation_result: Optional[str] = None
    extracted_period: Optional[str] = None
    sha256: Optional[str] = None
    observed_api_endpoints: List[str] = field(default_factory=list)
    final_page_url: Optional[str] = None
    selected_dropdown_values: Dict[str, str] = field(default_factory=dict)
    navigation_path: List[str] = field(default_factory=list)
    download_mechanism: str = ""
    content_type: str = ""
    content_disposition: str = ""
    stage_timings_ms: Dict[str, int] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "initial_url": sanitize_url_for_log(self.initial_url),
            "final_page_url": sanitize_url_for_log(self.final_page_url) if self.final_page_url else None,
            "website_type": self.website_type,
            "pagination_mechanism": self.pagination_mechanism,
            "pages_discovered": self.pages_discovered,
            "pages_inspected": self.pages_inspected,
            "requests_made": self.requests_made,
            "candidate_count": self.candidate_count,
            "candidates_summary": self.candidates_summary[:25],
            "selected_candidate": self.selected_candidate,
            "selection_reason": self.selection_reason,
            "document_url": sanitize_url_for_log(self.document_url) if self.document_url else None,
            "download_status": self.download_status,
            "download_mechanism": self.download_mechanism,
            "content_type": self.content_type,
            "content_disposition": self.content_disposition,
            "file_size_bytes": self.file_size_bytes,
            "detected_format": self.detected_format,
            "validation_result": self.validation_result,
            "extracted_period": self.extracted_period,
            "sha256": self.sha256,
            "selected_dropdown_values": self.selected_dropdown_values,
            "navigation_path": self.navigation_path,
            "stage_timings_ms": self.stage_timings_ms,
            "observed_api_endpoints": [sanitize_url_for_log(u) for u in self.observed_api_endpoints[:15]],
            "errors": self.errors[:10],
        }


@dataclass
class GenericDiscoveryOutcome:
    """Complete result of generic discovery and optional acquisition."""

    success: bool
    status: str  # "SUCCESS", "DISCOVERY_FAILED", "SOURCE_UNAVAILABLE", "INVALID_ARTIFACT"
    candidates: List[GenericCandidate] = field(default_factory=list)
    selected_candidate: Optional[GenericCandidate] = None
    raw_content: Optional[bytes] = None
    sha256: Optional[str] = None
    detected_format: Optional[str] = None
    diagnostics: Optional[GenericDiscoveryDiagnostics] = None
    remarks: str = ""


def _infer_format_from_url(url: str) -> str:
    clean = (url or "").split("?")[0].split("#")[0].lower()
    if clean.endswith(".pdf"):
        return "PDF"
    if clean.endswith(".xlsx"):
        return "XLSX"
    if clean.endswith(".xls"):
        return "XLS"
    if clean.endswith(".csv"):
        return "CSV"
    if clean.endswith(".zip"):
        return "ZIP"
    return "UNKNOWN"


def _detect_language(text: str) -> str:
    low = (text or "").lower()
    if "(hindi)" in low or "hindi" in low or "हिन्दी" in low or "हिंदी" in low:
        return "Hindi"
    return "English"


def detect_pagination_mechanism(html: str, current_url: str) -> str:
    """Inspect HTML and URL to classify the pagination mechanism."""
    soup = BeautifulSoup(html or "", "html.parser")
    if soup.select_one("[class*='load-more' i]") or any(
        "load more" in (el.get_text(" ", strip=True) or "").lower()
        for el in soup.find_all(["button", "a"])
    ):
        return "LOAD_MORE"

    if soup.select_one("a[rel='next'], a[aria-label*='Next' i], li.next a"):
        return "NEXT_PREV"
    for a in soup.find_all("a", href=True):
        txt = (a.get_text(" ", strip=True) or "").lower()
        if txt in ("next", "next >", "›", "»", "next page"):
            return "NEXT_PREV"

    parsed = urlparse(current_url)
    qs = parse_qs(parsed.query)
    if any(k in qs for k in ("page", "p", "paged", "pageNumber", "offset")):
        return "URL_PARAM"

    for a in soup.select(".pagination a, ul.pager a, nav a"):
        href = a.get("href") or ""
        if re.search(r"[?&](?:page|p|paged|offset)=\d+", href, re.IGNORECASE):
            return "URL_PARAM"
        if a.get_text(strip=True).isdigit():
            return "NUMBERED"

    return "NONE"


def find_next_page_url(html: str, current_url: str, current_page_num: int) -> Optional[str]:
    """Determine the next page URL from HTML pagination controls or URL query params."""
    soup = BeautifulSoup(html or "", "html.parser")

    # 1. Explicit rel=next or Next button href
    for sel in ("a[rel='next']", "a[aria-label*='Next' i]", "li.next a", "li.pager-next a"):
        el = soup.select_one(sel)
        if el and el.get("href"):
            href = el["href"].strip()
            if href and not href.startswith(("#", "javascript:")):
                return urljoin(current_url, href)

    for a in soup.find_all("a", href=True):
        txt = (a.get_text(" ", strip=True) or "").lower()
        if txt in ("next", "next >", "›", "»", "next page"):
            href = a["href"].strip()
            if href and not href.startswith(("#", "javascript:")):
                return urljoin(current_url, href)

    # 2. Numbered page link matching current_page_num + 1
    target_num = str(current_page_num + 1)
    for a in soup.find_all("a", href=True):
        if a.get_text(strip=True) == target_num:
            href = a["href"].strip()
            if href and not href.startswith(("#", "javascript:")):
                return urljoin(current_url, href)

    # 3. Query-parameter pagination (?page=N, ?p=N, ?paged=N)
    parsed = urlparse(current_url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    for param in ("page", "p", "paged", "pageNumber"):
        if param in qs:
            try:
                cur_val = int(qs[param][0])
            except (ValueError, IndexError):
                cur_val = current_page_num
            new_qs = dict(qs)
            new_qs[param] = [str(cur_val + 1)]
            # Only advance if the page itself has non-empty pagination links or an explicit N+1 page link
            has_pagination_markup = bool(
                soup.select(".pagination a[href], ul.pager a[href], [class*='paginat' i] a[href]")
                or re.search(rf"[?&]{param}={cur_val + 1}\b", html or "")
            )
            if has_pagination_markup:
                return urlunparse(parsed._replace(query=urlencode(new_qs, doseq=True)))

    return None


def extract_candidates_from_html(
    html: str,
    listing_url: str,
    page_number: int = 1,
    organization: Optional[str] = None,
    section: Optional[str] = None,
) -> List[GenericCandidate]:
    """Extract document and publication candidates from an HTML listing page."""
    soup = BeautifulSoup(html or "", "html.parser")
    candidates: List[GenericCandidate] = []
    seen_urls: Set[str] = set()

    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        full_url = urljoin(listing_url, href)
        fmt = _infer_format_from_url(full_url)
        link_text = " ".join((a.get_text(" ", strip=True) or "").split())
        aria = (a.get("aria-label") or "").strip()
        title_attr = (a.get("title") or "").strip()

        # Gather surrounding row/card context when anchor text is generic ("View", "Download", "PDF")
        parent_row = a.find_parent(["tr", "li", "article", "div"])
        context_text = ""
        if parent_row is not None:
            context_text = " ".join((parent_row.get_text(" ", strip=True) or "").split())
            if len(context_text) > 350:
                context_text = context_text[:350]

        is_doc_link = fmt != "UNKNOWN" or any(
            k in (link_text + " " + aria + " " + full_url).lower()
            for k in ("download", "pdf", "report", "document", "bulletin", "export")
        )
        if not is_doc_link:
            continue
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)

        effective_title = link_text
        if not effective_title or effective_title.lower() in ("view", "download", "pdf", "open", "click here", "देखें"):
            effective_title = title_attr or aria or context_text or full_url.rsplit("/", 1)[-1]
        elif context_text and len(effective_title) < 20 and len(context_text) > len(effective_title):
            effective_title = context_text

        period, sy, ey = parse_period_and_years(f"{effective_title} {context_text}".strip(), full_url)
        lang = _detect_language(f"{effective_title} {context_text} {full_url}")

        candidates.append(
            GenericCandidate(
                candidate_id=make_stable_candidate_id(full_url, effective_title),
                title=effective_title,
                document_url=full_url,
                listing_url=listing_url,
                page_number=page_number,
                organization=organization,
                section=section,
                listing_title=effective_title,
                listing_description=context_text or None,
                link_text=link_text or None,
                period=period,
                start_year=sy,
                end_year=ey,
                language=lang,
                document_format=fmt,
            )
        )

    return candidates


def extract_candidates_from_api_payload(
    payload: Any,
    api_url: str,
    listing_url: str,
    page_number: int = 1,
    organization: Optional[str] = None,
) -> Tuple[List[GenericCandidate], Optional[str]]:
    """Extract candidates and optional next-page API URL from a JSON response."""
    items: List[Dict[str, Any]] = []
    next_api_url: Optional[str] = None

    if isinstance(payload, list):
        items = [x for x in payload if isinstance(x, dict)]
    elif isinstance(payload, dict):
        for key in ("data", "items", "results", "records", "documents", "rows"):
            val = payload.get(key)
            if isinstance(val, list):
                items = [x for x in val if isinstance(x, dict)]
                break

        pag = payload.get("pagination") if isinstance(payload.get("pagination"), dict) else payload
        if isinstance(pag, dict):
            explicit_next = pag.get("next_page_url") or pag.get("next")
            if explicit_next:
                next_api_url = urljoin(api_url, str(explicit_next))
            else:
                cur_p = pag.get("current_page") or pag.get("page")
                last_p = pag.get("last_page") or pag.get("total_pages")
                if cur_p is not None and last_p is not None and int(cur_p) < int(last_p):
                    parsed = urlparse(api_url)
                    qs = parse_qs(parsed.query, keep_blank_values=True)
                    qs["page"] = [str(int(cur_p) + 1)]
                    next_api_url = urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))

    candidates: List[GenericCandidate] = []
    for entry in items:
        title = str(entry.get("title") or entry.get("name") or entry.get("publication_title") or "").strip()
        doc_rel = str(
            entry.get("document_url")
            or entry.get("pdf_url")
            or entry.get("download_url")
            or entry.get("file_url")
            or entry.get("file")
            or entry.get("link")
            or entry.get("url")
            or ""
        ).strip()
        if not doc_rel:
            continue
        doc_url = doc_rel if doc_rel.startswith(("http://", "https://")) else urljoin(api_url, doc_rel)
        period, sy, ey = parse_period_and_years(f"{title} {entry.get('period') or ''}".strip(), doc_url)
        candidates.append(
            GenericCandidate(
                candidate_id=make_stable_candidate_id(doc_url, title),
                title=title or doc_url.rsplit("/", 1)[-1],
                document_url=doc_url,
                listing_url=listing_url,
                page_number=page_number,
                organization=organization or entry.get("organization"),
                section=entry.get("section") or entry.get("label_name"),
                period=period or entry.get("period"),
                start_year=sy,
                end_year=ey,
                published_date=str(entry.get("published_date") or entry.get("date") or "").strip() or None,
                language=_detect_language(f"{title} {doc_url} {entry.get('language', '')}"),
                document_format=_infer_format_from_url(doc_url),
                file_size=str(entry.get("file_size") or "").strip() or None,
                raw_metadata=entry,
            )
        )

    return candidates, next_api_url


def score_and_rank_candidates(
    candidates: List[GenericCandidate],
    *,
    publication_target: str,
    table_name: Optional[str] = None,
    preferred_language: str = "English",
    expected_format: Optional[str] = None,
) -> List[GenericCandidate]:
    """Match, deduplicate, and rank candidates by relevance and latest reporting period."""
    # Deduplicate by candidate_id / normalized URL
    deduped: Dict[str, GenericCandidate] = {}
    for c in candidates:
        key = c.document_url.strip().lower()
        if key not in deduped:
            deduped[key] = c

    pref_lang = (preferred_language or "English").strip().lower()
    matched: List[GenericCandidate] = []
    for c in deduped.values():
        m = PublicationFamilyMatcher.match_candidate(
            publication_target,
            c.title,
            c.document_url,
            organization=c.organization,
            listing_title=c.listing_title,
            link_text=c.link_text,
            section=c.section,
            parent_page=c.listing_url,
        )
        if not m.is_match and table_name:
            m2 = PublicationFamilyMatcher.match_candidate(
                table_name,
                c.title,
                c.document_url,
                organization=c.organization,
                listing_title=c.listing_title,
                link_text=c.link_text,
                section=c.section,
                parent_page=c.listing_url,
            )
            if m2.is_match:
                m = m2
        if m.is_match:
            c.confidence_score = m.confidence_score
            c.match_reason = m.match_reason
            c.period = c.period or m.extracted_period
            if not c.end_year and m.extracted_year:
                c.end_year = m.extracted_year
            matched.append(c)

    if not matched:
        return []

    # Language preference filter (only exclude Hindi when English is preferred and English exists)
    if pref_lang == "hindi":
        lang_pool = [c for c in matched if c.language == "Hindi"]
    else:
        lang_pool = [c for c in matched if c.language != "Hindi"]
    pool = lang_pool or matched

    exp_fmt = (expected_format or "").strip().upper()
    pool.sort(
        key=lambda c: (
            1 if (exp_fmt and exp_fmt != "AUTO" and c.document_format == exp_fmt) else 0,
            int(c.end_year or c.start_year or 0),
            int(c.start_year or 0),
            1 if c.language.lower() == pref_lang else 0,
            str(c.published_date or ""),
            float(c.confidence_score or 0.0),
            -int(c.page_number or 1),
        ),
        reverse=True,
    )
    return pool


class GenericInteractiveDiscoveryEngine:
    """Reusable interactive discovery, pagination, and acquisition engine."""

    def __init__(
        self,
        http_client: Optional[ProductionHTTPClient] = None,
        limits: Optional[CrawlLimits] = None,
    ) -> None:
        self.http_client = http_client or ProductionHTTPClient(user_agent=DEFAULT_USER_AGENT)
        self.limits = limits or CrawlLimits()

    def discover_and_acquire(
        self,
        *,
        source_url: str,
        publication_target: str,
        table_name: Optional[str] = None,
        organization: Optional[str] = None,
        publication_section: Optional[str] = None,
        preferred_language: str = "English",
        expected_format: Optional[str] = None,
        selected_candidate_id: Optional[str] = None,
        acquire_document: bool = True,
        allow_browser: bool = True,
    ) -> GenericDiscoveryOutcome:
        """Discover relevant candidates across pages/APIs/interactions and acquire the selected document."""
        start_ts = time.monotonic()
        diag = GenericDiscoveryDiagnostics(initial_url=source_url)

        safe, safe_err = validate_safe_url(source_url, resolve_dns=False)
        if not safe:
            diag.errors.append(safe_err or "Unsafe URL rejected")
            return GenericDiscoveryOutcome(
                success=False,
                status="SOURCE_UNAVAILABLE",
                diagnostics=diag,
                remarks=safe_err or "Unsafe source URL.",
            )

        all_candidates: List[GenericCandidate] = []
        visited_pages: Set[str] = set()
        seen_html_hashes: Set[str] = set()

        # 1. Direct document URL check
        if _infer_format_from_url(source_url) in ("PDF", "XLSX", "XLS", "CSV"):
            diag.website_type = "DIRECT_DOCUMENT"
            cand = GenericCandidate(
                candidate_id=make_stable_candidate_id(source_url, publication_target),
                title=publication_target or source_url.rsplit("/", 1)[-1],
                document_url=source_url,
                listing_url=source_url,
                page_number=1,
                organization=organization,
                section=publication_section,
                document_format=_infer_format_from_url(source_url),
                confidence_score=1.0,
            )
            all_candidates.append(cand)
            diag.pages_discovered = 1
            diag.pages_inspected = 1
        else:
            # 2. Static HTTP / JSON API multi-page traversal
            current_url: Optional[str] = source_url
            page_num = 1
            while (
                current_url
                and page_num <= self.limits.max_pages
                and diag.requests_made < self.limits.max_requests
                and len(all_candidates) < self.limits.max_candidates
                and (time.monotonic() - start_ts) < self.limits.max_execution_seconds
            ):
                norm_page = current_url.strip()
                if norm_page in visited_pages:
                    break
                visited_pages.add(norm_page)
                is_safe_p, _ = validate_safe_url(norm_page, resolve_dns=False)
                if not is_safe_p:
                    break

                diag.requests_made += 1
                try:
                    resp = self.http_client.get(norm_page)
                except Exception as exc:
                    diag.errors.append(f"HTTP error on {sanitize_url_for_log(norm_page)}: {exc}")
                    break

                if resp.status_code != 200:
                    diag.errors.append(f"HTTP {resp.status_code} on {sanitize_url_for_log(norm_page)}")
                    break

                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "json" in ctype or resp.text.lstrip().startswith(("{", "[")):
                    diag.website_type = "REST_API"
                    diag.pagination_mechanism = "API_PAGINATION"
                    diag.observed_api_endpoints.append(norm_page)
                    try:
                        payload = resp.json()
                    except ValueError:
                        break
                    cands, next_api = extract_candidates_from_api_payload(
                        payload, norm_page, source_url, page_number=page_num, organization=organization
                    )
                    diag.pages_inspected += 1
                    all_candidates.extend(cands)
                    current_url = next_api
                    page_num += 1
                    continue

                html = resp.text or ""
                html_sig = hashlib.sha256(html.encode("utf-8", errors="ignore")).hexdigest()
                if html_sig in seen_html_hashes:
                    break
                seen_html_hashes.add(html_sig)

                diag.pages_inspected += 1
                if page_num == 1:
                    diag.pagination_mechanism = detect_pagination_mechanism(html, norm_page)
                    is_spa_shell = len(html) < 5000 and ("<app-root" in html.lower() or "id=\"root\"" in html.lower() or "id=\"app\"" in html.lower())
                    diag.website_type = "SPA" if is_spa_shell else "STATIC_HTML"

                page_cands = extract_candidates_from_html(
                    html,
                    norm_page,
                    page_number=page_num,
                    organization=organization,
                    section=publication_section,
                )
                all_candidates.extend(page_cands)

                next_url = find_next_page_url(html, norm_page, page_num)
                if next_url and next_url not in visited_pages:
                    diag.pages_discovered = max(diag.pages_discovered, page_num + 1)
                    current_url = next_url
                    page_num += 1
                else:
                    diag.pages_discovered = max(diag.pages_discovered, page_num)
                    break

            # 3. Interactive Browser Discovery (JS pagination, search, dropdowns, infinite scroll, API interception)
            ranked_static = score_and_rank_candidates(
                all_candidates,
                publication_target=publication_target,
                table_name=table_name,
                preferred_language=preferred_language,
                expected_format=expected_format,
            )
            if allow_browser and (not ranked_static or diag.website_type == "SPA"):
                try:
                    pw_cands, pw_meta = self._run_browser_discovery(
                        source_url=source_url,
                        publication_target=publication_target,
                        publication_section=publication_section,
                        organization=organization,
                    )
                    if pw_cands:
                        all_candidates.extend(pw_cands)
                    if pw_meta.get("website_type"):
                        diag.website_type = pw_meta["website_type"]
                    if pw_meta.get("pagination_mechanism") and diag.pagination_mechanism == "NONE":
                        diag.pagination_mechanism = pw_meta["pagination_mechanism"]
                    diag.pages_inspected = max(diag.pages_inspected, pw_meta.get("pages_inspected", 0))
                    diag.observed_api_endpoints.extend(pw_meta.get("api_endpoints", []))
                    if pw_meta.get("final_page_url"):
                        diag.final_page_url = pw_meta["final_page_url"]
                    if pw_meta.get("selected_dropdown_values"):
                        diag.selected_dropdown_values.update(pw_meta["selected_dropdown_values"])
                    if pw_meta.get("navigation_path"):
                        diag.navigation_path.extend(pw_meta["navigation_path"])
                    if pw_meta.get("stage_timings_ms"):
                        diag.stage_timings_ms.update(pw_meta["stage_timings_ms"])
                except Exception as pw_exc:
                    diag.errors.append(f"Browser discovery error: {pw_exc}")

        ranked = score_and_rank_candidates(
            all_candidates,
            publication_target=publication_target,
            table_name=table_name,
            preferred_language=preferred_language,
            expected_format=expected_format,
        )
        diag.candidate_count = len(ranked)
        diag.candidates_summary = [
            {
                "candidate_id": c.candidate_id,
                "title": c.title,
                "period": c.period,
                "page_number": c.page_number,
                "document_url": sanitize_url_for_log(c.document_url),
            }
            for c in ranked[:20]
        ]

        if not ranked:
            return GenericDiscoveryOutcome(
                success=False,
                status="DISCOVERY_FAILED",
                candidates=[],
                diagnostics=diag,
                remarks=f"No relevant candidate matched '{publication_target}' across {diag.pages_inspected} page(s).",
            )

        # Honor explicit manual candidate selection if provided
        chosen: Optional[GenericCandidate] = None
        if selected_candidate_id:
            for c in ranked:
                if c.candidate_id == selected_candidate_id:
                    chosen = c
                    diag.selection_reason = f"Explicit user-selected candidate ({selected_candidate_id})"
                    break
        if chosen is None:
            chosen = ranked[0]
            diag.selection_reason = (
                f"Highest-ranked relevant {chosen.language} edition "
                f"(period={chosen.period or 'N/A'}, page={chosen.page_number}, score={chosen.confidence_score:.2f})"
            )

        diag.selected_candidate = chosen.to_dict()
        diag.document_url = chosen.document_url
        diag.extracted_period = chosen.period

        if not acquire_document:
            return GenericDiscoveryOutcome(
                success=True,
                status="SUCCESS",
                candidates=ranked,
                selected_candidate=chosen,
                diagnostics=diag,
                remarks=f"Discovered {len(ranked)} candidate(s); selected '{chosen.title}' (page {chosen.page_number}).",
            )

        # 4. Acquire & validate the exact selected document
        return self._acquire_and_validate(chosen, ranked, diag, allow_browser=allow_browser)

    def _acquire_and_validate(
        self,
        chosen: GenericCandidate,
        ranked: List[GenericCandidate],
        diag: GenericDiscoveryDiagnostics,
        *,
        allow_browser: bool,
    ) -> GenericDiscoveryOutcome:
        import time as _time
        t_dl0 = _time.perf_counter()
        doc_url = chosen.document_url
        raw_bytes: Optional[bytes] = None
        ctype = ""
        cd = ""
        fname = doc_url.split("?")[0].rsplit("/", 1)[-1] or "document"
        status_code = 0

        try:
            diag.requests_made += 1
            resp = self.http_client.get(doc_url)
            status_code = resp.status_code
            diag.download_status = status_code
            if status_code == 200 and resp.content:
                raw_bytes = resp.content
                ctype = (resp.headers.get("Content-Type") or "").lower()
                cd = resp.headers.get("Content-Disposition") or ""
                diag.download_mechanism = "DIRECT_HTTP"
                diag.content_type = ctype
                diag.content_disposition = cd
                m_cd = re.search(r'filename="?([^";]+)"?', cd, re.IGNORECASE)
                if m_cd:
                    fname = m_cd.group(1).strip()
        except Exception as exc:
            diag.errors.append(f"HTTP download error: {exc}")

        # Browser-triggered download fallback (including ERR_ABORTED download navigation)
        if not raw_bytes and allow_browser:
            try:
                dl_bytes, dl_fname = self._browser_download_sync(doc_url)
                if dl_bytes:
                    raw_bytes = dl_bytes
                    fname = dl_fname or fname
                    status_code = 200
                    diag.download_status = 200
                    diag.download_mechanism = "PLAYWRIGHT_DOWNLOAD_EVENT"
            except Exception as dl_exc:
                diag.errors.append(f"Browser download error: {dl_exc}")
        diag.stage_timings_ms["download_completion_ms"] = int((_time.perf_counter() - t_dl0) * 1000)

        if not raw_bytes:
            return GenericDiscoveryOutcome(
                success=False,
                status="SOURCE_UNAVAILABLE",
                candidates=ranked,
                selected_candidate=chosen,
                diagnostics=diag,
                remarks=f"Failed to acquire document '{chosen.title}' (HTTP {status_code or 'N/A'}).",
            )

        max_bytes = get_max_download_size_bytes()
        if len(raw_bytes) > max_bytes:
            return GenericDiscoveryOutcome(
                success=False,
                status="INVALID_ARTIFACT",
                candidates=ranked,
                selected_candidate=chosen,
                diagnostics=diag,
                remarks=f"Downloaded artifact ({len(raw_bytes)} bytes) exceeds max allowed ({max_bytes} bytes).",
            )

        t_val0 = _time.perf_counter()
        ok, fmt, err = validate_document_artifact(raw_bytes, mime_type=ctype, filename=fname)
        diag.stage_timings_ms["document_validation_ms"] = int((_time.perf_counter() - t_val0) * 1000)
        diag.file_size_bytes = len(raw_bytes)
        diag.detected_format = fmt
        diag.validation_result = "PASSED" if ok else f"REJECTED: {err}"

        if not ok:
            return GenericDiscoveryOutcome(
                success=False,
                status="INVALID_ARTIFACT",
                candidates=ranked,
                selected_candidate=chosen,
                diagnostics=diag,
                remarks=err or f"Artifact validation failed ({fmt}).",
            )

        t_hash0 = _time.perf_counter()
        sha = calculate_sha256(raw_bytes)
        diag.stage_timings_ms["hashing_ms"] = int((_time.perf_counter() - t_hash0) * 1000)
        diag.sha256 = sha
        chosen.document_format = fmt

        return GenericDiscoveryOutcome(
            success=True,
            status="SUCCESS",
            candidates=ranked,
            selected_candidate=chosen,
            raw_content=raw_bytes,
            sha256=sha,
            detected_format=fmt,
            diagnostics=diag,
            remarks=f"Acquired & validated {fmt} '{chosen.title}' ({len(raw_bytes)} bytes, SHA-256={sha[:12]}...).",
        )

    def _run_browser_discovery(
        self,
        *,
        source_url: str,
        publication_target: str,
        publication_section: Optional[str],
        organization: Optional[str],
    ) -> Tuple[List[GenericCandidate], Dict[str, Any]]:
        def _run_discovery() -> Tuple[List[GenericCandidate], Dict[str, Any]]:
            return asyncio.run(
                self._browser_discovery_async(
                    source_url=source_url,
                    publication_target=publication_target,
                    publication_section=publication_section,
                    organization=organization,
                )
            )

        try:
            asyncio.get_running_loop()
            has_running_loop = True
        except RuntimeError:
            has_running_loop = False

        if has_running_loop:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                return ex.submit(_run_discovery).result()
        return _run_discovery()

    async def _browser_discovery_async(
        self,
        *,
        source_url: str,
        publication_target: str,
        publication_section: Optional[str],
        organization: Optional[str],
    ) -> Tuple[List[GenericCandidate], Dict[str, Any]]:
        import hashlib as _hashlib
        import time as _time
        from playwright.async_api import async_playwright

        cands: List[GenericCandidate] = []
        api_endpoints: List[str] = []
        stage_timings: Dict[str, int] = {}
        selected_dropdowns: Dict[str, str] = {}
        nav_path: List[str] = []
        meta: Dict[str, Any] = {
            "website_type": "JS_RENDERED",
            "pagination_mechanism": "NONE",
            "pages_inspected": 0,
            "final_page_url": source_url,
            "selected_dropdown_values": selected_dropdowns,
            "navigation_path": nav_path,
            "stage_timings_ms": stage_timings,
        }

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                ctx = await browser.new_context(accept_downloads=True, viewport={"width": 1440, "height": 900})
                page = await ctx.new_page()
                observed_payloads: List[Tuple[str, Any]] = []
                observed_binary_docs: List[Tuple[str, str, str]] = []

                async def on_resp(resp: Any) -> None:
                    ct = (resp.headers.get("content-type") or "").lower()
                    cd = (resp.headers.get("content-disposition") or "").lower()
                    if "json" in ct:
                        api_endpoints.append(resp.url)
                        try:
                            observed_payloads.append((resp.url, await resp.json()))
                        except Exception:
                            pass
                    elif any(k in ct for k in ("application/pdf", "spreadsheetml", "ms-excel", "text/csv")) or "attachment" in cd:
                        observed_binary_docs.append((resp.url, ct, cd))

                page.on("response", on_resp)
                t_nav0 = _time.perf_counter()
                await page.goto(source_url, wait_until="domcontentloaded", timeout=35000)
                stage_timings["page_navigation_ms"] = int((_time.perf_counter() - t_nav0) * 1000)

                t_ready0 = _time.perf_counter()
                try:
                    await page.wait_for_load_state("networkidle", timeout=10000)
                except Exception:
                    pass
                await page.wait_for_timeout(800)
                stage_timings["page_readiness_ms"] = int((_time.perf_counter() - t_ready0) * 1000)

                # Native <select> and custom dropdowns matching publication_section
                t_dd0 = _time.perf_counter()
                if publication_section:
                    sec_low = publication_section.strip().lower()
                    for idx_sel, sel in enumerate(await page.locator("select").all()):
                        try:
                            opts = await sel.evaluate(
                                "el => Array.from(el.options).map(o => ({v: o.value, t: (o.text || '').trim()}))"
                            )
                            hit = next((o for o in opts if sec_low in o["t"].lower()), None)
                            if hit:
                                await sel.select_option(hit["v"])
                                selected_dropdowns[f"select_{idx_sel}"] = hit["t"]
                                nav_path.append(hit["t"])
                                await page.wait_for_timeout(800)
                                break
                        except Exception:
                            pass

                    # Custom ARIA combobox / listbox dropdowns
                    if not selected_dropdowns:
                        combos = await page.locator("[role='combobox']:visible, [aria-haspopup='listbox']:visible").all()
                        for idx_cb, cb in enumerate(combos[:4]):
                            try:
                                await cb.click()
                                await page.wait_for_timeout(300)
                                opt_loc = page.locator(f"[role='option']:has-text('{publication_section}'):visible").first
                                if await opt_loc.count() > 0:
                                    opt_txt = (await opt_loc.inner_text()).strip()
                                    await opt_loc.click()
                                    selected_dropdowns[f"combobox_{idx_cb}"] = opt_txt
                                    nav_path.append(opt_txt)
                                    await page.wait_for_timeout(800)
                                    break
                            except Exception:
                                pass
                stage_timings["dropdown_filter_selection_ms"] = int((_time.perf_counter() - t_dd0) * 1000)

                # Optional search input interaction
                if publication_target:
                    search_loc = page.locator("input[type='search'], input[placeholder*='search' i], input[name*='search' i]").first
                    if await search_loc.count() > 0 and await search_loc.is_visible():
                        try:
                            await search_loc.fill(publication_target)
                            await search_loc.press("Enter")
                            await page.wait_for_timeout(900)
                        except Exception:
                            pass

                seen_dom_hashes: set[str] = set()
                t_pag_total = 0
                t_ext_total = 0

                for page_num in range(1, self.limits.max_pages + 1):
                    t_e0 = _time.perf_counter()
                    html = await page.content()
                    dom_sig = _hashlib.md5(html.encode("utf-8", errors="ignore")).hexdigest()
                    if dom_sig in seen_dom_hashes and page_num > 1:
                        break
                    seen_dom_hashes.add(dom_sig)

                    meta["pages_inspected"] = page_num
                    meta["final_page_url"] = page.url
                    cands.extend(
                        extract_candidates_from_html(
                            html,
                            page.url,
                            page_number=page_num,
                            organization=organization,
                            section=publication_section,
                        )
                    )
                    # Extract PDF viewer iframe/embed sources
                    try:
                        frame_urls = await page.eval_on_selector_all(
                            "iframe[src], embed[src], object[data]",
                            "els => els.map(e => e.src || e.data || '').filter(Boolean)",
                        )
                        for fu in frame_urls or []:
                            if ".pdf" in fu.lower() or "viewer" in fu.lower():
                                cands.append(
                                    GenericCandidate(
                                        candidate_id=make_stable_candidate_id(fu, publication_target or "Embedded Document"),
                                        title=publication_target or "Embedded Document",
                                        document_url=fu,
                                        listing_url=page.url,
                                        document_format="PDF" if ".pdf" in fu.lower() else "UNKNOWN",
                                        organization=organization,
                                        section=publication_section,
                                        page_number=page_num,
                                        raw_metadata={"discovery_source": "EMBEDDED_VIEWER"},
                                    )
                                )
                    except Exception:
                        pass

                    for bin_u, bin_ct, _bin_cd in observed_binary_docs:
                        fmt = "PDF" if "pdf" in bin_ct else ("XLSX" if "spreadsheetml" in bin_ct else ("CSV" if "csv" in bin_ct else _infer_format_from_url(bin_u)))
                        cands.append(
                            GenericCandidate(
                                candidate_id=make_stable_candidate_id(bin_u, publication_target or bin_u.rsplit("/", 1)[-1]),
                                title=publication_target or bin_u.rsplit("/", 1)[-1],
                                document_url=bin_u,
                                listing_url=page.url,
                                document_format=fmt,
                                organization=organization,
                                section=publication_section,
                                page_number=page_num,
                                raw_metadata={"discovery_source": "XHR_RESPONSE"},
                            )
                        )
                    observed_binary_docs.clear()

                    for api_u, payload in observed_payloads:
                        api_cands, _ = extract_candidates_from_api_payload(
                            payload, api_u, page.url, page_number=page_num, organization=organization
                        )
                        cands.extend(api_cands)
                    observed_payloads.clear()
                    t_ext_total += int((_time.perf_counter() - t_e0) * 1000)

                    # Pagination: Next / Load More / Numbered Page / Infinite Scroll
                    t_p0 = _time.perf_counter()
                    next_loc = page.locator(
                        "a[rel='next']:visible, a[aria-label*='Next' i]:visible, button:has-text('Next'):visible, button:has-text('Load More'):visible"
                    ).first
                    if await next_loc.count() > 0:
                        meta["pagination_mechanism"] = "JS_PAGINATION"
                        await next_loc.click()
                        await page.wait_for_timeout(900)
                        t_pag_total += int((_time.perf_counter() - t_p0) * 1000)
                        continue

                    next_num_loc = page.locator(f".pagination a:text-is('{page_num + 1}'):visible, nav[aria-label*='pagination' i] a:text-is('{page_num + 1}'):visible").first
                    if await next_num_loc.count() > 0:
                        meta["pagination_mechanism"] = "NUMBERED_PAGES"
                        await next_num_loc.click()
                        await page.wait_for_timeout(900)
                        t_pag_total += int((_time.perf_counter() - t_p0) * 1000)
                        continue

                    # Infinite scroll check
                    prev_h = await page.evaluate("document.body.scrollHeight")
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    await page.wait_for_timeout(600)
                    new_h = await page.evaluate("document.body.scrollHeight")
                    t_pag_total += int((_time.perf_counter() - t_p0) * 1000)
                    if new_h > prev_h:
                        meta["pagination_mechanism"] = "INFINITE_SCROLL"
                    else:
                        break

                stage_timings["candidate_extraction_ms"] = t_ext_total
                stage_timings["pagination_ms"] = t_pag_total
            finally:
                await browser.close()

        meta["api_endpoints"] = list(dict.fromkeys(api_endpoints))
        return cands, meta

    def _browser_download_sync(self, doc_url: str) -> Tuple[Optional[bytes], Optional[str]]:
        async def _dl() -> Tuple[Optional[bytes], Optional[str]]:
            from playwright.async_api import async_playwright

            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                ctx = None
                page = None
                try:
                    ctx = await browser.new_context(accept_downloads=True)
                    page = await ctx.new_page()
                    async with page.expect_download(timeout=15000) as dl_info:
                        try:
                            await page.goto(doc_url, timeout=15000)
                        except Exception as nav_exc:
                            if "ERR_ABORTED" not in str(nav_exc):
                                raise
                    dl = await dl_info.value
                    path = await dl.path()
                    if path:
                        with open(path, "rb") as fh:
                            data = fh.read()
                        if data:
                            return data, dl.suggested_filename
                    return None, None
                finally:
                    if page is not None:
                        try:
                            await page.close()
                        except Exception:
                            pass
                    if ctx is not None:
                        try:
                            await ctx.close()
                        except Exception:
                            pass
                    await browser.close()

        def _run_dl() -> Tuple[Optional[bytes], Optional[str]]:
            return asyncio.run(_dl())

        try:
            asyncio.get_running_loop()
            has_running_loop = True
        except RuntimeError:
            has_running_loop = False

        if has_running_loop:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                return ex.submit(_run_dl).result()
        return _run_dl()
