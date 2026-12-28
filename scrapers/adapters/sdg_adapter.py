"""NITI Aayog SDG India Index acquisition adapter.

Reproduces the real Angular dashboard download workflow on
https://sdgindiaindex.niti.gov.in/#/ranking by opening the ranking table's
ellipsis download menu and clicking "Download Data" to capture the browser's
exported CSV file.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import csv
import io
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from database.models import Source
from scrapers.adapters.base_adapter import (
    BaseDiscoveryAdapter,
    DiscoveryResult,
)
from scrapers.http_client import ProductionHTTPClient
from scrapers.publication_listing_scraper import validate_document_artifact
from utils.constants import DEFAULT_USER_AGENT
from utils.helpers import calculate_sha256
from utils.security import get_max_download_size_bytes

logger = logging.getLogger(__name__)

SDG_DEFAULT_URL = "https://sdgindiaindex.niti.gov.in/#/ranking"
_PERIOD_TOKEN_RE = re.compile(r"\b(20\d{2}(?:[-/]\d{2,4})?)\b")


def _extract_sdg_period_and_validate_csv(
    raw_bytes: bytes,
    filename: Optional[str] = None,
) -> Tuple[bool, Optional[str], int, int, str]:
    """Parse CSV bytes, verify SDG ranking relevance, and extract the latest period.

    Returns (is_relevant, extracted_period, row_count, max_cols, reason).
    """
    text: Optional[str] = None
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue

    if not text:
        return False, None, 0, 0, "Unable to decode downloaded CSV bytes as text."

    rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    if len(rows) < 2:
        return False, None, len(rows), 0, "CSV contains fewer than 2 non-empty rows."

    max_cols = max(len(r) for r in rows)
    multi_col_rows = [r for r in rows if len(r) >= 2]
    if len(multi_col_rows) < 2:
        return False, None, len(rows), max_cols, "CSV lacks tabular multi-column ranking rows."

    # Flatten first 15 rows to verify SDG ranking relevance
    sample_text = " ".join(" ".join(c.strip() for c in r) for r in rows[:15]).lower()
    header_tokens = ("area", "state", "states", "score", "rank", "goal", "composite", "nationalvalue", "ut")
    entity_tokens = ("india", "kerala", "tamil nadu", "maharashtra", "uttarakhand", "goa", "bihar")
    has_header_signal = any(tok in sample_text for tok in header_tokens)
    has_entity_signal = any(tok in sample_text for tok in entity_tokens)
    if not (has_header_signal or has_entity_signal):
        return (
            False,
            None,
            len(rows),
            max_cols,
            "CSV does not match expected SDG India Index state/UT ranking structure.",
        )

    # Extract reporting periods dynamically from header rows first, then filename
    periods: List[Tuple[int, str]] = []
    for row in rows[:5]:
        for cell in row:
            for m in _PERIOD_TOKEN_RE.finditer(cell.strip()):
                tok = m.group(1).replace("/", "-")
                start_yr = int(tok[:4])
                if 2015 <= start_yr <= 2100:
                    periods.append((start_yr, tok))

    if not periods and filename:
        for m in _PERIOD_TOKEN_RE.finditer(filename):
            tok = m.group(1).replace("/", "-")
            start_yr = int(tok[:4])
            if 2015 <= start_yr <= 2100:
                periods.append((start_yr, tok))

    latest_period: Optional[str] = None
    if periods:
        # Prefer full fiscal/range tokens like "2023-24" over bare years on tie
        periods.sort(key=lambda item: (item[0], len(item[1])), reverse=True)
        latest_period = periods[0][1]

    return True, latest_period, len(rows), max_cols, "Valid SDG India Index CSV dataset."


class SDGIndiaIndexAdapter(BaseDiscoveryAdapter):
    """Acquisition adapter for NITI Aayog SDG India Index ranking CSV."""

    @classmethod
    def can_handle(cls, url_or_source: Any) -> bool:
        if isinstance(url_or_source, str):
            host = urlparse(url_or_source.strip()).netloc.lower()
            return "sdgindiaindex.niti.gov.in" in host
        url = (
            getattr(url_or_source, "monitoring_endpoint_url", None)
            or getattr(url_or_source, "source_url", None)
            or ""
        )
        if url and "sdgindiaindex.niti.gov.in" in url.lower():
            return True
        name = (getattr(url_or_source, "source_name", "") or "").lower()
        return "sdg india index" in name

    def _run_coro_sync(self, coro: Any) -> Any:
        try:
            asyncio.get_running_loop()
            in_running_loop = True
        except RuntimeError:
            in_running_loop = False

        if in_running_loop:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                return executor.submit(asyncio.run, coro).result()
        return asyncio.run(coro)

    async def _acquire_csv_via_playwright_async(self, target_url: str) -> Dict[str, Any]:
        from playwright.async_api import async_playwright

        max_bytes = get_max_download_size_bytes()
        recorded_responses: List[Dict[str, Any]] = []
        main_status: Optional[int] = None
        main_ct: str = ""
        final_url: str = target_url

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                context = await browser.new_context(
                    viewport={"width": 1440, "height": 900},
                    accept_downloads=True,
                    user_agent=getattr(self.source, "user_agent", None) or DEFAULT_USER_AGENT,
                )
                page = await context.new_page()

                def on_response(resp: Any) -> None:
                    nonlocal main_status, main_ct
                    r_url = getattr(resp, "url", "") or ""
                    r_status = getattr(resp, "status", None)
                    headers = getattr(resp, "headers", {}) or {}
                    ct = headers.get("content-type", "")
                    cd = headers.get("content-disposition", "")
                    if r_url.rstrip("/") == target_url.split("#")[0].rstrip("/") and main_status is None:
                        main_status = r_status
                        main_ct = ct
                    if any(k in r_url.lower() for k in ("/api/", "csv", "download", "export", "getalltimeperiods", "getdataofallareas")):
                        recorded_responses.append(
                            {
                                "url": r_url,
                                "status_code": r_status,
                                "content_type": ct,
                                "content_disposition": cd,
                            }
                        )

                page.on("response", on_response)

                await page.goto(target_url, wait_until="networkidle", timeout=45000)
                await page.wait_for_timeout(1500)
                final_url = page.url

                # Prefer the ranking table panel's download menu first
                menu_selectors = [
                    "#downlaod-btn-table-area",
                    "#downlaod-btn-area",
                    ".download_data_area:visible",
                ]
                raw_bytes: Optional[bytes] = None
                suggested_filename: str = "SDG_India_Index_Ranking.csv"
                download_url: str = final_url
                download_cd: str = ""
                download_ct: str = "text/csv"

                for sel in menu_selectors:
                    loc = page.locator(sel).first
                    if await loc.count() == 0:
                        continue
                    try:
                        if not await loc.is_visible():
                            continue
                    except Exception:
                        continue

                    await loc.click()
                    await page.wait_for_timeout(400)

                    dl_btn = page.locator("button:has-text('Download Data'):visible").first
                    if await dl_btn.count() == 0:
                        continue

                    async with page.expect_download(timeout=15000) as dl_info:
                        await dl_btn.click()
                    dl = await dl_info.value
                    suggested_filename = dl.suggested_filename or suggested_filename
                    download_url = dl.url or final_url
                    dl_path = await dl.path()
                    if dl_path:
                        with open(dl_path, "rb") as fh:
                            raw_bytes = fh.read()
                    if raw_bytes:
                        break

                if not raw_bytes:
                    raise RuntimeError(
                        "SDG India Index dashboard did not trigger a CSV file download from the ranking download menu."
                    )
                if len(raw_bytes) > max_bytes:
                    raise RuntimeError(
                        f"Downloaded SDG CSV ({len(raw_bytes)} bytes) exceeds maximum allowed size ({max_bytes} bytes)."
                    )

                return {
                    "raw_bytes": raw_bytes,
                    "filename": suggested_filename,
                    "download_url": download_url,
                    "final_url": final_url,
                    "http_status": main_status or 200,
                    "content_type": download_ct,
                    "content_disposition": download_cd or f'attachment; filename="{suggested_filename}"',
                    "page_content_type": main_ct,
                    "responses": recorded_responses,
                }
            finally:
                await browser.close()

    def discover(self) -> DiscoveryResult:
        target_url = (self.target_url or SDG_DEFAULT_URL).strip()
        self.diagnostics.pages_examined += 1

        try:
            acq = self._run_coro_sync(self._acquire_csv_via_playwright_async(target_url))
        except Exception as exc:
            err_msg = f"SDG India Index CSV acquisition failed: {exc}"
            self.logger.warning("Table 106 / SDG acquisition error | url=%s | error=%s", target_url, exc)
            self.diagnostics.record_request(url=target_url, method="GET", error=str(exc))
            self.diagnostics.failure_reason = err_msg
            return DiscoveryResult(
                success=False,
                status="ERROR",
                remarks=err_msg,
                diagnostics=self.diagnostics,
                discovery_method="BROWSER_DOWNLOAD",
            )

        raw_bytes: bytes = acq["raw_bytes"]
        filename: str = acq["filename"]
        final_url: str = acq["final_url"]
        http_status: int = acq["http_status"]
        content_type: str = acq["content_type"]
        content_disposition: str = acq["content_disposition"]

        for resp_entry in acq.get("responses", []):
            self.diagnostics.record_request(
                url=resp_entry.get("url", target_url),
                method="GET",
                status_code=resp_entry.get("status_code"),
            )

        is_valid_fmt, detected_fmt, fmt_err = validate_document_artifact(
            raw_bytes,
            mime_type=content_type,
            filename=filename,
        )
        if not is_valid_fmt or detected_fmt != "CSV":
            reason = fmt_err or f"INVALID_ARTIFACT: Expected CSV but detected {detected_fmt}."
            self.logger.warning(
                "SDG artifact validation rejected | status=%s | url=%s | ct=%s | cd=%s | size=%s | fmt=%s | err=%s",
                http_status,
                final_url,
                content_type,
                content_disposition,
                len(raw_bytes),
                detected_fmt,
                reason,
            )
            self.diagnostics.failure_reason = reason
            return DiscoveryResult(
                success=False,
                status="INVALID_ARTIFACT",
                remarks=reason,
                diagnostics=self.diagnostics,
                discovery_method="BROWSER_DOWNLOAD",
            )

        is_relevant, period, row_count, col_count, rel_reason = _extract_sdg_period_and_validate_csv(
            raw_bytes,
            filename=filename,
        )
        if not is_relevant:
            self.logger.warning(
                "SDG relevance validation rejected | url=%s | file=%s | size=%s | reason=%s",
                final_url,
                filename,
                len(raw_bytes),
                rel_reason,
            )
            self.diagnostics.failure_reason = rel_reason
            return DiscoveryResult(
                success=False,
                status="INVALID_ARTIFACT",
                remarks=rel_reason,
                diagnostics=self.diagnostics,
                discovery_method="BROWSER_DOWNLOAD",
            )

        file_hash = calculate_sha256(raw_bytes)
        end_year: Optional[int] = None
        if period:
            m_yr = re.match(r"^(\d{4})(?:-(\d{2,4}))?$", period)
            if m_yr:
                sy = int(m_yr.group(1))
                ey_raw = m_yr.group(2)
                if ey_raw:
                    end_year = int(ey_raw) if len(ey_raw) == 4 else int(str(sy)[:2] + ey_raw)
                else:
                    end_year = sy

        self.logger.info(
            "SDG CSV acquired & validated | status=%s | final_url=%s | ct=%s | cd=%s | size=%d | fmt=%s | rows=%d | cols=%d | period=%s | sha256=%s",
            http_status,
            final_url,
            content_type,
            content_disposition,
            len(raw_bytes),
            detected_fmt,
            row_count,
            col_count,
            period,
            file_hash,
        )

        title = f"SDG India Index ({period})" if period else "SDG India Index"
        candidate: Dict[str, Any] = {
            "title": title,
            "document_url": target_url,
            "url": target_url,
            "file_name": filename,
            "content_type": content_type,
            "content_disposition": content_disposition,
            "artifact_type": "CSV",
            "file_hash": file_hash,
            "file_size": len(raw_bytes),
            "period": period,
            "year": end_year,
            "end_year": end_year,
            "record_count": row_count,
            "column_count": col_count,
            "download_url": acq.get("download_url"),
        }

        self.diagnostics.candidates_found = 1
        self.diagnostics.selected_candidate = candidate
        self.diagnostics.resolved_document_url = target_url
        self.diagnostics.accepted_candidates = [candidate]

        return DiscoveryResult(
            success=True,
            status="SUCCESS",
            candidates=[candidate],
            selected_candidate=candidate,
            document_url=target_url,
            raw_content=raw_bytes,
            diagnostics=self.diagnostics,
            remarks=f"Acquired SDG India Index CSV ({row_count} rows, period={period or 'N/A'}).",
            discovery_method="BROWSER_DOWNLOAD",
        )
