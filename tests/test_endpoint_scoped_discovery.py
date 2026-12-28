"""Regression tests for Endpoint-First, Publication-Scoped Interactive Browser Discovery.

Covers all 10 required scenarios:
1. Target heading visible on configured endpoint with associated PDF link.
2. Target heading visible with associated Excel export.
3. Target heading visible but data loads through AJAX.
4. Target heading inside a dynamically rendered SPA container.
5. Multiple unrelated document links present alongside the correct target.
6. Correct target selected even when unrelated documents are easier to download.
7. Target heading exists but has no associated download control.
8. Target heading exists but its report viewer fails.
9. Multiple tables sharing one endpoint but having different publication titles.
10. A failed target acquisition never causes unrelated document substitution.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from services.endpoint_scoped_discovery import (
    EndpointScopedDiscoveryRunner,
    INVALID_ARTIFACT,
    TARGET_DOWNLOAD_FAILED,
    TARGET_HEADING_NOT_FOUND,
    TARGET_LINK_NOT_FOUND,
    TARGET_NAVIGATION_FAILED,
    TargetPublicationScope,
    build_scoped_cache_key,
    correlate_target_network_requests,
    match_endpoint_entries,
)
from services.universal_discovery_engine import ExportCaptureResult, InteractiveDiscoveryEngine
from utils.security import classify_failure_category


class _FakeValidator:
    def __init__(self, valid: bool = True, artifact_type: str = "PDF", error: str = ""):
        self._valid = valid
        self._artifact_type = artifact_type
        self._error = error

    def validate_and_hash_bytes(self, raw_bytes: bytes, mime_type: str = "", filename: str = ""):
        return SimpleNamespace(
            valid=self._valid,
            artifact_type=self._artifact_type,
            sha256=hashlib.sha256(raw_bytes).hexdigest() if self._valid else "",
            error=self._error,
        )


class _FakeResp:
    def __init__(self, body: bytes, status: int = 200, content_type: str = "application/pdf"):
        self._body = body
        self.status = status
        self.ok = status == 200
        self.headers = {"content-type": content_type}

    def body(self):
        return self._body


class _FakeLocator:
    def __init__(self, on_click=None):
        self._on_click = on_click

    @property
    def first(self):
        return self

    def click(self, timeout=None):
        if self._on_click:
            self._on_click()


class _FakePage:
    def __init__(self, url: str, entries: list, *, locators=None):
        self.url = url
        self._entries = entries
        self._locators = locators or {}
        self.main_frame = object()
        self.frames = []
        self.goto_calls = []

    def evaluate(self, script):
        return list(self._entries)

    def locator(self, selector):
        return self._locators.get(selector, _FakeLocator())

    def goto(self, target_url, timeout=None, wait_until=None):
        self.goto_calls.append(target_url)
        self.url = target_url

    def is_closed(self):
        return False

    def on(self, event, fn):
        pass

    def remove_listener(self, event, fn):
        pass


class _FakeContext:
    def __init__(self, page: _FakePage, responses: dict | None = None):
        self.pages = [page]
        self._responses = responses or {}
        self.request = SimpleNamespace(
            get=lambda url, timeout=None: self._responses.get(url, _FakeResp(b"", status=404))
        )


# ---------------------------------------------------------------------------
# 1. Target heading visible on configured endpoint with associated PDF link
# ---------------------------------------------------------------------------

def test_01_target_heading_visible_with_pdf_link():
    url = "https://portal.gov.in/stats/prices"
    pdf_url = "https://portal.gov.in/files/cpi_2026.pdf"
    pdf_bytes = b"%PDF-1.4\nCPI Rural Urban Combined Nov 2026\n%%EOF"

    entries = [
        {
            "tag": "H3",
            "heading_text": "Consumer Price Index - Rural, Urban, Combined (All India)",
            "scope_id": "s1",
            "container_tag": "DIV",
            "container_text": "Consumer Price Index - Rural, Urban, Combined (All India) Nov 2026",
            "sibling_metadata": "Monthly | Nov 2026",
            "data_attributes": {"data-doc-id": "cpi-2026"},
            "controls": [
                {"tag": "A", "label": "Download PDF", "href": pdf_url, "selector": "[data-rbi-ctrl-id='c1']", "data_attributes": {}, "is_heading_el": False},
            ],
        }
    ]
    page = _FakePage(url, entries)
    ctx = _FakeContext(page, responses={pdf_url: _FakeResp(pdf_bytes, content_type="application/pdf")})
    scope = TargetPublicationScope(configured_endpoint_url=url, publication_title="Consumer Price Index - Rural, Urban, Combined")
    runner = EndpointScopedDiscoveryRunner(artifact_validator=_FakeValidator(True, "PDF"))

    out = runner.run_on_page(page, ctx, scope)

    assert out.success is True
    assert out.status == "SUCCESS"
    assert out.scope.locked is True
    assert out.document_url == pdf_url
    assert out.raw_content == pdf_bytes
    assert out.sha256 == hashlib.sha256(pdf_bytes).hexdigest()
    assert page.goto_calls == []  # Never abandoned configured endpoint!


# ---------------------------------------------------------------------------
# 2. Target heading visible with associated Excel export
# ---------------------------------------------------------------------------

def test_02_target_heading_visible_with_excel_export():
    url = "https://portal.gov.in/stats/prices"
    xlsx_bytes = b"PK\x03\x04fake-xlsx-content-for-cpi"
    entries = [
        {
            "tag": "TR",
            "heading_text": "Consumer Price Index - Rural, Urban, Combined",
            "scope_id": "s-xlsx",
            "container_tag": "TR",
            "container_text": "Consumer Price Index - Rural, Urban, Combined Export Excel",
            "sibling_metadata": "Nov 2026",
            "data_attributes": {},
            "controls": [
                {"tag": "BUTTON", "label": "Export to Excel", "href": None, "selector": "[data-rbi-ctrl-id='exp1']", "data_attributes": {}, "is_heading_el": False},
            ],
        }
    ]
    page = _FakePage(url, entries)
    ctx = _FakeContext(page)
    scope = TargetPublicationScope(configured_endpoint_url=url, publication_title="Consumer Price Index - Rural, Urban, Combined")
    runner = EndpointScopedDiscoveryRunner(artifact_validator=_FakeValidator(True, "XLSX"))

    with patch(
        "services.endpoint_scoped_discovery.DocumentExportHandler.trigger_and_capture",
        return_value=ExportCaptureResult(success=True, raw_bytes=xlsx_bytes, file_name="cpi.xlsx", content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", viewer_url=url),
    ):
        out = runner.run_on_page(page, ctx, scope)

    assert out.success is True
    assert out.artifact_type == "XLSX"
    assert out.selected_control.control_type == "EXPORT_BUTTON"
    assert out.sha256 == hashlib.sha256(xlsx_bytes).hexdigest()


# ---------------------------------------------------------------------------
# 3. Target heading visible but data loads through AJAX (correlated requests)
# ---------------------------------------------------------------------------

def test_03_target_ajax_network_correlation():
    net_reqs = [
        {"url": "https://data.rbi.org.in/CIMS_Gateway_DBIE/GATEWAY/SERVICES/dbie_updateCount", "payload": {}},
        {"url": "https://data.rbi.org.in/CIMS_Gateway_DBIE/GATEWAY/SERVICES/dbie_getPortalFooters", "payload": {}},
        {"url": "https://data.rbi.org.in/CIMS_Gateway_DBIE/GATEWAY/SERVICES/dbie_reportData?doc=cpi_108", "payload": {"series": "Consumer Price Index"}},
        {"url": "https://data.rbi.org.in/CIMS_Gateway_DBIE/GATEWAY/SERVICES/other_report", "payload": {"series": "Wages"}},
    ]
    correlated = correlate_target_network_requests(
        net_reqs,
        pre_action_index=2,
        publication_title="Consumer Price Index - Rural, Urban, Combined",
        container_doc_ids={"cpi_108"},
    )
    urls = [r["url"] for r in correlated]
    assert any("dbie_reportData?doc=cpi_108" in u for u in urls)
    assert not any("updateCount" in u for u in urls)
    assert not any("getPortalFooters" in u for u in urls)


# ---------------------------------------------------------------------------
# 4. Target heading inside a dynamically rendered SPA container (no href)
# ---------------------------------------------------------------------------

def test_04_target_heading_inside_spa_container():
    url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages"
    entries = [
        {
            "tag": "A",
            "heading_text": "Consumer Price Index - Rural, Urban, Combined (All India)",
            "scope_id": "spa-row-4",
            "container_tag": "TR",
            "container_text": "Consumer Price Index - Rural, Urban, Combined (All India) Monthly 30-Nov-2026",
            "sibling_metadata": "Monthly | 31-Jan-2011 | 30-Nov-2026",
            "data_attributes": {},
            "controls": [
                {"tag": "A", "label": "Consumer Price Index - Rural, Urban, Combined (All India)", "href": None, "selector": "[data-rbi-ctrl-id='spa-a4']", "data_attributes": {}, "is_heading_el": True},
            ],
        }
    ]
    xlsx_bytes = b"PK\x03\x04spa-dbie-xlsx-bytes"
    page = _FakePage(url, entries)
    ctx = _FakeContext(page)
    scope = TargetPublicationScope(configured_endpoint_url=url, publication_title="Consumer Price Index - Rural, Urban, Combined")
    runner = EndpointScopedDiscoveryRunner(artifact_validator=_FakeValidator(True, "XLSX"))

    with patch(
        "services.endpoint_scoped_discovery.DocumentExportHandler.trigger_and_capture",
        return_value=ExportCaptureResult(success=False, failure_reason="No direct download"),
    ), patch(
        "scrapers.adapters.report_viewer_adapter.ReportViewerExportHelper.wait_for_viewer_ready",
        return_value=object(),
    ), patch(
        "scrapers.adapters.report_viewer_adapter.ReportViewerExportHelper.inspect_and_select_latest_period_filter",
        return_value=None,
    ), patch(
        "scrapers.adapters.report_viewer_adapter.ReportViewerExportHelper.execute_export_and_capture",
        return_value={"success": True, "raw_bytes": xlsx_bytes, "filename": "cpi_all_india.xlsx", "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
    ):
        out = runner.run_on_page(page, ctx, scope)

    assert out.success is True
    assert out.artifact_type == "XLSX"
    assert out.selected_control.control_type == "CLICKABLE_HEADING"
    assert out.sha256 == hashlib.sha256(xlsx_bytes).hexdigest()


# ---------------------------------------------------------------------------
# 5 & 6. Multiple unrelated documents alongside target (even if easier to download)
# ---------------------------------------------------------------------------

def test_05_and_06_unrelated_easier_documents_ignored_target_selected():
    url = "https://portal.gov.in/stats/prices"
    easy_unrelated_pdf = "https://portal.gov.in/files/wages_easy.pdf"
    target_pdf = "https://portal.gov.in/files/cpi_ruc.pdf"
    target_bytes = b"%PDF-1.4\nTARGET CPI\n%%EOF"

    entries = [
        {
            "tag": "TR",
            "heading_text": "Average Daily Wage Rates (in Rs.) in Rural India for Men",
            "scope_id": "wage-row",
            "container_tag": "TR",
            "container_text": "Average Daily Wage Rates Download Excel Download PDF",
            "sibling_metadata": "Nov 2026",
            "data_attributes": {},
            "controls": [
                {"tag": "A", "label": "Download Excel", "href": "https://portal.gov.in/files/wages.xlsx", "selector": "[data-rbi-ctrl-id='w1']", "data_attributes": {}, "is_heading_el": False},
                {"tag": "A", "label": "Download PDF", "href": easy_unrelated_pdf, "selector": "[data-rbi-ctrl-id='w2']", "data_attributes": {}, "is_heading_el": False},
            ],
        },
        {
            "tag": "TR",
            "heading_text": "Consumer Price Index - Rural, Urban, Combined (All India)",
            "scope_id": "cpi-row",
            "container_tag": "TR",
            "container_text": "Consumer Price Index - Rural, Urban, Combined (All India)",
            "sibling_metadata": "Monthly | 30-Nov-2026",
            "data_attributes": {},
            "controls": [
                {"tag": "A", "label": "Download PDF", "href": target_pdf, "selector": "[data-rbi-ctrl-id='c1']", "data_attributes": {}, "is_heading_el": False},
            ],
        },
    ]
    page = _FakePage(url, entries)
    ctx = _FakeContext(
        page,
        responses={
            easy_unrelated_pdf: _FakeResp(b"%PDF-1.4\nWRONG\n%%EOF"),
            target_pdf: _FakeResp(target_bytes),
        },
    )
    scope = TargetPublicationScope(configured_endpoint_url=url, publication_title="Consumer Price Index - Rural, Urban, Combined")
    runner = EndpointScopedDiscoveryRunner(artifact_validator=_FakeValidator(True, "PDF"))

    out = runner.run_on_page(page, ctx, scope)

    assert out.success is True
    assert out.document_url == target_pdf
    assert out.raw_content == target_bytes
    assert out.unrelated_headings_ignored == 1
    assert all("wages" not in d.to_url for d in out.scope.navigation_log)


# ---------------------------------------------------------------------------
# 7. Target heading exists but has NO associated download control
# ---------------------------------------------------------------------------

def test_07_target_heading_without_controls_returns_target_link_not_found():
    url = "https://portal.gov.in/stats/prices"
    entries = [
        {
            "tag": "H2",
            "heading_text": "Consumer Price Index - Rural, Urban, Combined",
            "scope_id": "empty-target",
            "container_tag": "DIV",
            "container_text": "Consumer Price Index - Rural, Urban, Combined (coming soon)",
            "sibling_metadata": "",
            "data_attributes": {},
            "controls": [],
        },
        {
            "tag": "TR",
            "heading_text": "Average Daily Wage Rates in Rural India",
            "scope_id": "other-row",
            "container_tag": "TR",
            "container_text": "Wages Download PDF",
            "sibling_metadata": "",
            "data_attributes": {},
            "controls": [
                {"tag": "A", "label": "Download PDF", "href": "https://portal.gov.in/wages.pdf", "selector": "[data-rbi-ctrl-id='w1']", "data_attributes": {}, "is_heading_el": False},
            ],
        },
    ]
    page = _FakePage(url, entries)
    ctx = _FakeContext(page)
    scope = TargetPublicationScope(configured_endpoint_url=url, publication_title="Consumer Price Index - Rural, Urban, Combined")
    runner = EndpointScopedDiscoveryRunner(artifact_validator=_FakeValidator(True, "PDF"))

    out = runner.run_on_page(page, ctx, scope)

    assert out.success is False
    assert out.status == TARGET_LINK_NOT_FOUND
    assert out.scope.locked is True
    assert out.raw_content is None
    assert classify_failure_category(out.status, out.error_message) == TARGET_LINK_NOT_FOUND


# ---------------------------------------------------------------------------
# 8. Target heading exists but its report viewer fails
# ---------------------------------------------------------------------------

def test_08_target_viewer_failure_returns_target_navigation_failed():
    url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages"
    entries = [
        {
            "tag": "A",
            "heading_text": "Consumer Price Index - Rural, Urban, Combined (All India)",
            "scope_id": "spa-row-4",
            "container_tag": "TR",
            "container_text": "Consumer Price Index - Rural, Urban, Combined (All India)",
            "sibling_metadata": "",
            "data_attributes": {},
            "controls": [
                {"tag": "A", "label": "Consumer Price Index - Rural, Urban, Combined (All India)", "href": None, "selector": "[data-rbi-ctrl-id='spa-a4']", "data_attributes": {}, "is_heading_el": True},
            ],
        }
    ]
    page = _FakePage(url, entries)
    ctx = _FakeContext(page)
    scope = TargetPublicationScope(configured_endpoint_url=url, publication_title="Consumer Price Index - Rural, Urban, Combined")
    runner = EndpointScopedDiscoveryRunner(artifact_validator=_FakeValidator(True, "XLSX"))

    with patch(
        "services.endpoint_scoped_discovery.DocumentExportHandler.trigger_and_capture",
        return_value=ExportCaptureResult(success=False, failure_reason="No download"),
    ), patch(
        "scrapers.adapters.report_viewer_adapter.ReportViewerExportHelper.wait_for_viewer_ready",
        return_value=None,
    ):
        out = runner.run_on_page(page, ctx, scope)

    assert out.success is False
    assert out.status == TARGET_NAVIGATION_FAILED
    assert out.raw_content is None
    assert classify_failure_category(out.status, out.error_message) == TARGET_NAVIGATION_FAILED


# ---------------------------------------------------------------------------
# 9. Multiple tables sharing one endpoint but different publication titles
# ---------------------------------------------------------------------------

def test_09_multiple_tables_sharing_endpoint_keep_separate_scopes_and_cache_keys():
    shared_url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages"
    k_cpi = build_scoped_cache_key(shared_url, "Consumer Price Index - Rural, Urban, Combined")
    k_wages = build_scoped_cache_key(shared_url, "Average Daily Wage Rates (in Rs.) in Rural India for Men")
    assert k_cpi != k_wages

    entries = [
        {
            "tag": "TR",
            "heading_text": "Consumer Price Index - Rural, Urban, Combined (All India)",
            "scope_id": "s-cpi",
            "container_tag": "TR",
            "container_text": "Consumer Price Index - Rural, Urban, Combined (All India)",
            "sibling_metadata": "Monthly",
            "data_attributes": {},
            "controls": [{"tag": "A", "label": "PDF", "href": "https://portal.gov.in/cpi.pdf", "selector": "[data-rbi-ctrl-id='c1']", "data_attributes": {}, "is_heading_el": False}],
        },
        {
            "tag": "TR",
            "heading_text": "Average Daily Wage Rates (in Rs.) in Rural India for Men",
            "scope_id": "s-wages",
            "container_tag": "TR",
            "container_text": "Average Daily Wage Rates (in Rs.) in Rural India for Men",
            "sibling_metadata": "Monthly",
            "data_attributes": {},
            "controls": [{"tag": "A", "label": "PDF", "href": "https://portal.gov.in/wages.pdf", "selector": "[data-rbi-ctrl-id='w1']", "data_attributes": {}, "is_heading_el": False}],
        },
    ]
    m_cpi = match_endpoint_entries(entries, "Consumer Price Index - Rural, Urban, Combined", base_url=shared_url)
    m_wages = match_endpoint_entries(entries, "Average Daily Wage Rates (in Rs.) in Rural India for Men", base_url=shared_url)

    assert len(m_cpi) == 1 and "Consumer Price Index" in m_cpi[0].heading_text
    assert len(m_wages) == 1 and "Average Daily Wage Rates" in m_wages[0].heading_text
    assert m_cpi[0].associated_controls[0].href == "https://portal.gov.in/cpi.pdf"
    assert m_wages[0].associated_controls[0].href == "https://portal.gov.in/wages.pdf"


# ---------------------------------------------------------------------------
# 10. Failed target acquisition NEVER substitutes an unrelated document
# ---------------------------------------------------------------------------

def test_10_failed_target_never_substitutes_unrelated_document():
    url = "https://portal.gov.in/stats/prices"
    entries = [
        {
            "tag": "TR",
            "heading_text": "Consumer Price Index - Rural, Urban, Combined (All India)",
            "scope_id": "cpi-row",
            "container_tag": "TR",
            "container_text": "Consumer Price Index",
            "sibling_metadata": "",
            "data_attributes": {},
            "controls": [
                {"tag": "A", "label": "Download PDF", "href": "https://portal.gov.in/broken_cpi.pdf", "selector": "[data-rbi-ctrl-id='c1']", "data_attributes": {}, "is_heading_el": False},
            ],
        },
        {
            "tag": "TR",
            "heading_text": "Wholesale Price Index 2026",
            "scope_id": "wpi-row",
            "container_tag": "TR",
            "container_text": "Wholesale Price Index",
            "sibling_metadata": "",
            "data_attributes": {},
            "controls": [
                {"tag": "A", "label": "Download PDF", "href": "https://portal.gov.in/valid_wpi.pdf", "selector": "[data-rbi-ctrl-id='w1']", "data_attributes": {}, "is_heading_el": False},
            ],
        },
    ]
    page = _FakePage(url, entries)
    ctx = _FakeContext(
        page,
        responses={
            "https://portal.gov.in/broken_cpi.pdf": _FakeResp(b"", status=500),
            "https://portal.gov.in/valid_wpi.pdf": _FakeResp(b"%PDF-1.4\nWPI\n%%EOF", status=200),
        },
    )
    scope = TargetPublicationScope(configured_endpoint_url=url, publication_title="Consumer Price Index - Rural, Urban, Combined")
    runner = EndpointScopedDiscoveryRunner(artifact_validator=_FakeValidator(True, "PDF"))

    with patch(
        "services.endpoint_scoped_discovery.DocumentExportHandler.trigger_and_capture",
        return_value=ExportCaptureResult(success=False, failure_reason="HTTP 500"),
    ):
        out = runner.run_on_page(page, ctx, scope)

    assert out.success is False
    assert out.status == TARGET_DOWNLOAD_FAILED
    assert out.raw_content is None
    assert out.document_url is None
    assert all("wpi" not in d.to_url for d in out.scope.navigation_log)
    assert classify_failure_category(out.status, out.error_message) != "NO_NEW_DATA"

    # Also verify TargetPublicationScope blocks disallowed crawl/search relationships
    allowed, _ = scope.is_navigation_allowed("https://portal.gov.in/other", relationship="DOMAIN_CRAWL")
    assert allowed is False
    allowed2, _ = scope.is_navigation_allowed("https://portal.gov.in/search?q=cpi", relationship="SITE_SEARCH")
    assert allowed2 is False

    # And invalid artifact returns INVALID_ARTIFACT (never substituted)
    ctx_bad = _FakeContext(page, responses={"https://portal.gov.in/broken_cpi.pdf": _FakeResp(b"<html>error</html>", status=200, content_type="text/html")})
    bad_runner = EndpointScopedDiscoveryRunner(artifact_validator=_FakeValidator(False, "HTML", "Not a PDF"))
    out_bad = bad_runner.run_on_page(page, ctx_bad, TargetPublicationScope(configured_endpoint_url=url, publication_title="Consumer Price Index - Rural, Urban, Combined"))
    assert out_bad.success is False
    assert out_bad.status == INVALID_ARTIFACT
    assert out_bad.sha256 is None

    # And missing heading returns TARGET_HEADING_NOT_FOUND
    out_miss = runner.run_on_page(page, ctx, TargetPublicationScope(configured_endpoint_url=url, publication_title="Nonexistent Totally Different Survey 2099"))
    assert out_miss.success is False
    assert out_miss.status == TARGET_HEADING_NOT_FOUND
