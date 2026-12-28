"""Landing page PDF discovery strategies for PDF sources configured with HTML URLs."""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

from bs4 import BeautifulSoup
import requests

from database.models import Source
from scrapers.discovery import (
    filter_and_validate_candidates,
    parse_period_and_years,
    rank_and_select_latest_candidate,
)
from services.metadata_service import MetadataService

logger = logging.getLogger(__name__)
_m_svc = MetadataService()

EXCLUDE_PDF_PATTERNS = {
    "utkarsh", "accessibility", "citi_chart", "faq", "disclaimer", "privacy", "wim"
}


class GenericPDFDiscoveryStrategy:
    """Generic PDF discovery strategy extracting PDF links from a source landing page."""

    def __init__(self, source: Source, hbs_table: Optional[Any] = None) -> None:
        self.source = source
        self.hbs_table = hbs_table

    def discover_pdf_candidates(
        self, landing_url: str, html_content: bytes, safe_request_fn: Any
    ) -> Tuple[List[Dict[str, Any]], Optional[bytes], Optional[requests.Response]]:
        """Discover and download relevant PDF candidate from an HTML landing page."""
        soup = BeautifulSoup(html_content, "html.parser")
        raw_candidates: List[Dict[str, Any]] = []
        seen_urls: set[str] = set()

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith("javascript") or href.startswith("#") or href.startswith("mailto:"):
                continue

            full_url = urljoin(landing_url, href)
            if full_url in seen_urls:
                continue

            link_text = re.sub(r"\s+", " ", a.get_text(strip=True))
            is_pdf_target = (
                href.lower().endswith(".pdf")
                or ".pdf?" in href.lower()
                or "/pdf/" in href.lower()
                or "/download" in href.lower()
                or "pdf" in link_text.lower()
            )

            if is_pdf_target and not any(ex in full_url.lower() for ex in EXCLUDE_PDF_PATTERNS):
                seen_urls.add(full_url)
                title = link_text if len(link_text) >= 4 else (getattr(self.hbs_table, "publication_name", "") or self.source.publication_name)
                
                # Check section context
                section_name = None
                parent_container = a.find_parent(["section", "article", "fieldset", "div"])
                if parent_container:
                    header_el = parent_container.find(["h1", "h2", "h3", "h4", "h5", "h6", "summary", "legend"])
                    if header_el:
                        h_text = re.sub(r"\s+", " ", header_el.get_text(strip=True))
                        if len(h_text) >= 3:
                            section_name = h_text

                from scrapers.discovery import parse_period_and_years
                from services.metadata_service import MetadataService
                _m_svc = MetadataService()

                p_str, sy, ey = parse_period_and_years(title, full_url)
                d_obj = None
                try:
                    d_obj = _m_svc.normalize_date(title)
                except Exception:
                    d_obj = None

                raw_candidates.append({
                    "title": title,
                    "url": full_url,
                    "document_url": full_url,
                    "date": d_obj,
                    "period": p_str,
                    "start_year": sy,
                    "end_year": ey,
                    "year": ey,
                    "section": section_name,
                    "category": section_name,
                    "order_index": len(raw_candidates),
                })

        tbl_name = getattr(self.hbs_table, "table_name", None)
        pub_name = getattr(self.hbs_table, "publication_name", None) or self.source.publication_name
        pub_target = getattr(self.hbs_table, "publication_target", None)
        pub_section = getattr(self.hbs_table, "publication_section", None)
        pub_keywords = getattr(self.hbs_table, "publication_keywords", None)
        pub_exclude = getattr(self.hbs_table, "publication_exclude_keywords", None)
        org_name = getattr(self.source, "organization", None)

        accepted, rejected = filter_and_validate_candidates(
            raw_candidates,
            table_name=tbl_name,
            publication_name=pub_name,
            publication_target=pub_target,
            publication_section=pub_section,
            publication_keywords=pub_keywords,
            publication_exclude_keywords=pub_exclude,
            organization=org_name,
            endpoint_url=landing_url,
            source_url=self.source.source_url,
        )

        if not accepted:
            return [], None, None

        selected = rank_and_select_latest_candidate(
            accepted,
            table_name=tbl_name,
            publication_name=pub_name,
            publication_target=pub_target,
            publication_section=pub_section,
            publication_keywords=pub_keywords,
            publication_exclude_keywords=pub_exclude,
            organization=org_name,
            endpoint_url=landing_url,
            source_url=self.source.source_url,
        )

        if selected:
            try:
                pdf_url = selected["url"]
                resp = safe_request_fn(pdf_url)
                if resp.content.startswith(b"%PDF-"):
                    logger.info("Generic PDF discovery selected valid PDF: %r -> %s", selected["title"], pdf_url)
                    return accepted, resp.content, resp
            except Exception as exc:
                logger.debug("Failed to fetch selected candidate %s during PDF discovery: %s", selected["url"], exc)

        for cand in accepted:
            if selected and cand.get("url") == selected.get("url"):
                continue
            try:
                pdf_url = cand["url"]
                resp = safe_request_fn(pdf_url)
                if resp.content.startswith(b"%PDF-"):
                    logger.info("Generic PDF discovery fallback selected valid PDF: %r -> %s", cand["title"], pdf_url)
                    return accepted, resp.content, resp
            except Exception as exc:
                logger.debug("Failed to fetch candidate %s during PDF discovery: %s", cand["url"], exc)

        return accepted, None, None


class WSSDiscoveryStrategy:
    """Discovery strategy for Weekly Statistical Supplement landing pages (RBI-specific)."""

    def __init__(self, source: Source, hbs_table: Optional[Any] = None) -> None:
        self.source = source
        self.hbs_table = hbs_table

    def discover_pdf_candidates(
        self, landing_url: str, html_content: bytes, safe_request_fn: Any
    ) -> Tuple[List[Dict[str, Any]], Optional[bytes], Optional[requests.Response]]:
        """Discover PDF candidates starting from the WSS HTML landing page.

        Returns:
            Tuple of (candidates_list, pdf_bytes, pdf_response)
        """
        soup_landing = BeautifulSoup(html_content, "html.parser")
        links_to_check: List[str] = []

        # Find navigation links in landing page
        for a in soup_landing.find_all("a", href=True):
            href = a["href"].strip()
            if any(k in href.lower() for k in ["wssviewdetail", "bs_viewwss", "bs_viewwssextract", ".pdf"]):
                full_url = urljoin(landing_url, href)
                if full_url not in links_to_check:
                    links_to_check.append(full_url)

        # Standard WSS endpoints fallback
        for std_endpoint in [
            "https://www.rbi.org.in/scripts/WSSViewDetail.aspx?TYPE=Basic&PARAM1=08/08/2026",
            "https://www.rbi.org.in/scripts/BS_viewWssExtract.aspx",
            "https://www.rbi.org.in/scripts/WSSViewDetail.aspx",
        ]:
            if std_endpoint not in links_to_check:
                links_to_check.append(std_endpoint)

        candidates: List[Dict[str, Any]] = []
        seen_urls: set[str] = set()

        for target in links_to_check:
            if target.lower().endswith(".pdf"):
                if not any(ex in target.lower() for ex in EXCLUDE_PDF_PATTERNS):
                    p_str, sy, ey = parse_period_and_years(target, target)
                    d_obj = None
                    date_m = re.search(r"(\d{2})(\d{2})(\d{4})", target)
                    if date_m:
                        try:
                            d_obj = _m_svc.normalize_date(f"{date_m.group(1)}/{date_m.group(2)}/{date_m.group(3)}")
                        except Exception:
                            pass
                    candidates.append({
                        "title": "Weekly Statistical Supplement",
                        "url": target,
                        "document_url": target,
                        "date": d_obj,
                        "period": p_str,
                        "start_year": sy,
                        "end_year": ey,
                        "year": ey,
                        "section": "Weekly Statistical Supplement",
                        "order_index": len(candidates),
                    })
                continue

            try:
                resp = safe_request_fn(target)
                s = BeautifulSoup(resp.content, "html.parser")
                for a in s.find_all("a", href=True):
                    h = a["href"].strip()
                    t = a.get_text(strip=True)
                    if ".pdf" in h.lower() and ("wss" in h.lower() or "wss" in t.lower() or "rdocs" in h.lower()):
                        pdf_url = urljoin(target, h)
                        if pdf_url not in seen_urls and not any(ex in pdf_url.lower() for ex in EXCLUDE_PDF_PATTERNS):
                            seen_urls.add(pdf_url)
                            title_text = t if t and len(t) > 4 else "Weekly Statistical Supplement"
                            p_str, sy, ey = parse_period_and_years(title_text, pdf_url)
                            d_obj = None
                            try:
                                d_obj = _m_svc.normalize_date(title_text)
                            except Exception:
                                pass
                            if not d_obj:
                                date_m = re.search(r"(\d{2})(\d{2})(\d{4})", pdf_url)
                                if date_m:
                                    try:
                                        d_obj = _m_svc.normalize_date(f"{date_m.group(1)}/{date_m.group(2)}/{date_m.group(3)}")
                                    except Exception:
                                        pass
                            candidates.append({
                                "title": title_text,
                                "url": pdf_url,
                                "document_url": pdf_url,
                                "date": d_obj,
                                "period": p_str,
                                "start_year": sy,
                                "end_year": ey,
                                "year": ey,
                                "section": "Weekly Statistical Supplement",
                                "order_index": len(candidates),
                            })
            except Exception as exc:
                logger.debug("Failed to fetch subpage %s during WSS discovery: %s", target, exc)

        if not candidates:
            return [], None, None

        tbl_name = getattr(self.hbs_table, "table_name", None)
        pub_name = getattr(self.hbs_table, "publication_name", None) or self.source.publication_name
        pub_target = getattr(self.hbs_table, "publication_target", None)
        pub_section = getattr(self.hbs_table, "publication_section", None)
        pub_keywords = getattr(self.hbs_table, "publication_keywords", None)
        pub_exclude = getattr(self.hbs_table, "publication_exclude_keywords", None)
        org_name = getattr(self.source, "organization", None)

        accepted, _ = filter_and_validate_candidates(
            candidates,
            table_name=tbl_name,
            publication_name=pub_name,
            publication_target=pub_target,
            publication_section=pub_section,
            publication_keywords=pub_keywords,
            publication_exclude_keywords=pub_exclude,
            organization=org_name,
            endpoint_url=landing_url,
            source_url=self.source.source_url,
        )

        if not accepted:
            return [], None, None

        selected = rank_and_select_latest_candidate(
            accepted,
            table_name=tbl_name,
            publication_name=pub_name,
            publication_target=pub_target,
            publication_section=pub_section,
            publication_keywords=pub_keywords,
            publication_exclude_keywords=pub_exclude,
            organization=org_name,
            endpoint_url=landing_url,
            source_url=self.source.source_url,
        )

        # Select candidate that returns valid PDF bytes
        if selected:
            try:
                pdf_url = selected["url"]
                pdf_response = safe_request_fn(pdf_url)
                if pdf_response.content.startswith(b"%PDF-"):
                    logger.info(
                        "WSS PDF discovery selected valid PDF: '%s' -> %s", selected["title"], pdf_url
                    )
                    return accepted, pdf_response.content, pdf_response
            except Exception as exc:
                logger.debug("Failed to fetch candidate %s during WSS discovery: %s", selected["url"], exc)

        for cand in accepted:
            if selected and cand.get("url") == selected.get("url"):
                continue
            try:
                pdf_url = cand["url"]
                pdf_response = safe_request_fn(pdf_url)
                if pdf_response.content.startswith(b"%PDF-"):
                    logger.info(
                        "WSS PDF discovery fallback selected valid PDF: '%s' -> %s", cand["title"], pdf_url
                    )
                    return accepted, pdf_response.content, pdf_response
            except Exception as exc:
                logger.debug("Failed to fetch candidate %s during WSS discovery: %s", cand["url"], exc)

        return accepted, None, None


__all__ = ["GenericPDFDiscoveryStrategy", "WSSDiscoveryStrategy"]
