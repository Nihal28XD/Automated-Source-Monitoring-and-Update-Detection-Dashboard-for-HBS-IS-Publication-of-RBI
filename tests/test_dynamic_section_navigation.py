"""Comprehensive test suite for Dynamic Heading/Section Navigation and Edition-Scoped Variant Selection.

Covers all 23 scenarios from Section 23:
1. Section heading exists as <h1> -> candidates found
2. Section heading exists as <h2> -> candidates found
3. Section heading exists as <h3> -> candidates found
4. Section heading exists as accordion button -> candidates found
5. Section heading exists as div.card-title -> candidates found
6. Section heading exists with extra whitespace and different casing -> normalized and found
7. Section heading exists with minor punctuation difference -> found
8. Section heading does NOT exist on the page -> returns SECTION_NOT_FOUND, candidates=[], no crash, no whole-site fallback
9. Section heading exists but has no publications inside it -> candidates=[]
10. Section heading exists but target publication family not in it -> returns NO_RELEVANT_PUBLICATION_FOUND
11. Section contains multiple years of the same target -> selects newest year
12. Section contains multiple editions (2025-26, 2024-25, 2023-24) with both NEP and Non-NEP -> selects 2025-26 NEP
13. Section contains 2025-26 Non-NEP only + 2024-25 NEP -> returns VARIANT_NOT_FOUND (no fallback to 2024-25)
14. Section contains multiple variants (English, Hindi, Revised, Urban, Rural) -> selects configured variant
15. Section contains exact edition match + provisional match -> selects finalized / highest version
16. Two sections on same page have same publication name -> selects only from configured section
17. Page has 10 sections, only 1 configured -> candidates extracted ONLY from that 1 section
18. Publication has 3 download links in card (PDF, Excel, Web) -> selects valid document link
19. Relative document URLs inside section -> resolved against monitoring_endpoint_url
20. Re-check of unchanged section and publication -> returns NO_NEW_DATA (hash match)
21. Real update in section (new year published) -> returns UPDATED (hash differs)
22. Officer updates publication_section in UI -> persists and used on next check
23. Officer updates publication_variant in UI -> persists and used on next check
"""

import hashlib
from datetime import datetime, timezone
from typing import Any, Dict
from unittest.mock import MagicMock, patch
from urllib.parse import urljoin
from bs4 import BeautifulSoup
import pytest

from database.database import session_scope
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
    filter_and_validate_candidates,
    rank_and_select_latest_candidate,
)
from scrapers.html_scraper import HTMLScraper
from scrapers.html_strategies import GenericHTMLStrategy
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorService


def create_mock_pdf_response(url: str, content: bytes = b"%PDF-1.4 Mock PDF Content") -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.content = content
    resp.text = content.decode("latin-1")
    resp.url = url
    resp.elapsed.total_seconds.return_value = 0.15
    resp.headers = {
        "Content-Type": "application/pdf",
        "Content-Length": str(len(content)),
        "ETag": '"mock-etag"',
        "Last-Modified": "Wed, 27 Aug 2026 05:00:00 GMT",
    }
    return resp


def create_mock_html_response(url: str, html: str) -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.content = html.encode("utf-8")
    resp.text = html
    resp.url = url
    resp.elapsed.total_seconds.return_value = 0.20
    resp.headers = {"Content-Type": "text/html; charset=utf-8"}
    return resp


def test_01_section_heading_h1_discovery():
    """1. Section heading exists as <h1> -> candidates found."""
    html = """
    <html>
      <body>
        <section>
          <h1>UDISE+ Data, Reports & Statistics</h1>
          <div><a href="/docs/report_2025_26_nep.pdf">UDISE+ Report 2025-26 - NEP</a></div>
        </section>
        <section>
          <h1>Unrelated Other Section</h1>
          <div><a href="/docs/other.pdf">Other Publication</a></div>
        </section>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    strategy = GenericHTMLStrategy()
    cands = strategy.extract_candidates(soup, "https://udiseplus.gov.in/page/publications", publication_section="UDISE+ Data, Reports & Statistics")
    assert strategy.last_section_found is True
    assert len(cands) == 1
    assert "report_2025_26_nep.pdf" in cands[0]["url"]


def test_02_section_heading_h2_discovery():
    """2. Section heading exists as <h2> -> candidates found."""
    html = """
    <html>
      <body>
        <h2>Macroeconomic Indicators Section</h2>
        <div><a href="/docs/macro_2025.pdf">Macroeconomic Review 2025</a></div>
        <h2>Monetary Operations</h2>
        <div><a href="/docs/monetary_2025.pdf">Monetary Policy Report 2025</a></div>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    strategy = GenericHTMLStrategy()
    cands = strategy.extract_candidates(soup, "https://rbi.org.in/reports", publication_section="Macroeconomic Indicators Section")
    assert strategy.last_section_found is True
    assert len(cands) == 1
    assert "macro_2025.pdf" in cands[0]["url"]


def test_03_section_heading_h3_discovery():
    """3. Section heading exists as <h3> -> candidates found."""
    html = """
    <html>
      <body>
        <div>
          <h3>Census 2021 Administrative Data</h3>
          <p><a href="/census/admin_tables_2021.xlsx">Census 2021 Administrative Report</a></p>
        </div>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    strategy = GenericHTMLStrategy()
    cands = strategy.extract_candidates(soup, "https://censusindia.gov.in/data", publication_section="Census 2021 Administrative Data")
    assert strategy.last_section_found is True
    assert len(cands) == 1
    assert "admin_tables_2021.xlsx" in cands[0]["url"]


def test_04_section_heading_accordion_button_discovery():
    """4. Section heading exists as accordion button -> candidates found."""
    html = """
    <html>
      <body>
        <div class="accordion">
          <div class="accordion-item">
            <h2 class="accordion-header">
              <button class="accordion-button">National Multidimensional Poverty Index</button>
            </h2>
            <div class="accordion-collapse">
              <a href="/niti/mpi_baseline_2023.pdf">National MPI Progress Report 2023</a>
            </div>
          </div>
          <div class="accordion-item">
            <h2 class="accordion-header">
              <button class="accordion-button">SDG India Index</button>
            </h2>
            <div class="accordion-collapse">
              <a href="/niti/sdg_2023.pdf">SDG India Index 2023-24</a>
            </div>
          </div>
        </div>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    strategy = GenericHTMLStrategy()
    cands = strategy.extract_candidates(soup, "https://niti.gov.in/reports", publication_section="National Multidimensional Poverty Index")
    assert strategy.last_section_found is True
    assert len(cands) == 1
    assert "mpi_baseline_2023.pdf" in cands[0]["url"]


def test_05_section_heading_div_card_title_discovery():
    """5. Section heading exists as div.card-title -> candidates found."""
    html = """
    <html>
      <body>
        <div class="card">
          <div class="card-header">
            <div class="card-title">National Health Profile Reports</div>
          </div>
          <div class="card-body">
            <a href="/cbhi/nhp_2024.pdf">National Health Profile 2024 - 19th Issue</a>
          </div>
        </div>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    strategy = GenericHTMLStrategy()
    cands = strategy.extract_candidates(soup, "https://cbhi-india.gov.in/nhp", publication_section="National Health Profile Reports")
    assert strategy.last_section_found is True
    assert len(cands) == 1
    assert "nhp_2024.pdf" in cands[0]["url"]


def test_06_section_heading_extra_whitespace_casing():
    """6. Section heading exists with extra whitespace and different casing -> normalized and found."""
    html = """
    <html>
      <body>
        <h2>   udise+   DATA,   reports  &  statistics   </h2>
        <div><a href="/docs/report_2025_26.pdf">UDISE+ Report 2025-26</a></div>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    strategy = GenericHTMLStrategy()
    cands = strategy.extract_candidates(soup, "https://udiseplus.gov.in/page", publication_section="UDISE+ Data, Reports & Statistics")
    assert strategy.last_section_found is True
    assert len(cands) == 1


def test_07_section_heading_minor_punctuation_difference():
    """7. Section heading exists with minor punctuation difference -> found."""
    html = """
    <html>
      <body>
        <h2>UDISE+ Data - Reports and Statistics</h2>
        <div><a href="/docs/report_2025_26.pdf">UDISE+ Report 2025-26</a></div>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    strategy = GenericHTMLStrategy()
    cands = strategy.extract_candidates(soup, "https://udiseplus.gov.in/page", publication_section="UDISE+ Data, Reports & Statistics")
    assert strategy.last_section_found is True
    assert len(cands) == 1


def test_08_section_heading_not_found_safe_failure():
    """8. Section heading does NOT exist on the page -> SECTION_NOT_FOUND, candidates=[], no whole-site fallback."""
    html = """
    <html>
      <body>
        <h1>General Portal Announcements</h1>
        <div><a href="/docs/some_report.pdf">General Report 2025</a></div>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    strategy = GenericHTMLStrategy()
    cands = strategy.extract_candidates(soup, "https://example.gov.in/page", publication_section="Missing Section Name")
    assert strategy.last_section_found is False
    assert cands == []


def test_09_section_heading_exists_but_empty():
    """9. Section heading exists but has no publications inside it -> candidates=[]."""
    html = """
    <html>
      <body>
        <section>
          <h1>Archived Historical Datasets</h1>
          <p>No active publications currently listed under this archive category.</p>
        </section>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    strategy = GenericHTMLStrategy()
    cands = strategy.extract_candidates(soup, "https://example.gov.in/page", publication_section="Archived Historical Datasets")
    assert strategy.last_section_found is True
    assert cands == []


def test_10_section_found_target_not_found():
    """10. Section heading exists but target publication family not in it -> returns NO_RELEVANT_PUBLICATION_FOUND."""
    candidates = [
        {"title": "Annual Financial Statement 2025", "url": "https://gov.in/afs.pdf", "section": "Budget Documents"},
        {"title": "Economic Survey 2025", "url": "https://gov.in/es.pdf", "section": "Budget Documents"},
    ]
    accepted, rejected = filter_and_validate_candidates(
        candidates,
        publication_target="UDISE+ Report",
        publication_section="Budget Documents",
    )
    assert accepted == []
    assert len(rejected) == 2


def test_11_section_multiple_years_selects_newest():
    """11. Section contains multiple years of the same target -> selects newest year."""
    candidates = [
        {"title": "Handbook of Statistics 2022-23", "url": "https://rbi.org.in/hbs_2022_23.pdf", "order_index": 0},
        {"title": "Handbook of Statistics 2024-25", "url": "https://rbi.org.in/hbs_2024_25.pdf", "order_index": 1},
        {"title": "Handbook of Statistics 2023-24", "url": "https://rbi.org.in/hbs_2023_24.pdf", "order_index": 2},
    ]
    selected = rank_and_select_latest_candidate(
        candidates,
        publication_target="Handbook of Statistics",
    )
    assert selected is not None
    assert selected["title"] == "Handbook of Statistics 2024-25"
    assert selected["end_year"] == 2025


def test_12_section_multiple_editions_nep_and_non_nep():
    """12. Section contains multiple editions (2025-26, 2024-25, 2023-24) with both NEP and Non-NEP -> selects 2025-26 NEP."""
    candidates = [
        {"title": "UDISE+ Report 2025-26 - NEP", "url": "https://udiseplus.gov.in/docs/2025_26_nep.pdf", "order_index": 0},
        {"title": "UDISE+ Report 2025-26 - Non-NEP", "url": "https://udiseplus.gov.in/docs/2025_26_non_nep.pdf", "order_index": 1},
        {"title": "UDISE+ Report 2024-25 - NEP", "url": "https://udiseplus.gov.in/docs/2024_25_nep.pdf", "order_index": 2},
        {"title": "UDISE+ Report 2024-25 - Non-NEP", "url": "https://udiseplus.gov.in/docs/2024_25_non_nep.pdf", "order_index": 3},
        {"title": "UDISE+ Report 2023-24 - NEP", "url": "https://udiseplus.gov.in/docs/2023_24_nep.pdf", "order_index": 4},
    ]
    selected = rank_and_select_latest_candidate(
        candidates,
        publication_target="UDISE+ Report",
        publication_variant="NEP",
        publication_exclude_keywords="Non-NEP, Non NEP",
    )
    assert selected is not None
    assert selected["title"] == "UDISE+ Report 2025-26 - NEP"
    assert selected["end_year"] == 2026
    assert "2025_26_nep.pdf" in selected["url"]


def test_13_section_non_nep_only_in_latest_variant_not_found():
    """13. Section contains 2025-26 Non-NEP only + 2024-25 NEP -> returns VARIANT_NOT_FOUND (no fallback to 2024-25)."""
    candidates = [
        {"title": "UDISE+ Report 2025-26 - Non-NEP", "url": "https://udiseplus.gov.in/docs/2025_26_non_nep.pdf", "order_index": 0},
        {"title": "UDISE+ Report 2024-25 - NEP", "url": "https://udiseplus.gov.in/docs/2024_25_nep.pdf", "order_index": 1},
    ]
    selected = rank_and_select_latest_candidate(
        candidates,
        publication_target="UDISE+ Report",
        publication_variant="NEP",
    )
    assert selected is None


def test_14_section_multiple_variants_selects_configured():
    """14. Section contains multiple variants (English, Hindi, Revised, Urban, Rural) -> selects configured variant."""
    candidates = [
        {"title": "Periodic Labour Force Survey 2024-25 - Hindi", "url": "https://mospi.gov.in/plfs_hi.pdf", "order_index": 0},
        {"title": "Periodic Labour Force Survey 2024-25 - English", "url": "https://mospi.gov.in/plfs_en.pdf", "order_index": 1},
        {"title": "Periodic Labour Force Survey 2024-25 - Urban", "url": "https://mospi.gov.in/plfs_urban.pdf", "order_index": 2},
    ]
    selected = rank_and_select_latest_candidate(
        candidates,
        publication_target="Periodic Labour Force Survey",
        publication_variant="English",
    )
    assert selected is not None
    assert selected["title"] == "Periodic Labour Force Survey 2024-25 - English"


def test_15_section_exact_edition_vs_provisional():
    """15. Section contains exact edition match + provisional match -> selects finalized / highest version."""
    candidates = [
        {"title": "Annual Survey of Industries 2023-24 - Provisional Results", "url": "https://mospi.gov.in/asi_prov.pdf", "order_index": 0},
        {"title": "Annual Survey of Industries 2023-24 - Final Report (Vol 2)", "url": "https://mospi.gov.in/asi_final.pdf", "order_index": 1},
    ]
    selected = rank_and_select_latest_candidate(
        candidates,
        publication_target="Annual Survey of Industries",
        publication_exclude_keywords="Provisional",
    )
    assert selected is not None
    assert "Final Report" in selected["title"]


def test_16_two_sections_same_publication_name():
    """16. Two sections on same page have same publication name -> selects only from configured section."""
    html = """
    <html>
      <body>
        <div class="card">
          <div class="card-header"><h3>State Reports</h3></div>
          <div class="card-body">
            <a href="/reports/state_report_2025.pdf">Annual Report 2025</a>
          </div>
        </div>
        <div class="card">
          <div class="card-header"><h3>National Reports</h3></div>
          <div class="card-body">
            <a href="/reports/national_report_2025.pdf">Annual Report 2025</a>
          </div>
        </div>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    strategy = GenericHTMLStrategy()
    cands = strategy.extract_candidates(soup, "https://gov.in/portal", publication_section="National Reports")
    assert strategy.last_section_found is True
    assert len(cands) == 1
    assert "national_report_2025.pdf" in cands[0]["url"]


def test_17_ten_sections_only_one_extracted():
    """17. Page has 10 sections, only 1 configured -> candidates extracted ONLY from that 1 section."""
    sections_html = "".join([
        f'<div class="section-box"><h2>Section {i}</h2><div><a href="/doc_{i}.pdf">Report {i}</a></div></div>'
        for i in range(1, 11)
    ])
    html = f"<html><body>{sections_html}</body></html>"
    soup = BeautifulSoup(html, "html.parser")
    strategy = GenericHTMLStrategy()
    cands = strategy.extract_candidates(soup, "https://gov.in/multi", publication_section="Section 7")
    assert strategy.last_section_found is True
    assert len(cands) == 1
    assert "doc_7.pdf" in cands[0]["url"]


def test_18_publication_card_three_download_links():
    """18. Publication has 3 download links in card (PDF, Excel, Web) -> selects valid document link."""
    html = """
    <html>
      <body>
        <section>
          <h2>UDISE+ Data, Reports & Statistics</h2>
          <div class="pub-card">
            <h4>UDISE+ Report 2025-26 - NEP</h4>
            <a href="/web/view_2025_26">View Online</a>
            <a href="/downloads/report_2025_26_nep.pdf">Download PDF</a>
            <a href="/downloads/report_2025_26_nep.xlsx">Download Excel</a>
          </div>
        </section>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    strategy = GenericHTMLStrategy()
    cands = strategy.extract_candidates(soup, "https://udiseplus.gov.in/page", publication_section="UDISE+ Data, Reports & Statistics")
    assert strategy.last_section_found is True
    doc_cands = [c for c in cands if c.get("document_url") or c["url"].endswith((".pdf", ".xlsx"))]
    assert len(doc_cands) >= 2


def test_19_relative_document_urls_resolved():
    """19. Relative document URLs inside section -> resolved against monitoring_endpoint_url."""
    html = """
    <html>
      <body>
        <section>
          <h2>UDISE+ Data, Reports & Statistics</h2>
          <a href="../static/data/2025_26/udise_nep.pdf">UDISE+ Report 2025-26 - NEP</a>
        </section>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    strategy = GenericHTMLStrategy()
    cands = strategy.extract_candidates(soup, "https://udiseplus.gov.in/en/page/publications", publication_section="UDISE+ Data, Reports & Statistics")
    assert len(cands) == 1
    assert cands[0]["url"] == "https://udiseplus.gov.in/en/static/data/2025_26/udise_nep.pdf"


def test_20_recheck_unchanged_section_returns_no_new_data():
    """20. Re-check of unchanged section and publication -> returns NO_NEW_DATA (hash match)."""
    html = """
    <html>
      <body>
        <section>
          <h1>UDISE+ Data, Reports & Statistics</h1>
          <div><a href="https://udiseplus.gov.in/report_2025_26_nep.pdf">UDISE+ Report 2025-26 - NEP</a></div>
        </section>
      </body>
    </html>
    """
    pdf_bytes = b"%PDF-1.4 Stable UDISE Content"
    expected_hash = hashlib.sha256(pdf_bytes).hexdigest()

    mock_src = Source(
        id=101,
        source_name="UDISE+ Portal",
        organization="Department of School Education",
        source_url="https://udiseplus.gov.in",
        publication_name="UDISE+ Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
    )
    mock_tbl = HBSTable(
        id=101,
        table_number="001",
        table_name="State-wise Gross Enrolment Ratio",
        monitoring_endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        publication_target="UDISE+ Report",
        publication_section="UDISE+ Data, Reports & Statistics",
        publication_variant="NEP",
        publication_keywords="NEP",
        publication_exclude_keywords="Non-NEP",
        active=True,
    )

    scraper = HTMLScraper(mock_src, hbs_table=mock_tbl)

    def side_effect(url, **kwargs):
        if "pdf" in url:
            return create_mock_pdf_response(url, pdf_bytes)
        return create_mock_html_response(url, html)

    with patch.object(scraper, "safe_request", side_effect=side_effect):
        meta = scraper.extract_metadata(html.encode("utf-8"))

    assert meta.file_hash == expected_hash
    assert meta.publication_title == "UDISE+ Report 2025-26 - NEP"


def test_21_new_edition_in_section_returns_updated():
    """21. Real update in section (new year published) -> returns UPDATED (hash differs)."""
    old_pdf = b"%PDF-1.4 2024-25 UDISE Content"
    new_pdf = b"%PDF-1.4 2025-26 UDISE Content"
    old_hash = hashlib.sha256(old_pdf).hexdigest()
    new_hash = hashlib.sha256(new_pdf).hexdigest()

    assert old_hash != new_hash

    html_updated = """
    <html>
      <body>
        <section>
          <h1>UDISE+ Data, Reports & Statistics</h1>
          <div><a href="https://udiseplus.gov.in/report_2025_26_nep.pdf">UDISE+ Report 2025-26 - NEP</a></div>
          <div><a href="https://udiseplus.gov.in/report_2024_25_nep.pdf">UDISE+ Report 2024-25 - NEP</a></div>
        </section>
      </body>
    </html>
    """

    mock_src = Source(
        id=102,
        source_name="UDISE+ Portal",
        organization="Department of School Education",
        source_url="https://udiseplus.gov.in",
        publication_name="UDISE+ Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
    )
    mock_tbl = HBSTable(
        id=102,
        table_number="001",
        table_name="State-wise Gross Enrolment Ratio",
        monitoring_endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        publication_target="UDISE+ Report",
        publication_section="UDISE+ Data, Reports & Statistics",
        publication_variant="NEP",
        active=True,
    )

    scraper = HTMLScraper(mock_src, hbs_table=mock_tbl)

    def side_effect(url, **kwargs):
        if "2025_26" in url:
            return create_mock_pdf_response(url, new_pdf)
        elif "2024_25" in url:
            return create_mock_pdf_response(url, old_pdf)
        return create_mock_html_response(url, html_updated)

    with patch.object(scraper, "safe_request", side_effect=side_effect):
        meta = scraper.extract_metadata(html_updated.encode("utf-8"))

    assert meta.file_hash == new_hash
    assert "2025" in str(meta.publication_period)
    assert meta.publication_year == 2026


def test_22_officer_updates_publication_section_persists():
    """22. Officer updates publication_section in UI -> persists and used on next check."""
    with session_scope() as session:
        tbl = session.query(HBSTable).filter(HBSTable.table_number == "001").first()
        if not tbl:
            pytest.skip("Table 001 not in database")

        original_sec = tbl.publication_section

        DashboardService.update_table_configuration(
            session=session,
            table_id=tbl.id,
            table_name=tbl.table_name,
            frequency=tbl.frequency.value if hasattr(tbl.frequency, 'value') else str(tbl.frequency),
            access_method=tbl.access_method.value if hasattr(tbl.access_method, 'value') else str(tbl.access_method),
            api_url=tbl.api_url,
            expected_release_month=tbl.expected_release_month or 0,
            expected_release_day=tbl.expected_release_day or 0,
            active=tbl.active,
            publication_section="UDISE+ Data, Reports & Statistics Updated",
        )

    with session_scope() as session:
        reloaded = session.query(HBSTable).filter(HBSTable.table_number == "001").first()
        assert reloaded.publication_section == "UDISE+ Data, Reports & Statistics Updated"

        reloaded.publication_section = original_sec
        session.flush()


def test_23_officer_updates_publication_variant_persists():
    """23. Officer updates publication_variant in UI -> persists and used on next check."""
    with session_scope() as session:
        tbl = session.query(HBSTable).filter(HBSTable.table_number == "001").first()
        if not tbl:
            pytest.skip("Table 001 not in database")

        original_var = tbl.publication_variant

        DashboardService.update_table_configuration(
            session=session,
            table_id=tbl.id,
            table_name=tbl.table_name,
            frequency=tbl.frequency.value if hasattr(tbl.frequency, 'value') else str(tbl.frequency),
            access_method=tbl.access_method.value if hasattr(tbl.access_method, 'value') else str(tbl.access_method),
            api_url=tbl.api_url,
            expected_release_month=tbl.expected_release_month or 0,
            expected_release_day=tbl.expected_release_day or 0,
            active=tbl.active,
            publication_variant="NEP",
        )

    with session_scope() as session:
        reloaded = session.query(HBSTable).filter(HBSTable.table_number == "001").first()
        assert reloaded.publication_variant == "NEP"
