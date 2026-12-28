"""Comprehensive test suite for Census SRS Bulletin API verification and diagnostic pipeline.

Verifies:
1. Log raw API result summary (HTTP status, Content-Type, record count, keys, first 3 titles, candidate IDs, resource counts).
2. API response normalization: title, idno, catalogue URL, resources, resource URL, file name, extension, publication year/edition.
3. Trace every filter: Source identity, Target matching, Section matching, Keywords, Exclude keywords, Resource validation, with exact reasons.
4. Test Census configuration: API endpoint, parameters (ps=15, page=0, sk=SRSB, sort_by=title, sort_order=desc, include_resources=true) with trimmed sk="SRSB".
5. Verify Organization Identity: Rejection on mismatch (e.g. UDISE+ table with censusindia.gov.in API).
6. Resource extraction: Extract PDF download URL and verify catalogue URL is not used as document.
7. Latest edition ranking: Given 2024, 2023, 2022, selector chooses 2024.
8. Dry run non-mutating guarantee: No database records created, no baseline hash modified, no notifications sent.
9. Final dry run verification summary output.
"""

import inspect
import json
from unittest.mock import MagicMock, patch
import pytest
from requests.models import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    APIStatus,
    HBSTable,
    MonitoringHistory,
    NotificationLog,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.api_scraper import APIScraper
from scrapers.discovery import rank_and_select_latest_candidate
from services.dashboard_service import DashboardService


# ---------------------------------------------------------------------------
# Mock Payload matching official Census India NADA API response
# ---------------------------------------------------------------------------

CENSUS_NADA_API_RESPONSE = {
    "result": {
        "found": 15,
        "total": 15,
        "limit": 15,
        "offset": 0,
        "page": 0,
        "rows": [
            {
                "id": "47150",
                "idno": "SRS_Bulletin_2024_Vol_59_No_1",
                "title": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I",
                "url": "https://censusindia.gov.in/nada/index.php/catalog/47150",
                "resources": [
                    {
                        "resource_id": "51394",
                        "link": "https://censusindia.gov.in/nada/index.php/catalog/47150/download/51394/SRS_Bulletin_2024_Vol_59_No_1.pdf",
                        "ext": "pdf",
                        "title": "SRS_Bulletin_2024_Vol_59_No_1.pdf",
                    }
                ],
            },
            {
                "id": "46178",
                "idno": "SRS_Bulletin_2023_Vol_58_No_1",
                "title": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2023 VOLUME 58-I",
                "url": "https://censusindia.gov.in/nada/index.php/catalog/46178",
                "resources": [
                    {
                        "resource_id": "50426",
                        "link": "https://censusindia.gov.in/nada/index.php/catalog/46178/download/50426/SRS_Bulletin_2023_Vol_58_No_1.pdf",
                        "ext": "pdf",
                        "title": "SRS_Bulletin_2023_Vol_58_No_1.pdf",
                    }
                ],
            },
            {
                "id": "45567",
                "idno": "SRS_Bulletin_2022_Vol_57_No_1",
                "title": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2022 VOLUME 57-I",
                "url": "https://censusindia.gov.in/nada/index.php/catalog/45567",
                "resources": [
                    {
                        "resource_id": "49764",
                        "link": "https://censusindia.gov.in/nada/index.php/catalog/45567/download/49764/SRS_Bulletin_2022_Vol_57_No_1.pdf",
                        "ext": "pdf",
                        "title": "SRS_Bulletin_2022_Vol_57_No_1.pdf",
                    }
                ],
            },
            {
                "id": "41000",
                "idno": "SRS_Life_Tables_2020",
                "title": "SRS Based Abridged Life Tables 2016-2020",
                "url": "https://censusindia.gov.in/nada/index.php/catalog/41000",
                "resources": [
                    {
                        "resource_id": "43000",
                        "link": "https://censusindia.gov.in/nada/index.php/catalog/41000/download/43000/SRS_Life_Tables_2020.pdf",
                        "ext": "pdf",
                        "title": "SRS_Life_Tables_2020.pdf",
                    }
                ],
            },
        ],
    }
}


def _mock_response(url: str, content: bytes, status_code: int = 200, content_type: str = "application/json") -> Response:
    resp = Response()
    resp.status_code = status_code
    resp.url = url
    resp._content = content
    resp.headers["Content-Type"] = content_type
    return resp


# ---------------------------------------------------------------------------
# Test 1: Log Raw API Result Summary
# ---------------------------------------------------------------------------

def test_01_log_raw_api_result_summary(caplog):
    """1. Verify raw API result summary is logged without secrets."""
    src = Source(
        source_name="Census of India",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
        publication_name="SRS-BULLETIN",
        publication_type=PublicationType.API,
    )
    tbl = HBSTable(
        table_number="002",
        table_name="State-wise Birth Rate",
        publication_target="SRS-BULLETIN",
        source=src,
    )

    scraper = APIScraper(src, hbs_table=tbl)
    raw_json = json.dumps(CENSUS_NADA_API_RESPONSE).encode("utf-8")

    with caplog.at_level("INFO"):
        meta = scraper.extract_metadata(raw_json)

    assert meta.candidates_found == 4
    assert any("API Response Summary" in record.message for record in caplog.records)
    assert any("API Records Found" in record.message for record in caplog.records)


# ---------------------------------------------------------------------------
# Test 2: API Response Normalization
# ---------------------------------------------------------------------------

def test_02_api_response_normalization():
    """2. Confirm Census API fields are mapped into PublicationCandidate correctly."""
    src = Source(
        source_name="Census of India",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
        publication_name="SRS-BULLETIN",
        publication_type=PublicationType.API,
    )
    tbl = HBSTable(
        table_number="002",
        table_name="State-wise Birth Rate",
        publication_target="SRS-BULLETIN",
        source=src,
    )

    scraper = APIScraper(src, hbs_table=tbl)
    raw_json = json.dumps(CENSUS_NADA_API_RESPONSE).encode("utf-8")
    meta = scraper.extract_metadata(raw_json)

    assert len(meta.accepted_candidates) == 3
    cand_2024 = meta.accepted_candidates[0]
    assert cand_2024["title"] == "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I"
    assert cand_2024["idno"] == "SRS_Bulletin_2024_Vol_59_No_1"
    assert cand_2024["url"] == "https://censusindia.gov.in/nada/index.php/catalog/47150"
    assert cand_2024["document_url"] == "https://censusindia.gov.in/nada/index.php/catalog/47150/download/51394/SRS_Bulletin_2024_Vol_59_No_1.pdf"
    assert cand_2024["file_name"] == "SRS_Bulletin_2024_Vol_59_No_1.pdf"
    assert cand_2024["extension"] == "pdf"
    assert cand_2024["year"] == 2024


# ---------------------------------------------------------------------------
# Test 3: Trace Every Filter
# ---------------------------------------------------------------------------

def test_03_trace_every_filter():
    """3. Verify every candidate records detailed filtering decision and reasons."""
    src = Source(
        source_name="Census of India",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
        publication_name="SRS-BULLETIN",
        publication_type=PublicationType.API,
    )
    tbl = HBSTable(
        table_number="002",
        table_name="State-wise Birth Rate",
        publication_target="SRS-BULLETIN",
        publication_exclude_keywords="Life Tables",
        source=src,
    )

    scraper = APIScraper(src, hbs_table=tbl)
    raw_json = json.dumps(CENSUS_NADA_API_RESPONSE).encode("utf-8")
    meta = scraper.extract_metadata(raw_json)

    # 3 SRS Bulletins accepted, 1 Life Tables rejected
    assert len(meta.accepted_candidates) == 3
    assert len(meta.rejected_candidates) == 1

    rejected_life_tables = meta.rejected_candidates[0]
    assert "Life Tables" in rejected_life_tables["title"]
    assert rejected_life_tables["decision"] == "REJECTED"
    assert "exclude keyword" in rejected_life_tables["reason"].lower() or "publication target" in rejected_life_tables["reason"].lower()


# ---------------------------------------------------------------------------
# Test 4: Parameter Handling with sk="SRSB"
# ---------------------------------------------------------------------------

def test_04_api_parameters_parsed_and_passed():
    """4. Ensure API parameters are parsed and passed cleanly without whitespace."""
    src = Source(
        source_name="Census of India",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
        publication_name="SRS-BULLETIN",
        publication_type=PublicationType.API,
        api_parameters="ps=15\npage=0\nsk=SRSB  \nsort_by=title\nsort_order=desc\ninclude_resources=true",
    )
    tbl = HBSTable(
        table_number="002",
        table_name="State-wise Birth Rate",
        source=src,
    )

    scraper = APIScraper(src, hbs_table=tbl)
    params = scraper._parse_api_parameters()

    assert params["sk"] == "SRSB"  # Trailing whitespace stripped
    assert params["ps"] == "15"
    assert params["page"] == "0"
    assert params["include_resources"] == "true"


# ---------------------------------------------------------------------------
# Test 5: Organization Identity Mismatch Validation
# ---------------------------------------------------------------------------

def test_05_organization_identity_mismatch_rejected():
    """5. Reject test when organization is UDISE+ while API domain is censusindia.gov.in."""
    res = DashboardService.verify_official_api(
        api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
        publication_target="SRS-BULLETIN",
        table_name="UDISE School Enrolment",
        organization="Department of School Education and Literacy (UDISE+)",
    )

    assert res["success"] is False
    assert "Organization identity mismatch" in res["error"]
    assert "censusindia.gov.in" in res["error"]


# ---------------------------------------------------------------------------
# Test 6: Resource Extraction vs Catalogue URL
# ---------------------------------------------------------------------------

def test_06_resource_extraction_not_catalogue_url():
    """6. Ensure resource PDF URL is extracted and not the catalogue URL."""
    src = Source(
        source_name="Census of India",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
        publication_name="SRS-BULLETIN",
        publication_type=PublicationType.API,
    )
    tbl = HBSTable(
        table_number="002",
        table_name="State-wise Birth Rate",
        publication_target="SRS-BULLETIN",
        source=src,
    )

    scraper = APIScraper(src, hbs_table=tbl)
    raw_json = json.dumps(CENSUS_NADA_API_RESPONSE).encode("utf-8")

    pdf_bytes = b"%PDF-1.4 Mock Census PDF content for 2024"
    with patch.object(scraper, "safe_request", return_value=_mock_response("https://censusindia.gov.in/nada/index.php/catalog/47150/download/51394/SRS_Bulletin_2024_Vol_59_No_1.pdf", pdf_bytes, 200, "application/pdf")):
        meta = scraper.extract_metadata(raw_json)

    assert meta.document_url == "https://censusindia.gov.in/nada/index.php/catalog/47150/download/51394/SRS_Bulletin_2024_Vol_59_No_1.pdf"
    assert meta.publication_url == "https://censusindia.gov.in/nada/index.php/catalog/47150"
    assert meta.document_url != meta.publication_url
    assert meta.file_hash is not None


# ---------------------------------------------------------------------------
# Test 7: Latest Edition Ranking
# ---------------------------------------------------------------------------

def test_07_latest_edition_ranking_selects_2024():
    """7. Given 2024, 2023, 2022, rank_and_select_latest_candidate chooses 2024."""
    src = Source(
        source_name="Census of India",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
        publication_name="SRS-BULLETIN",
        publication_type=PublicationType.API,
    )
    tbl = HBSTable(
        table_number="002",
        table_name="State-wise Birth Rate",
        publication_target="SRS-BULLETIN",
        source=src,
    )

    scraper = APIScraper(src, hbs_table=tbl)
    raw_json = json.dumps(CENSUS_NADA_API_RESPONSE).encode("utf-8")
    meta = scraper.extract_metadata(raw_json)

    assert meta.publication_title == "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I"
    assert meta.publication_year == 2024


# ---------------------------------------------------------------------------
# Test 8: API Dry Run Does Not Modify Database State
# ---------------------------------------------------------------------------

def test_08_api_dry_run_does_not_modify_state(db_session: Session):
    """8. API dry-run verification does not create history, change baselines, or mutate tables."""
    history_count_before = db_session.scalar(select(func.count(MonitoringHistory.id)))
    table_count_before = db_session.scalar(select(func.count(HBSTable.id)))

    pdf_bytes = b"%PDF-1.4 Mock Census PDF content for 2024"
    with patch("scrapers.api_scraper.APIScraper.safe_request") as mock_safe:
        def side_effect(url, **kwargs):
            if "api/catalog/search" in url:
                return _mock_response(url, json.dumps(CENSUS_NADA_API_RESPONSE).encode("utf-8"), 200, "application/json")
            return _mock_response(url, pdf_bytes, 200, "application/pdf")

        mock_safe.side_effect = side_effect

        res = DashboardService.verify_official_api(
            api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
            publication_target="SRS-BULLETIN",
            table_name="State-wise Birth Rate",
            organization="Office of the Registrar General & Census Commissioner",
            api_parameters="sk=SRSB&include_resources=true",
        )

    assert res["success"] is True
    assert res["status"] == "VERIFIED"

    history_count_after = db_session.scalar(select(func.count(MonitoringHistory.id)))
    table_count_after = db_session.scalar(select(func.count(HBSTable.id)))

    assert history_count_after == history_count_before
    assert table_count_after == table_count_before


# ---------------------------------------------------------------------------
# Test 9: Complete Dry Run Output Structure
# ---------------------------------------------------------------------------

def test_09_dry_run_output_structure():
    """9. Verify complete structured return dictionary for UI display."""
    pdf_bytes = b"%PDF-1.4 Mock Census PDF content for 2024"
    with patch("scrapers.api_scraper.APIScraper.safe_request") as mock_safe:
        def side_effect(url, **kwargs):
            if "api/catalog/search" in url:
                return _mock_response(url, json.dumps(CENSUS_NADA_API_RESPONSE).encode("utf-8"), 200, "application/json")
            return _mock_response(url, pdf_bytes, 200, "application/pdf")

        mock_safe.side_effect = side_effect

        res = DashboardService.verify_official_api(
            api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
            publication_target="SRS-BULLETIN",
            table_name="State-wise Birth Rate",
            organization="Office of the Registrar General & Census Commissioner",
            api_parameters="ps=15&page=0&sk=SRSB&sort_by=title&sort_order=desc&include_resources=true",
        )

    assert res["success"] is True
    assert res["http_status"] == 200
    assert res["records_found"] == 4
    assert res["accepted_candidates_count"] == 3
    assert res["rejected_candidates_count"] == 1
    assert res["publication_title"] == "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I"
    assert "SRS_Bulletin_2024_Vol_59_No_1.pdf" in res["document_url"]
    assert res["file_hash"] is not None
    assert len(res["rejected_candidates"]) == 1


# ---------------------------------------------------------------------------
# Test 10: Explicit Method Signature Verification (No Masking **kwargs)
# ---------------------------------------------------------------------------

def test_10_verify_official_api_exact_signature():
    """10. Verify verify_official_api signature explicitly defines all parameters without **kwargs masking."""
    sig = inspect.signature(DashboardService.verify_official_api)
    params = sig.parameters

    # Must contain exact expected parameters
    expected_params = [
        "api_url",
        "publication_target",
        "publication_section",
        "publication_variant",
        "publication_keywords",
        "publication_exclude_keywords",
        "table_name",
        "organization",
        "api_parameters",
    ]
    for param_name in expected_params:
        assert param_name in params, f"Missing parameter '{param_name}' in verify_official_api signature"

    # Must NOT have **kwargs (VAR_KEYWORD)
    has_var_keyword = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    assert not has_var_keyword, "verify_official_api must not mask signature with **kwargs"


# ---------------------------------------------------------------------------
# Test 11: Reverse Organization Mismatch Validation (Census Table with UDISE API)
# ---------------------------------------------------------------------------

def test_11_reverse_organization_mismatch_rejected():
    """11. Reject test when organization is Census while API domain is udiseplus.gov.in."""
    res = DashboardService.verify_official_api(
        api_url="https://udiseplus.gov.in/api/report",
        publication_target="State-wise Birth Rate",
        table_name="State-wise Birth Rate",
        organization="Office of the Registrar General & Census Commissioner",
    )

    assert res["success"] is False
    assert "Organization identity mismatch" in res["error"]
    assert "udiseplus.gov.in" in res["error"]


# ---------------------------------------------------------------------------
# Test 12: Malformed API Response Handled Gracefully
# ---------------------------------------------------------------------------

def test_12_malformed_api_response_handled_gracefully():
    """12. Non-JSON API response returns clean failure dictionary without unhandled exception."""
    html_error_page = b"<html><body><h1>502 Bad Gateway</h1></body></html>"
    with patch("scrapers.api_scraper.APIScraper.safe_request") as mock_safe:
        mock_safe.return_value = _mock_response("https://api.gov.in/data", html_error_page, 200, "text/html")

        res = DashboardService.verify_official_api(
            api_url="https://api.gov.in/data",
            publication_target="Target Report",
            organization="Gov Organization",
        )

    assert res["success"] is False
    assert res["status"] == "FAILED"
    assert "Malformed API JSON response" in res["error"] or "No relevant publication" in res["error"]
    assert res["records_found"] == 0
    assert res["accepted_candidates_count"] == 0


# ---------------------------------------------------------------------------
# Test 13: HTTP Failure Handled Gracefully
# ---------------------------------------------------------------------------

def test_13_http_failure_handled_gracefully():
    """13. HTTP 404 or connection error returns structured failure without crashing."""
    from utils.exceptions import ScraperError

    with patch("scrapers.api_scraper.APIScraper.fetch", side_effect=ScraperError("HTTP 404 Not Found")):
        res = DashboardService.verify_official_api(
            api_url="https://api.gov.in/nonexistent",
            publication_target="Target Report",
            organization="Gov Organization",
        )

    assert res["success"] is False
    assert res["status"] == "FAILED"
    assert "404" in res["error"]


# ---------------------------------------------------------------------------
# Test 14: Missing Resource Falls Back Cleanly
# ---------------------------------------------------------------------------

def test_14_missing_resource_falls_back_to_candidate_hash():
    """14. When API records do not contain downloadable document links, candidate payload is hashed cleanly."""
    payload_without_resources = {
        "result": {
            "rows": [
                {
                    "title": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I",
                    "url": "https://censusindia.gov.in/nada/index.php/catalog/47150",
                    "year": 2024,
                }
            ]
        }
    }
    with patch("scrapers.api_scraper.APIScraper.safe_request") as mock_safe:
        mock_safe.return_value = _mock_response(
            "https://censusindia.gov.in/nada/index.php/api/catalog/search/",
            json.dumps(payload_without_resources).encode("utf-8"),
            200,
            "application/json",
        )

        res = DashboardService.verify_official_api(
            api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
            publication_target="SRS-BULLETIN",
            table_name="State-wise Birth Rate",
            organization="Census of India",
        )

    assert res["success"] is True
    assert res["status"] == "VERIFIED"
    assert res["file_hash"] is not None
    assert res["publication_title"] == "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I"


# ---------------------------------------------------------------------------
# Test 15: Dry Run Does Not Send Notifications
# ---------------------------------------------------------------------------

def test_15_dry_run_does_not_send_notifications(db_session: Session):
    """15. Dry run verification creates 0 NotificationLog entries."""
    notif_count_before = db_session.scalar(select(func.count(NotificationLog.id)))

    pdf_bytes = b"%PDF-1.4 Mock Census PDF content for 2024"
    with patch("scrapers.api_scraper.APIScraper.safe_request") as mock_safe:
        def side_effect(url, **kwargs):
            if "api/catalog/search" in url:
                return _mock_response(url, json.dumps(CENSUS_NADA_API_RESPONSE).encode("utf-8"), 200, "application/json")
            return _mock_response(url, pdf_bytes, 200, "application/pdf")

        mock_safe.side_effect = side_effect

        res = DashboardService.verify_official_api(
            api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
            publication_target="SRS-BULLETIN",
            organization="Office of the Registrar General & Census Commissioner",
        )

    assert res["success"] is True
    notif_count_after = db_session.scalar(select(func.count(NotificationLog.id)))
    assert notif_count_after == notif_count_before


# ---------------------------------------------------------------------------
# Test 16: Exact UI Caller Contract Compatibility
# ---------------------------------------------------------------------------

def test_16_ui_caller_contract_compatibility():
    """16. Exact keyword-argument call from dashboard/app.py executes without TypeError."""
    pdf_bytes = b"%PDF-1.4 Mock Census PDF content for 2024"
    with patch("scrapers.api_scraper.APIScraper.safe_request") as mock_safe:
        def side_effect(url, **kwargs):
            if "api/catalog/search" in url:
                return _mock_response(url, json.dumps(CENSUS_NADA_API_RESPONSE).encode("utf-8"), 200, "application/json")
            return _mock_response(url, pdf_bytes, 200, "application/pdf")

        mock_safe.side_effect = side_effect

        # Exact keyword arguments used in show_edit_table_dialog()
        v_res = DashboardService.verify_official_api(
            api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
            publication_target="SRS-BULLETIN",
            publication_section="SRS Bulletin",
            publication_variant=None,
            publication_keywords="SRS",
            publication_exclude_keywords="Death Rate",
            table_name="State-wise Birth Rate",
            organization="Census India",
            api_parameters="ps=15\npage=0\nsk=SRSB\nsort_by=title\nsort_order=desc\ninclude_resources=true",
        )

    assert v_res["success"] is True
    assert v_res["status"] == "VERIFIED"
    assert v_res["http_status"] == 200
    assert v_res["records_found"] == 4
    assert v_res["accepted_candidates_count"] >= 1
    assert v_res["document_url"] is not None


# ---------------------------------------------------------------------------
# Test 17: Chronological Ranking Over Arbitrary Years (2009 through 2024)
# ---------------------------------------------------------------------------

def test_17_chronological_ranking_over_arbitrary_years():
    """17. Multi-year API candidate dataset [2009, 2010, 2015, 2022, 2023, 2024] selects 2024."""
    years = [2009, 2010, 2015, 2022, 2023, 2024]
    candidates = [
        {
            "title": f"SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN {y} VOLUME {y-1965}-I",
            "url": f"https://censusindia.gov.in/nada/index.php/catalog/{y}",
            "document_url": f"https://censusindia.gov.in/download/{y}/SRS_Bulletin_{y}_Vol_{y-1965}_No_1.pdf",
            "file_name": f"SRS_Bulletin_{y}_Vol_{y-1965}_No_1.pdf",
            "year": y,
            "period": str(y),
        }
        for y in years
    ]

    selected = rank_and_select_latest_candidate(
        candidates,
        publication_target="SRS-BULLETIN",
    )

    assert selected is not None
    assert selected["year"] == 2024
    assert "2024" in selected["title"]
    assert "SRS_Bulletin_2024_Vol_59_No_1.pdf" in selected["document_url"]


# ---------------------------------------------------------------------------
# Test 18: Arbitrary API Order Independence ([2009, 2024, 2019, 2023, 2010])
# ---------------------------------------------------------------------------

def test_18_arbitrary_api_order_independence():
    """18. Candidates delivered in arbitrary/reversed order [2009, 2024, 2019, 2023, 2010] selects 2024."""
    shuffled_years = [2009, 2024, 2019, 2023, 2010]
    candidates = [
        {
            "title": f"SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN {y} VOLUME {y-1965}-I",
            "url": f"https://censusindia.gov.in/nada/index.php/catalog/{y}",
            "document_url": f"https://censusindia.gov.in/download/{y}/SRS_Bulletin_{y}_Vol_{y-1965}_No_1.pdf",
            "file_name": f"SRS_Bulletin_{y}_Vol_{y-1965}_No_1.pdf",
            "order_index": idx,
        }
        for idx, y in enumerate(shuffled_years)
    ]

    selected = rank_and_select_latest_candidate(
        candidates,
        publication_target="SRS-BULLETIN",
    )

    assert selected is not None
    assert selected["end_year"] == 2024
    assert "2024" in selected["title"]
    assert "SRS_Bulletin_2024_Vol_59_No_1.pdf" in selected["document_url"]


# ---------------------------------------------------------------------------
# Test 19: Multi-Year Ranges Chronological Ranking (2024-25 > 2023-24 > 2022-23)
# ---------------------------------------------------------------------------

def test_19_multi_year_ranges_chronological_ranking():
    """19. Year range candidates [2022-23, 2024-25, 2023-24] rank chronologically and select 2024-25."""
    candidates = [
        {
            "title": "UDISE+ Report 2022-23",
            "url": "https://udiseplus.gov.in/report_2022_23.pdf",
            "document_url": "https://udiseplus.gov.in/report_2022_23.pdf",
            "order_index": 0,
        },
        {
            "title": "UDISE+ Report 2024-25",
            "url": "https://udiseplus.gov.in/report_2024_25.pdf",
            "document_url": "https://udiseplus.gov.in/report_2024_25.pdf",
            "order_index": 1,
        },
        {
            "title": "UDISE+ Report 2023-24",
            "url": "https://udiseplus.gov.in/report_2023_24.pdf",
            "document_url": "https://udiseplus.gov.in/report_2023_24.pdf",
            "order_index": 2,
        },
    ]

    selected = rank_and_select_latest_candidate(
        candidates,
        publication_target="UDISE+ Report",
    )

    assert selected is not None
    assert selected["period"] == "2024-2025" or selected["period"] == "2024-25"
    assert selected["end_year"] == 2025
    assert "report_2024_25.pdf" in selected["document_url"]


# ---------------------------------------------------------------------------
# Test 20: Full Census API Verification Pipeline Selects 2024 with Document Hash
# ---------------------------------------------------------------------------

def test_20_census_api_verification_pipeline_selects_2024_with_document_hash():
    """20. End-to-end Census verification selects 2024, resolves PDF, hashes PDF bytes."""
    full_api_response = {
        "result": {
            "rows": [
                {
                    "id": "42692",
                    "idno": "SRS_Bulletin_2009_Vol_45_No_1",
                    "title": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2009 VOLUME 45-I",
                    "url": "https://censusindia.gov.in/nada/index.php/catalog/42692",
                    "resources": [
                        {
                            "resource_id": "46362",
                            "title": "SRS_Bulletin_2009_Vol_45_No_1.pdf",
                            "link": "https://censusindia.gov.in/nada/index.php/catalog/42692/download/46362/SRS_Bulletin_2009_Vol_45_No_1.pdf",
                            "ext": "pdf",
                        }
                    ],
                },
                {
                    "id": "47150",
                    "idno": "SRS_Bulletin_2024_Vol_59_No_1",
                    "title": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I",
                    "url": "https://censusindia.gov.in/nada/index.php/catalog/47150",
                    "resources": [
                        {
                            "resource_id": "51394",
                            "title": "SRS_Bulletin_2024_Vol_59_No_1.pdf",
                            "link": "https://censusindia.gov.in/nada/index.php/catalog/47150/download/51394/SRS_Bulletin_2024_Vol_59_No_1.pdf",
                            "ext": "pdf",
                        }
                    ],
                },
            ]
        }
    }

    pdf_2024_bytes = b"%PDF-1.4 Official SRS Bulletin 2024 Vol 59 No 1 Binary Content"
    with patch("scrapers.api_scraper.APIScraper.safe_request") as mock_safe:
        def side_effect(url, **kwargs):
            if "api/catalog/search" in url:
                return _mock_response(url, json.dumps(full_api_response).encode("utf-8"), 200, "application/json")
            if "51394" in url or "2024" in url:
                return _mock_response(url, pdf_2024_bytes, 200, "application/pdf")
            return _mock_response(url, b"other bytes", 200, "application/pdf")

        mock_safe.side_effect = side_effect

        res = DashboardService.verify_official_api(
            api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
            publication_target="SRS-BULLETIN",
            organization="Office of the Registrar General & Census Commissioner",
            table_name="State-wise Birth Rate",
            api_parameters="ps=15\npage=0\nsk=SRSB\nsort_by=title\nsort_order=desc\ninclude_resources=true",
        )

    assert res["success"] is True
    assert res["status"] == "VERIFIED"
    assert res["http_status"] == 200
    assert res["records_found"] == 2
    assert res["publication_title"] == "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I"
    assert res["publication_year"] == 2024
    assert res["publication_period"] == "2024"
    assert "SRS_Bulletin_2024_Vol_59_No_1.pdf" in (res["document_url"] or "")
    import hashlib
    expected_hash = hashlib.sha256(pdf_2024_bytes).hexdigest()
    assert res["file_hash"] == expected_hash

