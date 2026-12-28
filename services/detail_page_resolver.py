"""Shared, organization-independent recursive publication detail-page resolution service.

Resolves internal detail-page URLs (redirectional_path, detail_page_url,
publication_page_url, internal_page, relative publication links) into actual
official document URLs using bounded recursive crawling, loop prevention,
SSRF/domain validation, static HTML/iframe/embedded-JSON extraction, and
optional Playwright browser fallback.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from scrapers.discovery import PublicationFamilyMatcher, is_generic_download_label
from scrapers.http_client import ProductionHTTPClient
from utils.security import validate_safe_url

logger = logging.getLogger(__name__)


class DiscoveryPipelineStage(str, Enum):
    """Explicit stages separating publication discovery from artifact acquisition."""

    DISCOVERED_CANDIDATE = "DISCOVERED_CANDIDATE"
    DETAIL_PAGE_FOUND = "DETAIL_PAGE_FOUND"
    DETAIL_PAGE_INSPECTED = "DETAIL_PAGE_INSPECTED"
    DOCUMENT_LINK_FOUND = "DOCUMENT_LINK_FOUND"
    DOCUMENT_ACQUIRED = "DOCUMENT_ACQUIRED"
    ARTIFACT_VALIDATED = "ARTIFACT_VALIDATED"
    HASH_GENERATED = "HASH_GENERATED"
    READY_TO_SAVE = "READY_TO_SAVE"


DOCUMENT_EXTENSIONS = (".pdf", ".xlsx", ".xls", ".csv", ".docx", ".doc", ".zip")


@dataclass
class DetailResolutionResult:
    """Result of resolving a candidate's detail page(s) to an official document URL."""

    resolved: bool
    document_url: Optional[str] = None
    detail_page_url: Optional[str] = None
    stage: str = DiscoveryPipelineStage.DETAIL_PAGE_FOUND.value
    failure_stage: Optional[str] = None
    pages_visited: List[str] = field(default_factory=list)
    extracted_links: List[Dict[str, str]] = field(default_factory=list)
    rejection_reasons: List[str] = field(default_factory=list)
    used_browser: bool = False


class DetailPageResolutionService:
    """Reusable multi-level publication detail-page resolver for all organizations."""

    def __init__(
        self,
        http_client: Optional[ProductionHTTPClient] = None,
        timeout_seconds: int = 15,
        max_depth: int = 3,
        max_pages: int = 6,
        resolve_dns: bool = True,
    ) -> None:
        self.http_client = http_client or ProductionHTTPClient(total_timeout=timeout_seconds, max_retries=1)
        self.timeout_seconds = timeout_seconds
        self.max_depth = max(1, max_depth)
        self.max_pages = max(1, max_pages)
        self.resolve_dns = resolve_dns

    @staticmethod
    def is_document_url(url: Optional[str]) -> bool:
        if not url:
            return False
        path = urlparse(url).path.lower()
        return any(path.endswith(ext) for ext in DOCUMENT_EXTENSIONS)

    @staticmethod
    def _extract_links_from_html(base_url: str, html_text: str) -> Tuple[List[Dict[str, str]], List[str], bool]:
        """Extract document links, follow-up internal links, and JS-shell flag from HTML."""
        soup = BeautifulSoup(html_text or "", "html.parser")
        doc_links: List[Dict[str, str]] = []
        sub_links: List[str] = []
        seen_docs: Set[str] = set()
        seen_subs: Set[str] = set()

        def _add_doc(raw_href: str, label: str) -> None:
            if not raw_href or raw_href.startswith("#") or raw_href.startswith("javascript:"):
                return
            full = urljoin(base_url, raw_href.strip())
            if full in seen_docs:
                return
            seen_docs.add(full)
            doc_links.append({"url": full, "title": " ".join((label or "").split())})

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith("#") or href.startswith("javascript:") or href.startswith("mailto:"):
                continue
            full = urljoin(base_url, href)
            txt = " ".join(a.get_text(" ", strip=True).split()) or a.get("title", "") or a.get("aria-label", "")
            path_l = urlparse(full).path.lower()
            if any(path_l.endswith(ext) for ext in DOCUMENT_EXTENSIONS) or "download" in a.attrs:
                _add_doc(full, txt)
            elif full not in seen_subs and any(
                k in (path_l + " " + txt.lower())
                for k in ("innerpage", "publication", "report", "download", "overview", "chapter", "detail", "view", "/node/")
            ):
                seen_subs.add(full)
                sub_links.append(full)

        for tag in soup.find_all(["iframe", "embed", "object"]):
            ref = tag.get("src") or tag.get("data") or ""
            if ref and any(urlparse(urljoin(base_url, ref)).path.lower().endswith(ext) for ext in DOCUMENT_EXTENSIONS):
                _add_doc(ref, tag.get("title", "") or tag.get("aria-label", ""))

        for attr in ("data-href", "data-url", "data-download", "data-file"):
            for tag in soup.find_all(attrs={attr: True}):
                ref = str(tag.get(attr) or "").strip()
                if ref and any(urlparse(urljoin(base_url, ref)).path.lower().endswith(ext) for ext in DOCUMENT_EXTENSIONS):
                    _add_doc(ref, tag.get_text(" ", strip=True))

        for tag in soup.find_all(attrs={"onclick": True}):
            oc = str(tag.get("onclick") or "")
            m_oc = re.search(r"""['"]([^'"]+\.(?:pdf|xlsx|xls|csv|zip)(?:\?[^'"]*)?)['"]""", oc, re.IGNORECASE)
            if m_oc:
                _add_doc(m_oc.group(1), tag.get_text(" ", strip=True))

        # Embedded JSON in HTML (<script id="__NEXT_DATA__"> or application/json)
        for sc in soup.find_all("script"):
            st = (sc.string or sc.get_text() or "").strip()
            if not st:
                continue
            if sc.get("id") == "__NEXT_DATA__" or "application/json" in (sc.get("type") or "").lower() or ".pdf" in st.lower():
                for m_url in re.findall(r"""https?://[^\s"'<>\\]+\.(?:pdf|xlsx|xls|csv)""", st, re.IGNORECASE):
                    _add_doc(m_url, "")
                for m_rel in re.findall(r"""['"](/[^\s"'<>\\]+\.(?:pdf|xlsx|xls|csv))['"]""", st, re.IGNORECASE):
                    _add_doc(m_rel, "")

        body = soup.find("body")
        body_len = len(body.get_text(strip=True)) if body else 0
        is_js_shell = body_len < 120 and (
            soup.find(id=["root", "app", "__next"]) is not None or "<script" in html_text.lower()
        )
        return doc_links, sub_links, is_js_shell

    def resolve(
        self,
        detail_urls: List[str],
        *,
        expected_title: Optional[str] = None,
        base_domain: Optional[str] = None,
        browser_extractor: Optional[Callable[[str], List[Dict[str, str]]]] = None,
    ) -> DetailResolutionResult:
        """Recursively inspect candidate detail pages (up to max_depth/max_pages) to find an official document."""
        queue: List[Tuple[str, int]] = []
        visited: Set[str] = set()
        pages_visited: List[str] = []
        all_docs: List[Dict[str, str]] = []
        rejection_reasons: List[str] = []
        used_browser = False

        for raw_u in detail_urls:
            if raw_u and raw_u not in [q[0] for q in queue]:
                queue.append((raw_u, 1))

        first_detail = queue[0][0] if queue else None

        had_http_failure = False
        while queue and len(visited) < self.max_pages:
            curr_url, depth = queue.pop(0)
            if curr_url in visited or depth > self.max_depth:
                continue
            is_safe, _ = validate_safe_url(curr_url, resolve_dns=self.resolve_dns)
            if not is_safe:
                continue
            if base_domain:
                curr_host = (urlparse(curr_url).hostname or "").lower()
                if curr_host and not (curr_host == base_domain or curr_host.endswith("." + base_domain) or base_domain.endswith("." + curr_host)):
                    continue

            visited.add(curr_url)
            pages_visited.append(curr_url)

            try:
                resp = self.http_client.send_request("GET", curr_url, timeout=self.timeout_seconds)
            except Exception as exc:
                had_http_failure = True
                logger.debug("DetailPageResolutionService HTTP error on %s: %s", curr_url, exc)
                continue

            if resp.status_code >= 400:
                had_http_failure = True
                continue

            final_url = str(getattr(resp, "url", curr_url) or curr_url)
            ct = (resp.headers.get("Content-Type") or "").lower()
            raw = resp.content or b""
            if "application/pdf" in ct or raw[:5] == b"%PDF-" or raw[:4] == b"PK\x03\x04":
                return DetailResolutionResult(
                    resolved=True,
                    document_url=final_url,
                    detail_page_url=first_detail,
                    stage=DiscoveryPipelineStage.DOCUMENT_LINK_FOUND.value,
                    pages_visited=pages_visited,
                    extracted_links=[{"url": final_url, "title": expected_title or os.path.basename(final_url)}],
                )

            resp_text = getattr(resp, "text", None)
            if not isinstance(resp_text, str):
                resp_text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else ""
            docs, subs, is_js_shell = self._extract_links_from_html(final_url, resp_text)

            if not docs and is_js_shell and browser_extractor is not None:
                used_browser = True
                try:
                    pw_docs = browser_extractor(final_url) or []
                    docs.extend(pw_docs)
                except Exception as pw_exc:
                    logger.debug("DetailPageResolutionService browser fallback error on %s: %s", final_url, pw_exc)

            # Filter extracted documents against expected_title when provided
            for d in docs:
                d_url = d.get("url") or ""
                d_title = d.get("title") or os.path.basename(urlparse(d_url).path)
                is_safe_d, _ = validate_safe_url(d_url, resolve_dns=False)
                if not is_safe_d:
                    continue
                if expected_title:
                    m_raw = PublicationFamilyMatcher.match_candidate(expected_title, d_title or d_url, d_url)
                    if m_raw.match_type == "CONFLICT":
                        rejection_reasons.append(f"{d_title}: {m_raw.match_reason}")
                        continue
                    title_low = (d_title or "").lower().strip()
                    is_contextual = (
                        is_generic_download_label(d_title or "")
                        or any(tok in title_low for tok in ("overview", "complete", "full report", "main report", "download", "view pdf", "document"))
                    )
                    if not m_raw.is_match and not is_contextual:
                        rejection_reasons.append(f"{d_title}: {m_raw.match_reason or 'Unrelated document title'}")
                        continue
                    match_score = float(getattr(m_raw, "confidence_score", 0.9)) if m_raw.is_match else 0.5
                else:
                    match_score = 1.0
                all_docs.append({"url": d_url, "title": d_title, "_score": match_score})

            if all_docs:
                # Prefer direct title matches, then Overview / Complete / main report, then PDF
                def _doc_priority(item: Dict[str, Any]) -> Tuple[float, int, int]:
                    blob = f"{item.get('title', '')} {item.get('url', '')}".lower()
                    is_overview = 1 if ("overview" in blob or "complete" in blob) else 0
                    is_pdf = 1 if item.get("url", "").lower().endswith(".pdf") else 0
                    return (float(item.get("_score", 0.0)), is_overview, is_pdf)

                all_docs.sort(key=_doc_priority, reverse=True)
                cleaned_docs = [{"url": item["url"], "title": item["title"]} for item in all_docs]
                return DetailResolutionResult(
                    resolved=True,
                    document_url=cleaned_docs[0]["url"],
                    detail_page_url=first_detail,
                    stage=DiscoveryPipelineStage.DOCUMENT_LINK_FOUND.value,
                    pages_visited=pages_visited,
                    extracted_links=cleaned_docs,
                    rejection_reasons=rejection_reasons,
                    used_browser=used_browser,
                )

            if depth < self.max_depth:
                for sub_u in subs:
                    if sub_u not in visited:
                        queue.append((sub_u, depth + 1))

        return DetailResolutionResult(
            resolved=False,
            document_url=None,
            detail_page_url=first_detail,
            stage=DiscoveryPipelineStage.DETAIL_PAGE_INSPECTED.value if pages_visited else DiscoveryPipelineStage.DETAIL_PAGE_FOUND.value,
            failure_stage="DETAIL_PAGE_FAILED" if (had_http_failure and not all_docs) else "DOCUMENT_LINK_NOT_FOUND",
            pages_visited=pages_visited,
            extracted_links=all_docs,
            rejection_reasons=rejection_reasons,
            used_browser=used_browser,
        )
