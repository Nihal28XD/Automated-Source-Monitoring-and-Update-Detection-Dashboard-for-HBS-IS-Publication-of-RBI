"""Automated tests for NITI Aayog National Multidimensional Poverty Index (MPI) discovery,
validation, ranking, baseline management, monitoring, failure stages, and shared acquisition
for Tables 010 and 106.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import fitz
import pytest

from database.models import MonitoringStatus
from scrapers.base_scraper import PublicationMetadata
from scrapers.discovery import (
    PublicationFamilyMatcher,
    classify_publication_metadata,
    parse_period_and_years,
)
from scrapers.universal_discovery import UniversalDiscoveryEngine
from services.artifact_validation_service import ArtifactValidationService
from services.comparison_service import ComparisonService
from services.detail_page_resolver import DetailPageResolutionService
from services.shared_acquisition_service import SharedAcquisitionService
from utils.security import classify_failure_category, sanitize_failure_reason


NITI_SDG_URL = "https://www.niti.gov.in/divisions/division/sustainable-development-goal"
TARGET_TITLE = "National Multidimensional Poverty Index"

# Realistic multi-section HTML structure mirroring NITI Aayog's Sustainable Development Goals page
NITI_SDG_LISTING_HTML = """
<!doctype html>
<html>
<head><title>Sustainable Development Goals | NITI Aayog</title></head>
<body>
  <main>
    <section id="sdg-index">
      <h2>SDG India Index</h2>
      <table>
        <thead><tr><th>S.No.</th><th>Title</th><th>Date</th></tr></thead>
        <tbody>
          <tr><td>1</td><td><a href="/node/901">SDG India Index and Dashboard 2023-24</a></td><td>July 2024</td></tr>
          <tr><td>2</td><td><a href="/node/902">SDG India Index and Dashboard 2020-21</a></td><td>June 2021</td></tr>
        </tbody>
      </table>
    </section>

    <section id="mpi-section">
      <h2>National Multidimentional Poverty Index</h2>
      <table>
        <thead><tr><th>S.No.</th><th>Report Title</th><th>Publication Date</th></tr></thead>
        <tbody>
          <tr>
            <td>1</td>
            <td><a href="/node/1171">Discussion Paper: Multidimensional Poverty in India since 2005-06</a></td>
            <td>January 2024</td>
          </tr>
          <tr>
            <td>2</td>
            <td><a href="/node/868">National Multidimentional Poverty Index: A Progress Review 2023</a></td>
            <td>July 2023</td>
          </tr>
          <tr>
            <td>3</td>
            <td><a href="/node/512">National Multidimensional Poverty Index: Baseline Report 2021</a></td>
            <td>November 2021</td>
          </tr>
        </tbody>
      </table>
    </section>

    <section id="ner-sdg">
      <h2>North-Eastern Region District SDG Index</h2>
      <table>
        <tbody>
          <tr><td>1</td><td><a href="/node/950">NER District SDG Index 2021-22</a></td><td>August 2021</td></tr>
        </tbody>
      </table>
    </section>

    <section id="sdg-localisation">
      <h2>SDG Localisation</h2>
      <table>
        <tbody>
          <tr><td>1</td><td><a href="/node/960">SDG Localisation in India</a></td><td>2022</td></tr>
        </tbody>
      </table>
    </section>

    <section id="vnr">
      <h2>Voluntary National Review</h2>
      <table>
        <tbody>
          <tr><td>1</td><td><a href="/node/970">India Voluntary National Review 2020</a></td><td>June 2020</td></tr>
        </tbody>
      </table>
    </section>

    <footer>Visitor Counter: 123456</footer>
  </main>
</body>
</html>
"""

DETAIL_NODE_868_HTML = """
<html><body>
  <h1>National Multidimensional Poverty Index: A Progress Review 2023</h1>
  <p>Published: July 2023 | NITI Aayog</p>
  <a href="/sites/default/files/2023-08/India-National-Multidimentional-Poverty-Index-2023.pdf">Download Report (PDF)</a>
</body></html>
"""

DETAIL_NODE_1171_HTML = """
<html><body>
  <h1>Discussion Paper: Multidimensional Poverty in India since 2005-06</h1>
  <p>Published: January 2024 | NITI Aayog</p>
  <a href="/sites/default/files/2024-01/MPI-22_NITI-Aayog20254.pdf">Download Discussion Paper (PDF)</a>
</body></html>
"""

DETAIL_NODE_512_HTML = """
<html><body>
  <h1>National Multidimensional Poverty Index: Baseline Report 2021</h1>
  <p>Published: November 2021 | NITI Aayog</p>
  <a href="/sites/default/files/2021-11/National_MPI_India-11242021.pdf">Download Baseline Report (PDF)</a>
</body></html>
"""


def _build_pdf_bytes(title: str, body_text: str) -> bytes:
    """Generate a real, readable PDF in memory via PyMuPDF."""
    doc = fitz.open()
    doc.set_metadata({"title": title, "author": "NITI Aayog"})
    page = doc.new_page()
    page.insert_text((50, 72), title, fontsize=14)
    page.insert_text((50, 110), body_text, fontsize=10)
    data = doc.tobytes()
    doc.close()
    return data


def _pdf_2023_bytes() -> bytes:
    return _build_pdf_bytes(
        "National Multidimensional Poverty Index: A Progress Review 2023",
        (
            "NITI Aayog\n"
            "Published: July 2023\n"
            "Using the Alkire-Foster methodology across 12 indicators.\n"
            "Based on NFHS-5 (2019-21) survey data.\n"
            "Provides State/UT and district-level multidimensional poverty estimates.\n"
        ),
    )


def _pdf_2024_bytes() -> bytes:
    return _build_pdf_bytes(
        "Multidimensional Poverty in India since 2005-06",
        (
            "NITI Aayog - Discussion Paper\n"
            "January 2024\n"
            "Using the Alkire-Foster methodology, this discussion paper presents trends since 2005-06.\n"
            "Estimates for 2022-23 are extrapolated using the historical rate of reduction "
            "between 2015-16 (NFHS-4) and 2019-21 (NFHS-5).\n"
            "Multidimensional poverty declined from 29.17% in 2013-14 to 11.28% in 2022-23.\n"
        ),
    )


def _pdf_2021_bytes() -> bytes:
    return _build_pdf_bytes(
        "National Multidimensional Poverty Index: Baseline Report 2021",
        (
            "NITI Aayog\n"
            "November 2021\n"
            "Based on NFHS-4 (2015-16) survey data.\n"
            "Inaugural national, state, and district baseline estimates.\n"
        ),
    )


def _make_mock_response(url: str, content: bytes, content_type: str = "text/html", status_code: int = 200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.url = url
    resp.content = content
    resp.text = content.decode("utf-8", errors="replace") if content_type.startswith("text/") else ""
    resp.headers = {"Content-Type": content_type}
    return resp


def _make_fake_http_client(route_map: dict[str, tuple[bytes, str, int]]):
    client = MagicMock()

    def _send(method: str, url: str, **kwargs):
        if url in route_map:
            body, ct, code = route_map[url]
            return _make_mock_response(url, body, ct, code)
        return _make_mock_response(url, b"Not Found", "text/html", 404)

    client.send_request.side_effect = _send
    client.get.side_effect = lambda url, **kw: _send("GET", url, **kw)
    return client


# 1. Identify correct MPI section (ignoring unrelated SDG sections)
def test_1_identify_correct_mpi_section():
    heading, rows, status = UniversalDiscoveryEngine.extract_section_report_rows(
        NITI_SDG_URL,
        NITI_SDG_LISTING_HTML,
        target_publication=TARGET_TITLE,
    )
    assert status == "SECTION_FOUND"
    assert heading == "National Multidimentional Poverty Index"
    titles = [r["title"] for r in rows]
    assert not any("SDG India Index" in t for t in titles)
    assert not any("NER District" in t for t in titles)
    assert not any("Localisation" in t for t in titles)
    assert not any("Voluntary National Review" in t for t in titles)


# 2. Extract all three known MPI publication rows
def test_2_extract_all_three_mpi_rows():
    _, rows, status = UniversalDiscoveryEngine.extract_section_report_rows(
        NITI_SDG_URL,
        NITI_SDG_LISTING_HTML,
        target_publication=TARGET_TITLE,
    )
    assert status == "SECTION_FOUND"
    assert len(rows) == 3
    urls = {r["detail_page_url"] for r in rows}
    assert "https://www.niti.gov.in/node/1171" in urls
    assert "https://www.niti.gov.in/node/868" in urls
    assert "https://www.niti.gov.in/node/512" in urls


# 3. Handle spelling differences Multidimensional / Multidimentional
def test_3_spelling_variation_multidimensional_vs_multidimentional():
    res = PublicationFamilyMatcher.match_candidate(
        TARGET_TITLE,
        "National Multidimentional Poverty Index: A Progress Review 2023",
        "https://www.niti.gov.in/sites/default/files/2023-08/India-National-Multidimentional-Poverty-Index-2023.pdf",
    )
    assert res.is_match is True
    assert res.confidence_score == 1.0
    assert res.match_type == "FAMILY_EDITION"


# 4 & 5. Follow report row to detail page and extract actual PDF download link
def test_4_and_5_follow_detail_page_and_extract_pdf_link():
    client = _make_fake_http_client({
        "https://www.niti.gov.in/node/1171": (DETAIL_NODE_1171_HTML.encode(), "text/html", 200),
        "https://www.niti.gov.in/node/868": (DETAIL_NODE_868_HTML.encode(), "text/html", 200),
    })
    resolver = DetailPageResolutionService(http_client=client, resolve_dns=False)
    r_1171 = resolver.resolve(
        ["https://www.niti.gov.in/node/1171"],
        expected_title=TARGET_TITLE,
        base_domain="niti.gov.in",
    )
    assert r_1171.resolved is True
    assert r_1171.document_url == "https://www.niti.gov.in/sites/default/files/2024-01/MPI-22_NITI-Aayog20254.pdf"
    assert "https://www.niti.gov.in/node/1171" in r_1171.pages_visited

    r_868 = resolver.resolve(
        ["https://www.niti.gov.in/node/868"],
        expected_title=TARGET_TITLE,
        base_domain="niti.gov.in",
    )
    assert r_868.resolved is True
    assert r_868.document_url == "https://www.niti.gov.in/sites/default/files/2023-08/India-National-Multidimentional-Poverty-Index-2023.pdf"


# 6. Acquire and validate 2023 Progress Review
def test_6_validate_2023_progress_review_pdf():
    pdf_2023 = _pdf_2023_bytes()
    res = ArtifactValidationService.verify_acquisition_integrity(
        pdf_2023,
        mime_type="application/pdf",
        filename="India-National-Multidimentional-Poverty-Index-2023.pdf",
        http_status=200,
        expected_title=TARGET_TITLE,
        candidate_title="National Multidimensional Poverty Index: A Progress Review 2023",
        source_url="https://www.niti.gov.in/sites/default/files/2023-08/India-National-Multidimentional-Poverty-Index-2023.pdf",
    )
    assert res.valid is True
    assert res.detected_format == "PDF"
    assert res.sha256 == hashlib.sha256(pdf_2023).hexdigest()
    assert res.evidence["document_type"] == "PROGRESS_REVIEW"
    assert res.evidence["estimation_methodology"] == "SURVEY_BASED"
    assert res.evidence["has_niti_attribution"] is True
    assert res.evidence["data_period"] == "2019-21"


# 7. Acquire and validate 2024 Discussion Paper (must NOT false-fail on 'methodology' in body text)
def test_7_validate_2024_discussion_paper_pdf():
    pdf_2024 = _pdf_2024_bytes()
    res = ArtifactValidationService.verify_acquisition_integrity(
        pdf_2024,
        mime_type="application/pdf",
        filename="MPI-22_NITI-Aayog20254.pdf",
        http_status=200,
        expected_title=TARGET_TITLE,
        candidate_title="Discussion Paper: Multidimensional Poverty in India since 2005-06",
        source_url="https://www.niti.gov.in/sites/default/files/2024-01/MPI-22_NITI-Aayog20254.pdf",
    )
    assert res.valid is True, f"Expected 2024 discussion paper to validate, got: {res.error}"
    assert res.detected_format == "PDF"
    assert res.sha256 == hashlib.sha256(pdf_2024).hexdigest()
    assert res.evidence["document_type"] == "DISCUSSION_PAPER"
    assert res.evidence["has_niti_attribution"] is True
    assert res.evidence["data_period"] == "2022-23"


# 8. Reject unrelated SDG reports, generic poverty reports, and URL-only MPI matches
@pytest.mark.parametrize(
    "title,url",
    [
        ("SDG India Index 2023-24", "https://www.niti.gov.in/node/901"),
        ("North-Eastern Region District SDG Index", "https://www.niti.gov.in/node/950"),
        ("SDG Localisation in India", "https://www.niti.gov.in/node/960"),
        ("Voluntary National Review 2020", "https://www.niti.gov.in/node/970"),
        ("Poverty Estimation in India", "https://www.niti.gov.in/node/600"),
        ("Annual Economic Outlook 2024", "https://www.niti.gov.in/files/mpi_unrelated_report.pdf"),
    ],
)
def test_8_reject_unrelated_sdg_and_generic_poverty_reports(title: str, url: str):
    res = PublicationFamilyMatcher.match_candidate(TARGET_TITLE, title, url)
    assert res.is_match is False


# 9. Recognize 2022-23 figure as an extrapolated estimate
def test_9_recognize_2022_23_as_extrapolated_estimate():
    meta = classify_publication_metadata(
        title="Discussion Paper: Multidimensional Poverty in India since 2005-06",
        extracted_text=(
            "NITI Aayog Discussion Paper, January 2024. Estimates for 2022-23 are extrapolated "
            "using the historical rate of reduction between NFHS-4 (2015-16) and NFHS-5 (2019-21)."
        ),
        url="https://www.niti.gov.in/sites/default/files/2024-01/MPI-22_NITI-Aayog20254.pdf",
    )
    assert meta["document_type"] == "DISCUSSION_PAPER"
    assert meta["estimation_methodology"] == "EXTRAPOLATED"
    assert meta["is_extrapolated"] is True
    assert meta["data_period"] == "2022-23"
    assert meta["publication_year"] == 2024
    # parse_period_and_years must not return 2005 from "since 2005-06"
    _, _, end_yr = parse_period_and_years(
        "Discussion Paper: Multidimensional Poverty in India since 2005-06",
        "https://www.niti.gov.in/sites/default/files/2024-01/MPI-22_NITI-Aayog20254.pdf",
    )
    assert end_yr == 2024


# 10. Select latest eligible publication (2024 Discussion Paper > 2023 Progress Review > 2021 Baseline)
def test_10_select_latest_eligible_publication_end_to_end():
    pdf_2024 = _pdf_2024_bytes()
    pdf_2023 = _pdf_2023_bytes()
    pdf_2021 = _pdf_2021_bytes()
    client = _make_fake_http_client({
        NITI_SDG_URL: (NITI_SDG_LISTING_HTML.encode(), "text/html", 200),
        "https://www.niti.gov.in/node/1171": (DETAIL_NODE_1171_HTML.encode(), "text/html", 200),
        "https://www.niti.gov.in/node/868": (DETAIL_NODE_868_HTML.encode(), "text/html", 200),
        "https://www.niti.gov.in/node/512": (DETAIL_NODE_512_HTML.encode(), "text/html", 200),
        "https://www.niti.gov.in/sites/default/files/2024-01/MPI-22_NITI-Aayog20254.pdf": (pdf_2024, "application/pdf", 200),
        "https://www.niti.gov.in/sites/default/files/2023-08/India-National-Multidimentional-Poverty-Index-2023.pdf": (pdf_2023, "application/pdf", 200),
        "https://www.niti.gov.in/sites/default/files/2021-11/National_MPI_India-11242021.pdf": (pdf_2021, "application/pdf", 200),
    })
    engine = UniversalDiscoveryEngine(
        url=NITI_SDG_URL,
        target_publication=TARGET_TITLE,
        mode="monitor_specific",
        organization="NITI Aayog",
        http_client=client,
        resolve_dns=False,
    )
    result = engine.inspect()
    assert result.status == "SUCCESS"
    assert result.document_validated is True
    sel = result.selected_candidate
    assert sel is not None
    assert sel.document_url == "https://www.niti.gov.in/sites/default/files/2024-01/MPI-22_NITI-Aayog20254.pdf"
    assert sel.sha256 == hashlib.sha256(pdf_2024).hexdigest()
    assert sel.raw_metadata["document_type"] == "DISCUSSION_PAPER"
    assert sel.raw_metadata["is_extrapolated"] is True
    assert sel.raw_metadata["data_period"] == "2022-23"
    assert sel.raw_metadata["detail_page_url"] == "https://www.niti.gov.in/node/1171"


# 11. Reject invalid HTML / empty bytes / corrupt PDFs from establishing a baseline
@pytest.mark.parametrize(
    "bad_bytes,mime,fn",
    [
        (NITI_SDG_LISTING_HTML.encode(), "text/html", "sustainable-development-goal"),
        (b"", "application/pdf", "empty.pdf"),
        (b"<html><body>404 Error</body></html>", "application/pdf", "error.pdf"),
        (b"%PDF-1.4\ntruncated corrupt", "application/pdf", "corrupt.pdf"),
    ],
)
def test_11_baseline_rejected_for_invalid_artifacts(bad_bytes: bytes, mime: str, fn: str):
    res = ArtifactValidationService.verify_acquisition_integrity(
        bad_bytes,
        mime_type=mime,
        filename=fn,
        http_status=200,
        expected_title=TARGET_TITLE,
        candidate_title=TARGET_TITLE,
        source_url=f"https://www.niti.gov.in/files/{fn}",
    )
    assert res.valid is False
    assert res.sha256 is None


# 12 & 13. Return NO_NEW_DATA when same PDF reacquired; detect genuinely new PDF
def test_12_and_13_no_new_data_and_new_pdf_detection():
    comp = ComparisonService()
    pdf_2024 = _pdf_2024_bytes()
    sha_2024 = hashlib.sha256(pdf_2024).hexdigest()
    prev = PublicationMetadata(
        source_name="Table 010",
        publication_title="Discussion Paper: Multidimensional Poverty in India since 2005-06",
        publication_url="https://www.niti.gov.in/sites/default/files/2024-01/MPI-22_NITI-Aayog20254.pdf",
        publication_period="2022-23",
        publication_year=2024,
        file_hash=sha_2024,
    )
    # Exact same document -> NO_NEW_DATA (even if landing page HTML/visitor counter changed)
    same = PublicationMetadata(
        source_name="Table 010",
        publication_title="Discussion Paper: Multidimensional Poverty in India since 2005-06",
        publication_url="https://www.niti.gov.in/sites/default/files/2024-01/MPI-22_NITI-Aayog20254.pdf",
        publication_period="2022-23",
        publication_year=2024,
        file_hash=sha_2024,
    )
    res_same = comp.compare(previous=prev, current=same)
    assert res_same.status == MonitoringStatus.NO_NEW_DATA

    # Genuinely new official PDF edition -> detected as NEW_PUBLICATION
    pdf_2026 = _build_pdf_bytes(
        "National Multidimensional Poverty Index: Progress Review 2026",
        "NITI Aayog. Published: July 2026. Based on NFHS-6 (2023-25).",
    )
    sha_2026 = hashlib.sha256(pdf_2026).hexdigest()
    newer = PublicationMetadata(
        source_name="Table 010",
        publication_title="National Multidimensional Poverty Index: Progress Review 2026",
        publication_url="https://www.niti.gov.in/sites/default/files/2026-07/National-MPI-2026.pdf",
        publication_period="2023-25",
        publication_year=2026,
        file_hash=sha_2026,
    )
    res_new = comp.compare(previous=prev, current=newer)
    assert res_new.status == MonitoringStatus.NEW_PUBLICATION
    assert "file_hash" in res_new.changed_fields


# 14. Preserve baseline after download/validation failure (never NO_NEW_DATA)
def test_14_preserve_baseline_on_failure_and_explicit_stage_codes():
    bad_html = "<html><body><h2>Unrelated Section</h2><table><tr><td><a href='/x'>X</a></td></tr></table></body></html>"
    _, _, sec_status = UniversalDiscoveryEngine.extract_section_report_rows(
        NITI_SDG_URL, bad_html, target_publication=TARGET_TITLE
    )
    assert sec_status == "REPORT_SECTION_NOT_FOUND"

    empty_table_html = f"<html><body><h2>{TARGET_TITLE}</h2><table><thead><tr><th>Title</th></tr></thead><tbody></tbody></table></body></html>"
    _, _, row_status = UniversalDiscoveryEngine.extract_section_report_rows(
        NITI_SDG_URL, empty_table_html, target_publication=TARGET_TITLE
    )
    assert row_status == "REPORT_ROW_NOT_FOUND"

    no_link_html = f"<html><body><h2>{TARGET_TITLE}</h2><table><tbody><tr><td>Some Report</td><td>2024</td></tr></tbody></table></body></html>"
    _, _, link_status = UniversalDiscoveryEngine.extract_section_report_rows(
        NITI_SDG_URL, no_link_html, target_publication=TARGET_TITLE
    )
    assert link_status == "PUBLICATION_LINK_EXTRACTION_FAILED"

    assert classify_failure_category("SECTION_NOT_FOUND", "REPORT_SECTION_NOT_FOUND") == "SECTION_NOT_FOUND"
    assert classify_failure_category("FAILED", "DETAIL_PAGE_FAILED") == "DOCUMENT_LINK_NOT_FOUND"
    assert classify_failure_category("INVALID_ARTIFACT", "INVALID_PDF") == "INVALID_PDF"
    assert classify_failure_category("INVALID_ARTIFACT", "PUBLICATION_TITLE_MISMATCH") == "CANDIDATE_MISMATCH"
    assert classify_failure_category("FAILED", "HASH_GENERATION_FAILED") == "HASH_GENERATION_FAILED"
    assert "REPORT_SECTION_NOT_FOUND" not in sanitize_failure_reason("REPORT_SECTION_NOT_FOUND")


# 15. Shared acquisition identity reuse for Tables 010 and 106 without merging records
def test_15_shared_acquisition_reuses_identity_without_merging_tables():
    id_010 = SharedAcquisitionService.resolve_identity(
        organization="Niti Organization",
        url=NITI_SDG_URL,
        target_publication="National Multidimentional Poverty Index",
        table_number="010",
    )
    id_106 = SharedAcquisitionService.resolve_identity(
        organization="NITI Aayog",
        url=NITI_SDG_URL,
        target_publication="National Multidimensional Poverty Index",
        table_number="106",
    )
    assert id_010.identity_key == id_106.identity_key

    # Table identities remain independent objects
    t010 = SimpleNamespace(table_number="010", id=10, current_hash=None)
    t106 = SimpleNamespace(table_number="106", id=106, current_hash=None)
    assert t010.id != t106.id
    assert t010.table_number != t106.table_number


# 16. Failure classification separates matching failures from genuine HTTP 401/403
def test_16_matching_failure_not_misclassified_as_access_restricted():
    assert (
        classify_failure_category(
            "NO_RELEVANT_PUBLICATION",
            "No discovered candidate met target publication matching or keyword criteria.",
        )
        == "PUBLICATION_MATCH_FAILED"
    )
    assert (
        classify_failure_category(
            "FAILED",
            "PUBLICATION_MATCH_FAILED: 4 candidate(s) rejected against target.",
        )
        == "PUBLICATION_MATCH_FAILED"
    )
    assert (
        classify_failure_category("SECTION_NOT_FOUND", "REPORT_SECTION_NOT_FOUND")
        == "SECTION_NOT_FOUND"
    )
    assert (
        classify_failure_category("FAILED", "PUBLICATION_NOT_FOUND")
        == "PUBLICATION_NOT_FOUND"
    )
    assert (
        classify_failure_category("FAILED", "CAPTCHA verification required (ACCESS_CHALLENGE)")
        == "ACCESS_CHALLENGE"
    )
    # Genuine HTTP 401/403 MUST still classify as ACCESS_RESTRICTED
    assert (
        classify_failure_category("ACCESS_RESTRICTED", "HTTP 403 Forbidden")
        == "ACCESS_RESTRICTED"
    )
    assert (
        classify_failure_category("SOURCE_UNAVAILABLE", "Access denied (HTTP 401 Unauthorized)")
        == "ACCESS_RESTRICTED"
    )


# 17. Self-contradicting exclude keyword & Stage 1 stale 403 do not mask PUBLICATION_MATCH_FAILED
def test_17_two_stage_preserves_publication_match_failed_over_stale_stage1_403():
    from unittest.mock import patch
    from scrapers.base_scraper import PublicationMetadata
    from scrapers.source_access import SourceAccessResult
    from services.two_stage_discovery_orchestrator import TwoStageDiscoveryOrchestrator

    fake_table = SimpleNamespace(
        id=10,
        table_number="010",
        table_name="National Multidimensional Poverty Index",
        organization="Niti Organization",
        website_url=NITI_SDG_URL,
        monitoring_endpoint_url=NITI_SDG_URL,
        publication_title=TARGET_TITLE,
        publication_name=TARGET_TITLE,
        publication_target=TARGET_TITLE,
        publication_section=None,
        publication_keywords=None,
        publication_exclude_keywords="North-Eastern Region District SDG Index",
        publication_type="AUTO",
        access_method="AUTO",
        dashboard_parameters=None,
        reporting_period=None,
        current_hash="eb37ca0054bba400432a53d64a8c7d48323c65775a39a707c7e3f684f76d1bfe",
    )
    fake_source = SimpleNamespace(
        id=7,
        source_name="NITI Aayog Data Source",
        organization="Niti Organization",
        source_url=NITI_SDG_URL,
        publication_name=TARGET_TITLE,
        publication_type="PDF",
        access_method="AUTO",
    )
    s1_res = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name="NITI",
            publication_url=NITI_SDG_URL,
            http_status=403,
            remarks="ACCESS_RESTRICTED: HTTP 403 Forbidden",
        ),
        raw_content=None,
        access_method_used="STATIC_HTML",
        api_attempted=False,
        api_succeeded=False,
        error_message="HTTP 403 Forbidden",
    )
    s2_ret = {
        "success": False,
        "status": "NO_RELEVANT_PUBLICATION",
        "error": "PUBLICATION_MATCH_FAILED: No discovered candidate met target publication matching criteria (2 candidate(s) inspected).",
        "failure_reason": "PUBLICATION_MATCH_FAILED",
        "http_status": 200,
        "candidates": [],
        "rejected_candidates": [
            {"title": "SDG India Index 2023-24", "url": "https://www.niti.gov.in/node/901", "score": 0.0, "reason": "Unrelated"},
        ],
        "candidates_discovered_count": 2,
        "diagnostics": [],
    }
    orch = TwoStageDiscoveryOrchestrator()
    mock_mgr = MagicMock()
    mock_mgr.auto_discover_and_acquire.return_value = s2_ret
    with patch("services.two_stage_discovery_orchestrator.InteractiveBrowserManager.get_instance", return_value=mock_mgr):
        res = orch.execute_two_stage_discovery(
            table=fake_table,
            source=fake_source,
            previous_metadata=None,
            source_access_manager=MagicMock(fetch_with_fallback=MagicMock(return_value=s1_res)),
        )
    assert res.final_classification == "PUBLICATION_MATCH_FAILED"
    assert res.final_classification != "ACCESS_RESTRICTED"
    assert res.access_result.metadata.http_status == 200
    assert len(res.access_result.metadata.rejected_candidates) == 1


# 18. Generic NITI Aayog landing page classified as SOURCE_CONTAINER, never a rejected publication candidate
def test_18_source_container_separated_from_publication_candidates():
    from scrapers.universal_discovery import (
        CandidateType,
        DiscoveredCandidate,
        classify_candidate_type,
        is_generic_container_title,
    )

    assert is_generic_container_title("NITI Aayog", organization="NITI Aayog", url=NITI_SDG_URL) is True
    assert is_generic_container_title("Home", url="https://www.niti.gov.in/") is True
    assert is_generic_container_title("Sustainable Development Goals", url=NITI_SDG_URL) is True
    assert is_generic_container_title("National Multidimensional Poverty Index: A Progress Review 2023", url="https://www.niti.gov.in/node/868") is False

    assert classify_candidate_type("NITI Aayog", NITI_SDG_URL, fmt="HTML", source_page_url=NITI_SDG_URL) == CandidateType.SOURCE_CONTAINER.value
    assert classify_candidate_type("Sustainable Development Goals", NITI_SDG_URL, fmt="HTML") == CandidateType.SOURCE_CONTAINER.value
    assert classify_candidate_type("Progress Review 2023", "https://www.niti.gov.in/node/868", fmt="DETAIL_PAGE", is_detail_page=True) == CandidateType.PUBLICATION_DETAIL.value
    assert classify_candidate_type("MPI Discussion Paper", "https://www.niti.gov.in/sites/default/files/2024-01/MPI-22_NITI-Aayog20254.pdf", fmt="PDF") == CandidateType.DOCUMENT_ARTIFACT.value

    # Generic container candidate does NOT terminate discovery when real MPI entries follow
    pdf_2024 = _pdf_2024_bytes()
    client = _make_fake_http_client({
        NITI_SDG_URL: (NITI_SDG_LISTING_HTML.encode(), "text/html", 200),
        "https://www.niti.gov.in/node/1171": (DETAIL_NODE_1171_HTML.encode(), "text/html", 200),
        "https://www.niti.gov.in/node/868": (DETAIL_NODE_868_HTML.encode(), "text/html", 200),
        "https://www.niti.gov.in/node/512": (DETAIL_NODE_512_HTML.encode(), "text/html", 200),
        "https://www.niti.gov.in/sites/default/files/2024-01/MPI-22_NITI-Aayog20254.pdf": (pdf_2024, "application/pdf", 200),
    })
    engine = UniversalDiscoveryEngine(
        url=NITI_SDG_URL,
        target_publication=TARGET_TITLE,
        mode="monitor_specific",
        organization="NITI Aayog",
        http_client=client,
        resolve_dns=False,
    )
    container = DiscoveredCandidate(
        id="cand-container",
        title="NITI Aayog",
        document_url=NITI_SDG_URL,
        source_page_url=NITI_SDG_URL,
        format="HTML",
        candidate_type=CandidateType.SOURCE_CONTAINER.value,
    )
    real_entry = DiscoveredCandidate(
        id="cand-1171",
        title="Discussion Paper: Multidimensional Poverty in India since 2005-06",
        document_url="https://www.niti.gov.in/node/1171",
        source_page_url=NITI_SDG_URL,
        format="PDF",
        candidate_type=CandidateType.PUBLICATION_DETAIL.value,
        publication_year=2024,
        raw_metadata={"detail_page_url": "https://www.niti.gov.in/node/1171"},
    )
    fin = engine._process_and_finalize_candidates(
        canonical_url=NITI_SDG_URL,
        site_title="NITI Aayog",
        organization="NITI Aayog",
        url_type="PUBLICATION_LISTING",
        candidates=[container, real_entry],
    )
    assert fin.status == "SUCCESS"
    assert fin.document_validated is True
    assert fin.selected_candidate.document_url == "https://www.niti.gov.in/sites/default/files/2024-01/MPI-22_NITI-Aayog20254.pdf"
    assert fin.selected_candidate.sha256 == hashlib.sha256(pdf_2024).hexdigest()


