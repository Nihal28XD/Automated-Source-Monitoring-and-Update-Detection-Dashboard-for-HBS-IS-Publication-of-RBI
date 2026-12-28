"""Reusable Interactive Report Viewer & Export Acquisition Adapter.

Supports dynamic SPA dashboards, nested category navigation, new-tab / popup
report viewers (including SAP BusinessObjects / OpenDocument WebiView.do),
and automated Export-button artifact capture (XLSX, CSV, PDF) across all tables.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from scrapers.adapters.base_adapter import (
    BaseDiscoveryAdapter,
    DiscoveryResult,
)
from scrapers.discovery import PublicationFamilyMatcher, parse_period_and_years
from scrapers.publication_listing_scraper import validate_document_artifact
from utils.helpers import (
    calculate_sha256,
    collapse_whitespace,
    sanitize_text,
)
from utils.security import validate_safe_url

logger = logging.getLogger(__name__)

# Preferred export format order for tabular report viewers
PREFERRED_EXPORT_ORDER = ("XLSX", "CSV", "PDF")


class ReportViewerExportHelper:
    """Shared helper for detecting report viewers, export controls, and capturing downloads."""

    @staticmethod
    def is_report_viewer_url(url: str) -> bool:
        u = (url or "").lower()
        return any(
            marker in u
            for marker in (
                "opendocument.jsp",
                "webiview.do",
                "/boe/",
                "analyticalreporting",
                "/reportviewer",
                "/viewer/",
            )
        )

    @staticmethod
    def detect_viewer_frame(page: Any) -> Optional[Any]:
        """Return the child frame hosting the report viewer (e.g. WebiView.do) or main frame if it has export controls."""
        if not page or page.is_closed():
            return None
        try:
            frames = list(getattr(page, "frames", []) or [])
        except Exception:
            frames = []

        # 1. Prefer known viewer iframes (SAP WebI, analytical reporting, embedded viewers)
        for fr in frames:
            fr_url = (getattr(fr, "url", "") or "").lower()
            if any(k in fr_url for k in ("webiview.do", "analyticalreporting", "reportviewer", "viewer")):
                return fr

        # 2. Check any non-main frame that exposes an export/download button
        main_fr = getattr(page, "main_frame", None)
        for fr in frames:
            if fr == main_fr:
                continue
            fr_url = (getattr(fr, "url", "") or "").lower()
            if not fr_url or fr_url.startswith(("about:", "javascript:")):
                continue
            if ReportViewerExportHelper.find_export_control(fr) is not None:
                return fr

        # 3. Fallback to main frame only if page itself is a report viewer URL
        if ReportViewerExportHelper.is_report_viewer_url(getattr(page, "url", "") or ""):
            if ReportViewerExportHelper.find_export_control(page) is not None:
                return main_fr or page
        return None

    @staticmethod
    def find_export_control(frame_or_page: Any) -> Optional[Dict[str, Any]]:
        """Semantically locate an Export or Download toolbar control inside a frame or page."""
        if not frame_or_page:
            return None
        js = """() => {
            const candidates = Array.from(document.querySelectorAll(
                'button, [role="button"], a[role="menuitem"], [title], [aria-label]'
            ));
            for (const el of candidates) {
                if (el.tagName === 'IMG') continue;
                const anc = el.closest ? el.closest('a[href]') : null;
                const ancHref = anc ? (anc.getAttribute('href') || '').toLowerCase() : '';
                if (ancHref.includes('play.google.com') || ancHref.includes('apps.apple.com')) continue;
                const title = (el.getAttribute('title') || '').trim();
                const aria = (el.getAttribute('aria-label') || '').trim();
                const text = (el.innerText || el.textContent || '').trim();
                const combined = (title + ' ' + aria + ' ' + text).toLowerCase();
                if (!combined) continue;
                // Exclude non-export actions and app store badges
                if (combined.includes('cancel') || combined.includes('close') || combined.includes('refresh') || combined.includes('google play') || combined.includes('app store')) continue;
                if (/\\bexport\\b/i.test(combined) || /\\bdownload\\b/i.test(combined)) {
                    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : {width: 1, height: 1};
                    if (rect.width === 0 && rect.height === 0) continue;
                    return {
                        tag: el.tagName,
                        title,
                        aria,
                        text: text.slice(0, 80),
                        selector: title
                            ? `[title="${title.replace(/"/g, '\\\\"')}"]`
                            : (aria ? `[aria-label="${aria.replace(/"/g, '\\\\"')}"]` : null),
                    };
                }
            }
            return null;
        }"""
        try:
            return frame_or_page.evaluate(js)
        except Exception:
            return None

    @staticmethod
    def is_loading_overlay_visible(frame_or_page: Any) -> bool:
        """Return True if a SAP WebI / DBIE busy or loading overlay is currently visible."""
        js = """() => {
            const sels = [
                '.sapUiLocalBusyIndicator',
                '.sapMBusyDialog',
                '[aria-busy="true"]',
                '.loading-overlay',
                '.spinner-border'
            ];
            for (const sel of sels) {
                const els = document.querySelectorAll(sel);
                for (const el of els) {
                    const style = window.getComputedStyle(el);
                    if (style && style.display !== 'none' && style.visibility !== 'hidden' && style.opacity !== '0') {
                        const rect = el.getBoundingClientRect();
                        if (rect.width > 0 && rect.height > 0) return true;
                    }
                }
            }
            return false;
        }"""
        try:
            return bool(frame_or_page.evaluate(js))
        except Exception:
            return False

    @staticmethod
    def collect_viewer_diagnostics(page: Any, viewer_frame: Optional[Any] = None) -> Dict[str, Any]:
        """Collect safe UI diagnostics (title, toolbar text, loading state, controls) on readiness failure."""
        target = viewer_frame or page
        js = """() => {
            const title = (document.title || '').trim();
            const h = document.querySelector('h1, h2, .sapMTitle, .reportTitle');
            const heading = h ? (h.innerText || h.textContent || '').trim().slice(0, 160) : '';
            const btns = Array.from(document.querySelectorAll('button, [role="button"], a[title], [aria-label]'))
                .map(el => (el.getAttribute('aria-label') || el.getAttribute('title') || el.innerText || '').replace(/\\s+/g, ' ').trim())
                .filter(Boolean)
                .slice(0, 15);
            const busy = !!document.querySelector('.sapUiLocalBusyIndicator, .sapMBusyDialog, [aria-busy="true"]');
            return { title, heading, controls: btns, busy };
        }"""
        try:
            info = target.evaluate(js) or {}
        except Exception:
            info = {}
        return {
            "page_url": getattr(page, "url", "") if page else "",
            "title": info.get("title", ""),
            "heading": info.get("heading", ""),
            "busy": bool(info.get("busy", False)),
            "controls": info.get("controls", []),
        }

    @staticmethod
    def wait_for_viewer_ready_with_status(
        page: Any, timeout_seconds: float = 35.0
    ) -> Tuple[Optional[Any], Optional[str]]:
        """Bounded poll returning (viewer_frame, failure_status_if_none) distinguishing VIEWER_NOT_READY vs EXPORT_CONTROL_NOT_READY."""
        deadline = time.monotonic() + timeout_seconds
        saw_viewer_frame = False
        while time.monotonic() < deadline:
            if not page or page.is_closed():
                return None, "VIEWER_NOT_READY"
            viewer_fr = ReportViewerExportHelper.detect_viewer_frame(page)
            if viewer_fr is not None:
                saw_viewer_frame = True
                if not ReportViewerExportHelper.is_loading_overlay_visible(viewer_fr):
                    ctrl = ReportViewerExportHelper.find_export_control(viewer_fr)
                    if ctrl is not None:
                        try:
                            sel = ctrl.get("selector")
                            loc = viewer_fr.locator(sel).first if sel else None
                            if loc is not None and not loc.is_disabled(timeout=500):
                                return viewer_fr, None
                        except Exception:
                            return viewer_fr, None
            try:
                page.wait_for_timeout(600)
            except Exception:
                break
        return None, ("EXPORT_CONTROL_NOT_READY" if saw_viewer_frame else "VIEWER_NOT_READY")

    @staticmethod
    def wait_for_viewer_ready(page: Any, timeout_seconds: float = 35.0) -> Optional[Any]:
        """Bounded poll waiting for a report viewer frame, no busy overlay, and enabled Export control."""
        fr, _ = ReportViewerExportHelper.wait_for_viewer_ready_with_status(page, timeout_seconds=timeout_seconds)
        return fr

    @staticmethod
    def discover_export_formats(frame_or_page: Any) -> List[str]:
        """Inspect open export dialog/menu options and normalize available formats."""
        js = """() => {
            const opts = Array.from(document.querySelectorAll(
                '[role="dialog"] [role="option"], [role="dialog"] li, [role="menu"] [role="menuitem"], .sapMDialog li, .sapMPopover li, select option'
            ));
            return opts.map(el => (el.innerText || el.textContent || '').trim()).filter(Boolean);
        }"""
        try:
            raw_opts = frame_or_page.evaluate(js) or []
        except Exception:
            raw_opts = []

        found: List[str] = []
        for opt in raw_opts:
            low = opt.lower()
            if "excel" in low or "xlsx" in low:
                if "XLSX" not in found:
                    found.append("XLSX")
            elif "csv" in low:
                if "CSV" not in found:
                    found.append("CSV")
            elif "pdf" in low:
                if "PDF" not in found:
                    found.append("PDF")
        return found

    @staticmethod
    def select_preferred_format(available_formats: List[str], preferred_format: Optional[str] = None) -> str:
        """Choose XLSX > CSV > PDF unless a specific supported format is explicitly requested."""
        pref = (preferred_format or "").upper().strip()
        if pref in ("XLSX", "CSV", "PDF") and (not available_formats or pref in available_formats):
            return pref
        for fmt in PREFERRED_EXPORT_ORDER:
            if fmt in available_formats:
                return fmt
        return available_formats[0] if available_formats else (pref or "XLSX")

    @staticmethod
    def inspect_and_select_latest_period_filter(viewer_frame: Any, page: Any) -> Optional[str]:
        """Inspect viewer <select> period/year filters and select the maximum available period if older is selected."""
        if not viewer_frame:
            return None
        try:
            from services.artifact_validation_service import parse_period_token

            selects = viewer_frame.evaluate("""() => {
                return Array.from(document.querySelectorAll('select')).map((s, idx) => ({
                    idx,
                    id: s.id || '',
                    name: s.name || '',
                    aria: s.getAttribute('aria-label') || '',
                    value: s.value,
                    options: Array.from(s.options).map(o => ({
                        value: o.value,
                        text: (o.text || '').trim(),
                        selected: o.selected
                    }))
                }));
            }""") or []

            for sel in selects:
                meta = f"{sel.get('id','')} {sel.get('name','')} {sel.get('aria','')}".lower()
                opts = sel.get("options") or []
                parsed_opts: List[Tuple[Tuple[int, int, str], str]] = []
                for o in opts:
                    pt = parse_period_token(o.get("text") or o.get("value"))
                    if pt is not None:
                        parsed_opts.append((pt, o.get("value")))
                if not parsed_opts and not any(k in meta for k in ("year", "period", "month", "date", "quarter")):
                    continue
                if len(parsed_opts) < 2:
                    continue
                parsed_opts.sort(key=lambda x: (x[0][0], x[0][1]))
                max_pt, max_val = parsed_opts[-1]
                cur_val = sel.get("value")
                if max_val and cur_val != max_val:
                    loc = viewer_frame.locator("select").nth(sel["idx"])
                    loc.select_option(max_val)
                    try:
                        page.wait_for_timeout(1500)
                    except Exception:
                        pass
                    return max_pt[2]
        except Exception:
            pass
        return None

    @staticmethod
    def execute_export_and_capture(
        page: Any,
        viewer_frame: Any,
        preferred_format: Optional[str] = None,
        timeout_ms: int = 30000,
    ) -> Dict[str, Any]:
        """Click Export control, handle format dialog if present, and capture downloaded bytes in memory."""
        ctrl = ReportViewerExportHelper.find_export_control(viewer_frame)
        if not ctrl:
            return {"success": False, "error": "EXPORT_CONTROL_NOT_FOUND"}

        try:
            if ctrl.get("selector"):
                btn = viewer_frame.locator(ctrl["selector"]).first
            elif ctrl.get("text"):
                btn = viewer_frame.locator("button, [role='button'], a", has_text=ctrl["text"]).first
            else:
                return {"success": False, "error": "EXPORT_SELECTOR_UNAVAILABLE"}

            # Capture XHR/fetch binary export responses if the viewer streams bytes directly
            captured_resp: Dict[str, Any] = {}

            def _on_export_resp(resp: Any) -> None:
                try:
                    ct = (resp.headers.get("content-type") or "").lower()
                    cd = (resp.headers.get("content-disposition") or "").lower()
                    is_bin = any(k in ct for k in ("spreadsheetml", "ms-excel", "text/csv", "application/pdf")) or (
                        "attachment" in cd and "html" not in ct and "json" not in ct
                    )
                    if is_bin and resp.status == 200 and not captured_resp.get("raw_bytes"):
                        b = resp.body()
                        if b:
                            captured_resp["raw_bytes"] = b
                            captured_resp["url"] = resp.url
                            captured_resp["content_type"] = ct
                            m_fn = re.search(r'filename="?([^";]+)"?', cd, re.IGNORECASE)
                            if m_fn:
                                captured_resp["filename"] = m_fn.group(1).strip()
                except Exception:
                    pass

            try:
                page.on("response", _on_export_resp)
            except Exception:
                pass

            try:
                # Wait briefly if the Export button is still disabled during initial report refresh
                for _ in range(10):
                    try:
                        if btn.is_visible() and btn.is_enabled():
                            break
                    except Exception:
                        pass
                    try:
                        viewer_frame.wait_for_timeout(400)
                    except Exception:
                        break

                # Some buttons trigger download directly; others open a format dialog.
                direct_download = None
                try:
                    with page.expect_download(timeout=3500) as dl_ctx:
                        try:
                            btn.click(timeout=5000)
                        except Exception as click_exc:
                            if "ERR_ABORTED" not in str(click_exc):
                                raise
                    direct_download = dl_ctx.value
                except Exception:
                    direct_download = None

                if direct_download is None and not captured_resp.get("raw_bytes"):
                    # Wait for format dialog/menu to render
                    try:
                        viewer_frame.wait_for_selector(
                            "[role='dialog'], .sapMDialog, [role='menu'], .sapMPopover",
                            timeout=4000,
                        )
                    except Exception:
                        # Retry click once if initial click occurred during viewer settle
                        try:
                            btn.click(timeout=3000)
                            viewer_frame.wait_for_selector(
                                "[role='dialog'], .sapMDialog, [role='menu'], .sapMPopover",
                                timeout=4000,
                            )
                        except Exception:
                            pass
                    avail = ReportViewerExportHelper.discover_export_formats(viewer_frame)
                    chosen_fmt = ReportViewerExportHelper.select_preferred_format(avail, preferred_format)
                    opt_label = "Excel" if chosen_fmt == "XLSX" else chosen_fmt

                    try:
                        opt_loc = viewer_frame.locator(
                            "[role='dialog'] [role='option'], [role='dialog'] li, [role='menu'] [role='menuitem'], .sapMDialog li",
                            has_text=opt_label,
                        ).first
                        if opt_loc.count() > 0:
                            opt_loc.click(timeout=3000)
                    except Exception:
                        pass

                    # Locate confirm Export button inside dialog
                    confirm_loc = viewer_frame.locator("[role='dialog'] button, .sapMDialog button", has_text="Export").first
                    if confirm_loc.count() == 0:
                        confirm_loc = viewer_frame.locator("[role='dialog'] button, .sapMDialog button", has_text="OK").first
                    if confirm_loc.count() == 0:
                        return {"success": False, "error": "EXPORT_CONFIRM_BUTTON_NOT_FOUND", "available_formats": avail}

                    try:
                        with page.expect_download(timeout=timeout_ms) as dl_ctx:
                            try:
                                confirm_loc.click(timeout=5000)
                            except Exception as click_exc:
                                if "ERR_ABORTED" not in str(click_exc):
                                    raise
                        direct_download = dl_ctx.value
                    except Exception as dl_wait_exc:
                        if not captured_resp.get("raw_bytes"):
                            return {"success": False, "error": f"DOWNLOAD_FAILED: {dl_wait_exc}"}

                raw_bytes: Optional[bytes] = None
                fn = "exported_report.xlsx"
                dl_url = ""
                dl_mech = "PLAYWRIGHT_DOWNLOAD_EVENT"
                ct_val = ""

                if direct_download is not None:
                    fn = getattr(direct_download, "suggested_filename", None) or fn
                    dl_url = getattr(direct_download, "url", None) or ""
                    ct_val = captured_resp.get("content_type") or ""
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        tmp_path = os.path.join(tmp_dir, os.path.basename(fn) or "export.bin")
                        direct_download.save_as(tmp_path)
                        with open(tmp_path, "rb") as fh:
                            raw_bytes = fh.read()
                elif captured_resp.get("raw_bytes"):
                    raw_bytes = captured_resp["raw_bytes"]
                    fn = captured_resp.get("filename") or fn
                    dl_url = captured_resp.get("url") or ""
                    ct_val = captured_resp.get("content_type") or ""
                    dl_mech = "XHR_EXPORT_RESPONSE"

                if not raw_bytes or len(raw_bytes) == 0:
                    # Fallback: inspect if viewer generated an in-page blob: download link
                    try:
                        blob_res = viewer_frame.evaluate("""async () => {
                            const a = document.querySelector('a[download][href^="blob:"], a[href^="blob:"]');
                            if (!a) return null;
                            const resp = await fetch(a.href);
                            const buf = await resp.arrayBuffer();
                            return {
                                name: a.getAttribute('download') || 'exported_report.xlsx',
                                type: resp.headers.get('content-type') || '',
                                bytes: Array.from(new Uint8Array(buf))
                            };
                        }""")
                        if blob_res and blob_res.get("bytes"):
                            raw_bytes = bytes(blob_res["bytes"])
                            fn = blob_res.get("name") or fn
                            ct_val = blob_res.get("type") or ct_val
                            dl_mech = "BROWSER_BLOB_EXPORT"
                    except Exception:
                        pass

                if not raw_bytes or len(raw_bytes) == 0:
                    return {"success": False, "error": "EMPTY_EXPORT_DOWNLOAD"}

                is_valid, art_type, val_err = validate_document_artifact(raw_bytes, mime_type=ct_val, filename=fn)
                if not is_valid:
                    return {
                        "success": False,
                        "error": val_err or "Downloaded export failed artifact validation.",
                        "filename": fn,
                        "file_size": len(raw_bytes),
                    }

                if not ct_val:
                    art_u = (art_type or "").upper()
                    ct_val = (
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                        if art_u == "XLSX"
                        else "application/vnd.ms-excel"
                        if art_u == "XLS"
                        else "text/csv"
                        if art_u == "CSV"
                        else "application/pdf"
                        if art_u == "PDF"
                        else ""
                    )

                sha = calculate_sha256(raw_bytes)
                return {
                    "success": True,
                    "filename": fn,
                    "download_url": dl_url,
                    "download_mechanism": dl_mech,
                    "content_type": ct_val,
                    "artifact_type": art_type,
                    "file_size": len(raw_bytes),
                    "sha256": sha,
                    "raw_bytes": raw_bytes,
                }
            finally:
                try:
                    page.remove_listener("response", _on_export_resp)
                except Exception:
                    pass
        except Exception as exc:
            return {"success": False, "error": f"EXPORT_EXECUTION_FAILED: {exc}"}


class InteractiveReportViewerAdapter(BaseDiscoveryAdapter):
    """Reusable discovery adapter for interactive report-viewer portals (e.g., RBI DBIE / SAP WebI)."""

    discovery_method = "REPORT_VIEWER"

    @classmethod
    def can_handle(cls, url_or_source: Any) -> bool:
        if isinstance(url_or_source, str):
            u = url_or_source.lower()
            return any(
                k in u
                for k in (
                    "data.rbi.org.in/dbie",
                    "data.rbi.org.in/boe",
                    "opendocument.jsp",
                    "webiview.do",
                )
            )
        src_url = (
            getattr(url_or_source, "monitoring_endpoint_url", None)
            or getattr(url_or_source, "source_url", None)
            or getattr(url_or_source, "website_url", None)
            or ""
        ).lower()
        org = (getattr(url_or_source, "organization", None) or "").lower()
        access_m = str(getattr(url_or_source, "access_method", None) or "").upper()
        return (
            "dbie" in org
            or "data.rbi.org.in/dbie" in src_url
            or "opendocument.jsp" in src_url
            or "REPORT_VIEWER" in access_m
        )

    @staticmethod
    def _normalize_dbie_label(text: str) -> str:
        """Normalize spacing around slashes, dashes, and parentheses for DBIE label matching."""
        t = collapse_whitespace(text or "")
        t = re.sub(r"\s*/\s*", "/", t)
        t = re.sub(r"\s*[–—-]\s*", " - ", t)
        t = re.sub(r"\)\s*-\s*", ") - ", t)
        return collapse_whitespace(t)

    @staticmethod
    def _extract_table_number_token(text: str) -> Optional[str]:
        """Extract explicit table number like '2.3' from 'Table No. 2.3 - ...' or 'Table 2.3'."""
        m = re.search(r"\btable\s*(?:no\.?)?\s*(\d+(?:\.\d+)+)\b", text or "", re.IGNORECASE)
        return m.group(1) if m else None

    def _navigate_category_menu(self, page: Any, section_path: str) -> bool:
        """Attempt semantic menu navigation for sections like 'Basic Statistical Return (BSR)-2 -> Section 2: Deposits'."""
        parts = [p.strip() for p in re.split(r"->|>|\||/", section_path or "") if p.strip()]
        navigated = False
        for part in parts[:5]:
            norm_part = self._normalize_dbie_label(part).lower()
            try:
                candidates = page.eval_on_selector_all(
                    "span.repNameLink, nav a, header a, .nav a, .menu a, a, button, [role='link']",
                    """els => els.map(e => ({
                        text: (e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim()
                    })).filter(x => x.text && x.text.length >= 2 && x.text.length <= 240)"""
                ) or []
            except Exception:
                candidates = []
            matched_raw = None
            for c in candidates:
                c_txt = c.get("text") or ""
                norm_c = self._normalize_dbie_label(c_txt).lower()
                if norm_part == norm_c or norm_part in norm_c or norm_c in norm_part:
                    matched_raw = c_txt
                    break
            if matched_raw:
                try:
                    loc = page.locator("span.repNameLink, nav a, header a, .nav a, .menu a, a, button, [role='link']", has_text=matched_raw).first
                    if loc.count() > 0 and loc.is_visible():
                        loc.click(timeout=3500)
                        page.wait_for_timeout(1800)
                        navigated = True
                except Exception:
                    continue
        return navigated

    def _navigate_dbie_hierarchy_step(
        self,
        page: Any,
        target_title: str,
        table_name: str,
        keywords: str,
        visited_labels: set,
    ) -> Optional[str]:
        """Select the best intermediate DBIE report/section folder on the current SPA view."""
        has_rep_links = False
        try:
            has_rep_links = page.locator("span.repNameLink").count() > 0
            if not has_rep_links and page.locator("table a").count() == 0:
                page.locator("span.repNameLink").first.wait_for(state="visible", timeout=8000)
                has_rep_links = page.locator("span.repNameLink").count() > 0
        except Exception:
            pass
        if not has_rep_links and "data.rbi.org.in/dbie" in (getattr(page, "url", "") or "").lower():
            return None
        sel_query = "span.repNameLink" if has_rep_links else "table a, [role='link']"
        try:
            items = page.eval_on_selector_all(
                sel_query,
                """els => els.map(e => {
                    const anc = e.closest ? e.closest('a[href]') : null;
                    const href = (e.getAttribute('href') || (anc && anc.getAttribute('href')) || '').trim().toLowerCase();
                    const curDomain = (window.location.hostname || '').split('.').slice(-2).join('.').toLowerCase();
                    if (href && (href.startsWith('http://') || href.startsWith('https://')) && curDomain && !href.includes(curDomain)) {
                        return null;
                    }
                    return {
                        text: (e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim()
                    };
                }).filter(x => x && x.text && x.text.length >= 3 && x.text.length <= 240)"""
            ) or []
        except Exception:
            items = []

        seen = set()
        unique_texts: List[str] = []
        for it in items:
            t = it.get("text") or ""
            if t and t not in seen and t not in visited_labels:
                seen.add(t)
                unique_texts.append(t)

        if not unique_texts:
            return None

        req_tbl_num = self._extract_table_number_token(f"{target_title} {keywords}")
        req_section_num = req_tbl_num.split(".")[0] if req_tbl_num and "." in req_tbl_num else None

        ctx_blob = self._normalize_dbie_label(f"{unquote(self.target_url or '')} {target_title} {keywords}").lower()
        ctx_tokens = {
            w for w in re.split(r"[^a-z0-9]+", ctx_blob)
            if len(w) >= 3 and w not in {"the", "and", "for", "with", "from", "table", "data", "report", "reports", "annual"}
        }

        best_label: Optional[str] = None
        best_score = 0.0
        for label in unique_texts:
            norm_lbl = self._normalize_dbie_label(label).lower()
            # Skip generic portal links or leaf table items from other numbers
            if any(skip in norm_lbl for skip in ("skip to main", "subscribe", "contact us", "feedback", "faq", "sitemap", "disclaimer", "privacy", "youtube")):
                continue
            item_tbl_num = self._extract_table_number_token(norm_lbl)
            if item_tbl_num:
                continue  # Leaf table nodes are handled by _select_matching_report

            score = 0.0
            # Match implied section number (e.g. Table 2.3 -> Section 2)
            if req_section_num and re.search(rf"\bsection\s*{re.escape(req_section_num)}\b", norm_lbl):
                score += 5.0
            elif re.search(r"\bsection\s*\d+\b", norm_lbl) and req_section_num:
                score -= 2.0

            lbl_tokens = {w for w in re.split(r"[^a-z0-9]+", norm_lbl) if len(w) >= 3}
            overlap = len(lbl_tokens & ctx_tokens)
            score += overlap * 0.8

            # Deprioritize 'Historical Data' / 'Time Series' unless explicitly requested
            if ("historical" in norm_lbl and "historical" not in ctx_blob) or ("time series" in norm_lbl and "time series" not in ctx_blob):
                score -= 1.5
            if "notes on tables" in norm_lbl:
                score -= 3.0

            if score > best_score:
                best_score = score
                best_label = label

        if best_label and best_score >= 0.8:
            try:
                loc = page.locator(sel_query, has_text=best_label).first
                if loc.count() > 0 and loc.is_visible():
                    visited_labels.add(best_label)
                    loc.click(timeout=4000)
                    page.wait_for_timeout(2000)
                    return best_label
            except Exception:
                return None
        return None

    def _select_matching_report(self, page: Any, target_title: str) -> Tuple[Optional[str], Optional[str]]:
        """Find and click the report row matching target_title; return (selected_title, advertised_latest_period)."""
        try:
            try:
                has_rep = int(page.locator("span.repNameLink").count()) > 0
            except Exception:
                has_rep = False
            if not has_rep and "data.rbi.org.in/dbie" in (getattr(page, "url", "") or "").lower():
                try:
                    page.locator("span.repNameLink, table a").first.wait_for(state="visible", timeout=5000)
                    has_rep = int(page.locator("span.repNameLink").count()) > 0
                except Exception:
                    pass
            rep_sel = "span.repNameLink, table a" if has_rep else "table a, a:not([href]), a[href], button, [role='link']"
            items = page.eval_on_selector_all(
                rep_sel,
                """els => els.map(e => {
                    const anc = e.closest ? e.closest('a[href]') : null;
                    const href = (e.getAttribute('href') || (anc && anc.getAttribute('href')) || '').trim().toLowerCase();
                    const curDomain = (window.location.hostname || '').split('.').slice(-2).join('.').toLowerCase();
                    if (href && (href.startsWith('http://') || href.startsWith('https://')) && curDomain && !href.includes(curDomain)) {
                        return null;
                    }
                    const tr = e.closest('tr, [role="row"]');
                    const cells = tr ? Array.from(tr.querySelectorAll('td, [role="cell"]')).map(c => (c.innerText || '').trim()) : [];
                    return {
                        text: (e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim(),
                        tag: e.tagName,
                        cells: cells.slice(0, 8)
                    };
                }).filter(x => x && x.text && x.text.length >= 4 && x.text.length <= 240).slice(0, 160)"""
            ) or []
        except Exception:
            rep_sel = "span.repNameLink, a, button, [role='link']"
            items = []

        keywords = (getattr(self.hbs_table, "publication_keywords", None) or "").strip()
        req_tbl_num = self._extract_table_number_token(f"{target_title} {keywords}")
        norm_target = self._normalize_dbie_label(target_title)
        norm_target_low = norm_target.lower()
        self._ambiguous_candidates: List[str] = []

        scored_candidates: List[Tuple[float, str, List[str]]] = []
        for item in items:
            txt = (item.get("text") or "").strip()
            if not txt:
                continue
            norm_txt = self._normalize_dbie_label(txt)
            norm_txt_low = norm_txt.lower()
            cand_tbl_num = self._extract_table_number_token(norm_txt)
            # If target specifies an explicit table number (e.g. 2.3), require the candidate to carry that table number
            # so intermediate DBIE folders (which lack a table number) are not prematurely selected as leaf reports.
            if req_tbl_num and cand_tbl_num != req_tbl_num:
                continue
            # Reject distinct CPI/price sub-series unless explicitly requested in target
            series_mismatch = False
            for sub_kw in ("agricultural labourer", "industrial workers", "rural labourer", "house price", "wholesale price", "gold and silver", "wage rates"):
                if (sub_kw in norm_txt_low and sub_kw not in norm_target_low) or (sub_kw in norm_target_low and sub_kw not in norm_txt_low):
                    series_mismatch = True
                    break
            if series_mismatch:
                continue
            m = PublicationFamilyMatcher.match_candidate(norm_target, norm_txt, self.target_url)
            score = m.confidence_score if m.is_match else 0.0
            if req_tbl_num and cand_tbl_num == req_tbl_num:
                score = max(score, 0.92 if m.is_match else 0.85)
            if score > 0.0:
                scored_candidates.append((score, txt, item.get("cells") or []))

        if not scored_candidates:
            return None, None

        scored_candidates.sort(key=lambda x: x[0], reverse=True)
        if (
            len(scored_candidates) >= 2
            and scored_candidates[1][0] >= 0.85
            and (scored_candidates[0][0] - scored_candidates[1][0]) < 0.05
            and scored_candidates[0][1] != scored_candidates[1][1]
        ):
            self._ambiguous_candidates = [scored_candidates[0][1], scored_candidates[1][1]]
            return None, None

        _, best_text, best_cells = scored_candidates[0]

        # Extract the latest advertised period from the row's cells (e.g. From: 31-Jan-2011 | To: 31-Oct-2026)
        advertised_latest: Optional[str] = None
        try:
            from services.artifact_validation_service import parse_period_token
            row_periods = []
            for cell in best_cells:
                pt = parse_period_token(cell)
                if pt is not None:
                    row_periods.append(pt)
            if row_periods:
                row_periods.sort(key=lambda x: (x[0], x[1]))
                advertised_latest = row_periods[-1][2]
        except Exception:
            pass

        loc = page.locator(rep_sel, has_text=best_text).first
        try:
            loc.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        try:
            loc.click(timeout=6000)
        except Exception as click_err:
            if "intercepts pointer events" in str(click_err) or "modal" in str(click_err).lower():
                self._dismiss_dbie_modal_if_present(page)
                loc.click(timeout=6000)
            else:
                raise
        return best_text, advertised_latest

    @staticmethod
    def _dismiss_dbie_modal_if_present(page: Any) -> bool:
        """Dismiss any blocking DBIE modal overlay (e.g. 'Subscribe to DBIE Reports' app-modal)."""
        try:
            for sel in (
                "app-modal button.close",
                "app-modal button:has-text('×')",
                "app-modal button:has-text('x')",
                ".modal.show button.close",
                ".modal.show [aria-label='Close']",
                ".modal-header button",
            ):
                btn = page.locator(sel).first
                if btn.count() > 0 and btn.is_visible():
                    btn.click(timeout=2000)
                    page.wait_for_timeout(400)
                    return True
            if page.locator(".modal-backdrop.show, app-modal .modal.show").count() > 0:
                page.keyboard.press("Escape")
                page.wait_for_timeout(400)
                return True
        except Exception:
            pass
        return False

    def discover(self) -> DiscoveryResult:
        """Navigate dashboard -> select report -> capture new tab/viewer -> export artifact -> hash."""
        url = self.target_url
        is_safe, sec_err = validate_safe_url(url, resolve_dns=True)
        if not is_safe:
            self.diagnostics.failure_reason = f"SSRF check rejected URL: {sec_err}"
            return DiscoveryResult(
                success=False,
                status="ERROR",
                diagnostics=self.diagnostics,
                remarks=self.diagnostics.failure_reason,
                discovery_method=self.discovery_method,
            )

        target_title = (
            getattr(self.hbs_table, "publication_target", None)
            or getattr(self.hbs_table, "publication_title", None)
            or getattr(self.hbs_table, "publication_name", None)
            or ""
        ).strip()
        section_path = (getattr(self.hbs_table, "publication_section", None) or "").strip()
        if "rbi.org.in/dbie" in (url or "").lower() and "udise" in section_path.lower():
            section_path = ""

        if not target_title:
            self.diagnostics.failure_reason = "Target publication title is required for report-viewer discovery."
            return DiscoveryResult(
                success=False,
                status="TARGET_NOT_FOUND",
                diagnostics=self.diagnostics,
                remarks=self.diagnostics.failure_reason,
                discovery_method=self.discovery_method,
            )

        try:
            from services.browser_manager import ensure_windows_proactor_loop, get_browser_manager
            ensure_windows_proactor_loop()
            bm = get_browser_manager()
        except Exception as bm_err:
            self.diagnostics.failure_reason = f"BROWSER_LAUNCH_FAILURE: {bm_err}"
            return DiscoveryResult(
                success=False,
                status="BROWSER_REQUIRED",
                diagnostics=self.diagnostics,
                remarks=self.diagnostics.failure_reason,
                discovery_method=self.discovery_method,
            )

        opened_pages: List[Any] = []
        ctx = None
        _on_new_page = lambda np: opened_pages.append(np)
        try:
            with bm.page_session(url) as session_obj:
                page = session_obj[0] if isinstance(session_obj, (tuple, list)) else session_obj
                ctx = getattr(page, "context", None)
                if ctx is not None:
                    ctx.on("page", _on_new_page)

                self.diagnostics.record_request(url, method="GET", status_code=200)
                import time as _time
                stage_timings_ms: Dict[str, int] = {}
                acquisition_stages: List[Dict[str, Any]] = []
                t_start_all = _time.perf_counter()

                def _rec_stage(step: str, status: str, detail: str = "") -> None:
                    acquisition_stages.append({
                        "step": step,
                        "status": status,
                        "elapsed_ms": int((_time.perf_counter() - t_start_all) * 1000),
                        "detail": detail,
                    })

                _rec_stage("browser_launched", "PASS")
                _rec_stage("browser_mode", "PASS", f"headless={getattr(getattr(page, 'context', None), 'browser', None) is not None}")

                t_nav0 = _time.perf_counter()
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                stage_timings_ms["page_navigation_ms"] = int((_time.perf_counter() - t_nav0) * 1000)
                _rec_stage("initial_url_opened", "PASS", url)
                _rec_stage("main_page_loaded", "PASS")
                t_ready0 = _time.perf_counter()
                try:
                    page.locator("span.repNameLink, table a, [role='link']").first.wait_for(state="visible", timeout=15000)
                    _rec_stage("publication_listing_detected", "PASS")
                except Exception as list_exc:
                    _rec_stage("publication_listing_detected", "WARN", str(list_exc)[:120])
                    try:
                        page.wait_for_load_state("networkidle", timeout=12000)
                    except Exception:
                        pass
                page.wait_for_timeout(800)
                self._dismiss_dbie_modal_if_present(page)
                stage_timings_ms["page_readiness_ms"] = int((_time.perf_counter() - t_ready0) * 1000)
                self.diagnostics.pages_examined += 1

                t_insp0 = _time.perf_counter()
                tbl_name_str = (getattr(self.hbs_table, "table_name", None) or "").strip()
                kw_str = (getattr(self.hbs_table, "publication_keywords", None) or "").strip()

                # Navigate DBIE / report-viewer hierarchy (up to 4 levels) until target report/table is selected
                nav_path: List[str] = []
                selected_report, advertised_latest = self._select_matching_report(page, target_title)
                if not selected_report and section_path:
                    self._navigate_category_menu(page, section_path)
                    nav_path.append(section_path)
                    selected_report, advertised_latest = self._select_matching_report(page, target_title)

                visited_labels: set = set()
                for _depth in range(6):
                    if selected_report:
                        break
                    clicked_node = self._navigate_dbie_hierarchy_step(
                        page=page,
                        target_title=target_title,
                        table_name=tbl_name_str,
                        keywords=kw_str,
                        visited_labels=visited_labels,
                    )
                    if not clicked_node:
                        break
                    nav_path.append(str(clicked_node))
                    self.diagnostics.pages_examined += 1
                    selected_report, advertised_latest = self._select_matching_report(page, target_title)
                stage_timings_ms["interactive_inspection_ms"] = int((_time.perf_counter() - t_insp0) * 1000)

                if not selected_report:
                    _rec_stage("matching_publication_found", "FAIL", f"No match for '{target_title}'")
                    if getattr(self, "_ambiguous_candidates", None):
                        amb_str = ", ".join(self._ambiguous_candidates[:4])
                        self.diagnostics.failure_reason = (
                            f"NEEDS_REVIEW: Multiple plausible publications matched '{target_title}': {amb_str}"
                        )
                        return DiscoveryResult(
                            success=False,
                            status="NEEDS_REVIEW",
                            diagnostics=self.diagnostics,
                            remarks=self.diagnostics.failure_reason,
                            discovery_method=self.discovery_method,
                        )
                    self.diagnostics.failure_reason = f"Could not locate report '{target_title}' on {url}"
                    return DiscoveryResult(
                        success=False,
                        status="TARGET_NOT_FOUND",
                        diagnostics=self.diagnostics,
                        remarks=self.diagnostics.failure_reason,
                        discovery_method=self.discovery_method,
                    )

                _rec_stage("matching_publication_found", "PASS", selected_report)
                _rec_stage("publication_clicked", "PASS", selected_report)

                # Wait for new tab/popup or in-page viewer
                t_view0 = _time.perf_counter()
                viewer_page = page
                for _step in range(28):
                    if opened_pages:
                        viewer_page = opened_pages[-1]
                        break
                    if _step >= 6 and ReportViewerExportHelper.detect_viewer_frame(page) is not None:
                        viewer_page = page
                        break
                    page.wait_for_timeout(350)

                _rec_stage("popup_or_new_tab_opened", "PASS" if opened_pages else "SKIPPED", f"pages={len(opened_pages)}")
                _rec_stage("viewer_page_identified", "PASS", getattr(viewer_page, "url", "")[:160])

                self.diagnostics.pages_examined += 1
                viewer_frame = ReportViewerExportHelper.wait_for_viewer_ready(viewer_page, timeout_seconds=30.0)
                ready_err: Optional[str] = None
                if viewer_frame is None and opened_pages and opened_pages[-1] is not viewer_page:
                    viewer_page = opened_pages[-1]
                    viewer_frame, ready_err = ReportViewerExportHelper.wait_for_viewer_ready_with_status(viewer_page, timeout_seconds=15.0)
                if viewer_frame is None:
                    viewer_frame, ready_err = ReportViewerExportHelper.wait_for_viewer_ready_with_status(viewer_page, timeout_seconds=0.5)
                if viewer_frame is None:
                    # Bounded recovery: navigate back to configured URL and repeat selection once
                    try:
                        opened_before_retry = len(opened_pages)
                        page.goto(url, wait_until="domcontentloaded", timeout=25000)
                        page.locator("span.repNameLink, table a, [role='link']").first.wait_for(state="visible", timeout=15000)
                        sel_retry, _ = self._select_matching_report(page, target_title)
                        if sel_retry:
                            for _ in range(20):
                                if len(opened_pages) > opened_before_retry:
                                    viewer_page = opened_pages[-1]
                                    break
                                if ReportViewerExportHelper.detect_viewer_frame(page) is not None:
                                    viewer_page = page
                                    break
                                page.wait_for_timeout(350)
                            viewer_frame, ready_err = ReportViewerExportHelper.wait_for_viewer_ready_with_status(viewer_page, timeout_seconds=25.0)
                    except Exception:
                        pass
                stage_timings_ms["viewer_opening_ms"] = int((_time.perf_counter() - t_view0) * 1000)
                if viewer_frame is None:
                    _rec_stage("viewer_ready", "FAIL", ready_err or "VIEWER_NOT_READY")
                    v_diag = ReportViewerExportHelper.collect_viewer_diagnostics(viewer_page)
                    ctrl_summary = ", ".join(v_diag.get("controls", [])[:6]) or "none"
                    err_code = ready_err or "EXPORT_CONTROL_NOT_READY"
                    self.diagnostics.failure_reason = (
                        f"{err_code}: Report '{selected_report}' opened, but interactive report viewer "
                        f"did not become ready (busy={v_diag.get('busy')}, controls=[{ctrl_summary}])."
                    )
                    return DiscoveryResult(
                        success=False,
                        status=err_code,
                        diagnostics=self.diagnostics,
                        remarks=self.diagnostics.failure_reason,
                        discovery_method=self.discovery_method,
                    )

                _rec_stage("viewer_ready", "PASS")
                _rec_stage("export_control_discovered", "PASS")
                _rec_stage("export_control_enabled", "PASS")

                # Inspect report prompts/filters and select latest available period if applicable
                t_filt0 = _time.perf_counter()
                ReportViewerExportHelper.inspect_and_select_latest_period_filter(viewer_frame, viewer_page)
                stage_timings_ms["dropdown_filter_selection_ms"] = int((_time.perf_counter() - t_filt0) * 1000)

                # Execute Export (prefer XLSX > CSV > PDF) with one bounded retry on the same open session
                t_exp0 = _time.perf_counter()
                exp_res = ReportViewerExportHelper.execute_export_and_capture(
                    page=viewer_page,
                    viewer_frame=viewer_frame,
                    preferred_format="XLSX",
                    timeout_ms=30000,
                )
                if not exp_res.get("success"):
                    viewer_page.wait_for_timeout(1000)
                    exp_res = ReportViewerExportHelper.execute_export_and_capture(
                        page=viewer_page,
                        viewer_frame=viewer_frame,
                        preferred_format="XLSX",
                        timeout_ms=30000,
                    )
                stage_timings_ms["download_completion_ms"] = int((_time.perf_counter() - t_exp0) * 1000)
                _rec_stage("export_action_triggered", "PASS" if exp_res.get("success") else "FAIL", str(exp_res.get("error") or ""))
                if not exp_res.get("success"):
                    _rec_stage("download_or_blob_captured", "FAIL", str(exp_res.get("error") or "Export failed"))
                    err_txt = str(exp_res.get("error") or "Export failed")
                    self.diagnostics.failure_reason = err_txt
                    fail_st = "DOWNLOAD_FAILED" if "DOWNLOAD" in err_txt or "EMPTY_EXPORT" in err_txt else (
                        "INVALID_ARTIFACT" if "INVALID" in err_txt or "HTML" in err_txt else "EXPORT_CONTROL_NOT_READY"
                    )
                    return DiscoveryResult(
                        success=False,
                        status=fail_st,
                        diagnostics=self.diagnostics,
                        remarks=f"Report viewer export failed: {self.diagnostics.failure_reason}",
                        discovery_method=self.discovery_method,
                    )

                raw_bytes: bytes = exp_res["raw_bytes"]
                sha = exp_res["sha256"]
                art_type = exp_res["artifact_type"]
                fn = exp_res["filename"]
                viewer_url = getattr(viewer_page, "url", "") or url

                # Dataset-level completeness & reporting-period inspection (before accepting baseline)
                t_val0 = _time.perf_counter()
                from services.artifact_validation_service import ArtifactValidationService
                ds_info = ArtifactValidationService.inspect_tabular_dataset(
                    raw_bytes,
                    art_type,
                    expected_latest_period=advertised_latest,
                )
                stage_timings_ms["document_validation_ms"] = int((_time.perf_counter() - t_val0) * 1000)
                if not ds_info.is_complete:
                    self.diagnostics.failure_reason = ds_info.error or "INCOMPLETE_DATASET"
                    return DiscoveryResult(
                        success=False,
                        status="INCOMPLETE_DATASET",
                        diagnostics=self.diagnostics,
                        remarks=f"Exported dataset failed completeness validation: {self.diagnostics.failure_reason}",
                        discovery_method=self.discovery_method,
                    )

                # Prefer actual dataset max_period / latest_year over legacy filename base-year (e.g. Base 2010=100)
                rep_period, s_yr, e_yr = parse_period_and_years(f"{selected_report} {fn}", viewer_url)
                if ds_info.max_period:
                    rep_period = ds_info.max_period
                eff_year = ds_info.latest_year or e_yr or s_yr

                # Keep re-acquirable URL (never persist transient blob: or tokenized openDocument URLs)
                raw_dl_u = str(exp_res.get("download_url", "") or "")
                persisted_doc_url = url if (not raw_dl_u or raw_dl_u.startswith("blob:") or "token=" in raw_dl_u.lower()) else raw_dl_u
                from scrapers.generic_discovery_engine import sanitize_url_for_log
                safe_viewer_url = sanitize_url_for_log(viewer_url)

                canonical_sha = None
                if art_type == "XLSX":
                    try:
                        from services.excel_diff_service import ExcelDiffService
                        canonical_sha = ExcelDiffService.compute_canonical_content_hash(
                            raw_bytes,
                            reporting_period=rep_period,
                        )
                    except Exception:
                        canonical_sha = None

                _rec_stage("download_or_blob_captured", "PASS", exp_res.get("download_mechanism") or "PLAYWRIGHT_DOWNLOAD_EVENT")
                _rec_stage("file_size_and_signature", "PASS", f"{len(raw_bytes)} bytes ({art_type})")
                _rec_stage("passed_to_validation", "PASS")

                cand_dict = {
                    "id": f"cand_rv_{sha[:10]}",
                    "title": sanitize_text(selected_report),
                    "url": persisted_doc_url,
                    "document_url": persisted_doc_url,
                    "viewer_url": safe_viewer_url,
                    "file_name": fn,
                    "content_type": exp_res.get("content_type") or "",
                    "artifact_type": art_type,
                    "file_size": len(raw_bytes),
                    "file_hash": sha,
                    "content_hash": canonical_sha,
                    "http_status": 200,
                    "period": rep_period,
                    "publication_period": rep_period,
                    "year": eff_year,
                    "end_year": eff_year,
                    "dataset_inspection": ds_info.details,
                    "stage_timings_ms": stage_timings_ms,
                    "acquisition_stages": acquisition_stages,
                    "download_mechanism": exp_res.get("download_mechanism") or "PLAYWRIGHT_DOWNLOAD_EVENT",
                    "navigation_path": nav_path,
                    "confidence_score": 0.96,
                    "match_reason": (
                        f"Selected report '{selected_report}' and exported {art_type} "
                        f"({ds_info.total_data_rows} rows, periods {ds_info.min_period or 'N/A'}..{ds_info.max_period or 'N/A'})."
                    ),
                }
                self.diagnostics.candidates_found = 1
                self.diagnostics.selected_candidate = cand_dict
                self.diagnostics.resolved_document_url = persisted_doc_url
                self.diagnostics.candidate_titles = [selected_report]

                return DiscoveryResult(
                    success=True,
                    status="SUCCESS",
                    candidates=[cand_dict],
                    selected_candidate=cand_dict,
                    document_url=persisted_doc_url,
                    raw_content=raw_bytes,
                    diagnostics=self.diagnostics,
                    remarks=f"Exported {art_type} ({fn}, {len(raw_bytes)} bytes) from interactive report viewer.",
                    discovery_method=self.discovery_method,
                )
        except Exception as exc:
            self.diagnostics.failure_reason = str(exc)
            return DiscoveryResult(
                success=False,
                status="ERROR",
                diagnostics=self.diagnostics,
                remarks=f"Report viewer discovery failed: {exc}",
                discovery_method=self.discovery_method,
            )
        finally:
            if ctx is not None:
                try:
                    ctx.remove_listener("page", _on_new_page)
                except Exception:
                    pass
