"""Shared source destination-resolution, HTML classification, and artifact acquisition service.

Provides a single canonical mechanism reused by BOTH Open Source URL resolution and
the automated/interactive monitoring pipeline so they never diverge on:
  - Which configured URL is opened first (`website_url` vs cached `monitoring_endpoint_url`).
  - Redirect following and complete redirect-chain capture.
  - HTML-vs-document classification based on actual bytes (magic signatures) rather than
    stale or misleading Content-Type headers.
  - HTML wrapper classification (valid HTML statistical report, intermediate document
    viewer, publication landing page, error page, access restriction page).
  - Publication-link matching (including shortened or year-suffix titles such as
    'Basic Animal Husbandry Statistics' -> 'Basic Animal Husbandry Statistics – 2026').
  - Canonical granular failure/outcome codes (never turning incomplete acquisition into
    NO_NEW_DATA or false ACCESS_RESTRICTED).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from scrapers.discovery import PublicationFamilyMatcher, is_latest_target
from scrapers.publication_listing_scraper import validate_document_artifact
from utils.helpers import calculate_sha256
from utils.security import validate_safe_url

logger = logging.getLogger(__name__)

DOCUMENT_EXTENSIONS = (".pdf", ".xlsx", ".xls", ".csv", ".docx", ".doc", ".zip")

_OPAQUE_FILENAME_RE = re.compile(
    r"^(?:[0-9a-f]{16,64}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|document|download|file|report|embedded_pdf_document|network_document|index)$",
    re.IGNORECASE,
)

_CANONICAL_MIME_BY_FORMAT: Dict[str, str] = {
    "PDF": "application/pdf",
    "XLSX": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "XLS": "application/vnd.ms-excel",
    "CSV": "text/csv",
    "DOCX": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "DOC": "application/msword",
    "ZIP": "application/zip",
    "HTML": "text/html",
}

_ACCESS_RESTRICTION_PATTERNS = (
    "access denied",
    "403 forbidden",
    "forbidden",
    "unauthorized",
    "401 unauthorized",
    "please sign in",
    "please log in",
    "login required",
    "authentication required",
    "verify you are human",
    "checking your browser before accessing",
    "cf-turnstile",
    "attention required! | cloudflare",
    "request blocked",
    "you don't have permission",
    "you do not have permission",
)

_ERROR_PAGE_PATTERNS = (
    "404 not found",
    "page not found",
    "500 internal server error",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "the requested url was not found",
    "file not found",
    "error 404",
    "error 500",
    "sorry, this page isn't available",
    "something went wrong",
)

_VIEWER_PATTERNS = (
    "pdf.js",
    "pdfviewer",
    "viewer.html",
    "opendocument",
    "webiview",
    "reportviewer",
    "application/pdf",
    "chrome-extension://",
)


class DestinationOutcome(str, Enum):
    """Distinct canonical outcomes for destination resolution and acquisition."""

    SOURCE_PAGE_FOUND = "SOURCE_PAGE_FOUND"
    PUBLICATION_LINK_FOUND = "PUBLICATION_LINK_FOUND"
    DOCUMENT_DESTINATION_RESOLVED = "DOCUMENT_DESTINATION_RESOLVED"
    DOCUMENT_DOWNLOAD_SUCCESS = "DOCUMENT_DOWNLOAD_SUCCESS"
    HTML_WRAPPER_ONLY = "HTML_WRAPPER_ONLY"
    TARGET_PUBLICATION_NOT_FOUND = "TARGET_PUBLICATION_NOT_FOUND"
    DOCUMENT_NAVIGATION_FAILED = "DOCUMENT_NAVIGATION_FAILED"
    DOCUMENT_DOWNLOAD_FAILED = "DOCUMENT_DOWNLOAD_FAILED"
    ACCESS_RESTRICTED = "ACCESS_RESTRICTED"
    INVALID_ARTIFACT = "INVALID_ARTIFACT"


class HtmlPageKind(str, Enum):
    """Semantic classification of a genuine HTML response."""

    STATISTICAL_REPORT = "HTML_STATISTICAL_REPORT"
    DOCUMENT_VIEWER = "INTERMEDIATE_DOCUMENT_VIEWER"
    PUBLICATION_LANDING = "PUBLICATION_LANDING_PAGE"
    ERROR_PAGE = "ERROR_PAGE"
    ACCESS_RESTRICTION = "ACCESS_RESTRICTION_PAGE"
    WRAPPER_ONLY = "HTML_WRAPPER_ONLY"


@dataclass
class DestinationResolutionResult:
    """Consolidated result of resolving a configured source URL to its final destination."""

    initial_url: str
    final_url: Optional[str] = None
    redirect_chain: List[Dict[str, Any]] = field(default_factory=list)
    outcome: DestinationOutcome = DestinationOutcome.SOURCE_PAGE_FOUND
    http_status: Optional[int] = None
    artifact_type: str = "UNKNOWN"
    content_type: str = ""
    html_kind: Optional[str] = None
    filename: Optional[str] = None
    file_size: int = 0
    sha256: Optional[str] = None
    raw_bytes: Optional[bytes] = None
    publication_link: Optional[str] = None
    control_label: Optional[str] = None
    matched_title: Optional[str] = None
    used_browser: bool = False
    error_message: Optional[str] = None
    diagnostics: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self, include_bytes: bool = False) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "initial_url": self.initial_url,
            "final_url": self.final_url,
            "redirect_chain": list(self.redirect_chain),
            "outcome": self.outcome.value,
            "http_status": self.http_status,
            "artifact_type": self.artifact_type,
            "content_type": self.content_type,
            "html_kind": self.html_kind,
            "filename": self.filename,
            "file_size": self.file_size,
            "sha256": self.sha256,
            "publication_link": self.publication_link,
            "control_label": self.control_label,
            "matched_title": self.matched_title,
            "used_browser": self.used_browser,
            "error_message": self.error_message,
            "diagnostics": list(self.diagnostics),
        }
        if include_bytes:
            payload["raw_bytes"] = self.raw_bytes
        return payload


def is_direct_document_url(url: Optional[str]) -> bool:
    """Return True if URL path clearly ends with a supported binary/data document extension."""
    if not url:
        return False
    path = (urlparse(str(url).strip()).path or "").lower()
    return any(path.endswith(ext) for ext in DOCUMENT_EXTENSIONS)


def is_homepage_url(url: Optional[str], reference_url: Optional[str] = None) -> bool:
    """Return True when *url* points strictly to a site's root homepage (e.g. '/', '/en', 'https://host/').

    A homepage URL must never be mistaken for a publication link or considered successful
    publication navigation when the configured source is a sub-page or document listing.
    """
    raw = (url or "").strip()
    if not raw:
        return False
    if raw in ("/", "#"):
        return True
    parsed = urlparse(raw)
    if not parsed.scheme and not parsed.netloc:
        path = parsed.path or ""
        return bool(re.fullmatch(r"/(?:en|hi|en-in|hi-in)?/?", path.strip(), re.IGNORECASE)) and not parsed.query
    path = (parsed.path or "").strip()
    is_root_path = bool(re.fullmatch(r"/?(?:en|hi|en-in|hi-in)?/?", path, re.IGNORECASE)) and not parsed.query
    if not is_root_path:
        return False
    if reference_url:
        ref_host = (urlparse(reference_url.strip()).netloc or "").lower().removeprefix("www.")
        cur_host = (parsed.netloc or "").lower().removeprefix("www.")
        if ref_host and cur_host and cur_host != ref_host:
            return False
    return True


_SITE_CHROME_BANNER_RE = re.compile(
    r"^(?:government\s+of\s+india\b.*\b(?:ministry|department|directorate|commission|board|authority)\b|"
    r"home\s*$|skip\s+to\s+main\s+content|screen\s+reader\s+access|accessibility)",
    re.IGNORECASE,
)


def is_site_chrome_label(label: Optional[str]) -> bool:
    """Return True when *label* looks like a ministry logo/banner, header chrome, or homepage link."""
    cleaned = " ".join((label or "").split()).strip()
    if not cleaned:
        return True
    if _SITE_CHROME_BANNER_RE.search(cleaned):
        return True
    low = cleaned.lower()
    if low in ("home", "logo", "emblem", "national emblem", "back to home", "main menu", "sitemap"):
        return True
    return False


def is_opaque_document_title(title: Optional[str], url: Optional[str] = None) -> bool:
    """Return True when a candidate title/filename carries no descriptive publication name.

    Example: '627af9e2afb6583034a481ae819901d7.pdf' or 'Embedded PDF Document'.
    """
    raw = (title or "").strip()
    if not raw:
        return True
    low = raw.lower()
    if low in ("embedded pdf document", "network document", "downloaded_file", "document", "pdf"):
        return True
    stem = os.path.splitext(os.path.basename(raw))[0].strip()
    if _OPAQUE_FILENAME_RE.match(stem):
        return True
    # Pure hex/UUID/hash with optional extension or separators
    compact = re.sub(r"[^a-z0-9]", "", stem.lower())
    if len(compact) >= 16 and re.fullmatch(r"[0-9a-f]+", compact):
        return True
    if url:
        url_stem = os.path.splitext(os.path.basename(urlparse(url).path or ""))[0].strip()
        if url_stem and stem.lower() == url_stem.lower() and _OPAQUE_FILENAME_RE.match(url_stem):
            return True
    return False


def sniff_artifact_format(raw_bytes: Optional[bytes], mime_type: Optional[str] = None, filename: Optional[str] = None) -> Tuple[str, str]:
    """Infer actual artifact format and canonical MIME type from raw bytes first, then hints."""
    if not raw_bytes:
        return "EMPTY", ""
    stripped = raw_bytes.lstrip()
    if stripped.startswith(b"%PDF-"):
        return "PDF", _CANONICAL_MIME_BY_FORMAT["PDF"]
    if stripped.startswith(b"PK\x03\x04"):
        fn_l = (filename or "").lower()
        ct_l = (mime_type or "").lower()
        if fn_l.endswith(".docx") or "wordprocessingml" in ct_l or b"word/" in stripped[:2000]:
            return "DOCX", _CANONICAL_MIME_BY_FORMAT["DOCX"]
        if fn_l.endswith(".xlsx") or "spreadsheetml" in ct_l or "excel" in ct_l or b"xl/" in stripped[:2000]:
            return "XLSX", _CANONICAL_MIME_BY_FORMAT["XLSX"]
        return "ZIP", _CANONICAL_MIME_BY_FORMAT["ZIP"]
    if stripped.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        fn_l = (filename or "").lower()
        ct_l = (mime_type or "").lower()
        if fn_l.endswith(".doc") or "msword" in ct_l:
            return "DOC", _CANONICAL_MIME_BY_FORMAT["DOC"]
        return "XLS", _CANONICAL_MIME_BY_FORMAT["XLS"]
    head_l = stripped[:512].lower()
    if head_l.startswith((b"<!doctype html", b"<html", b"<head", b"<body")):
        return "HTML", _CANONICAL_MIME_BY_FORMAT["HTML"]
    ok, fmt, _ = validate_document_artifact(raw_bytes, mime_type=mime_type, filename=filename)
    if ok and fmt in _CANONICAL_MIME_BY_FORMAT:
        return fmt, _CANONICAL_MIME_BY_FORMAT[fmt]
    return fmt or "UNKNOWN", (mime_type or "").split(";")[0].strip().lower()


def resolve_authoritative_source_url(table: Any, source: Any = None) -> str:
    """Resolve the single authoritative starting URL shared by Open Source and monitoring.

    Rule:
      1. Prefer the table's configured `website_url` whenever it exists and is an HTTP(S) URL.
         This guarantees monitoring opens the exact same publication listing/portal page that
         Open Source opens instead of getting stuck on a stale cached direct PDF URL.
      2. Fall back to `monitoring_endpoint_url`.
      3. Fall back to `source.source_url` (or `table.source_url`).
    """
    website_url = (getattr(table, "website_url", None) or "").strip() if table is not None else ""
    endpoint_url = (getattr(table, "monitoring_endpoint_url", None) or "").strip() if table is not None else ""
    src_url = (
        (getattr(source, "source_url", None) or "").strip()
        if source is not None
        else (getattr(table, "source_url", None) or "").strip()
        if table is not None
        else ""
    )

    # Prefer configured website_url when present — matches frontend resolveConfiguredSourceUrl()
    # and ensures titled publication listings (e.g. DAHD Table 090) are always traversed fresh.
    if website_url and website_url.lower().startswith(("http://", "https://")):
        return website_url
    if endpoint_url and endpoint_url.lower().startswith(("http://", "https://")):
        return endpoint_url
    if src_url and src_url.lower().startswith(("http://", "https://")):
        return src_url
    return website_url or endpoint_url or src_url


def has_genuine_access_restriction(
    http_status: Optional[int] = None,
    raw_bytes: Optional[bytes] = None,
    final_classification: Optional[str] = None,
    html_text: Optional[str] = None,
) -> bool:
    """Return True ONLY when concrete evidence of access restriction exists.

    A missing title on an HTTP 200 page is NEVER proof of access restriction.
    """
    if http_status in (401, 403):
        return True
    if (final_classification or "").upper() in ("ACCESS_RESTRICTED", "ACCESS_DENIED"):
        return True
    text_probe = ""
    if html_text:
        text_probe = html_text[:8000].lower()
    elif raw_bytes:
        try:
            text_probe = raw_bytes[:8000].decode("utf-8", errors="ignore").lower()
        except Exception:
            text_probe = ""
    if text_probe and any(pat in text_probe for pat in _ACCESS_RESTRICTION_PATTERNS):
        # Require either non-200 status, a challenge widget, or an explicit short block page
        if http_status in (401, 403, 429, 503):
            return True
        if any(w in text_probe for w in ("cf-turnstile", "attention required! | cloudflare", "verify you are human")):
            return True
        soup = BeautifulSoup(text_probe, "html.parser")
        title_txt = (soup.title.get_text(" ", strip=True) if soup.title else "").lower()
        if any(k in title_txt for k in ("access denied", "403", "forbidden", "unauthorized", "login", "sign in")):
            return True
    return False


def classify_html_response(
    html_bytes: Optional[bytes],
    *,
    http_status: Optional[int] = 200,
    url: str = "",
    expected_title: Optional[str] = None,
) -> HtmlPageKind:
    """Classify a genuine HTML response instead of treating all HTML as INVALID_ARTIFACT."""
    if not html_bytes:
        return HtmlPageKind.ERROR_PAGE if (http_status or 0) >= 400 else HtmlPageKind.WRAPPER_ONLY

    html_text = html_bytes.decode("utf-8", errors="replace")
    low = html_text.lower()
    soup = BeautifulSoup(html_text, "html.parser")
    title_txt = (soup.title.get_text(" ", strip=True) if soup.title else "").lower()
    visible_txt = " ".join(soup.get_text(" ", strip=True).split()).lower()

    if has_genuine_access_restriction(http_status=http_status, html_text=html_text):
        return HtmlPageKind.ACCESS_RESTRICTION

    if (http_status or 200) >= 400:
        return HtmlPageKind.ERROR_PAGE
    if any(p in title_txt for p in _ERROR_PAGE_PATTERNS) and len(visible_txt) < 1200:
        return HtmlPageKind.ERROR_PAGE

    # Embedded PDF / document viewer shell
    has_pdf_embed = bool(
        soup.find("iframe", src=True)
        and any(
            any(k in (f.get("src") or "").lower() for k in (".pdf", "viewer", "opendocument", "blob:"))
            for f in soup.find_all("iframe", src=True)
        )
    ) or bool(soup.find(["embed", "object"]))
    if has_pdf_embed or any(p in (url or "").lower() or p in low[:4000] for p in _VIEWER_PATTERNS):
        if len(soup.find_all("table")) == 0 or has_pdf_embed:
            return HtmlPageKind.DOCUMENT_VIEWER

    # Check if page contains document links / publication cards
    doc_links = [
        a for a in soup.find_all("a", href=True)
        if any((urlparse(a["href"]).path or "").lower().endswith(ext) for ext in DOCUMENT_EXTENSIONS)
        or "download" in (a.get("href") or "").lower()
    ]
    if doc_links:
        return HtmlPageKind.PUBLICATION_LANDING

    # Check if genuine HTML statistical report (structured data table matching target/statistics)
    tables = soup.find_all("table")
    has_data_table = any(len(tbl.find_all("tr")) >= 3 for tbl in tables)
    if has_data_table:
        if not expected_title or is_latest_target(expected_title):
            return HtmlPageKind.STATISTICAL_REPORT
        if PublicationFamilyMatcher.match_candidate(expected_title, f"{title_txt} {visible_txt[:4000]}", url).is_match:
            return HtmlPageKind.STATISTICAL_REPORT

    return HtmlPageKind.WRAPPER_ONLY


def _extract_meta_refresh_url(html_text: str, base_url: str) -> Optional[str]:
    soup = BeautifulSoup(html_text, "html.parser")
    for meta in soup.find_all("meta"):
        if (meta.get("http-equiv") or "").strip().lower() == "refresh":
            content = meta.get("content") or ""
            m = re.search(r"url\s*=\s*['\"]?([^'\"\s;>]+)", content, re.IGNORECASE)
            if m:
                return urljoin(base_url, m.group(1).strip())
    return None


def _extract_embedded_doc_urls(html_text: str, base_url: str) -> List[str]:
    soup = BeautifulSoup(html_text, "html.parser")
    found: List[str] = []
    for tag in soup.find_all(["iframe", "embed", "object"]):
        ref = (tag.get("src") or tag.get("data") or "").strip()
        if not ref or ref.startswith(("javascript:", "about:", "data:")):
            continue
        full = urljoin(base_url, ref)
        if is_direct_document_url(full) or any(k in full.lower() for k in ("pdf", "download", "export", "viewer")):
            if full not in found:
                found.append(full)
    return found


def _extract_publication_controls(
    html_text: str,
    base_url: str,
    expected_title: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Extract publication-specific links and controls with container context and metadata."""
    soup = BeautifulSoup(html_text, "html.parser")
    candidates: List[Dict[str, Any]] = []
    seen: set[str] = set()

    for a in soup.find_all("a", href=True):
        raw_href = (a.get("href") or "").strip()
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        # Never treat header/nav/footer/logo/banner links as publication links
        if a.find_parent(["header", "nav", "footer"]):
            continue
        in_chrome = a.find_parent(
            attrs={"role": lambda r: bool(r and str(r).lower() in ("banner", "navigation", "contentinfo"))}
        ) or a.find_parent(
            class_=lambda c: bool(
                c
                and any(
                    k in (" ".join(c).lower() if isinstance(c, (list, tuple)) else str(c).lower())
                    for k in ("navbar-brand", "site-logo", "header-logo", "brand-logo", "breadcrumb")
                )
            )
        )
        if in_chrome:
            continue
        full_url = urljoin(base_url, raw_href)
        if full_url in seen:
            continue
        # A homepage root link is never a publication link unless explicitly a direct document
        if is_homepage_url(full_url, base_url) and not is_direct_document_url(full_url):
            continue
        link_text = " ".join(a.get_text(" ", strip=True).split())
        aria_label = " ".join((a.get("aria-label") or "").split())
        title_attr = " ".join((a.get("title") or "").split())
        if is_site_chrome_label(link_text or aria_label or title_attr) and not is_direct_document_url(full_url):
            continue

        def _is_pub_container_class(c: Any) -> bool:
            if not c:
                return False
            cls_str = " ".join(c).lower() if isinstance(c, (list, tuple)) else str(c).lower()
            return any(k in cls_str for k in ("card", "item", "row", "pub", "doc", "report", "list"))

        container = a.find_parent(["tr", "li", "article"]) or a.find_parent(
            "div",
            class_=_is_pub_container_class,
        )
        container_text = " ".join(container.get_text(" ", strip=True).split())[:350] if container else ""
        is_doc = is_direct_document_url(full_url) or "download" in raw_href.lower() or "download" in a.attrs

        combined_label = " ".join(p for p in (link_text, aria_label, title_attr, container_text) if p).strip()
        score = 0.0
        matched = False
        reason = ""
        if expected_title and not is_latest_target(expected_title):
            m = PublicationFamilyMatcher.match_candidate(expected_title, combined_label, full_url)
            if m.is_match:
                matched = True
                score = m.confidence_score + (0.08 if is_doc else 0.0)
                reason = m.match_reason
        elif is_doc:
            matched = True
            score = 0.70
            reason = "Direct document link on source page"

        if matched or is_doc:
            seen.add(full_url)
            candidates.append({
                "url": full_url,
                "label": link_text or aria_label or title_attr or os.path.basename(urlparse(full_url).path),
                "aria_label": aria_label,
                "title_attr": title_attr,
                "container_text": container_text,
                "is_direct_doc": is_doc,
                "matched": matched,
                "score": score,
                "reason": reason,
            })

    candidates.sort(key=lambda x: (1 if x["matched"] else 0, 1 if x["is_direct_doc"] else 0, x["score"]), reverse=True)
    return candidates


class SourceDestinationResolver:
    """Reusable final-destination resolver supporting direct files, redirects, HTML wrappers,
    embedded viewers, JS controls, new tabs/popups, and blob downloads via browser fallback."""

    def __init__(
        self,
        *,
        http_getter: Optional[Callable[..., Any]] = None,
        browser_manager: Any = None,
        max_redirects: int = 8,
        resolve_dns: bool = True,
        timeout_seconds: int = 30,
    ) -> None:
        self._http_getter = http_getter
        self._browser_manager = browser_manager
        self.max_redirects = max_redirects
        self.resolve_dns = resolve_dns
        self.timeout_seconds = timeout_seconds

    def _default_get(self, url: str) -> Any:
        import requests

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "application/pdf,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,text/csv,text/html,*/*;q=0.8",
        }
        return requests.get(
            url,
            headers=headers,
            allow_redirects=True,
            timeout=self.timeout_seconds,
        )

    def resolve(
        self,
        configured_url: str,
        *,
        publication_title: Optional[str] = None,
        table_name: Optional[str] = None,
        organization: Optional[str] = None,
        expected_format: Optional[str] = None,
        allow_browser_fallback: bool = True,
        headless: bool = False,
    ) -> DestinationResolutionResult:
        """Resolve a configured URL to its final document or classified HTML destination."""
        res = DestinationResolutionResult(initial_url=configured_url, final_url=configured_url)

        is_safe, safe_err = validate_safe_url(configured_url, resolve_dns=self.resolve_dns)
        if not is_safe:
            res.outcome = DestinationOutcome.DOCUMENT_NAVIGATION_FAILED
            res.error_message = f"Unsafe URL blocked: {safe_err}"
            return res

        getter = self._http_getter or self._default_get
        resp = None
        try:
            resp = getter(configured_url)
        except Exception as req_exc:
            err_s = str(req_exc)
            res.diagnostics.append({"stage": "HTTP_FETCH", "status": "FAILED", "url": configured_url, "error": err_s})
            if not allow_browser_fallback:
                res.outcome = DestinationOutcome.DOCUMENT_NAVIGATION_FAILED
                res.error_message = err_s
                return res

        if resp is not None:
            for h in getattr(resp, "history", []) or []:
                res.redirect_chain.append({
                    "status": getattr(h, "status_code", None),
                    "url": getattr(h, "url", ""),
                    "location": (getattr(h, "headers", {}) or {}).get("Location", ""),
                })
            final_url = str(getattr(resp, "url", None) or configured_url)
            status = getattr(resp, "status_code", None)
            headers = {k.lower(): v for k, v in (getattr(resp, "headers", {}) or {}).items()}
            ct = (headers.get("content-type") or "").split(";")[0].strip().lower()
            cd = headers.get("content-disposition") or ""
            body = getattr(resp, "content", None) or b""
            fn = self._extract_filename(final_url, cd)

            res.final_url = final_url
            res.http_status = status
            res.filename = fn
            res.redirect_chain.append({"status": status, "url": final_url, "content_type": ct})

            if status in (401, 403):
                if allow_browser_fallback:
                    return self._fallback_via_browser(
                        res,
                        configured_url=configured_url,
                        publication_title=publication_title,
                        table_name=table_name,
                        organization=organization,
                        expected_format=expected_format,
                        headless=headless,
                        http_fallback_status=status,
                    )
                res.outcome = DestinationOutcome.ACCESS_RESTRICTED
                res.error_message = f"HTTP {status} access restriction at {final_url}."
                return res

            if status is not None and status >= 400:
                res.outcome = DestinationOutcome.DOCUMENT_NAVIGATION_FAILED
                res.error_message = f"HTTP {status} error at {final_url}."
                res.html_kind = HtmlPageKind.ERROR_PAGE.value
                return res

            # Sniff actual bytes FIRST before trusting Content-Type header
            fmt, canonical_ct = sniff_artifact_format(body, mime_type=ct, filename=fn)
            if fmt in ("PDF", "XLSX", "XLS", "CSV", "DOCX", "DOC", "ZIP"):
                res.artifact_type = fmt
                res.content_type = canonical_ct
                res.file_size = len(body)
                res.raw_bytes = body
                res.sha256 = calculate_sha256(body)
                res.outcome = DestinationOutcome.DOCUMENT_DOWNLOAD_SUCCESS
                res.diagnostics.append({
                    "stage": "DIRECT_OR_REDIRECT_DOCUMENT",
                    "status": "SUCCESS",
                    "final_url": final_url,
                    "format": fmt,
                    "reported_content_type": ct,
                    "file_size": len(body),
                })
                return res

            # Genuine HTML response — inspect instead of declaring INVALID_ARTIFACT
            if fmt == "HTML" or "html" in ct:
                html_kind = classify_html_response(
                    body,
                    http_status=status,
                    url=final_url,
                    expected_title=publication_title,
                )
                res.html_kind = html_kind.value
                res.artifact_type = "HTML"
                res.content_type = "text/html"
                res.outcome = DestinationOutcome.SOURCE_PAGE_FOUND

                if html_kind == HtmlPageKind.ACCESS_RESTRICTION:
                    if allow_browser_fallback:
                        return self._fallback_via_browser(
                            res,
                            configured_url=configured_url,
                            publication_title=publication_title,
                            table_name=table_name,
                            organization=organization,
                            expected_format=expected_format,
                            headless=headless,
                            http_fallback_status=status,
                        )
                    res.outcome = DestinationOutcome.ACCESS_RESTRICTED
                    res.error_message = f"Access restriction page detected at {final_url}."
                    return res

                if html_kind == HtmlPageKind.ERROR_PAGE:
                    res.outcome = DestinationOutcome.INVALID_ARTIFACT
                    res.error_message = f"HTML error page returned from {final_url}."
                    return res

                html_text = body.decode("utf-8", errors="replace")

                # 1. Follow HTML meta-refresh redirect if present
                refresh_url = _extract_meta_refresh_url(html_text, final_url)
                if refresh_url and refresh_url != final_url:
                    res.redirect_chain.append({"status": "meta-refresh", "url": refresh_url})
                    return self._fetch_candidate_document(
                        res,
                        refresh_url,
                        getter,
                        publication_title=publication_title,
                        table_name=table_name,
                        organization=organization,
                        expected_format=expected_format,
                        allow_browser_fallback=allow_browser_fallback,
                        headless=headless,
                    )

                # 2. Check embedded PDF/document viewer iframes/objects
                embedded = _extract_embedded_doc_urls(html_text, final_url)
                if embedded:
                    res.outcome = DestinationOutcome.PUBLICATION_LINK_FOUND
                    res.publication_link = embedded[0]
                    return self._fetch_candidate_document(
                        res,
                        embedded[0],
                        getter,
                        publication_title=publication_title,
                        table_name=table_name,
                        organization=organization,
                        expected_format=expected_format,
                        allow_browser_fallback=allow_browser_fallback,
                        headless=headless,
                    )

                # 3. Extract publication-specific links/controls from the HTML
                controls = _extract_publication_controls(html_text, final_url, expected_title=publication_title)
                matched_controls = [c for c in controls if c["matched"]]
                if matched_controls:
                    chosen = matched_controls[0]
                    res.outcome = DestinationOutcome.PUBLICATION_LINK_FOUND
                    res.publication_link = chosen["url"]
                    res.control_label = chosen["label"]
                    res.matched_title = chosen.get("container_text") or chosen["label"]
                    return self._fetch_candidate_document(
                        res,
                        chosen["url"],
                        getter,
                        publication_title=publication_title,
                        table_name=table_name,
                        organization=organization,
                        expected_format=expected_format,
                        allow_browser_fallback=allow_browser_fallback,
                        headless=headless,
                    )

                # 4. If genuine HTML statistical report and no document link exists, preserve HTML bytes
                if html_kind == HtmlPageKind.STATISTICAL_REPORT and (expected_format or "").upper() in ("", "AUTO", "HTML"):
                    res.raw_bytes = body
                    res.file_size = len(body)
                    res.sha256 = calculate_sha256(body)
                    res.outcome = DestinationOutcome.DOCUMENT_DOWNLOAD_SUCCESS
                    return res

                # 5. Otherwise fall back to browser to resolve SPA/JS-rendered cards, View buttons, popups, blobs
                if allow_browser_fallback:
                    return self._fallback_via_browser(
                        res,
                        configured_url=configured_url,
                        publication_title=publication_title,
                        table_name=table_name,
                        organization=organization,
                        expected_format=expected_format,
                        headless=headless,
                    )

                res.outcome = (
                    DestinationOutcome.TARGET_PUBLICATION_NOT_FOUND
                    if publication_title and not is_latest_target(publication_title)
                    else DestinationOutcome.HTML_WRAPPER_ONLY
                )
                res.error_message = (
                    f"No matching publication link found on HTML page ({html_kind.value}) at {final_url}."
                )
                return res

            # Non-HTML, non-document payload (e.g., corrupted/error response claiming to be PDF)
            res.artifact_type = fmt
            res.content_type = canonical_ct or ct
            res.outcome = DestinationOutcome.INVALID_ARTIFACT
            res.error_message = f"Invalid or unsupported artifact ({fmt}) returned from {final_url}."
            return res

        if allow_browser_fallback:
            return self._fallback_via_browser(
                res,
                configured_url=configured_url,
                publication_title=publication_title,
                table_name=table_name,
                organization=organization,
                expected_format=expected_format,
                headless=headless,
            )
        res.outcome = DestinationOutcome.DOCUMENT_NAVIGATION_FAILED
        res.error_message = f"Could not reach {configured_url}."
        return res

    def _fetch_candidate_document(
        self,
        res: DestinationResolutionResult,
        doc_url: str,
        getter: Callable[..., Any],
        *,
        publication_title: Optional[str],
        table_name: Optional[str],
        organization: Optional[str],
        expected_format: Optional[str],
        allow_browser_fallback: bool,
        headless: bool,
    ) -> DestinationResolutionResult:
        res.outcome = DestinationOutcome.DOCUMENT_DESTINATION_RESOLVED
        res.final_url = doc_url
        try:
            doc_resp = getter(doc_url)
        except Exception as exc:
            res.diagnostics.append({"stage": "DOCUMENT_FETCH", "status": "FAILED", "url": doc_url, "error": str(exc)})
            if allow_browser_fallback:
                return self._fallback_via_browser(
                    res,
                    configured_url=res.initial_url,
                    publication_title=publication_title,
                    table_name=table_name,
                    organization=organization,
                    expected_format=expected_format,
                    headless=headless,
                )
            res.outcome = DestinationOutcome.DOCUMENT_DOWNLOAD_FAILED
            res.error_message = str(exc)
            return res

        for h in getattr(doc_resp, "history", []) or []:
            res.redirect_chain.append({
                "status": getattr(h, "status_code", None),
                "url": getattr(h, "url", ""),
                "location": (getattr(h, "headers", {}) or {}).get("Location", ""),
            })
        final_doc_url = str(getattr(doc_resp, "url", None) or doc_url)
        status = getattr(doc_resp, "status_code", None)
        headers = {k.lower(): v for k, v in (getattr(doc_resp, "headers", {}) or {}).items()}
        ct = (headers.get("content-type") or "").split(";")[0].strip().lower()
        cd = headers.get("content-disposition") or ""
        body = getattr(doc_resp, "content", None) or b""
        fn = self._extract_filename(final_doc_url, cd)

        res.final_url = final_doc_url
        res.http_status = status
        res.filename = fn
        res.redirect_chain.append({"status": status, "url": final_doc_url, "content_type": ct})

        if status in (401, 403):
            res.outcome = DestinationOutcome.ACCESS_RESTRICTED
            res.error_message = f"HTTP {status} access restriction downloading {final_doc_url}."
            return res

        fmt, canonical_ct = sniff_artifact_format(body, mime_type=ct, filename=fn)
        if status == 200 and fmt in ("PDF", "XLSX", "XLS", "CSV", "DOCX", "DOC", "ZIP"):
            res.artifact_type = fmt
            res.content_type = canonical_ct
            res.file_size = len(body)
            res.raw_bytes = body
            res.sha256 = calculate_sha256(body)
            res.outcome = DestinationOutcome.DOCUMENT_DOWNLOAD_SUCCESS
            return res

        if allow_browser_fallback:
            return self._fallback_via_browser(
                res,
                configured_url=res.initial_url,
                publication_title=publication_title,
                table_name=table_name,
                organization=organization,
                expected_format=expected_format,
                headless=headless,
            )

        if fmt == "HTML":
            res.html_kind = classify_html_response(body, http_status=status, url=final_doc_url, expected_title=publication_title).value
            res.outcome = DestinationOutcome.HTML_WRAPPER_ONLY if res.html_kind != HtmlPageKind.ERROR_PAGE.value else DestinationOutcome.INVALID_ARTIFACT
        else:
            res.outcome = DestinationOutcome.INVALID_ARTIFACT
        res.artifact_type = fmt
        res.content_type = canonical_ct or ct
        res.error_message = f"Expected document at {final_doc_url} but received {fmt} (HTTP {status})."
        return res

    def _fallback_via_browser(
        self,
        res: DestinationResolutionResult,
        *,
        configured_url: str,
        publication_title: Optional[str],
        table_name: Optional[str],
        organization: Optional[str],
        expected_format: Optional[str],
        headless: bool,
        http_fallback_status: Optional[int] = None,
    ) -> DestinationResolutionResult:
        res.used_browser = True
        mgr = self._browser_manager
        if mgr is None:
            from services.interactive_browser_service import InteractiveBrowserManager
            mgr = InteractiveBrowserManager.get_instance()

        b_res = mgr.auto_discover_and_acquire(
            url=configured_url,
            target_publication=publication_title,
            expected_format=expected_format,
            headless=headless,
            resolve_dns=self.resolve_dns,
            table_name=table_name,
            organization=organization,
        )
        res.diagnostics.extend(b_res.get("diagnostics") or [])

        if b_res.get("success") and b_res.get("raw_content"):
            raw = b_res["raw_content"]
            sel = b_res.get("selected_candidate") or {}
            final_doc_url = b_res.get("document_url") or sel.get("document_url") or configured_url
            fn = os.path.basename(urlparse(final_doc_url).path) or sel.get("title") or "document"
            fmt, canonical_ct = sniff_artifact_format(raw, mime_type=b_res.get("artifact_type"), filename=fn)
            res.final_url = final_doc_url
            res.publication_link = final_doc_url
            res.matched_title = sel.get("title")
            res.http_status = b_res.get("http_status") or 200
            res.artifact_type = fmt
            res.content_type = canonical_ct
            res.filename = fn
            res.file_size = len(raw)
            res.raw_bytes = raw
            res.sha256 = calculate_sha256(raw)
            res.outcome = DestinationOutcome.DOCUMENT_DOWNLOAD_SUCCESS
            res.error_message = None
            return res

        b_status = b_res.get("http_status")
        b_fail = (b_res.get("failure_reason") or "").upper()
        b_err = b_res.get("error") or "Browser resolution failed."
        res.http_status = b_status if b_status is not None else http_fallback_status
        res.error_message = b_err

        if b_status in (401, 403) or b_fail in ("ACCESS_RESTRICTED", "ACCESS_DENIED"):
            res.outcome = DestinationOutcome.ACCESS_RESTRICTED
        elif "INVALID_ARTIFACT" in b_fail:
            res.outcome = DestinationOutcome.INVALID_ARTIFACT
        elif "DOWNLOAD" in b_fail:
            res.outcome = DestinationOutcome.DOCUMENT_DOWNLOAD_FAILED
        elif "NAVIGATION" in b_fail or "LAUNCH" in b_fail:
            res.outcome = DestinationOutcome.DOCUMENT_NAVIGATION_FAILED
        elif "NOT_FOUND" in b_fail or "MATCH_FAILED" in b_fail or (b_res.get("status") == "NO_RELEVANT_PUBLICATION"):
            res.outcome = DestinationOutcome.TARGET_PUBLICATION_NOT_FOUND
        else:
            res.outcome = DestinationOutcome.DOCUMENT_NAVIGATION_FAILED
        return res

    @staticmethod
    def _extract_filename(url: str, content_disposition: str = "") -> Optional[str]:
        if content_disposition and "filename=" in content_disposition.lower():
            m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', content_disposition, re.IGNORECASE)
            if m:
                return m.group(1).strip()
        base = os.path.basename(urlparse(url).path or "").strip()
        return base or None
