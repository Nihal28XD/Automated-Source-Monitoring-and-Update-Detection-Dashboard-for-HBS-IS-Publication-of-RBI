"""Regression and acceptance tests for publication matching, matcher NameError,
DBIE readiness, PMGSY async Playwright, CEA/MoRTH adapters, error precedence,
and baseline integrity.
"""

from __future__ import annotations

import asyncio
import io
import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from database.models import AccessMethod, HBSTable, PublicationType, Source, UpdateFrequency
from scrapers.adapters import CEADiscoveryAdapter, MoRTHDiscoveryAdapter, get_discovery_adapter
from scrapers.adapters.mospi_adapter import MOSPIDiscoveryAdapter
from scrapers.adapters.pmgsy_adapter import PMGSYDashboardAdapter
from scrapers.adapters.report_viewer_adapter import ReportViewerExportHelper
from scrapers.discovery import PublicationFamilyMatcher, filter_and_validate_candidates
from scrapers.html_scraper import HTMLScraper
from scrapers.http_client import ProductionHTTPClient, redact_url_for_log
from scrapers.source_access import SourceAccessResult
from scrapers.base_scraper import PublicationMetadata
from services.publication_matching_service import PublicationMatchingService
from services.two_stage_discovery_orchestrator import TwoStageDiscoveryOrchestrator
from utils.exceptions import AccessDeniedError


# ---------------------------------------------------------------------------
# 1. Candidate Matching Tests
# ---------------------------------------------------------------------------


def test_exact_title_match():
    res = PublicationFamilyMatcher.match_candidate(
        "Basic Road Statistics of India",
        "Basic Road Statistics of India 2020-22",
    )
    assert res.is_match is True
    assert res.confidence_score >= 0.90


def test_same_major_terms_different_word_order_and_minor_wording():
    res = PublicationFamilyMatcher.match_candidate(
        "State-wise Per Capita Availability of Power",
        "State-wise Power Availability Report 2025-26",
    )
    assert res.is_match is True
    assert res.confidence_score >= 0.70
    assert "power" in res.matched_terms
    assert "availability" in res.matched_terms


def test_unrelated_subject_rejected_even_with_shared_power_word():
    res = PublicationFamilyMatcher.match_candidate(
        "State-wise Installed Capacity of Power",
        "State-wise Power Availability Report",
    )
    assert res.is_match is False


def test_missing_optional_keywords_do_not_reject_relevant_candidate():
    cand = {
        "title": "State-wise Power Availability Report 2026",
        "document_url": "https://cea.nic.in/reports/power_avail_2026.pdf",
        "text": "State-wise Power Availability Report 2026",
    }
    accepted, rejected = filter_and_validate_candidates(
        [cand],
        publication_target="State-wise Per Capita Availability of Power",
        publication_keywords="kWh, per-capita, energy-deficit",
    )
    assert len(accepted) == 1, f"Should not reject on missing optional keywords: {rejected}"

    summary = PublicationMatchingService.match_and_rank(
        candidates=[SimpleNamespace(title="State-wise Power Availability Report 2026", document_url="https://cea.nic.in/r.pdf")],
        expected_publication_title="State-wise Per Capita Availability of Power",
        table_name="State-wise Per Capita Availability of Power",
        publication_keywords="kWh, energy-deficit",
        organization="Central Electricity Authority",
    )
    assert summary.selected_candidate is not None


def test_org_missing_and_subject_terms_not_treated_as_org_names():
    for title in (
        "State-wise Labourers in Rural Areas",
        "Deposits with Scheduled Commercial Banks",
        "Outstanding Credit of Regional Rural Banks",
    ):
        res = PublicationFamilyMatcher.match_candidate(title, f"{title} 2026")
        assert res.is_match is True


def test_missing_table_number_allows_content_inspection_while_wrong_number_rejected():
    # Missing table number in candidate -> allowed to proceed for content inspection
    res_missing = PublicationFamilyMatcher.match_candidate(
        "Table No 3.6 State and bank group-wise classification of outstanding credit according to occupation",
        "State and bank group-wise classification of outstanding credit according to occupation",
    )
    assert res_missing.is_match is True

    # Table 3.1 vs 3.6 -> rejected
    res_31 = PublicationFamilyMatcher.match_candidate(
        "Table No 3.6 Classification of Outstanding Credit",
        "Table No 3.1 Classification of Outstanding Credit",
    )
    assert res_31.is_match is False
    assert res_31.match_type == "CONFLICT"

    # Table 2.1 vs 2.9 -> rejected
    res_21 = PublicationFamilyMatcher.match_candidate(
        "Table No. 2.9 State-wise Deposits of Scheduled Commercial Banks",
        "Table No. 2.1 State-wise Deposits of Scheduled Commercial Banks",
    )
    assert res_21.is_match is False

    # Table 2.13 vs 2.3 -> rejected
    res_213 = PublicationFamilyMatcher.match_candidate(
        "Table No. 2.3 Deposits of Scheduled Commercial Banks",
        "Table No. 2.13 Deposits of Scheduled Commercial Banks",
    )
    assert res_213.is_match is False


# ---------------------------------------------------------------------------
# 2. Matcher NameError Regression (scrapers/html_scraper.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "org,pub_target,html_title",
    [
        ("Reserve Bank of India", "Handbook of Statistics on Indian States", "Handbook of Statistics on Indian States 2026"),
        ("Ministry of Tourism", "India Tourism Statistics", "India Tourism Statistics 2025"),
    ],
)
def test_html_scraper_extract_metadata_no_publication_family_matcher_nameerror(org, pub_target, html_title):
    src = Source(
        source_name=org,
        organization=org,
        publication_name=pub_target,
        source_url="https://example.gov.in/reports",
        access_method=AccessMethod.HTML,
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    tbl = HBSTable(
        table_number="001",
        table_name=pub_target,
        organization=org,
        publication_target=pub_target,
        monitoring_endpoint_url="https://example.gov.in/reports",
        access_method=AccessMethod.HTML,
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    scraper = HTMLScraper(source=src, hbs_table=tbl, allow_browser=False, allow_discovery_adapter=False)
    html_bytes = f"<html><head><title>{html_title}</title></head><body><h1>{html_title}</h1></body></html>".encode("utf-8")
    meta = scraper.extract_metadata(html_bytes)
    assert meta.remarks != "No relevant publication candidate found." or meta.file_hash is not None or meta.publication_title is not None


# ---------------------------------------------------------------------------
# 3. CEA, MoRTH, DBIE, PMGSY Dynamic Acquisition Tests
# ---------------------------------------------------------------------------


def test_cea_does_not_route_through_mospi_taxonomy():
    mospi_parent = Source(
        source_name="MOSPI Portal",
        organization="MOSPI",
        publication_name="Energy Statistics",
        source_url="https://www.mospi.gov.in/publications-reports/innerpage/438",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.MONTHLY,
        active=True,
    )
    cea_table = HBSTable(
        table_number="138",
        table_name="State-wise Per Capita Availability of Power",
        organization="Central Electricity Authority",
        monitoring_endpoint_url="https://cea.nic.in/power-supply/?lang=en",
        publication_target="Power Supply Position - Energy",
        publication_section="Power Supply",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.MONTHLY,
        active=True,
    )
    assert MOSPIDiscoveryAdapter.can_handle(cea_table) is False
    assert CEADiscoveryAdapter.can_handle(cea_table) is True
    adapter = get_discovery_adapter(mospi_parent, hbs_table=cea_table, target_url=cea_table.monitoring_endpoint_url)
    assert isinstance(adapter, CEADiscoveryAdapter)


def test_morth_resolves_api_metadata_and_downloads_pdf_separately():
    src = Source(
        source_name="MoRTH",
        organization="Ministry of Road Transport and Highways",
        publication_name="Basic Road Statistics of India",
        source_url="https://morth.nic.in",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    tbl = HBSTable(
        table_number="147",
        table_name="State-wise Length of State Highways",
        organization="Ministry of Road Transport and Highways",
        monitoring_endpoint_url="https://morth.gov.in/#/documents/reports/details/Basic%20Road%20Statistics%20of%20India",
        publication_target="Basic Road Statistics of India",
        publication_section="Basic Road Statistics of India",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    mock_http = MagicMock()
    api_resp = MagicMock(status_code=200)
    api_resp.json.return_value = {
        "data": [
            {
                "title": "Basic Road Statistics of India 2020-22",
                "file": "documents/uploaded/Basic_Road_Statistics_2020_22.pdf",
                "published_date": "2026-01-15",
            }
        ]
    }
    pdf_resp = MagicMock(
        status_code=200,
        content=b"%PDF-1.4\n%Mock valid PDF content for MoRTH\n%%EOF",
        headers={"Content-Type": "application/pdf"},
    )
    mock_http.get.side_effect = [api_resp, pdf_resp]

    adapter = MoRTHDiscoveryAdapter(source=src, hbs_table=tbl, target_url=tbl.monitoring_endpoint_url, http_client=mock_http)
    with patch.object(adapter, "_discover_via_async_playwright", side_effect=RuntimeError("skip browser in unit test")):
        res = adapter.discover()

    assert res.success is True
    assert res.selected_candidate["artifact_type"] == "PDF"
    assert res.document_url.endswith("Basic_Road_Statistics_2020_22.pdf")
    assert res.raw_content.startswith(b"%PDF-1.4")


def test_dbie_wait_for_viewer_ready_checks_busy_overlay_and_enabled_control():
    fake_page = MagicMock()
    fake_page.is_closed.return_value = False
    fake_frame = MagicMock()
    fake_loc = MagicMock()
    fake_loc.is_disabled.return_value = False
    fake_frame.locator.return_value.first = fake_loc

    # First poll: busy overlay visible; second poll: overlay gone and export enabled
    with patch.object(ReportViewerExportHelper, "detect_viewer_frame", return_value=fake_frame), patch.object(
        ReportViewerExportHelper, "is_loading_overlay_visible", side_effect=[True, False]
    ), patch.object(
        ReportViewerExportHelper, "find_export_control", return_value={"selector": "button[title='Export']", "text": "Export"}
    ):
        fr = ReportViewerExportHelper.wait_for_viewer_ready(fake_page, timeout_seconds=5.0)
    assert fr is fake_frame


def test_pmgsy_async_playwright_runs_inside_active_asyncio_loop():
    src = Source(
        source_name="PMGSY",
        organization="PMGSY",
        publication_name="PMGSY",
        source_url="https://pmgsy.dord.gov.in/dbweb",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    tbl = HBSTable(
        table_number="150",
        table_name="State-wise Road Constructed under PMGSY",
        organization="PMGSY",
        monitoring_endpoint_url="https://pmgsy.dord.gov.in/dbweb",
        publication_target="latest",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    adapter = PMGSYDashboardAdapter(source=src, hbs_table=tbl, target_url="https://pmgsy.dord.gov.in/dbweb")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
    mock_xlsx = buf.getvalue()

    async def _fake_async(*args, **kwargs):
        return mock_xlsx, "PMGSY.xlsx", {"table_heading": "Progress", "table_row_count": 36}

    async def _run_inside_loop():
        with patch.object(adapter, "_acquire_via_playwright_async", side_effect=_fake_async):
            return adapter._acquire_via_playwright(
                "https://pmgsy.dord.gov.in/dbweb",
                MagicMock(),
                MagicMock(),
                "State-wise Road Constructed under PMGSY",
            )

    raw_bytes, fn, meta = asyncio.run(_run_inside_loop())
    assert fn == "PMGSY.xlsx"
    assert raw_bytes == mock_xlsx


# ---------------------------------------------------------------------------
# 4. Error Precedence, 403/404/503/TLS Classification & Redaction
# ---------------------------------------------------------------------------


def test_error_precedence_prevents_section_not_found_overwriting_technical_failures():
    orchestrator = TwoStageDiscoveryOrchestrator()

    # 1. TLS failure
    res_tls = SourceAccessResult(
        metadata=PublicationMetadata(source_name="Niryat", remarks="SECTION_NOT_FOUND"),
        raw_content=None,
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
        error_message="SSL_CERTIFICATE_FAILURE: Hostname mismatch",
    )
    failed, reason = orchestrator.evaluate_stage1_failure(res_tls)
    assert failed is True
    assert reason.startswith("SSL_CERTIFICATE_FAILURE")

    # 2. 403 Access Restricted
    res_403 = SourceAccessResult(
        metadata=PublicationMetadata(source_name="Railway", http_status=403, remarks="SECTION_NOT_FOUND"),
        raw_content=None,
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
        error_message="HTTP 403 Forbidden",
    )
    failed, reason = orchestrator.evaluate_stage1_failure(res_403)
    assert failed is True
    assert reason.startswith("ACCESS_RESTRICTED")

    # 3. 404 / 503 Source Unavailable
    for code in (404, 503):
        res_http = SourceAccessResult(
            metadata=PublicationMetadata(source_name="Demo", http_status=code, remarks="SECTION_NOT_FOUND"),
            raw_content=None,
            access_method_used="HTML",
            api_attempted=False,
            api_succeeded=False,
            error_message="",
        )
        failed, reason = orchestrator.evaluate_stage1_failure(res_http)
        assert failed is True
        assert reason.startswith("SOURCE_UNAVAILABLE")


def test_403_memoized_and_sensitive_query_params_redacted():
    client = ProductionHTTPClient(max_retries=1)
    mock_403 = MagicMock(status_code=403, headers={}, history=[], url="https://indianrailways.gov.in/test?token=secret123")
    with patch.object(client, "_request_with_ssl_recovery", return_value=mock_403) as mock_req:
        with pytest.raises(AccessDeniedError):
            client.get("https://indianrailways.gov.in/test?token=secret123")
        # Second call to same URL in same run must not repeat HTTP request
        with pytest.raises(AccessDeniedError):
            client.get("https://indianrailways.gov.in/test?token=secret123")
        assert mock_req.call_count == 1

    redacted = redact_url_for_log("https://example.com/export?token=abc123&lang=en&api_key=xyz")
    assert "abc123" not in redacted
    assert "xyz" not in redacted
    assert "lang=en" in redacted
