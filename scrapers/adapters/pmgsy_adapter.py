"""PMGSY Dynamic Dashboard acquisition adapter.

Acquires data from https://pmgsy.dord.gov.in/dbweb exclusively via Table View
and its Excel export control (never Card View, screenshots, chart images, or
HTML scraping as primary acquisition).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import io
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from database.models import Source
from scrapers.adapters.base_adapter import (
    BaseDiscoveryAdapter,
    DiscoveryDiagnostics,
    DiscoveryResult,
)
from scrapers.http_client import ProductionHTTPClient
from utils.helpers import calculate_sha256

logger = logging.getLogger(__name__)

PMGSY_DASHBOARD_URL = "https://pmgsy.dord.gov.in/dbweb"
PMGSY_TABULAR_API_URL = "https://pmgsy.dord.gov.in/dbweb/Home/GetPmgsYTabularData"
from utils.security import get_max_download_size_bytes

MAX_PMGSY_ARTIFACT_BYTES = get_max_download_size_bytes()

XLSX_MAGIC = b"PK\x03\x04"
XLS_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

_STOP_WORDS = {
    "the", "of", "and", "in", "under", "for", "to", "a", "an", "by", "on", "with", "wise",
}


@dataclass(frozen=True)
class PMGSYTableSpec:
    """Descriptor for a known Table View report on the PMGSY dashboard."""

    key: str
    module_name: str
    table_view_btn_selector: str
    table_selector: str
    export_btn_selector: str
    expected_heading_tokens: Tuple[str, ...]
    required_header_tokens: Tuple[str, ...]
    title_signals: Tuple[str, ...]
    excluded_signals: Tuple[str, ...] = ()
    is_default_module: bool = False


PMGSY_TABLE_SPECS: Tuple[PMGSYTableSpec, ...] = (
    PMGSYTableSpec(
        key="physical_progress",
        module_name="Road and Bridge Status",
        table_view_btn_selector="#TableViewBtn",
        table_selector="#TablePhyView",
        export_btn_selector="button[onclick*=\"DownloadPhyViewReport('excel')\"]",
        expected_heading_tokens=("detailed physical progress report", "physical progress"),
        required_header_tokens=("location", "state", "road", "length"),
        title_signals=(
            "road",
            "constructed",
            "pmgsy",
            "state",
            "physical progress",
            "road and bridge",
            "bridge",
            "sanctioned",
            "completed",
            "length",
        ),
        excluded_signals=(
            "quality",
            "grading",
            "qms",
            "tender",
            "forest",
            "wildlife",
            "pm-janman",
            "janman",
            "pmgsy-iv",
            "pmgsy iv",
            "vvp",
            "contractor",
        ),
        is_default_module=True,
    ),
    PMGSYTableSpec(
        key="quality_grading",
        module_name="Quality Grading Abstract",
        table_view_btn_selector="",
        table_selector="#TableQmsView",
        export_btn_selector="button[onclick*=\"DownloadPhyViewReportQMS('excel')\"]",
        expected_heading_tokens=("quality", "grading abstract"),
        required_header_tokens=("state",),
        title_signals=("quality", "grading", "abstract", "qms", "nqm", "sqm"),
        excluded_signals=("road constructed", "physical progress"),
    ),
    PMGSYTableSpec(
        key="pm_janman_vvp",
        module_name="PM-JANMAN & VVP",
        table_view_btn_selector="#TableViewBtn-pmgsyiv",
        table_selector="#TablePhyViewPMGSYIV",
        export_btn_selector="button[onclick*=\"DownloadPMGSYIVreport('excel')\"]",
        expected_heading_tokens=("detailed physical progress report",),
        required_header_tokens=("location", "road"),
        title_signals=("pm-janman", "janman", "vvp", "vibrant villages"),
        excluded_signals=(),
    ),
    PMGSYTableSpec(
        key="pmgsy_iv",
        module_name="PMGSY -IV",
        table_view_btn_selector="#TableViewBtn-pmgsyiv",
        table_selector="#TablePhyViewPMGSYIV",
        export_btn_selector="button[onclick*=\"DownloadPMGSYIVreport('excel')\"]",
        expected_heading_tokens=("detailed physical progress report",),
        required_header_tokens=("location", "road"),
        title_signals=("pmgsy-iv", "pmgsy iv", "pm-dajgua", "pm-ajay"),
        excluded_signals=(),
    ),
)


@dataclass
class PMGSYFilterConfig:
    """Resolved filter configuration for PMGSY dashboard Table View."""

    state_id: str = "0"
    district_id: str = "0"
    mp_constituency_id: str = "0"
    scheme: str = "0"
    from_year: Optional[str] = None
    from_month: Optional[str] = None
    to_year: Optional[str] = None
    to_month: Optional[str] = None
    use_latest_to_date: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "state_id": self.state_id,
            "district_id": self.district_id,
            "mp_constituency_id": self.mp_constituency_id,
            "scheme": self.scheme,
            "from_year": self.from_year,
            "from_month": self.from_month,
            "to_year": self.to_year,
            "to_month": self.to_month,
            "use_latest_to_date": self.use_latest_to_date,
        }


def _tokenize(text: str) -> List[str]:
    return [
        tok for tok in re.findall(r"[a-z0-9]+", (text or "").lower())
        if tok and tok not in _STOP_WORDS
    ]


_GENERIC_TITLE_PLACEHOLDERS = {"latest", "default", "auto", "table", "n/a", "none"}


def resolve_pmgsy_table_spec(
    publication_title: Optional[str],
    table_name: Optional[str] = None,
    publication_keywords: Optional[str] = None,
) -> Optional[PMGSYTableSpec]:
    """Match configured publication title (and optional keywords) to a PMGSY table spec.

    Publication Title alone must be sufficient; keywords are strictly optional.
    Returns None if no PMGSY dashboard table matches confidently.
    """
    clean_pub = (publication_title or "").strip()
    if clean_pub.lower() in _GENERIC_TITLE_PLACEHOLDERS:
        clean_pub = ""
    primary_text = " ".join(
        p.strip() for p in (clean_pub, table_name or "") if p and p.strip()
    ).lower()
    kw_text = (publication_keywords or "").strip().lower()
    combined = f"{primary_text} {kw_text}".strip()

    if not combined:
        return None

    # Reject obviously unrelated domains/titles immediately
    primary_tokens = set(_tokenize(primary_text))
    combined_tokens = set(_tokenize(combined))

    best_spec: Optional[PMGSYTableSpec] = None
    best_score = 0.0

    for spec in PMGSY_TABLE_SPECS:
        # Check exclusions against primary title first
        if any(ex in primary_text for ex in spec.excluded_signals):
            continue

        score = 0.0
        for sig in spec.title_signals:
            if sig in primary_text:
                score += 2.0 if " " in sig else 1.2
            elif kw_text and sig in kw_text:
                score += 0.4

        # Require at least one meaningful domain match from primary title (or combined if primary is generic)
        if score >= 1.5 and score > best_score:
            best_score = score
            best_spec = spec

    # Require PMGSY / road / progress / quality / janman relevance
    if best_spec is None:
        return None
    if not (combined_tokens & {"pmgsy", "road", "roads", "bridge", "bridges", "quality", "janman", "vvp", "physical"}):
        return None
    if not primary_tokens and not kw_text:
        return None

    return best_spec


def validate_pmgsy_excel_bytes(
    raw_bytes: bytes,
    spec: PMGSYTableSpec,
    publication_title: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate downloaded PMGSY Excel bytes in memory and extract summary metadata.

    Raises ValueError on empty, HTML/error, corrupted, or mismatched workbooks.
    """
    if not raw_bytes:
        raise ValueError("EMPTY_EXCEL: Downloaded PMGSY Excel payload is empty (0 bytes).")
    if len(raw_bytes) > MAX_PMGSY_ARTIFACT_BYTES:
        raise ValueError(f"ARTIFACT_TOO_LARGE: Payload exceeds {MAX_PMGSY_ARTIFACT_BYTES} bytes.")

    head = raw_bytes[:512].lstrip()
    head_l = head.lower()
    if head_l.startswith(b"<!doctype") or head_l.startswith(b"<html") or b"<html" in head_l or b"<title>error" in head_l or b"login" in head_l[:200]:
        raise ValueError("INVALID_EXCEL_RESPONSE: Received HTML/error/login page instead of Excel workbook.")

    is_xlsx = raw_bytes.startswith(XLSX_MAGIC)
    is_xls = raw_bytes.startswith(XLS_MAGIC)
    if not (is_xlsx or is_xls):
        raise ValueError("INVALID_EXCEL_FORMAT: Payload does not have valid XLSX or XLS magic bytes.")

    rows_data: List[List[str]] = []
    sheet_names: List[str] = []

    if is_xlsx:
        import openpyxl

        try:
            wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
        except Exception as exc:
            raise ValueError(f"CORRUPT_XLSX: Failed to parse XLSX workbook: {exc}") from exc

        try:
            sheet_names = list(wb.sheetnames)
            if not sheet_names:
                raise ValueError("EMPTY_WORKBOOK: XLSX workbook contains no sheets.")
            ws = wb[sheet_names[0]]
            for row in ws.iter_rows(values_only=True):
                cleaned = [str(c).strip() if c is not None else "" for c in row]
                if any(cleaned):
                    rows_data.append(cleaned)
        finally:
            wb.close()
    else:
        import xlrd

        try:
            wb_xls = xlrd.open_workbook(file_contents=raw_bytes)
        except Exception as exc:
            raise ValueError(f"CORRUPT_XLS: Failed to parse XLS workbook: {exc}") from exc
        sheet_names = wb_xls.sheet_names()
        if not sheet_names:
            raise ValueError("EMPTY_WORKBOOK: XLS workbook contains no sheets.")
        sh = wb_xls.sheet_by_index(0)
        for r_idx in range(sh.nrows):
            cleaned = [str(sh.cell_value(r_idx, c_idx)).strip() for c_idx in range(sh.ncols)]
            if any(cleaned):
                rows_data.append(cleaned)

    if len(rows_data) < 3:
        raise ValueError(f"EMPTY_WORKBOOK: Expected tabular data rows, found only {len(rows_data)} non-empty rows.")

    max_cols = max(len(r) for r in rows_data)
    if max_cols < 3:
        raise ValueError(f"INVALID_WORKBOOK_STRUCTURE: Expected >= 3 columns, found {max_cols}.")

    # Verify header rows contain expected domain tokens (e.g. Location/States/Road/Length)
    header_sample = " ".join(" ".join(r) for r in rows_data[:4]).lower()
    if not any(tok in header_sample for tok in spec.required_header_tokens):
        raise ValueError(
            f"WORKBOOK_TABLE_MISMATCH: Workbook headers do not match expected table '{spec.module_name}' "
            f"(missing tokens from {spec.required_header_tokens})."
        )

    # Count data rows (exclude header rows where first column is not numeric Sr. No. or Total)
    data_rows = []
    states = set()
    for r in rows_data[2:]:
        first_cell = r[0] if len(r) > 0 else ""
        second_cell = r[1] if len(r) > 1 else ""
        if first_cell.isdigit() or first_cell.lower() in ("total", "grand total"):
            data_rows.append(r)
            if first_cell.isdigit() and second_cell:
                states.add(second_cell)

    # Fallback row count if Sr. No. isn't present in other modules
    record_count = len(data_rows) if data_rows else max(0, len(rows_data) - 2)
    if record_count < 1:
        raise ValueError("EMPTY_WORKBOOK: No data records found in exported PMGSY workbook.")

    # Canonical content hash from normalized cell values
    canonical_payload = json.dumps(
        {"sheet": sheet_names[0], "rows": rows_data},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    content_hash = hashlib.sha256(canonical_payload).hexdigest()

    return {
        "format": "XLSX" if is_xlsx else "XLS",
        "sheet_names": sheet_names,
        "total_rows": len(rows_data),
        "record_count": record_count,
        "unique_states_count": len(states),
        "max_cols": max_cols,
        "content_hash": content_hash,
        "header_preview": rows_data[:2],
    }


class PMGSYDashboardAdapter(BaseDiscoveryAdapter):
    """Discovery and acquisition adapter for the PMGSY Dynamic Dashboard."""

    discovery_method = "PMGSY_TABLE_VIEW_EXCEL"
    handles_language_switching = True

    @classmethod
    def can_handle(cls, url_or_source: Any) -> bool:
        """Return True if the URL or Source/HBSTable targets pmgsy.dord.gov.in."""
        if isinstance(url_or_source, str):
            low = url_or_source.strip().lower()
            if not low:
                return False
            parsed = urlparse(low if "://" in low else f"https://{low}")
            host = (parsed.hostname or "").lower()
            return host == "pmgsy.dord.gov.in" or host.endswith(".pmgsy.dord.gov.in")

        url = (
            getattr(url_or_source, "monitoring_endpoint_url", None)
            or getattr(url_or_source, "source_url", None)
            or ""
        )
        if url and cls.can_handle(str(url)):
            return True
        return False

    def resolve_filters(self) -> PMGSYFilterConfig:
        """Resolve dashboard filter configuration from HBSTable dashboard_parameters."""
        cfg = PMGSYFilterConfig()
        raw_params = getattr(self.hbs_table, "dashboard_parameters", None)
        if not raw_params:
            return cfg
        try:
            params = json.loads(raw_params) if isinstance(raw_params, str) else dict(raw_params)
        except Exception:
            return cfg

        if isinstance(params, dict):
            if params.get("state_id") is not None:
                cfg.state_id = str(params["state_id"])
            if params.get("district_id") is not None:
                cfg.district_id = str(params["district_id"])
            if params.get("mp_constituency_id") is not None:
                cfg.mp_constituency_id = str(params["mp_constituency_id"])
            if params.get("scheme") is not None:
                cfg.scheme = str(params["scheme"])
            if params.get("from_year") is not None:
                cfg.from_year = str(params["from_year"])
            if params.get("from_month") is not None:
                cfg.from_month = str(params["from_month"])
            if params.get("to_year") is not None:
                cfg.to_year = str(params["to_year"])
                cfg.use_latest_to_date = False
            if params.get("to_month") is not None:
                cfg.to_month = str(params["to_month"])
        return cfg

    def _get_publication_context(self) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        pub_target = getattr(self.hbs_table, "publication_target", None) or getattr(
            self.source, "publication_name", None
        )
        table_name = getattr(self.hbs_table, "table_name", None)
        keywords = getattr(self.hbs_table, "publication_keywords", None)
        return pub_target, table_name, keywords

    def discover(self) -> DiscoveryResult:
        """Execute PMGSY Table View Excel acquisition via Playwright."""
        pub_target, table_name, keywords = self._get_publication_context()
        clean_pub = (pub_target or "").strip()
        effective_title = (
            table_name or clean_pub
            if clean_pub.lower() in _GENERIC_TITLE_PLACEHOLDERS or not clean_pub
            else clean_pub
        )

        spec = resolve_pmgsy_table_spec(
            publication_title=pub_target,
            table_name=table_name,
            publication_keywords=keywords,
        )
        if spec is None:
            self.diagnostics.failure_reason = "TARGET_NOT_FOUND"
            return DiscoveryResult(
                success=False,
                status="TARGET_NOT_FOUND",
                diagnostics=self.diagnostics,
                remarks=(
                    f"TARGET_NOT_FOUND: Configured publication title {effective_title!r} "
                    "does not match any known PMGSY dashboard table."
                ),
            )

        filters = self.resolve_filters()
        target_url = self.target_url or PMGSY_DASHBOARD_URL

        try:
            raw_bytes, filename, runtime_meta = self._acquire_via_playwright(
                target_url=target_url,
                spec=spec,
                filters=filters,
                effective_title=effective_title,
            )
        except ValueError as val_err:
            err_msg = str(val_err)
            status = "TARGET_NOT_FOUND" if "TABLE_MISMATCH" in err_msg or "NOT_FOUND" in err_msg else "EMPTY_RESULTS"
            self.diagnostics.failure_reason = status
            return DiscoveryResult(
                success=False,
                status=status,
                diagnostics=self.diagnostics,
                remarks=err_msg,
            )
        except Exception as exc:
            self.logger.error("PMGSY Playwright acquisition failed: %s", exc)
            self.diagnostics.failure_reason = "BROWSER_REQUIRED"
            return DiscoveryResult(
                success=False,
                status="ERROR",
                diagnostics=self.diagnostics,
                remarks=f"PMGSY dashboard acquisition failed: {type(exc).__name__}: {exc}",
            )

        try:
            meta = validate_pmgsy_excel_bytes(raw_bytes, spec=spec, publication_title=effective_title)
        except ValueError as val_err:
            self.diagnostics.failure_reason = "INVALID_ARTIFACT"
            return DiscoveryResult(
                success=False,
                status="EMPTY_RESULTS",
                diagnostics=self.diagnostics,
                remarks=f"PMGSY Excel validation failed: {val_err}",
            )

        file_hash = calculate_sha256(raw_bytes)
        art_type = meta["format"]
        mime_type = (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            if art_type == "XLSX"
            else "application/vnd.ms-excel"
        )
        table_num = getattr(self.hbs_table, "table_number", None)
        title_label = effective_title or runtime_meta.get("table_heading") or spec.module_name

        candidate = {
            "title": title_label,
            "url": target_url,
            "document_url": target_url,
            "artifact_type": art_type,
            "content_type": mime_type,
            "file_name": filename,
            "file_size": len(raw_bytes),
            "file_hash": file_hash,
            "content_hash": meta["content_hash"],
            "period": runtime_meta.get("effective_to_period") or "",
            "year": runtime_meta.get("effective_to_year"),
            "confidence_score": 1.0,
            "discovery_method": self.discovery_method,
            "effective_filters": runtime_meta.get("effective_filters") or filters.to_dict(),
            "record_count": meta["record_count"],
            "unique_states_count": meta["unique_states_count"],
            "geographic_coverage": f"{meta['unique_states_count']} states/UTs",
            "table_number": table_num,
            "table_heading": runtime_meta.get("table_heading"),
            "sheet_names": meta["sheet_names"],
        }

        self.diagnostics.pages_examined += 1
        self.diagnostics.candidates_found = 1
        self.diagnostics.selected_candidate = candidate
        self.diagnostics.resolved_document_url = target_url

        return DiscoveryResult(
            success=True,
            status="SUCCESS",
            candidates=[candidate],
            selected_candidate=candidate,
            document_url=target_url,
            raw_content=raw_bytes,
            diagnostics=self.diagnostics,
            remarks=(
                f"Acquired {meta['record_count']} records ({meta['unique_states_count']} states/UTs) "
                f"from PMGSY Table View Excel ({filename}, sha256={file_hash[:12]}...)."
            ),
            discovery_method=self.discovery_method,
        )

    def _acquire_via_playwright(
        self,
        target_url: str,
        spec: PMGSYTableSpec,
        filters: PMGSYFilterConfig,
        effective_title: str,
    ) -> Tuple[bytes, str, Dict[str, Any]]:
        """Run async Playwright acquisition safely from sync or asyncio contexts."""
        coro = self._acquire_via_playwright_async(target_url, spec, filters, effective_title)
        try:
            asyncio.get_running_loop()
            in_running_loop = True
        except RuntimeError:
            in_running_loop = False

        if in_running_loop:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                return executor.submit(asyncio.run, coro).result()
        return asyncio.run(coro)

    async def _acquire_via_playwright_async(
        self,
        target_url: str,
        spec: PMGSYTableSpec,
        filters: PMGSYFilterConfig,
        effective_title: str,
    ) -> Tuple[bytes, str, Dict[str, Any]]:
        """Open PMGSY dashboard with Async Playwright, switch to English + Table View, verify table, and export Excel."""
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                context = await browser.new_context(
                    viewport={"width": 1440, "height": 900},
                    accept_downloads=True,
                )
                page = await context.new_page()

                self.diagnostics.record_request(target_url, method="GET", status_code=None)
                resp = await page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
                if resp is not None:
                    self.diagnostics.record_request(target_url, method="GET", status_code=resp.status)

                # Wait for primary controls to render
                await page.locator("#langBtn, #TableViewBtn, .module-link.module-item").first.wait_for(
                    state="attached", timeout=30000
                )
                await page.wait_for_timeout(1500)

                # Switch to English if currently in Hindi (TableViewBtn text is 'Table View' in English)
                tv_default = page.locator("#TableViewBtn")
                if await tv_default.count() > 0:
                    tv_text = ((await tv_default.first.inner_text()) or "").strip().lower()
                    if "table" not in tv_text and await page.locator("#langBtn").count() > 0:
                        await page.locator("#langBtn").first.click()
                        await page.wait_for_timeout(2000)

                # Navigate to the target module if not the default active module
                if not spec.is_default_module:
                    mod_loc = page.locator(".module-link.module-item:visible").filter(
                        has_text=re.compile(re.escape(spec.module_name), re.IGNORECASE)
                    ).first
                    if await mod_loc.count() == 0:
                        raise ValueError(f"MODULE_NOT_FOUND: PMGSY module {spec.module_name!r} not found.")
                    await mod_loc.click()
                    await page.wait_for_timeout(2500)

                # Apply filters if configured or ensure latest ToYear/ToMonth
                effective_filters = await self._apply_filters_async(page, filters)

                # Click Table View button for the matched module
                if spec.table_view_btn_selector:
                    tv_btn = page.locator(spec.table_view_btn_selector).first
                    try:
                        await tv_btn.wait_for(state="visible", timeout=15000)
                    except Exception:
                        raise ValueError(
                            f"TABLE_VIEW_NOT_FOUND: Table View control {spec.table_view_btn_selector} is not visible."
                        )
                    try:
                        async with page.expect_response(
                            lambda r: "GetPmgsYTabularData" in r.url or "Get" in r.url,
                            timeout=25000,
                        ) as api_resp_info:
                            await tv_btn.click()
                        api_resp = await api_resp_info.value
                        self.diagnostics.record_request(
                            api_resp.url, method=api_resp.request.method, status_code=api_resp.status
                        )
                    except Exception:
                        if await tv_btn.count() > 0:
                            try:
                                await tv_btn.click()
                            except Exception:
                                pass

                # Wait for target table to become visible and populated
                table_loc = page.locator(f"{spec.table_selector}:visible").first
                await table_loc.wait_for(state="visible", timeout=25000)
                await page.locator(f"{spec.table_selector} tbody tr").first.wait_for(state="visible", timeout=25000)
                await page.wait_for_timeout(800)

                # Verify table identity (heading & column headers)
                table_meta = await page.evaluate(
                    """(tblSel) => {
                        const tbl = document.querySelector(tblSel);
                        if (!tbl) return null;
                        let heading = '';
                        let p = tbl.parentElement;
                        for (let d = 0; d < 6 && p; d++) {
                            const h = p.querySelector('h1,h2,h3,h4,h5,h6,.card-title,.card-header,div[class*="title"],div[class*="header"]');
                            if (h && !heading) {
                                heading = (h.innerText || '').trim().replace(/\\s+/g, ' ');
                            }
                            p = p.parentElement;
                        }
                        const headers = Array.from(tbl.querySelectorAll('thead th')).map(
                            th => (th.innerText || '').trim().replace(/\\s+/g, ' ')
                        );
                        const rowCount = tbl.querySelectorAll('tbody tr').length;
                        return { heading, headers, rowCount };
                    }""",
                    spec.table_selector,
                )
                if not table_meta or table_meta.get("rowCount", 0) == 0:
                    raise ValueError(f"EMPTY_TABLE: Table {spec.table_selector} has no rows.")

                heading_l = (table_meta.get("heading") or "").lower()
                headers_l = " ".join(table_meta.get("headers") or []).lower()
                if not any(tok in heading_l for tok in spec.expected_heading_tokens):
                    raise ValueError(
                        f"TABLE_MISMATCH: Rendered table heading {table_meta.get('heading')!r} "
                        f"does not match expected {spec.expected_heading_tokens}."
                    )
                if not any(tok in headers_l for tok in spec.required_header_tokens):
                    raise ValueError(
                        f"TABLE_MISMATCH: Rendered table columns do not match expected {spec.required_header_tokens}."
                    )

                # Locate the Excel export button specifically associated with this table
                export_btn = page.locator(f"{spec.export_btn_selector}:visible").first
                if await export_btn.count() == 0:
                    raise ValueError(
                        f"EXPORT_BUTTON_NOT_FOUND: Excel export control {spec.export_btn_selector} is not visible."
                    )

                # Capture either a standard browser download OR a JS-generated blob download
                raw_bytes: Optional[bytes] = None
                filename = "PMGSY_Table_View.xlsx"
                blob_hook_installed = False
                try:
                    await context.add_init_script("""() => {
                        if (window.__rbiBlobCaptureInstalled) return;
                        window.__rbiBlobCaptureInstalled = true;
                        window.__rbiCapturedBlobs = [];
                        const origCreate = URL.createObjectURL.bind(URL);
                        URL.createObjectURL = function(obj) {
                            const url = origCreate(obj);
                            try {
                                if (obj instanceof Blob && obj.size > 0 && obj.size < 25 * 1024 * 1024) {
                                    const reader = new FileReader();
                                    reader.onload = () => {
                                        try {
                                            window.__rbiCapturedBlobs.push({
                                                url, type: obj.type || '', size: obj.size, dataUrl: reader.result
                                            });
                                        } catch (_) {}
                                    };
                                    reader.readAsDataURL(obj);
                                }
                            } catch (_) {}
                            return url;
                        };
                    }""")
                    blob_hook_installed = True
                except Exception:
                    pass

                dl_path = None
                try:
                    async with page.expect_download(timeout=30000) as dl_info:
                        await export_btn.click()
                    download = await dl_info.value
                    dl_path = await download.path()
                    if dl_path:
                        with open(dl_path, "rb") as fh:
                            raw_bytes = fh.read()
                        filename = download.suggested_filename or filename
                except Exception as dl_exc:
                    if blob_hook_installed:
                        try:
                            import base64 as _b64
                            await page.wait_for_timeout(1000)
                            blobs = await page.evaluate("() => window.__rbiCapturedBlobs || []")
                            for blob_item in reversed(blobs):
                                data_url = str(blob_item.get("dataUrl") or "")
                                if "," in data_url:
                                    b_bytes = _b64.b64decode(data_url.split(",", 1)[1])
                                    if b_bytes.startswith((XLSX_MAGIC, XLS_MAGIC)):
                                        raw_bytes = b_bytes
                                        filename = "PMGSY_Table_View_Blob.xlsx" if b_bytes.startswith(XLSX_MAGIC) else "PMGSY_Table_View_Blob.xls"
                                        break
                        except Exception:
                            pass
                    if not raw_bytes:
                        raise ValueError(f"DOWNLOAD_FAILED: Failed to capture PMGSY Excel export: {dl_exc}") from dl_exc
                finally:
                    # Clean up Playwright temporary downloaded file immediately after reading bytes
                    if dl_path:
                        try:
                            import os as _os
                            if _os.path.exists(dl_path):
                                _os.remove(dl_path)
                        except Exception:
                            pass

                if not raw_bytes:
                    raise ValueError("DOWNLOAD_FAILED: PMGSY Excel export produced empty bytes.")
                to_yr = effective_filters.get("to_year")
                to_mo = effective_filters.get("to_month")
                runtime_meta = {
                    "table_heading": table_meta.get("heading"),
                    "table_row_count": table_meta.get("rowCount"),
                    "effective_filters": effective_filters,
                    "effective_to_year": int(to_yr) if to_yr and str(to_yr).isdigit() else None,
                    "effective_to_period": f"{to_yr}-{str(to_mo).zfill(2)}" if to_yr and to_mo else "",
                }
                return raw_bytes, filename, runtime_meta
            finally:
                await browser.close()

    async def _apply_filters_async(self, page: Any, filters: PMGSYFilterConfig) -> Dict[str, Any]:
        """Read current dashboard filters and apply configured/latest selections asynchronously."""
        filter_btn = page.locator("#filterToggleBtn:visible").first
        if await filter_btn.count() > 0 and not await page.locator("#ddlStateID").is_visible():
            try:
                await filter_btn.click()
                await page.wait_for_timeout(500)
            except Exception:
                pass

        available = await page.evaluate("""() => {
            const getSel = (id) => {
                const el = document.getElementById(id);
                if (!el) return null;
                return {
                    value: el.value,
                    options: Array.from(el.options).map(o => ({value: o.value, text: o.text.trim()}))
                };
            };
            return {
                state: getSel('ddlStateID'),
                district: getSel('ddlDistrictID'),
                mp: getSel('ddlMPConstituencyID'),
                scheme: getSel('ddlScheme'),
                fromYear: getSel('ddlFromYear'),
                fromMonth: getSel('ddlFromMonth'),
                toYear: getSel('ddlToYear'),
                toMonth: getSel('ddlToMonth'),
            };
        }""")

        async def _select_if_needed(sel_id: str, target_val: Optional[str]) -> Optional[str]:
            loc = page.locator(f"#{sel_id}")
            if await loc.count() == 0 or target_val is None:
                return None
            current = await loc.input_value()
            if str(current) != str(target_val):
                await loc.select_option(str(target_val))
                await page.wait_for_timeout(300)
            return str(target_val)

        eff_state = await _select_if_needed("ddlStateID", filters.state_id) or (available.get("state") or {}).get("value", "0")
        eff_scheme = await _select_if_needed("ddlScheme", filters.scheme) or (available.get("scheme") or {}).get("value", "0")
        eff_mp = await _select_if_needed("ddlMPConstituencyID", filters.mp_constituency_id) or (available.get("mp") or {}).get("value", "0")
        eff_dist = await _select_if_needed("ddlDistrictID", filters.district_id) or (available.get("district") or {}).get("value", "0")
        eff_from_yr = await _select_if_needed("ddlFromYear", filters.from_year) or (available.get("fromYear") or {}).get("value")
        eff_from_mo = await _select_if_needed("ddlFromMonth", filters.from_month) or (available.get("fromMonth") or {}).get("value")

        eff_to_yr = filters.to_year
        if filters.use_latest_to_date and available.get("toYear"):
            yr_opts = [int(o["value"]) for o in available["toYear"]["options"] if str(o["value"]).isdigit()]
            if yr_opts:
                eff_to_yr = str(max(yr_opts))
        eff_to_yr = await _select_if_needed("ddlToYear", eff_to_yr) or (available.get("toYear") or {}).get("value")
        eff_to_mo = await _select_if_needed("ddlToMonth", filters.to_month) or (available.get("toMonth") or {}).get("value")

        return {
            "state_id": eff_state,
            "district_id": eff_dist,
            "mp_constituency_id": eff_mp,
            "scheme": eff_scheme,
            "from_year": eff_from_yr,
            "from_month": eff_from_mo,
            "to_year": eff_to_yr,
            "to_month": eff_to_mo,
        }
