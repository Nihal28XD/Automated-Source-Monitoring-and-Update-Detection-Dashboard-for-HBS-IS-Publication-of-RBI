"""Ministry of Road Transport and Highways (MoRTH) Dynamic Discovery Adapter.

Resolves MoRTH publication listings (Annual Reports, Basic Road Statistics of
India) via the structured MoRTH documents metadata API (with pagination support
and Playwright fallback), selects the latest relevant edition by reporting
period and language, downloads the actual PDF artifact, and validates PDF
integrity before computing SHA-256.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote, urljoin

from database.models import Source
from scrapers.adapters.base_adapter import (
    BaseDiscoveryAdapter,
    DiscoveryResult,
)
from scrapers.discovery import PublicationFamilyMatcher, parse_period_and_years
from scrapers.publication_listing_scraper import validate_document_artifact
from utils.helpers import calculate_sha256
from utils.security import get_max_download_size_bytes

logger = logging.getLogger(__name__)

MORTH_BASE_URL = "https://morth.gov.in/"
MORTH_BACKEND_URL = "https://morth.gov.in/backend/"


def _detect_language(title: str, doc_url: str) -> str:
    combined = f"{title} {doc_url}".lower()
    if "(hindi)" in combined or "hindi" in combined or "हिन्दी" in combined or "हिंदी" in combined:
        return "Hindi"
    if "(english)" in combined or "english" in combined:
        return "English"
    return "English"


def _validate_pdf_bytes(raw_bytes: bytes, mime_type: str, filename: str) -> Tuple[bool, str]:
    """Verify PDF binary signature and PyMuPDF structural validity."""
    ok, fmt, err = validate_document_artifact(raw_bytes, mime_type=mime_type, filename=filename)
    if not ok or fmt != "PDF":
        return False, err or f"INVALID_ARTIFACT: Expected PDF document, received {fmt}."

    try:
        import fitz

        doc = fitz.open(stream=raw_bytes, filetype="pdf")
        try:
            page_count = doc.page_count
            if page_count <= 0:
                return False, "INVALID_ARTIFACT: PDF has 0 pages."
        finally:
            doc.close()
    except Exception as exc:
        return False, f"INVALID_ARTIFACT: PDF parser validation failed: {exc}"

    return True, f"Valid PDF ({len(raw_bytes)} bytes)"


class MoRTHDiscoveryAdapter(BaseDiscoveryAdapter):
    """Dynamic discovery and acquisition adapter for MoRTH (morth.gov.in / morth.nic.in)."""

    discovery_method = "MORTH_DYNAMIC_ADAPTER"

    @classmethod
    def can_handle(cls, url_or_source: Any) -> bool:
        url = ""
        name = ""
        org = ""
        if isinstance(url_or_source, str):
            url = url_or_source
        elif hasattr(url_or_source, "monitoring_endpoint_url"):
            url = (
                getattr(url_or_source, "monitoring_endpoint_url", "")
                or getattr(url_or_source, "website_url", "")
                or ""
            )
            name = getattr(url_or_source, "table_name", "") or ""
            org = getattr(url_or_source, "organization", "") or ""
        elif isinstance(url_or_source, Source):
            url = getattr(url_or_source, "source_url", "") or ""
            name = getattr(url_or_source, "source_name", "") or ""
            org = getattr(url_or_source, "organization", "") or ""

        if "morth.gov.in" in url.lower() or "morth.nic.in" in url.lower():
            return True
        if "road transport and highways" in f"{name} {org}".lower():
            return True
        return False

    def _resolve_category_name(self) -> str:
        pub_section = (getattr(self.hbs_table, "publication_section", None) or "").strip()
        pub_target = (getattr(self.hbs_table, "publication_target", None) or "").strip()
        table_name = (getattr(self.hbs_table, "table_name", None) or "").strip()
        combined = f"{pub_section} {pub_target} {table_name} {self.target_url}".lower()
        if "basic road statistics" in combined:
            return "Basic Road Statistics of India"
        if "annual report" in combined:
            return "Annual Reports"
        return pub_section or pub_target or "Basic Road Statistics of India"

    def _build_candidate(
        self,
        *,
        title: str,
        doc_url: str,
        published_date: Optional[str] = None,
        file_size: Optional[str] = None,
        label_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        period, sy, ey = parse_period_and_years(title, doc_url)
        lang = _detect_language(title, doc_url)
        fmt = "PDF" if doc_url.lower().split("?")[0].endswith(".pdf") else "UNKNOWN"
        return {
            "title": title or doc_url.rsplit("/", 1)[-1],
            "document_url": doc_url,
            "url": doc_url,
            "published_date": str(published_date).strip() if published_date else None,
            "period": period,
            "start_year": sy,
            "end_year": ey,
            "year": ey or sy,
            "language": lang,
            "document_format": fmt,
            "file_size_label": file_size,
            "label_name": label_name,
        }

    async def _discover_via_async_playwright(self, spa_url: str) -> List[Dict[str, Any]]:
        """Fallback: render MoRTH Angular/JS listing using Async Playwright."""
        from playwright.async_api import async_playwright

        candidates: List[Dict[str, Any]] = []
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                await page.goto(spa_url, wait_until="domcontentloaded", timeout=35000)
                try:
                    await page.locator("a[href*='.pdf'], table tbody tr").first.wait_for(
                        state="visible", timeout=15000
                    )
                except Exception:
                    await page.wait_for_timeout(4000)

                rows = await page.evaluate("""() => {
                    const out = [];
                    const trs = Array.from(document.querySelectorAll('table tbody tr'));
                    for (const tr of trs) {
                        const tds = Array.from(tr.querySelectorAll('td')).map(td => (td.innerText || '').trim());
                        const a = tr.querySelector('a[href]');
                        const href = a ? a.getAttribute('href') : '';
                        if (href) {
                            out.push({
                                title: tds[0] || (a.innerText || '').trim(),
                                published_date: tds[1] || '',
                                href: href
                            });
                        }
                    }
                    if (out.length === 0) {
                        for (const a of Array.from(document.querySelectorAll('a[href*=".pdf"]'))) {
                            out.push({
                                title: (a.innerText || '').trim(),
                                published_date: '',
                                href: a.getAttribute('href') || ''
                            });
                        }
                    }
                    return out;
                }""")
                for r in rows or []:
                    href = (r.get("href") or "").strip()
                    if not href:
                        continue
                    full_url = urljoin(MORTH_BASE_URL, href if href.startswith("/") else href.lstrip("/"))
                    title = (r.get("title") or "").strip() or full_url.rsplit("/", 1)[-1]
                    candidates.append(
                        self._build_candidate(
                            title=title,
                            doc_url=full_url,
                            published_date=r.get("published_date"),
                        )
                    )
            finally:
                await browser.close()
        return candidates

    def _discover_via_metadata_api(self, category: str) -> Tuple[str, int, List[Dict[str, Any]]]:
        """Query MoRTH metadata API (/backend/api/documents/<category>) across all pages."""
        base_api_url = f"https://morth.gov.in/backend/api/documents/{quote(category)}"
        all_items: List[Dict[str, Any]] = []
        seen_keys: Set[Tuple[str, str]] = set()
        next_url: Optional[str] = base_api_url
        page_num = 1
        max_pages = 20

        while next_url and page_num <= max_pages:
            self.diagnostics.record_request(next_url, method="GET")
            resp = self.http_client.get(next_url)
            if resp.status_code != 200:
                break
            try:
                payload = resp.json()
            except ValueError:
                break

            items = payload.get("data") if isinstance(payload, dict) else payload
            if not isinstance(items, list) or not items:
                break

            added_this_page = 0
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                title = str(entry.get("title") or "").strip()
                file_rel = str(entry.get("file") or "").strip()
                link_rel = str(entry.get("link") or "").strip()
                doc_rel = file_rel or link_rel
                if not doc_rel:
                    continue
                key = (title, doc_rel)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                all_items.append(entry)
                added_this_page += 1

            pagination = payload.get("pagination") if isinstance(payload, dict) else None
            if not isinstance(pagination, dict):
                break

            explicit_next = pagination.get("next_page_url") or pagination.get("next")
            total_pages = pagination.get("last_page") or pagination.get("total_pages")
            total_files = pagination.get("total_files") or pagination.get("total")
            current_page = pagination.get("current_page") or page_num

            if explicit_next:
                next_url = str(explicit_next)
                page_num += 1
            elif total_pages and int(current_page) < int(total_pages) and added_this_page > 0:
                page_num = int(current_page) + 1
                next_url = f"{base_api_url}?page={page_num}"
            elif total_files and len(all_items) < int(total_files) and added_this_page > 0:
                page_num += 1
                next_url = f"{base_api_url}?page={page_num}"
            else:
                break

        candidates: List[Dict[str, Any]] = []
        for entry in all_items:
            title = str(entry.get("title") or "").strip()
            file_rel = str(entry.get("file") or "").strip()
            link_rel = str(entry.get("link") or "").strip()
            doc_rel = file_rel or link_rel
            if doc_rel.startswith(("http://", "https://")):
                doc_url = doc_rel
            else:
                doc_url = urljoin(MORTH_BACKEND_URL, doc_rel.lstrip("/"))
            candidates.append(
                self._build_candidate(
                    title=title,
                    doc_url=doc_url,
                    published_date=entry.get("published_date"),
                    file_size=entry.get("file_size"),
                    label_name=entry.get("label_name"),
                )
            )

        return base_api_url, len(all_items), candidates

    def discover(self) -> DiscoveryResult:
        category = self._resolve_category_name()
        spa_url = f"https://morth.gov.in/#/documents/reports/details/{quote(category)}"
        pub_target = (getattr(self.hbs_table, "publication_target", None) or "").strip() or category
        table_name = (getattr(self.hbs_table, "table_name", None) or "").strip()
        preferred_lang = (getattr(self.hbs_table, "preferred_language", None) or "English").strip().lower()

        api_url_used = f"https://morth.gov.in/backend/api/documents/{quote(category)}"
        total_records_returned = 0
        candidates: List[Dict[str, Any]] = []

        # 1. Prefer structured MoRTH metadata API (preserves full titles, dates, and pagination)
        try:
            api_url_used, total_records_returned, candidates = self._discover_via_metadata_api(category)
        except Exception as api_exc:
            logger.debug("MoRTH metadata API error: %s", api_exc)

        # 2. Fallback to Async Playwright DOM discovery only if metadata API yielded nothing
        if not candidates:
            try:
                coro = self._discover_via_async_playwright(spa_url)
                try:
                    asyncio.get_running_loop()
                    in_loop = True
                except RuntimeError:
                    in_loop = False
                if in_loop:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                        candidates = ex.submit(asyncio.run, coro).result()
                else:
                    candidates = asyncio.run(coro)
                total_records_returned = len(candidates)
            except Exception as pw_exc:
                logger.debug("MoRTH Playwright fallback error: %s", pw_exc)

        self.diagnostics.candidates_found = len(candidates)
        if not candidates:
            self.diagnostics.failure_reason = (
                f"DYNAMIC_PAGE_UNRESOLVED: Could not resolve MoRTH documents for '{category}'."
            )
            return DiscoveryResult(
                success=False,
                status="DYNAMIC_PAGE_UNRESOLVED",
                diagnostics=self.diagnostics,
                remarks=self.diagnostics.failure_reason,
                discovery_method=self.discovery_method,
            )

        # Filter by preferred language (never treat Hindi edition as interchangeable with English)
        if preferred_lang == "hindi":
            lang_pool = [c for c in candidates if c["language"] == "Hindi"]
        else:
            lang_pool = [c for c in candidates if c["language"] != "Hindi"]
        pool = lang_pool or candidates

        matched: List[Dict[str, Any]] = []
        for c in pool:
            m = PublicationFamilyMatcher.match_candidate(pub_target, c["title"], c["document_url"])
            if not m.is_match and category:
                m_cat = PublicationFamilyMatcher.match_candidate(category, c["title"], c["document_url"])
                if m_cat.is_match:
                    m = m_cat
            if not m.is_match and table_name:
                m2 = PublicationFamilyMatcher.match_candidate(table_name, c["title"], c["document_url"])
                if m2.is_match:
                    m = m2
            if m.is_match:
                c["confidence_score"] = m.confidence_score
                c["year"] = c.get("year") or m.extracted_year
                c["end_year"] = c.get("end_year") or m.extracted_year
                c["period"] = c.get("period") or m.extracted_period
                matched.append(c)

        ranked = matched if matched else pool
        ranked.sort(
            key=lambda x: (
                int(x.get("end_year") or x.get("year") or 0),
                int(x.get("start_year") or 0),
                1 if "english" in (x.get("title", "") + x.get("document_url", "")).lower() else 0,
                str(x.get("published_date") or ""),
                float(x.get("confidence_score") or 0.0),
            ),
            reverse=True,
        )

        extracted_periods = [c.get("period") or str(c.get("year") or "N/A") for c in ranked]
        chosen = ranked[0]
        doc_url = chosen["document_url"]
        selection_reason = (
            f"Highest reporting period ({chosen.get('period') or chosen.get('year')}) "
            f"in {chosen.get('language')} among {len(ranked)} candidate(s)"
        )
        self.diagnostics.resolved_document_url = doc_url
        self.diagnostics.selected_candidate = chosen
        self.diagnostics.accepted_candidates = ranked[:10]

        logger.info(
            "MoRTH discovery | api=%s | total_records=%d | candidates=%d | periods=%s | selected='%s' (%s) | reason=%s | doc_url=%s",
            api_url_used,
            total_records_returned,
            len(candidates),
            extracted_periods[:10],
            chosen["title"],
            chosen.get("language"),
            selection_reason,
            doc_url,
        )

        try:
            self.diagnostics.record_request(doc_url, method="GET")
            doc_resp = self.http_client.get(doc_url)
            if doc_resp.status_code != 200 or not doc_resp.content:
                err_msg = (
                    f"SOURCE_UNAVAILABLE: HTTP {doc_resp.status_code} downloading latest edition "
                    f"'{chosen['title']}' ({doc_url}); refusing fallback to older edition."
                )
                self.diagnostics.failure_reason = err_msg
                return DiscoveryResult(
                    success=False,
                    status="SOURCE_UNAVAILABLE",
                    selected_candidate=chosen,
                    document_url=doc_url,
                    diagnostics=self.diagnostics,
                    remarks=err_msg,
                    discovery_method=self.discovery_method,
                )

            raw_bytes = doc_resp.content
            max_bytes = get_max_download_size_bytes()
            if len(raw_bytes) > max_bytes:
                err_msg = f"INVALID_ARTIFACT: Downloaded PDF ({len(raw_bytes)} bytes) exceeds max allowed ({max_bytes} bytes)."
                self.diagnostics.failure_reason = err_msg
                return DiscoveryResult(
                    success=False,
                    status="INVALID_ARTIFACT",
                    diagnostics=self.diagnostics,
                    remarks=err_msg,
                    discovery_method=self.discovery_method,
                )

            ctype = (doc_resp.headers.get("Content-Type") or "").lower()
            fname = doc_url.rsplit("/", 1)[-1]
            pdf_ok, pdf_msg = _validate_pdf_bytes(raw_bytes, mime_type=ctype, filename=fname)
            if not pdf_ok:
                self.logger.warning(
                    "MoRTH PDF validation failed | url=%s | status=%s | size=%d | err=%s",
                    doc_url,
                    doc_resp.status_code,
                    len(raw_bytes),
                    pdf_msg,
                )
                self.diagnostics.failure_reason = pdf_msg
                return DiscoveryResult(
                    success=False,
                    status="INVALID_ARTIFACT",
                    selected_candidate=chosen,
                    document_url=doc_url,
                    diagnostics=self.diagnostics,
                    remarks=pdf_msg,
                    discovery_method=self.discovery_method,
                )

            sha = calculate_sha256(raw_bytes)
            chosen["artifact_type"] = "PDF"
            chosen["file_name"] = fname
            chosen["content_type"] = ctype or "application/pdf"
            chosen["file_hash"] = sha
            chosen["file_size"] = len(raw_bytes)
            chosen["selection_reason"] = selection_reason

            logger.info(
                "MoRTH PDF acquired & validated | url=%s | status=%s | size=%d | validation=%s | period=%s | sha256=%s",
                doc_url,
                doc_resp.status_code,
                len(raw_bytes),
                pdf_msg,
                chosen.get("period"),
                sha,
            )

            return DiscoveryResult(
                success=True,
                status="SUCCESS",
                selected_candidate=chosen,
                document_url=doc_url,
                raw_content=raw_bytes,
                candidates=ranked[:10],
                diagnostics=self.diagnostics,
                remarks=f"Acquired MoRTH report '{chosen['title']}' ({len(raw_bytes)} bytes, period={chosen.get('period')}).",
                discovery_method=self.discovery_method,
            )
        except Exception as exc:
            self.diagnostics.failure_reason = f"MoRTH download failed for latest edition '{chosen['title']}': {exc}"
            return DiscoveryResult(
                success=False,
                status="SOURCE_UNAVAILABLE",
                selected_candidate=chosen,
                document_url=doc_url,
                diagnostics=self.diagnostics,
                remarks=self.diagnostics.failure_reason,
                discovery_method=self.discovery_method,
            )
