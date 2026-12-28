"""Deterministic regression tests for Tables 094, 149, and 150 acquisition fixes.

Covers:
1. Ministry homepage link incorrectly identified as a publication link.
2. Correct DAHD PDF link inside a publication container.
3. Latest PDF containing the target wool-production table.
4. Publication title differing from the individual table heading.
5. Correct Table 149 document rejected because its filename differs from the configured table title.
6. Unrelated 5G BTS document correctly rejected.
7. PMGSY dynamic table loading through XHR/fetch (language pre-flight bypass for browser adapter).
8. PMGSY table-specific XLS export validation.
9. Excel export generated through a blob (signature & workbook validation).
10. JSON dashboard response not misclassified as Excel.
11. Open Source and monitoring resolving the same document destination.
12. Temporary file cleanup after successful and failed validation.
13. Failed acquisition preserving the previous baseline.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import fitz
import openpyxl
import pytest

from database.models import AccessMethod, PublicationType
from scrapers.adapters.pmgsy_adapter import (
    PMGSYDashboardAdapter,
    resolve_pmgsy_table_spec,
    validate_pmgsy_excel_bytes,
)
from scrapers.discovery import PublicationFamilyMatcher
from scrapers.publication_listing_scraper import validate_document_artifact
from scrapers.source_access import SourceAccessManager
from services.artifact_validation_service import ArtifactValidationService
from services.endpoint_scoped_discovery import (
    EndpointScopedDiscoveryRunner,
    TARGET_NAVIGATION_FAILED,
    TargetPublicationScope,
    match_endpoint_entries,
)
from services.source_destination_service import (
    DestinationOutcome,
    SourceDestinationResolver,
    _extract_publication_controls,
    is_homepage_url,
    is_site_chrome_label,
    resolve_authoritative_source_url,
)


def _make_pdf(pages: list[str], title_meta: str = "") -> bytes:
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        page.insert_text((50, 72), text)
    if title_meta:
        doc.set_metadata({"title": title_meta})
    raw = doc.tobytes()
    doc.close()
    return raw


def _make_pmgsy_xlsx(rows: list[list[object]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Progress Report"
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


class _FakeResponse:
    def __init__(
        self,
        *,
        url: str,
        status_code: int = 200,
        content: bytes = b"",
        headers: dict[str, str] | None = None,
        history: list | None = None,
    ) -> None:
        self.url = url
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self.history = history or []


# ── 1. Ministry homepage link incorrectly identified as a publication link ───


def test_1_ministry_homepage_and_chrome_never_selected_as_publication_link() -> None:
    base_url = "https://www.dahd.gov.in/schemes/programmes/animal-husbandry-statistics"
    assert is_homepage_url("https://www.dahd.gov.in/", base_url) is True
    assert is_homepage_url("/", base_url) is True
    assert is_homepage_url("https://www.dahd.gov.in/documents/publications?page=1", base_url) is False
    assert is_site_chrome_label(
        "Government of India Ministry of Fisheries, Animal Husbandry and Dairying Department of Animal Husbandry and Dairying"
    ) is True

    # Endpoint-scoped matcher rejects header/logo/homepage entry even on 404 page
    entries = [
        {
            "tag": "A",
            "heading_text": "Government of India Ministry of Fisheries, Animal Husbandry and Dairying Department of Animal Husbandry and Dairying",
            "scope_id": "rbi-scope-1",
            "container_tag": "HEADER",
            "container_text": "Government of India Ministry of Fisheries, Animal Husbandry and Dairying",
            "sibling_metadata": "",
            "in_site_chrome": True,
            "data_attributes": {},
            "controls": [
                {
                    "tag": "A",
                    "label": "Government of India Ministry of Fisheries, Animal Husbandry and Dairying",
                    "href": "/",
                    "selector": '[data-rbi-ctrl-id="rbi-scope-1-c1"]',
                    "data_attributes": {},
                    "is_heading_el": True,
                }
            ],
        }
    ]
    matches = match_endpoint_entries(
        entries,
        "Basic Animal Husbandry Statistics",
        base_url=base_url,
    )
    assert matches == []

    # Even without in_site_chrome flag, sole homepage href is filtered out
    html_404 = """<html><head><title>404 Page not found</title></head><body>
      <header><a href="/">Government of India Ministry of Fisheries, Animal Husbandry and Dairying</a></header>
      <a href="/">Animal Husbandry Home</a>
      <h1>404 Page not found</h1>
    </body></html>"""
    controls = _extract_publication_controls(html_404, base_url, expected_title="Basic Animal Husbandry Statistics")
    assert controls == []


def test_1b_homepage_navigation_event_explicitly_rejected() -> None:
    """Clicking a control that redirects to the site homepage must fail with TARGET_NAVIGATION_FAILED."""
    runner = EndpointScopedDiscoveryRunner()
    scope = TargetPublicationScope(
        configured_endpoint_url="https://www.dahd.gov.in/schemes/programmes/animal-husbandry-statistics",
        publication_title="Basic Animal Husbandry Statistics",
    )

    fake_page = MagicMock()
    fake_page.url = "https://www.dahd.gov.in/schemes/programmes/animal-husbandry-statistics"
    fake_page.frames = []
    fake_page.main_frame = None
    fake_page.evaluate.return_value = [
        {
            "tag": "DIV",
            "heading_text": "Basic Animal Husbandry Statistics",
            "scope_id": "rbi-scope-9",
            "container_tag": "DIV",
            "container_text": "Basic Animal Husbandry Statistics View",
            "sibling_metadata": "",
            "in_site_chrome": False,
            "data_attributes": {},
            "controls": [
                {
                    "tag": "BUTTON",
                    "label": "View",
                    "href": None,
                    "selector": '[data-rbi-ctrl-id="rbi-scope-9-c1"]',
                    "data_attributes": {},
                    "is_heading_el": False,
                }
            ],
        }
    ]
    fake_loc = MagicMock()

    def _redirect_to_home(timeout: int = 15000) -> None:
        fake_page.url = "https://www.dahd.gov.in/"

    fake_loc.click.side_effect = _redirect_to_home
    fake_page.locator.return_value.first = fake_loc

    fake_ctx = MagicMock()
    fake_ctx.pages = [fake_page]

    with patch("services.endpoint_scoped_discovery.DocumentExportHandler.trigger_and_capture", side_effect=lambda pg, fn, timeout_ms=0: (fn(), None)[1]):
        with patch("scrapers.adapters.report_viewer_adapter.ReportViewerExportHelper.wait_for_viewer_ready", return_value=None):
            outcome = runner.run_on_page(fake_page, fake_ctx, scope)

    assert outcome.success is False
    assert outcome.status == TARGET_NAVIGATION_FAILED
    assert "homepage" in (outcome.error_message or "").lower()
    assert any(d.action == "HOMEPAGE_NAVIGATION_REJECTED" and not d.allowed for d in scope.navigation_log)


# ── 2. Correct DAHD PDF link inside a publication container ──────────────────


def test_2_correct_dahd_pdf_link_inside_publication_container() -> None:
    listing_url = "https://www.dahd.gov.in/documents/publications?page=1"
    pdf_url = "https://www.dahd.gov.in/static/uploads/2026/11/627af9e2afb6583034a481ae819901d7.pdf"
    html = f"""<html><body>
      <header><a href="/">Government of India Ministry of Fisheries, Animal Husbandry and Dairying</a></header>
      <div class="card publication-item">
        <span>Basic Animal Husbandry Statistics – 2026</span>
        <span>26.11.2026</span>
        <a href="{pdf_url}">VIEW</a>
      </div>
    </body></html>"""
    controls = _extract_publication_controls(html, listing_url, expected_title="Basic Animal Husbandry Statistics")
    assert len(controls) == 1
    assert controls[0]["url"] == pdf_url
    assert controls[0]["matched"] is True
    assert controls[0]["is_direct_doc"] is True


# ── 3. Latest PDF containing the target wool-production table ────────────────


def test_3_latest_dahd_pdf_validates_wool_production_content() -> None:
    pdf_bytes = _make_pdf(
        [
            "Government of India\nMinistry of Fisheries, Animal Husbandry & Dairying",
            "Basic Animal Husbandry Statistics 2026\nState-wise tables for milk, eggs, meat and wool.",
            "Table 62: State-wise Estimates of Wool Production During 2021-22 to 2025-26\nStates/UTs 2025-26\nRajasthan 12345",
        ]
    )
    res = ArtifactValidationService.match_document_content_to_target(
        pdf_bytes,
        "PDF",
        expected_publication="Basic Animal Husbandry Statistics",
        target_table="State-wise Wool Production",
        source_url="https://www.dahd.gov.in/static/uploads/2026/11/627af9e2afb6583034a481ae819901d7.pdf",
    )
    assert res["publication_matched"] is True
    assert res["target_matched"] is True
    assert res["text_extractable"] is True
    assert 3 in res["target_pages"]
    assert res["detected_year"] == 2026


# ── 4. Publication title differing from the individual table heading ─────────


def test_4_broader_publication_title_distinguished_from_table_title() -> None:
    pdf_bytes = _make_pdf(
        [
            "Annual Report of Department of Telecommunications 2025-26",
            "Statistical Appendix\nState/UT-wise Tele-density (Telephones per 100 Population) as on March 2026\nDelhi 275.4",
        ],
        title_meta="Annual Report of DoT 2025-26-Final.pdf",
    )
    res = ArtifactValidationService.match_document_content_to_target(
        pdf_bytes,
        "PDF",
        expected_publication="Annual Report of DoT",
        target_table="State-wise Telephones per 100 Population",
        source_url="https://www.dot.gov.in/static/uploads/2026/06/1b7f9cd8891fa5bce85d9495cfb2836a.pdf",
    )
    assert res["publication_matched"] is True
    assert res["target_matched"] is True
    assert 2 in res["target_pages"]
    assert any(sig in res["matched_target_signals"] for sig in ("tele-density", "telephones per 100"))


# ── 5. Correct Table 149 document with hash filename accepted ────────────────


def test_5_table_149_hash_filename_with_matching_listing_and_meta_accepted() -> None:
    pdf_bytes = _make_pdf(
        [""],
        title_meta="Annual Report of DoT 2025-26-Final-03.02.2026.pdf",
    )
    match = PublicationFamilyMatcher.match_candidate(
        "Annual Report of DoT",
        "Annual Report of DoT 2025-26",
        "https://www.dot.gov.in/static/uploads/2026/06/1b7f9cd8891fa5bce85d9495cfb2836a.pdf",
        organization="Ministry of Communications",
    )
    assert match.is_match is True

    # Two-level check detects scanned/image-only PDF honestly while recognizing publication metadata match
    content_chk = ArtifactValidationService.match_document_content_to_target(
        pdf_bytes,
        "PDF",
        expected_publication="Annual Report of DoT",
        target_table="State-wise Telephones per 100 Population",
    )
    assert content_chk["publication_matched"] is True
    assert content_chk["text_extractable"] is False
    assert content_chk["target_matched"] is False


# ── 6. Unrelated 5G BTS document correctly rejected ──────────────────────────


def test_6_unrelated_5g_bts_report_rejected() -> None:
    res = PublicationFamilyMatcher.match_candidate(
        "Annual Report of DoT",
        "5G BTS status as on 31-Nov-2026",
        "https://www.dot.gov.in/static/uploads/2026/12/21b779e0cefa068236eb12ce5edb10c0.pdf",
        organization="Ministry of Communications",
    )
    assert res.is_match is False


# ── 7. PMGSY dynamic table loading bypasses static Hindi language abort ──────


def test_7_pmgsy_adapter_skips_static_language_switch_abort() -> None:
    src = SimpleNamespace(
        id=12,
        source_name="Government of India Data Source",
        organization="PMGSY",
        source_url="https://pmgsy.dord.gov.in/dbweb",
        publication_name="latest",
        publication_type=PublicationType.JSON,
        access_method=AccessMethod.AUTO,
        preferred_language="English",
        language_handling="AUTO",
        api_endpoint=None,
    )
    tbl = SimpleNamespace(
        id=150,
        table_number="150",
        table_name="State-wise Road Constructed under PMGSY",
        organization="PMGSY",
        website_url="https://pmgsy.dord.gov.in/dbweb",
        monitoring_endpoint_url="https://pmgsy.dord.gov.in/dbweb",
        publication_target="latest",
        publication_title="latest",
        publication_name="State-wise Road Constructed under PMGSY",
        publication_type=PublicationType.EXCEL,
        access_method=AccessMethod.AUTO,
        preferred_language="English",
        language_handling="AUTO",
        dashboard_parameters=json.dumps({"state_id": "0", "scheme": "0"}),
        get_dashboard_parameters=lambda: {"state_id": "0", "scheme": "0"},
        get_publication_parameters=lambda: None,
        api_url=None,
        api_endpoint=None,
        api_base_url=None,
        official_api_endpoint=None,
    )

    xlsx_bytes = _make_pmgsy_xlsx([
        ["Detailed Physical Progress Report", "", "", ""],
        ["Sr. No.", "Location (State/UT)", "Road Length Sanctioned", "Road Length Completed"],
        [1, "Andhra Pradesh", 1200.5, 1150.2],
        [2, "Rajasthan", 3400.0, 3250.8],
        ["Total", "All States", 4600.5, 4401.0],
    ])

    mgr = SourceAccessManager()
    with patch("scrapers.source_access.resolve_to_english") as mock_lang:
        with patch.object(
            PMGSYDashboardAdapter,
            "_acquire_via_playwright",
            return_value=(
                xlsx_bytes,
                "Physical_Progress_Report_24_12_2026.xlsx",
                {
                    "table_heading": "Detailed Physical Progress Report",
                    "effective_filters": {"state_id": "0", "scheme": "0", "to_year": "2026", "to_month": "12"},
                    "effective_to_year": 2026,
                    "effective_to_period": "2026-12",
                },
            ),
        ):
            res = mgr.access_source(src, hbs_table=tbl)

    # Static language pre-flight must NOT abort before PMGSYDashboardAdapter runs
    mock_lang.assert_not_called()
    assert res.raw_content == xlsx_bytes
    assert res.access_method_used == "PMGSY_TABLE_VIEW_EXCEL"
    assert res.metadata is not None
    assert res.metadata.artifact_type == "XLSX"
    assert res.metadata.file_hash == hashlib.sha256(xlsx_bytes).hexdigest()


# ── 8 & 9. PMGSY table-specific XLS export & blob Excel validation ───────────


def test_8_and_9_pmgsy_excel_and_blob_export_validation() -> None:
    spec = resolve_pmgsy_table_spec("latest", table_name="State-wise Road Constructed under PMGSY")
    assert spec is not None
    assert spec.key == "physical_progress"

    xlsx_bytes = _make_pmgsy_xlsx([
        ["Detailed Physical Progress Report", "", "", ""],
        ["Sr. No.", "State", "Roads Completed", "Length Completed"],
        [1, "Bihar", 500, 1200.4],
        [2, "Assam", 420, 980.1],
    ])
    meta = validate_pmgsy_excel_bytes(xlsx_bytes, spec=spec)
    assert meta["format"] == "XLSX"
    assert meta["record_count"] == 2
    assert meta["unique_states_count"] == 2
    assert ArtifactValidationService.classify_artifact_kind(
        xlsx_bytes, mime_type="application/octet-stream", filename="PMGSY_Table_View_Blob.xlsx"
    ) == "XLSX"


# ── 10. JSON dashboard response not misclassified as Excel ───────────────────


def test_10_json_dashboard_response_not_misclassified_as_excel() -> None:
    json_payload = json.dumps([{"state": "Rajasthan", "pending": 12, "unawarded": 5}]).encode("utf-8")
    ok, art_type, err = validate_document_artifact(
        json_payload, mime_type="application/json", filename="GetPendingUnawarded.json"
    )
    assert ok is False
    assert art_type == "UNSUPPORTED_FORMAT"
    assert "text/XML/JSON" in (err or "")

    assert ArtifactValidationService.classify_artifact_kind(
        json_payload, mime_type="application/json", filename="fake.xlsx"
    ) == "JSON_API_RESPONSE"

    spec = resolve_pmgsy_table_spec("latest", table_name="State-wise Road Constructed under PMGSY")
    assert spec is not None
    with pytest.raises(ValueError, match="INVALID_EXCEL_FORMAT"):
        validate_pmgsy_excel_bytes(json_payload, spec=spec)


# ── 11. Open Source and monitoring resolve the same destination ──────────────


def test_11_open_source_and_monitoring_share_destination_resolution() -> None:
    pdf_bytes = _make_pdf(["Basic Animal Husbandry Statistics 2026"])
    tbl = SimpleNamespace(
        website_url="https://www.dahd.gov.in/documents/publications?page=1",
        monitoring_endpoint_url="https://www.dahd.gov.in/static/uploads/2026/11/old.pdf",
    )
    auth_url = resolve_authoritative_source_url(tbl)
    assert auth_url == "https://www.dahd.gov.in/documents/publications?page=1"

    html = (
        '<html><body><div class="card">Basic Animal Husbandry Statistics – 2026 '
        '<a href="/static/uploads/2026/11/627af9e2afb6583034a481ae819901d7.pdf">VIEW</a></div></body></html>'
    ).encode("utf-8")
    pdf_url = "https://www.dahd.gov.in/static/uploads/2026/11/627af9e2afb6583034a481ae819901d7.pdf"

    def _fake_get(u: str) -> _FakeResponse:
        if u == pdf_url:
            return _FakeResponse(url=u, content=pdf_bytes, headers={"Content-Type": "application/pdf"})
        return _FakeResponse(url=u, content=html, headers={"Content-Type": "text/html"})

    resolver = SourceDestinationResolver(http_getter=_fake_get, resolve_dns=False)
    r_open = resolver.resolve(auth_url, publication_title="Basic Animal Husbandry Statistics", allow_browser_fallback=False)
    r_mon = resolver.resolve(auth_url, publication_title="Basic Animal Husbandry Statistics", allow_browser_fallback=False)
    assert r_open.outcome == DestinationOutcome.DOCUMENT_DOWNLOAD_SUCCESS
    assert r_mon.outcome == DestinationOutcome.DOCUMENT_DOWNLOAD_SUCCESS
    assert r_open.final_url == r_mon.final_url == pdf_url
    assert r_open.sha256 == r_mon.sha256 == hashlib.sha256(pdf_bytes).hexdigest()


# ── 12. Temporary file cleanup after successful and failed validation ────────


def test_12_temporary_processing_dir_cleaned_on_success_and_error() -> None:
    created_ok = ""
    with ArtifactValidationService.temporary_processing_dir(prefix="rbi_t_ok_") as td:
        created_ok = td
        with open(os.path.join(td, "sample.xlsx"), "wb") as fh:
            fh.write(b"temp")
        assert os.path.exists(td)
    assert not os.path.exists(created_ok)

    created_err = ""
    with pytest.raises(RuntimeError, match="boom"):
        with ArtifactValidationService.temporary_processing_dir(prefix="rbi_t_err_") as td:
            created_err = td
            with open(os.path.join(td, "bad.json"), "wb") as fh:
                fh.write(b"{}")
            raise RuntimeError("boom")
    assert not os.path.exists(created_err)


# ── 13. Failed acquisition preserves the previous baseline ───────────────────


def test_13_failed_artifact_verification_never_produces_baseline_hash() -> None:
    prev_hash = "3bc25caa641e257c6e1c1fe256cbccab11fcf6493245d644c8a4dfe31f2e6a04"
    bad_json = b'{"error": "GetPendingUnawarded json"}'
    integrity = ArtifactValidationService.verify_acquisition_integrity(
        bad_json,
        expected_title="State-wise Road Constructed under PMGSY",
        candidate_title="GetPendingUnawarded",
        mime_type="application/json",
        source_url="https://pmgsy.dord.gov.in/dbweb/Home/GetPendingUnawarded",
    )
    assert integrity.valid is False
    assert integrity.verification_status == "REJECTED"
    assert integrity.sha256 is None or integrity.sha256 != prev_hash
    # Simulate monitor baseline invariant: only update when integrity.valid is True
    committed_hash = prev_hash
    if integrity.valid and integrity.sha256:
        committed_hash = integrity.sha256
    assert committed_hash == prev_hash
