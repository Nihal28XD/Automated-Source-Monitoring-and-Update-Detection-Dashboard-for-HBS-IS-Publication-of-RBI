"""Comprehensive tests for Generalized Structured Publication Link Discovery.

Covers all 26 generalized scenarios:
1. Direct PDF link in section
2. Relative download link with query params (e.g. downloadfile?fileid=65)
3. Absolute download link in section
4. Parent relative URL resolution (../ and ./)
5. Multiple editions ranking (latest selected)
6. Future edition auto-selection (e.g. 2024-25 over 2023-24)
7. FY-prefixed editions (FY 2024-25 vs FY 2023-24)
8. Short FY editions (FY 24-25 vs FY 23-24)
9. Volume edition ranking (Volume 59-I vs Volume 58-II)
10. Revised edition parsing (2024 Revised Edition vs 2024 Edition)
11. Single year editions (2024 vs 2023)
12. DOM order fallback tie-break
13. Section isolation (ignores outside links/nav/footer)
14. Section not found suppresses update (SECTION_NOT_FOUND)
15. Unconfigured table guard (PUBLICATION_TARGET_NOT_CONFIGURED)
16. Cross-domain rejection
17. Same-domain acceptance
18. Subdomain acceptance
19. SHA-256 computed strictly from raw document bytes
20. Never hash landing HTML on document failure
21. Conditional HTTP 304 handling (NO_NEW_DATA)
22. Document hash change triggers update (PUBLICATION FILE REVISED)
23. New edition triggers update (NEW PUBLICATION EDITION)
24. Endpoint URL vs document URL separation
25. Content-Disposition filename extraction
26. Angular / data-attribute link discovery
"""

from datetime import datetime, timedelta, timezone
import hashlib
from typing import Optional
from unittest.mock import MagicMock, patch
from urllib.parse import quote

from bs4 import BeautifulSoup
import pytest
import requests

from database.models import (
    AccessMethod,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.base_scraper import PublicationMetadata
from scrapers.discovery import (
    PublicationCandidate,
    extract_edition_and_version,
    extract_hostname,
    filter_and_validate_candidates,
    is_domain_consistent,
    parse_period_and_years,
    parse_version_edition,
    rank_and_select_latest_candidate,
    validate_candidate_relevance,
)
from scrapers.html_scraper import HTMLScraper
from scrapers.html_strategies import GenericHTMLStrategy
from services.comparison_service import ComparisonService
from services.metadata_service import MetadataService
from services.monitor_service import MonitorService


# ---------------------------------------------------------------------------
# Test Helpers & Fixtures
# ---------------------------------------------------------------------------

def make_dummy_response(content: bytes, status_code: int = 200, headers: Optional[dict] = None, url: str = "https://example.gov.in/page"):
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = content
    resp.url = url
    resp.headers = requests.structures.CaseInsensitiveDict(headers or {"Content-Type": "text/html; charset=utf-8"})
    resp.elapsed = timedelta(milliseconds=50)
    return resp


@pytest.fixture
def metadata_service():
    return MetadataService()


@pytest.fixture
def comparison_service():
    return ComparisonService()


@pytest.fixture
def generic_strategy():
    return GenericHTMLStrategy()


# ---------------------------------------------------------------------------
# Scenario 1: Direct PDF Link in Section
# ---------------------------------------------------------------------------

def test_01_direct_pdf_link_in_section(generic_strategy):
    html = """
    <html>
      <body>
        <div class="content">
          <h3>Health Indicators</h3>
          <div class="card">
            <a href="https://example.gov.in/reports/health_report_2023_24.pdf">Health Indicators 2023-24</a>
          </div>
        </div>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    candidates = generic_strategy.extract_candidates(soup, "https://example.gov.in/page", publication_section="Health Indicators")
    assert len(candidates) == 1
    cand = candidates[0]
    assert cand["title"] == "Health Indicators 2023-24"
    assert cand["url"] == "https://example.gov.in/reports/health_report_2023_24.pdf"
    assert cand["period"] == "2023-2024"
    assert cand["end_year"] == 2024


# ---------------------------------------------------------------------------
# Scenario 2: Relative Download Link with Query Params
# ---------------------------------------------------------------------------

def test_02_relative_download_link_with_query_params(generic_strategy):
    html = """
    <html>
      <body>
        <div class="panel">
          <h2>Development Index</h2>
          <ul>
            <li><a href="downloadfile?fileid=65">Development Index 2023-24</a></li>
            <li><a href="downloadfile?fileid=68">Development Index 2022-23</a></li>
          </ul>
        </div>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    candidates = generic_strategy.extract_candidates(soup, "https://data.gov.in/portal/#!/", publication_section="Development Index")
    assert len(candidates) == 2
    assert candidates[0]["candidate_href"] == "downloadfile?fileid=65"
    assert candidates[0]["resolved_url"] == "https://data.gov.in/portal/downloadfile?fileid=65"
    assert candidates[0]["candidate_display_text"] == "Development Index 2023-24"
    assert candidates[1]["candidate_href"] == "downloadfile?fileid=68"
    assert candidates[1]["resolved_url"] == "https://data.gov.in/portal/downloadfile?fileid=68"


# ---------------------------------------------------------------------------
# Scenario 3: Absolute Download Link in Section
# ---------------------------------------------------------------------------

def test_03_absolute_download_link_in_section(generic_strategy):
    html = """
    <html>
      <body>
        <section id="reports">
          <h2>Annual Survey</h2>
          <a href="https://data.gov.in/downloads/survey_2023.pdf">Survey Report 2023</a>
        </section>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    candidates = generic_strategy.extract_candidates(soup, "https://data.gov.in/reports", publication_section="Annual Survey")
    assert len(candidates) == 1
    assert candidates[0]["resolved_url"] == "https://data.gov.in/downloads/survey_2023.pdf"
    assert candidates[0]["year"] == 2023


# ---------------------------------------------------------------------------
# Scenario 4: Parent Relative URL Resolution (../ and ./)
# ---------------------------------------------------------------------------

def test_04_parent_relative_url_resolution(generic_strategy):
    html = """
    <div>
      <h3>National Accounts</h3>
      <a href="../downloads/accounts_2024.pdf">National Accounts 2024</a>
      <a href="./details/accounts_2023.pdf">National Accounts 2023</a>
    </div>
    """
    soup = BeautifulSoup(html, "html.parser")
    candidates = generic_strategy.extract_candidates(soup, "https://stats.gov.in/reports/annual/", publication_section="National Accounts")
    assert len(candidates) == 2
    assert candidates[0]["resolved_url"] == "https://stats.gov.in/reports/downloads/accounts_2024.pdf"
    assert candidates[1]["resolved_url"] == "https://stats.gov.in/reports/annual/details/accounts_2023.pdf"


# ---------------------------------------------------------------------------
# Scenario 5: Multiple Editions Ranking (Latest Selected)
# ---------------------------------------------------------------------------

def test_05_multiple_editions_latest_selected():
    candidates = [
        {"title": "Economic Report 2021-22", "url": "https://gov.in/doc1", "period": "2021-2022", "end_year": 2022, "order_index": 0},
        {"title": "Economic Report 2023-24", "url": "https://gov.in/doc2", "period": "2023-2024", "end_year": 2024, "order_index": 1},
        {"title": "Economic Report 2022-23", "url": "https://gov.in/doc3", "period": "2022-2023", "end_year": 2023, "order_index": 2},
    ]
    accepted, _ = filter_and_validate_candidates(candidates, publication_target="Economic Report")
    selected = rank_and_select_latest_candidate(accepted, publication_target="Economic Report")
    assert selected is not None
    assert selected["title"] == "Economic Report 2023-24"
    assert selected["end_year"] == 2024


# ---------------------------------------------------------------------------
# Scenario 6: Future Edition Auto-Selection
# ---------------------------------------------------------------------------

def test_06_future_edition_auto_selection():
    candidates = [
        {"title": "Index Report 2024-25", "url": "https://gov.in/doc_new", "period": "2024-2025", "end_year": 2025, "order_index": 0},
        {"title": "Index Report 2023-24", "url": "https://gov.in/doc_old", "period": "2023-2024", "end_year": 2024, "order_index": 1},
    ]
    accepted, _ = filter_and_validate_candidates(candidates, publication_target="Index Report")
    selected = rank_and_select_latest_candidate(accepted, publication_target="Index Report")
    assert selected["title"] == "Index Report 2024-25"
    assert selected["end_year"] == 2025


# ---------------------------------------------------------------------------
# Scenario 7: FY-Prefixed Editions Parsing & Ranking
# ---------------------------------------------------------------------------

def test_07_fy_prefixed_editions():
    p1, s1, e1 = parse_period_and_years("Statistical Statement FY 2024-25")
    assert p1 == "2024-2025"
    assert e1 == 2025

    p2, s2, e2 = parse_period_and_years("Statistical Statement FY 2023-24")
    assert p2 == "2023-2024"
    assert e2 == 2024

    candidates = [
        {"title": "Statistical Statement FY 2023-24", "url": "https://gov.in/d1", "period": p2, "end_year": e2, "order_index": 0},
        {"title": "Statistical Statement FY 2024-25", "url": "https://gov.in/d2", "period": p1, "end_year": e1, "order_index": 1},
    ]
    accepted, _ = filter_and_validate_candidates(candidates, publication_target="Statistical Statement")
    selected = rank_and_select_latest_candidate(accepted, publication_target="Statistical Statement")
    assert selected["title"] == "Statistical Statement FY 2024-25"


# ---------------------------------------------------------------------------
# Scenario 8: Short FY Editions (FY 24-25 vs FY 23-24)
# ---------------------------------------------------------------------------

def test_08_short_fy_editions():
    p1, s1, e1 = parse_period_and_years("Annual Report FY 24-25")
    assert p1 == "2024-2025"
    assert e1 == 2025

    candidates = [
        {"title": "Annual Report FY 23-24", "url": "https://gov.in/d1", "period": "2023-2024", "end_year": 2024, "order_index": 0},
        {"title": "Annual Report FY 24-25", "url": "https://gov.in/d2", "period": p1, "end_year": e1, "order_index": 1},
    ]
    accepted, _ = filter_and_validate_candidates(candidates, publication_target="Annual Report")
    selected = rank_and_select_latest_candidate(accepted, publication_target="Annual Report")
    assert selected["title"] == "Annual Report FY 24-25"


# ---------------------------------------------------------------------------
# Scenario 9: Volume Edition Ranking
# ---------------------------------------------------------------------------

def test_09_volume_edition_ranking():
    ed1, v1, vol1 = extract_edition_and_version("Bulletin Volume 59-I")
    assert v1 == 59.0
    assert vol1 == "Volume 59-I"

    ed2, v2, vol2 = extract_edition_and_version("Bulletin Volume 58-II")
    assert v2 == 58.0
    assert vol2 == "Volume 58-II"

    candidates = [
        {"title": "Bulletin Volume 58-II", "url": "https://gov.in/v58", "version": v2, "order_index": 0},
        {"title": "Bulletin Volume 59-I", "url": "https://gov.in/v59", "version": v1, "order_index": 1},
    ]
    accepted, _ = filter_and_validate_candidates(candidates, publication_target="Bulletin")
    selected = rank_and_select_latest_candidate(accepted, publication_target="Bulletin")
    assert selected["title"] == "Bulletin Volume 59-I"


# ---------------------------------------------------------------------------
# Scenario 10: Revised Edition Parsing & Ranking
# ---------------------------------------------------------------------------

def test_10_revised_edition_parsing():
    ed1, v1, vol1 = extract_edition_and_version("Handbook 2024 Revised Edition")
    assert ed1 == "2024 Revised Edition"

    candidates = [
        {"title": "Handbook 2024 Edition", "url": "https://gov.in/h1", "year": 2024, "end_year": 2024, "version": 1.0, "order_index": 0},
        {"title": "Handbook 2024 Revised Edition", "url": "https://gov.in/h2", "year": 2024, "end_year": 2024, "version": 2.0, "order_index": 1},
    ]
    accepted, _ = filter_and_validate_candidates(candidates, publication_target="Handbook")
    selected = rank_and_select_latest_candidate(accepted, publication_target="Handbook")
    assert selected["title"] == "Handbook 2024 Revised Edition"


# ---------------------------------------------------------------------------
# Scenario 11: Single Year Editions (2024 vs 2023)
# ---------------------------------------------------------------------------

def test_11_single_year_editions():
    p, s, e = parse_period_and_years("National Accounts 2024")
    assert p == "2024"
    assert e == 2024

    candidates = [
        {"title": "National Accounts 2023", "url": "https://gov.in/na23", "year": 2023, "end_year": 2023, "order_index": 0},
        {"title": "National Accounts 2024", "url": "https://gov.in/na24", "year": 2024, "end_year": 2024, "order_index": 1},
    ]
    accepted, _ = filter_and_validate_candidates(candidates, publication_target="National Accounts")
    selected = rank_and_select_latest_candidate(accepted, publication_target="National Accounts")
    assert selected["title"] == "National Accounts 2024"


# ---------------------------------------------------------------------------
# Scenario 12: DOM Order Fallback Tiebreak
# ---------------------------------------------------------------------------

def test_12_dom_order_fallback_tiebreak():
    candidates = [
        {"title": "Overview Report 2024", "url": "https://gov.in/overview_first", "year": 2024, "end_year": 2024, "order_index": 0},
        {"title": "Overview Report 2024", "url": "https://gov.in/overview_second", "year": 2024, "end_year": 2024, "order_index": 1},
    ]
    accepted, _ = filter_and_validate_candidates(candidates, publication_target="Overview Report")
    selected = rank_and_select_latest_candidate(accepted, publication_target="Overview Report")
    assert selected["url"] == "https://gov.in/overview_first"


# ---------------------------------------------------------------------------
# Scenario 13: Section Isolation Ignores Outside Links
# ---------------------------------------------------------------------------

def test_13_section_isolation_ignores_outside_links(generic_strategy):
    html = """
    <html>
      <body>
        <nav><a href="https://example.gov.in/nav_doc.pdf">Nav Document 2025</a></nav>
        <div class="section-one">
          <h2>Target Section</h2>
          <a href="https://example.gov.in/target_doc_2023.pdf">Target Document 2023-24</a>
        </div>
        <div class="section-two">
          <h2>Unrelated Section</h2>
          <a href="https://example.gov.in/unrelated_doc_2025.pdf">Unrelated Document 2024-25</a>
        </div>
        <footer><a href="https://example.gov.in/footer.pdf">Footer 2025</a></footer>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    candidates = generic_strategy.extract_candidates(soup, "https://example.gov.in/page", publication_section="Target Section")
    assert len(candidates) == 1
    assert candidates[0]["title"] == "Target Document 2023-24"
    assert candidates[0]["url"] == "https://example.gov.in/target_doc_2023.pdf"


# ---------------------------------------------------------------------------
# Scenario 14: Section Not Found Suppresses Update (SECTION_NOT_FOUND)
# ---------------------------------------------------------------------------

def test_14_section_not_found_suppresses_update(generic_strategy):
    html = """
    <html>
      <body>
        <div class="content">
          <h2>Some Other Section</h2>
          <a href="/doc.pdf">Doc 2024</a>
        </div>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    candidates = generic_strategy.extract_candidates(soup, "https://example.gov.in/page", publication_section="Missing Section Heading")
    assert len(candidates) == 0
    assert generic_strategy.last_section_found is False


# ---------------------------------------------------------------------------
# Scenario 15: Unconfigured Table Guard (PUBLICATION_TARGET_NOT_CONFIGURED)
# ---------------------------------------------------------------------------

def test_15_unconfigured_table_guard():
    cand = {"title": "Random Link On Landing Page", "url": "https://example.gov.in/random.pdf"}
    is_valid, reason = validate_candidate_relevance(
        candidate=cand,
        table_name=None,
        publication_name=None,
        publication_target=None,
        publication_section=None,
        publication_keywords=None,
    )
    assert is_valid is False
    assert "PUBLICATION_TARGET_NOT_CONFIGURED" in reason


# ---------------------------------------------------------------------------
# Scenario 16: Cross-Domain Candidate Rejection
# ---------------------------------------------------------------------------

def test_16_cross_domain_candidate_rejection():
    is_consistent, reason = is_domain_consistent(
        candidate_url="https://malicious-external-site.com/report.pdf",
        endpoint_url="https://data.gov.in/portal",
        organization="Government Portal",
    )
    assert is_consistent is False
    assert "does not belong to configured endpoint domain" in reason


# ---------------------------------------------------------------------------
# Scenario 17: Same-Domain Candidate Acceptance
# ---------------------------------------------------------------------------

def test_17_same_domain_candidate_acceptance():
    is_consistent, reason = is_domain_consistent(
        candidate_url="https://data.gov.in/downloads/report.pdf",
        endpoint_url="https://data.gov.in/portal",
    )
    assert is_consistent is True


# ---------------------------------------------------------------------------
# Scenario 18: Subdomain Candidate Acceptance
# ---------------------------------------------------------------------------

def test_18_subdomain_candidate_acceptance():
    is_consistent, reason = is_domain_consistent(
        candidate_url="https://rbidocs.rbi.org.in/rdocs/PublicationReport/Pdfs/REPORT.PDF",
        endpoint_url="https://rbi.org.in/Scripts/AnnualPublications.aspx",
        organization="Reserve Bank of India",
    )
    assert is_consistent is True


# ---------------------------------------------------------------------------
# Scenario 19: SHA-256 Computed Strictly from Raw Document Bytes
# ---------------------------------------------------------------------------

def test_19_sha256_computed_from_raw_document_bytes(metadata_service):
    doc_bytes = b"%PDF-1.4\n1 0 obj\n<< /Title (Official Report) >>\nendobj\n%%EOF"
    expected_hash = hashlib.sha256(doc_bytes).hexdigest()
    computed_hash = metadata_service.calculate_file_hash(doc_bytes)
    assert computed_hash == expected_hash


# ---------------------------------------------------------------------------
# Scenario 20: Never Hash Landing HTML on Document Failure
# ---------------------------------------------------------------------------

def test_20_never_hash_landing_html_on_document_failure():
    source = Source(id=1, source_name="Test Source", source_url="https://portal.gov.in/page", publication_type=PublicationType.HTML)
    table = HBSTable(id=1, source_id=1, table_number="1.1", table_name="Test Table", publication_section="Report Section", publication_target="Report")

    scraper = HTMLScraper(source=source, hbs_table=table, target_url="https://portal.gov.in/page")
    landing_html = b"<html><body><h2>Report Section</h2><a href='downloadfile?id=99'>Report 2023-24</a></body></html>"

    with patch.object(scraper, "safe_request") as mock_req:
        mock_req.side_effect = requests.RequestException("Connection timed out on document server")

        metadata = scraper.extract_metadata(landing_html)
        assert metadata.file_hash is None
        assert "Document download failed" in (metadata.remarks or "")


# ---------------------------------------------------------------------------
# Scenario 21: Conditional HTTP 304 Handling (NO_NEW_DATA)
# ---------------------------------------------------------------------------

def test_21_conditional_http_304_handling():
    source = Source(id=1, source_name="Test Source", source_url="https://portal.gov.in/page", publication_type=PublicationType.HTML)
    table = HBSTable(id=1, source_id=1, table_number="1.1", table_name="Test Table", publication_section="Report Section", publication_target="Report")

    prev_metadata = PublicationMetadata(
        source_name="Test Source",
        publication_title="Report 2023-24",
        publication_period="2023-2024",
        publication_url="https://portal.gov.in/downloadfile?id=99",
        document_url="https://portal.gov.in/downloadfile?id=99",
        file_hash="prev_sha256_hash_12345",
        etag='"etag-12345"',
        last_modified="Wed, 21 Oct 2025 07:28:00 GMT",
    )

    scraper = HTMLScraper(source=source, hbs_table=table, target_url="https://portal.gov.in/page")
    scraper.previous_metadata = prev_metadata

    landing_html = b"<html><body><h2>Report Section</h2><a href='downloadfile?id=99'>Report 2023-24</a></body></html>"

    with patch.object(scraper, "safe_request") as mock_req:
        resp_304 = make_dummy_response(b"", status_code=304, url="https://portal.gov.in/downloadfile?id=99")
        mock_req.return_value = resp_304

        metadata = scraper.extract_metadata(landing_html)
        assert metadata.http_status == 304
        assert metadata.file_hash == "prev_sha256_hash_12345"
        assert "304 Not Modified" in metadata.remarks


# ---------------------------------------------------------------------------
# Scenario 22: Document Hash Change Triggers Update (PUBLICATION FILE REVISED)
# ---------------------------------------------------------------------------

def test_22_document_hash_change_triggers_update(comparison_service):
    prev = PublicationMetadata(
        source_name="Test Source",
        publication_title="Health Report 2023-24",
        publication_period="2023-2024",
        publication_url="https://portal.gov.in/doc.pdf",
        document_url="https://portal.gov.in/doc.pdf",
        file_hash="old_sha256_hash",
    )
    curr = PublicationMetadata(
        source_name="Test Source",
        publication_title="Health Report 2023-24",
        publication_period="2023-2024",
        publication_url="https://portal.gov.in/doc.pdf",
        document_url="https://portal.gov.in/doc.pdf",
        file_hash="new_revised_sha256_hash",
    )
    result = comparison_service.compare(prev, curr)
    assert result.status == MonitoringStatus.UPDATED
    assert "file_hash" in result.changed_fields


# ---------------------------------------------------------------------------
# Scenario 23: New Edition Triggers Update (NEW PUBLICATION EDITION)
# ---------------------------------------------------------------------------

def test_23_new_edition_triggers_new_publication_edition(comparison_service):
    prev = PublicationMetadata(
        source_name="Test Source",
        publication_title="Health Report 2023-24",
        publication_period="2023-2024",
        publication_year=2024,
        publication_url="https://portal.gov.in/doc_2023.pdf",
        document_url="https://portal.gov.in/doc_2023.pdf",
        file_hash="hash_2023",
    )
    curr = PublicationMetadata(
        source_name="Test Source",
        publication_title="Health Report 2024-25",
        publication_period="2024-2025",
        publication_year=2025,
        publication_url="https://portal.gov.in/doc_2024.pdf",
        document_url="https://portal.gov.in/doc_2024.pdf",
        file_hash="hash_2024",
    )
    result = comparison_service.compare(prev, curr)
    assert result.status == MonitoringStatus.UPDATED
    assert "publication_title" in result.changed_fields
    assert "publication_period" in result.changed_fields


# ---------------------------------------------------------------------------
# Scenario 24: Endpoint URL vs Document URL Separation
# ---------------------------------------------------------------------------

def test_24_endpoint_vs_document_url_separation():
    source = Source(id=1, source_name="Gov Portal", source_url="https://portal.gov.in/#!/", publication_type=PublicationType.HTML)
    table = HBSTable(
        id=1,
        source_id=1,
        table_number="2.1",
        table_name="Demo Table",
        monitoring_endpoint_url="https://portal.gov.in/#!/",
        publication_section="Demo Section",
        publication_target="Demo Target",
    )

    scraper = HTMLScraper(source=source, hbs_table=table, target_url="https://portal.gov.in/#!/")
    landing_html = b"<html><body><h3>Demo Section</h3><a href='downloadfile?fileid=65'>Demo Target 2023-24</a></body></html>"

    pdf_bytes = b"%PDF-1.5 Demo content"
    with patch.object(scraper, "safe_request") as mock_req:
        mock_req.return_value = make_dummy_response(
            pdf_bytes,
            status_code=200,
            headers={"Content-Type": "application/pdf", "Content-Disposition": 'attachment; filename="Demo_2023_24.pdf"'},
            url="https://portal.gov.in/downloadfile?fileid=65",
        )

        metadata = scraper.extract_metadata(landing_html)
        assert metadata.document_url == "https://portal.gov.in/downloadfile?fileid=65"
        assert metadata.candidate_href == "downloadfile?fileid=65"
        assert metadata.resolved_url == "https://portal.gov.in/downloadfile?fileid=65"
        assert metadata.source_page_url == "https://portal.gov.in/#!/"
        assert metadata.file_hash == hashlib.sha256(pdf_bytes).hexdigest()
        assert metadata.file_name == "Demo_2023_24.pdf"


# ---------------------------------------------------------------------------
# Scenario 25: Content-Disposition Filename Extraction
# ---------------------------------------------------------------------------

def test_25_content_disposition_filename_extraction(metadata_service):
    cd_header = 'attachment; filename="Health_Index_Report_2023_24.pdf"'
    filename = metadata_service.extract_filename("https://gov.in/downloadfile?id=65", content_disposition=cd_header)
    assert filename == "Health_Index_Report_2023_24.pdf"

    cd_utf8 = "attachment; filename*=UTF-8''Special%20Report%202024.pdf"
    filename_utf8 = metadata_service.extract_filename("https://gov.in/doc", content_disposition=cd_utf8)
    assert filename_utf8 == "Special Report 2024.pdf"


# ---------------------------------------------------------------------------
# Scenario 26: Angular and Data-Attribute Link Discovery
# ---------------------------------------------------------------------------

def test_26_angular_and_data_attribute_link_discovery(generic_strategy):
    html = """
    <html>
      <body>
        <div class="section-container">
          <h2>Statistical Tables</h2>
          <div data-url="/data/tables_2024.pdf">Statistical Tables 2024</div>
          <button data-download-url="/data/tables_2023.pdf">Statistical Tables 2023</button>
          <a ng-href="/data/tables_2022.pdf">Statistical Tables 2022</a>
        </div>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    candidates = generic_strategy.extract_candidates(soup, "https://example.gov.in/reports", publication_section="Statistical Tables")
    assert len(candidates) == 3
    urls = [c["resolved_url"] for c in candidates]
    assert "https://example.gov.in/data/tables_2024.pdf" in urls
    assert "https://example.gov.in/data/tables_2023.pdf" in urls
    assert "https://example.gov.in/data/tables_2022.pdf" in urls
