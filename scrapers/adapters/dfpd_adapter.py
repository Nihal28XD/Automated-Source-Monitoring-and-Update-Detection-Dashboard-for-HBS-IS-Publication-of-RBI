"""Dedicated DFPD (Department of Food and Public Distribution) Interactive Reports Adapter.

Navigates https://dfpd.gov.in/reports/en via Playwright, selects the configured report
category (e.g., "Food Grain Bulletin") from #txtSelectCategory, extracts all monthly
editions, sorts chronologically by parsed (year, month), acquires the newest edition's
PDF bytes within the browser session, validates PDF structure, and returns structured metadata.
"""

from __future__ import annotations

import io
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from config.settings import settings
from scrapers.adapters.base_adapter import (
    BaseDiscoveryAdapter,
    DiscoveryDiagnostics,
    DiscoveryResult,
)
from scrapers.publication_listing_scraper import validate_document_artifact
from utils.cancellation import check_cancelled
from utils.helpers import calculate_sha256, sanitize_text
from utils.security import get_max_download_size_bytes, validate_safe_url

logger = logging.getLogger(__name__)

_MONTH_MAP: Dict[str, int] = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_MONTH_NAMES: Dict[int, str] = {
    1: "January", 2: "February", 3: "March", 4: "April",
    5: "May", 6: "June", 7: "July", 8: "August",
    9: "September", 10: "October", 11: "November", 12: "December",
}


def parse_month_year_period(text: Optional[str]) -> Optional[Tuple[int, int, str]]:
    """Extract normalized (year, month, 'Month YYYY') from a period string like 'October, 2026' or '2026-10'."""
    if not text:
        return None
    cleaned = re.sub(r"\s+", " ", str(text).strip())
    # Match "Month, YYYY" or "Month YYYY" or "Month-YYYY"
    m = re.search(
        r"\b(january|february|march|april|may|june|july|august|september|october|november|december|"
        r"jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\b[\s,\-_]*((?:19|20)\d{2})\b",
        cleaned,
        re.IGNORECASE,
    )
    if m:
        month_num = _MONTH_MAP.get(m.group(1).lower())
        year_num = int(m.group(2))
        if month_num:
            return (year_num, month_num, f"{_MONTH_NAMES[month_num]} {year_num}")

    # Match YYYY-MM or YYYY/MM
    m_iso = re.search(r"\b((?:19|20)\d{2})[-/](0?[1-9]|1[0-2])\b", cleaned)
    if m_iso:
        year_num = int(m_iso.group(1))
        month_num = int(m_iso.group(2))
        return (year_num, month_num, f"{_MONTH_NAMES[month_num]} {year_num}")

    return None


class DFPDReportsAdapter(BaseDiscoveryAdapter):
    """Discovery and acquisition adapter for DFPD Reports portal (https://dfpd.gov.in/reports/en)."""

    @classmethod
    def can_handle(cls, target: Any) -> bool:
        if isinstance(target, str):
            return "dfpd.gov.in" in target.lower()
        url = (
            getattr(target, "monitoring_endpoint_url", None)
            or getattr(target, "website_url", None)
            or getattr(target, "source_url", None)
            or ""
        )
        org = (getattr(target, "organization", None) or getattr(target, "source_name", None) or "").lower()
        return "dfpd.gov.in" in url.lower() or "department of food and public distribution" in org

    def _resolve_target_category(self) -> str:
        sec = (getattr(self.hbs_table, "publication_section", None) or "").strip()
        pub_target = (getattr(self.hbs_table, "publication_target", None) or "").strip()
        if sec:
            return sec
        if pub_target and pub_target.upper() != "LATEST_AVAILABLE":
            return pub_target
        return "Food Grain Bulletin"

    def discover(self) -> DiscoveryResult:
        """Open DFPD reports page in Playwright, select category, sort editions, and acquire newest PDF."""
        diagnostics = DiscoveryDiagnostics()
        target_url = (
            self.target_url
            or getattr(self.hbs_table, "monitoring_endpoint_url", None)
            or getattr(self.hbs_table, "website_url", None)
            or getattr(self.source, "source_url", "")
            or "https://dfpd.gov.in/reports/en"
        )
        is_safe, safe_err = validate_safe_url(target_url, resolve_dns=True)
        if not is_safe:
            return DiscoveryResult(
                success=False,
                status="ERROR",
                diagnostics=diagnostics,
                remarks=f"SSRF check blocked target URL: {safe_err}",
                discovery_method="INTERACTIVE_BROWSER",
            )

        category_name = self._resolve_target_category()
        is_headless = bool(getattr(settings, "interactive_browser_headless", False))
        max_bytes = get_max_download_size_bytes()

        from playwright.sync_api import sync_playwright

        browser = None
        context = None
        try:
            check_cancelled("dfpd_pre_launch")
            with sync_playwright() as p:
                launch_kwargs: Dict[str, Any] = {"headless": is_headless}
                chrome_path = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
                if os.path.exists(chrome_path):
                    launch_kwargs["executable_path"] = chrome_path

                browser = p.chromium.launch(**launch_kwargs)
                context = browser.new_context(accept_downloads=True)
                page = context.new_page()

                captured_downloads: List[Dict[str, Any]] = []
                captured_pdf_responses: Dict[str, bytes] = {}

                def _on_download(dl: Any) -> None:
                    try:
                        import tempfile
                        tmp_dir = tempfile.mkdtemp(prefix="dfpd_dl_")
                        tmp_path = os.path.join(tmp_dir, dl.suggested_filename or "dfpd_report.pdf")
                        dl.save_as(tmp_path)
                        with open(tmp_path, "rb") as f:
                            data = f.read()
                        try:
                            os.remove(tmp_path)
                            os.rmdir(tmp_dir)
                        except Exception:
                            pass
                        if data and len(data) <= max_bytes:
                            captured_downloads.append({"url": dl.url, "filename": dl.suggested_filename, "bytes": data})
                    except Exception as dl_err:
                        logger.debug("DFPD download capture notice: %s", dl_err)

                def _on_response(resp: Any) -> None:
                    try:
                        ct = (resp.headers.get("content-type") or "").lower()
                        if resp.status == 200 and ("pdf" in ct or resp.url.lower().endswith(".pdf")):
                            if resp.url not in captured_pdf_responses:
                                b = resp.body()
                                if b and b.lstrip().startswith(b"%PDF-") and len(b) <= max_bytes:
                                    captured_pdf_responses[resp.url] = b
                    except Exception:
                        pass

                page.on("download", _on_download)
                page.on("response", _on_response)

                check_cancelled("dfpd_goto")
                resp = page.goto(target_url, wait_until="domcontentloaded", timeout=35000)
                diagnostics.pages_examined += 1
                diagnostics.record_request(target_url, "GET", resp.status if resp else None)
                if resp and resp.status in (401, 403):
                    diagnostics.failure_reason = f"ACCESS_RESTRICTED: HTTP {resp.status}"
                    return DiscoveryResult(
                        success=False,
                        status="ACCESS_RESTRICTED",
                        diagnostics=diagnostics,
                        remarks=f"ACCESS_RESTRICTED: DFPD returned HTTP {resp.status}.",
                        discovery_method="INTERACTIVE_BROWSER",
                    )

                # Wait for #txtSelectCategory dropdown options to populate
                page.wait_for_selector("#txtSelectCategory", timeout=15000)
                page.wait_for_selector("#txtSelectCategory option", state="attached", timeout=15000)
                page.wait_for_timeout(1200)
                check_cancelled("dfpd_dropdown_inspect")

                options: List[Dict[str, str]] = page.evaluate(
                    """() => Array.from(document.querySelectorAll('#txtSelectCategory option')).map(o => ({
                        value: (o.value || '').trim(),
                        text: (o.text || '').trim()
                    }))"""
                )
                diagnostics.discovered_categories = [o["text"] for o in options if o.get("text")]

                matched_opt = None
                cat_low = category_name.lower()
                for opt in options:
                    if opt["text"].lower() == cat_low:
                        matched_opt = opt
                        break
                if matched_opt is None:
                    for opt in options:
                        if cat_low in opt["text"].lower() or opt["text"].lower() in cat_low:
                            matched_opt = opt
                            break

                if matched_opt is None:
                    diagnostics.failure_reason = f"INTERACTION_FAILED: Category '{category_name}' not found in #txtSelectCategory"
                    return DiscoveryResult(
                        success=False,
                        status="SECTION_NOT_FOUND",
                        diagnostics=diagnostics,
                        remarks=f"INTERACTION_FAILED: Dropdown option '{category_name}' not found among {diagnostics.discovered_categories}.",
                        discovery_method="INTERACTIVE_BROWSER",
                    )

                # Wait for initial DataTable rows to finish populating before switching category
                try:
                    page.wait_for_selector("table tbody tr a[href]", state="attached", timeout=10000)
                except Exception:
                    pass
                prev_first_href = page.evaluate(
                    "() => { const a = document.querySelector('table tbody tr a[href]'); return a ? (a.getAttribute('href') || a.href || '') : ''; }"
                )
                logger.info(
                    "DFPDReportsAdapter: Selecting category '%s' (value=%s) in #txtSelectCategory (prev_href=%s)",
                    matched_opt["text"],
                    matched_opt["value"],
                    prev_first_href[:60],
                )
                page.select_option("#txtSelectCategory", value=matched_opt["value"])
                # Wait until DataTable rows actually update away from initial default category
                try:
                    page.wait_for_function(
                        """(args) => {
                            const a = document.querySelector('table tbody tr a[href]');
                            if (!a) return false;
                            const cur = a.getAttribute('href') || a.href || '';
                            if (!cur || cur === args.prevHref) return false;
                            if (args.isBulletin) {
                                return cur.toLowerCase().includes('bulletin');
                            }
                            return true;
                        }""",
                        arg={"prevHref": prev_first_href, "isBulletin": "bulletin" in matched_opt["text"].lower()},
                        timeout=12000,
                    )
                except Exception:
                    pass
                try:
                    page.wait_for_load_state("networkidle", timeout=4000)
                except Exception:
                    pass
                page.wait_for_timeout(800)
                check_cancelled("dfpd_rows_extract")

                raw_rows: List[Dict[str, Any]] = page.evaluate(
                    """() => Array.from(document.querySelectorAll('table tbody tr')).map(tr => {
                        const tds = Array.from(tr.querySelectorAll('td')).map(td => (td.innerText || '').trim());
                        const links = Array.from(tr.querySelectorAll('a[href]')).map(a => ({
                            text: (a.innerText || '').trim(),
                            href: a.getAttribute('href') || a.href || ''
                        }));
                        return { tds, links };
                    })"""
                )

                parsed_editions: List[Dict[str, Any]] = []
                for row in raw_rows:
                    tds = row.get("tds") or []
                    links = row.get("links") or []
                    if not links:
                        continue
                    href = links[0].get("href") or ""
                    if not href:
                        continue
                    full_pdf_url = urljoin(target_url, href)
                    period_raw = tds[1] if len(tds) > 1 else ""
                    upload_raw = tds[2] if len(tds) > 2 else ""
                    parsed_p = parse_month_year_period(period_raw) or parse_month_year_period(full_pdf_url)
                    year_val = parsed_p[0] if parsed_p else 0
                    month_val = parsed_p[1] if parsed_p else 0
                    norm_period = parsed_p[2] if parsed_p else sanitize_text(period_raw)
                    fn = os.path.basename(urlparse(full_pdf_url).path) or "food_grain_bulletin.pdf"

                    parsed_editions.append({
                        "title": f"{matched_opt['text']} - {norm_period or fn}",
                        "document_url": full_pdf_url,
                        "url": full_pdf_url,
                        "file_name": fn,
                        "period": norm_period,
                        "year": year_val,
                        "month": month_val,
                        "end_year": year_val,
                        "date": sanitize_text(upload_raw) or None,
                        "uploaded_date": sanitize_text(upload_raw) or None,
                        "format": "PDF",
                        "artifact_type": "PDF",
                        "content_type": "application/pdf",
                    })

                if not parsed_editions:
                    diagnostics.failure_reason = "DISCOVERY_FAILED: No editions rendered after selecting category"
                    return DiscoveryResult(
                        success=False,
                        status="EMPTY_RESULTS",
                        diagnostics=diagnostics,
                        remarks=f"DISCOVERY_FAILED: No PDF editions found after selecting '{matched_opt['text']}'.",
                        discovery_method="INTERACTIVE_BROWSER",
                    )

                # Sort chronologically descending by (year, month) so newest edition is first
                parsed_editions.sort(key=lambda e: (e["year"], e["month"]), reverse=True)
                newest = parsed_editions[0]
                diagnostics.candidates_found = len(parsed_editions)
                diagnostics.candidate_titles = [e["title"] for e in parsed_editions[:10]]
                diagnostics.selected_candidate = newest
                diagnostics.resolved_document_url = newest["document_url"]
                diagnostics.accepted_candidates = parsed_editions[:5]

                check_cancelled("dfpd_acquire_pdf")
                pdf_url = newest["document_url"]
                is_pdf_safe, pdf_safe_err = validate_safe_url(pdf_url, resolve_dns=True)
                if not is_pdf_safe:
                    return DiscoveryResult(
                        success=False,
                        status="ERROR",
                        candidates=parsed_editions,
                        selected_candidate=newest,
                        diagnostics=diagnostics,
                        remarks=f"SSRF blocked PDF URL: {pdf_safe_err}",
                        discovery_method="INTERACTIVE_BROWSER",
                    )

                # Acquire actual PDF bytes using browser context (preserves browser TLS/session)
                pdf_bytes: Optional[bytes] = None
                dl_status: Optional[int] = None
                dl_ct: str = "application/pdf"
                try:
                    ctx_resp = context.request.get(pdf_url, timeout=45000)
                    dl_status = ctx_resp.status
                    dl_ct = (ctx_resp.headers.get("content-type") or "application/pdf").lower()
                    diagnostics.record_request(pdf_url, "GET", dl_status)
                    if dl_status == 200:
                        pdf_bytes = ctx_resp.body()
                    elif dl_status in (401, 403):
                        return DiscoveryResult(
                            success=False,
                            status="ACCESS_RESTRICTED",
                            candidates=parsed_editions,
                            selected_candidate=newest,
                            diagnostics=diagnostics,
                            remarks=f"ACCESS_RESTRICTED: PDF download returned HTTP {dl_status}.",
                            discovery_method="INTERACTIVE_BROWSER",
                        )
                except Exception as req_err:
                    logger.debug("DFPD context.request.get failed (%s), trying page navigation/download...", req_err)

                if not pdf_bytes:
                    try:
                        dl_page = context.new_page()
                        dl_page.on("download", _on_download)
                        dl_page.on("response", _on_response)
                        try:
                            dl_page.goto(pdf_url, wait_until="domcontentloaded", timeout=30000)
                        except Exception as nav_err:
                            if "ERR_ABORTED" not in str(nav_err):
                                raise
                        dl_page.wait_for_timeout(1500)
                        if captured_downloads:
                            pdf_bytes = captured_downloads[-1]["bytes"]
                        elif pdf_url in captured_pdf_responses:
                            pdf_bytes = captured_pdf_responses[pdf_url]
                        dl_page.close()
                    except Exception as dl_nav_err:
                        logger.warning("DFPD fallback PDF navigation failed: %s", dl_nav_err)

                if not pdf_bytes:
                    return DiscoveryResult(
                        success=False,
                        status="DOWNLOAD_FAILED",
                        candidates=parsed_editions,
                        selected_candidate=newest,
                        document_url=pdf_url,
                        diagnostics=diagnostics,
                        remarks=f"DOWNLOAD_FAILED: Could not capture PDF bytes from {pdf_url} (HTTP {dl_status}).",
                        discovery_method="INTERACTIVE_BROWSER",
                    )

                if len(pdf_bytes) > max_bytes:
                    return DiscoveryResult(
                        success=False,
                        status="INVALID_ARTIFACT",
                        candidates=parsed_editions,
                        selected_candidate=newest,
                        document_url=pdf_url,
                        diagnostics=diagnostics,
                        remarks=f"INVALID_ARTIFACT: Document size ({len(pdf_bytes)} bytes) exceeds max allowed ({max_bytes}).",
                        discovery_method="INTERACTIVE_BROWSER",
                    )

                is_valid, art_t, val_err = validate_document_artifact(
                    pdf_bytes, mime_type=dl_ct, filename=newest["file_name"]
                )
                if not is_valid or art_t != "PDF":
                    return DiscoveryResult(
                        success=False,
                        status="INVALID_ARTIFACT",
                        candidates=parsed_editions,
                        selected_candidate=newest,
                        document_url=pdf_url,
                        diagnostics=diagnostics,
                        remarks=f"INVALID_ARTIFACT: {val_err or 'Acquired content is not a valid PDF.'}",
                        discovery_method="INTERACTIVE_BROWSER",
                    )

                sha = calculate_sha256(pdf_bytes)
                newest["file_hash"] = sha
                newest["file_size"] = len(pdf_bytes)
                newest["content_type"] = dl_ct

                logger.info(
                    "DFPDReportsAdapter SUCCESS: Selected '%s' (period=%s, size=%d, sha256=%s...)",
                    newest["title"],
                    newest["period"],
                    len(pdf_bytes),
                    sha[:12],
                )

                return DiscoveryResult(
                    success=True,
                    status="SUCCESS",
                    candidates=parsed_editions,
                    selected_candidate=newest,
                    document_url=pdf_url,
                    raw_content=pdf_bytes,
                    diagnostics=diagnostics,
                    remarks=f"Acquired newest edition ({newest['period']}) via DFPDReportsAdapter.",
                    discovery_method="INTERACTIVE_BROWSER",
                )
        finally:
            try:
                if context is not None:
                    context.close()
            except Exception:
                pass
            try:
                if browser is not None:
                    browser.close()
            except Exception:
                pass
