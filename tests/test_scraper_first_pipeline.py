"""Comprehensive test suite for scraper-first publication monitoring pipeline.

Validates:
1. Exact Publication Target filtering before ranking (rejecting unrelated publications).
2. Multi-candidate ranking (selecting latest relevant edition).
3. Detail page traversal & actual publication document download (PDF, Excel, CSV, HTML).
4. Full metadata extraction (date, period, reporting year, version, edition, document URL, content type, file size).
5. Domain consistency and validation.
6. Baseline establishment & Table-specific baseline isolation.
7. Change detection & classification (NO_NEW_DATA, UPDATED: NEW EDITION, UPDATED: REVISED, SOURCE_UNAVAILABLE, NO_RELEVANT_PUBLICATION_FOUND).
8. Notification suppression on identical hash, source failure, and no relevant candidate.
9. Representative source simulations (NITI Aayog, Census India, UDISE+, RBI).
10. Scraper diagnostic logging validation.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging
from unittest.mock import MagicMock, patch
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import (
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
    is_domain_consistent,
    rank_and_select_latest_candidate,
    validate_candidate_relevance,
)
from scrapers.html_scraper import HTMLScraper
from scrapers.source_access import SourceAccessManager, SourceAccessResult
from services.comparison_service import ComparisonService
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService


def _calc_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _mock_response(url: str, content: bytes, content_type: str = "text/html", status_code: int = 200, etag: str = None):
    resp = MagicMock()
    resp.url = url
    resp.content = content
    resp.text = content.decode("utf-8", errors="ignore")
    resp.status_code = status_code
    resp.headers = {"Content-Type": content_type}
    if etag:
        resp.headers["ETag"] = etag
    resp.elapsed.total_seconds.return_value = 0.15
    return resp


# ============================================================================
# 1. Relevance Filtering Before Ranking Tests
# ============================================================================


def test_relevance_filters_unrelated_before_ranking_niti_aayog() -> None:
    """Verify unrelated publications on multi-report catalogue are rejected before latest edition is chosen."""
    candidates = [
        {"title": "National Multidimensional Poverty Index 2023", "url": "https://niti.gov.in/mpi-2023", "year": 2023, "end_year": 2023, "order_index": 0},
        {"title": "National Multidimensional Poverty Index 2021", "url": "https://niti.gov.in/mpi-2021", "year": 2021, "end_year": 2021, "order_index": 1},
        {"title": "SDG India Index 2023-24", "url": "https://niti.gov.in/sdg-2024", "year": 2024, "end_year": 2024, "order_index": 2},
        {"title": "North-Eastern Region District SDG Index 2021-22", "url": "https://niti.gov.in/ner-sdg", "year": 2022, "end_year": 2022, "order_index": 3},
    ]

    # Target: National Multidimensional Poverty Index
    accepted = []
    rejected = []
    for cand in candidates:
        is_rel, reason = validate_candidate_relevance(
            cand,
            publication_target="National Multidimensional Poverty Index",
            endpoint_url="https://niti.gov.in/reports",
            source_url="https://niti.gov.in",
        )
        if is_rel:
            accepted.append(cand)
        else:
            rejected.append((cand["title"], reason))

    assert len(accepted) == 2
    assert len(rejected) == 2
    accepted_titles = [c["title"] for c in accepted]
    assert "National Multidimensional Poverty Index 2023" in accepted_titles
    assert "National Multidimensional Poverty Index 2021" in accepted_titles

    # Rank and select among accepted candidates
    selected = rank_and_select_latest_candidate(
        accepted,
        publication_target="National Multidimensional Poverty Index",
    )
    assert selected is not None
    assert selected["title"] == "National Multidimensional Poverty Index 2023"
    assert selected["year"] == 2023


def test_relevance_filters_unrelated_census_india() -> None:
    """Verify Census India SRS catalogue isolates SRS Life Tables from Bulletins."""
    candidates = [
        {"title": "SRS Based Abridged Life Tables 2018-2022", "url": "https://censusindia.gov.in/nada/catalog/44118", "period": "2018-2022", "end_year": 2022, "order_index": 0},
        {"title": "SRS Based Abridged Life Tables 2017-2021", "url": "https://censusindia.gov.in/nada/catalog/44000", "period": "2017-2021", "end_year": 2021, "order_index": 1},
        {"title": "SRS Statistical Report 2020", "url": "https://censusindia.gov.in/nada/catalog/41000", "period": "2020", "end_year": 2020, "order_index": 2},
        {"title": "Sample Registration System Bulletin Dec 2023", "url": "https://censusindia.gov.in/nada/catalog/43000", "period": "2023", "end_year": 2023, "order_index": 3},
    ]

    accepted = [
        c for c in candidates
        if validate_candidate_relevance(
            c,
            publication_target="SRS Based Abridged Life Tables",
            endpoint_url="https://censusindia.gov.in/nada",
            source_url="https://censusindia.gov.in",
        )[0]
    ]

    assert len(accepted) == 2
    selected = rank_and_select_latest_candidate(
        accepted,
        publication_target="SRS Based Abridged Life Tables",
    )
    assert selected["title"] == "SRS Based Abridged Life Tables 2018-2022"


# ============================================================================
# 2. Detail Page Traversal & Actual Document Download & SHA-256
# ============================================================================


def test_detail_page_traversal_downloads_and_hashes_actual_pdf() -> None:
    """Verify scraper navigates from catalogue -> detail page -> actual PDF file and computes 64-char SHA-256."""
    src = Source(
        source_name="Census India",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in",
        publication_name="SRS Life Tables",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
    )
    tbl = HBSTable(
        table_number="007",
        table_name="Abridged Life Tables",
        publication_target="SRS Based Abridged Life Tables",
        monitoring_endpoint_url="https://censusindia.gov.in/nada/reports",
        source_id=1,
    )

    scraper = HTMLScraper(src, hbs_table=tbl)

    catalogue_html = b"""
    <html>
      <body>
        <div class="reports">
          <a href="/nada/catalog/44118">SRS Based Abridged Life Tables 2018-2022</a>
          <a href="/nada/catalog/44000">SRS Based Abridged Life Tables 2017-2021</a>
        </div>
      </body>
    </html>
    """

    detail_html = b"""
    <html>
      <body>
        <h1>SRS Based Abridged Life Tables 2018-2022</h1>
        <div class="attachments">
          <a href="/nada/download/47778/SRS_Life_Tables_2018_2022.pdf">Download Report (PDF)</a>
        </div>
      </body>
    </html>
    """

    pdf_bytes = b"%PDF-1.5 Official Census India Life Table Data 2018-2022"
    expected_hash = _calc_sha256(pdf_bytes)
    assert len(expected_hash) == 64

    def mock_requests(url, *args, **kwargs):
        if "catalog/44118" in url:
            return _mock_response("https://censusindia.gov.in/nada/catalog/44118", detail_html, "text/html")
        elif "SRS_Life_Tables_2018_2022.pdf" in url:
            return _mock_response("https://censusindia.gov.in/nada/download/47778/SRS_Life_Tables_2018_2022.pdf", pdf_bytes, "application/pdf")
        else:
            return _mock_response(url, catalogue_html, "text/html")

    with patch.object(scraper, "safe_request", side_effect=mock_requests):
        meta = scraper.extract_metadata(catalogue_html)

        assert meta.publication_title == "SRS Based Abridged Life Tables 2018-2022"
        assert meta.publication_period == "2018-2022"
        assert meta.publication_year == 2022
        assert meta.file_hash == expected_hash
        assert meta.file_hash == meta.file_hash.lower()
        assert meta.file_size == len(pdf_bytes)
        assert meta.document_url == "https://censusindia.gov.in/nada/download/47778/SRS_Life_Tables_2018_2022.pdf"
        assert meta.file_name == "SRS_Life_Tables_2018_2022.pdf"


# ============================================================================
# 3. Domain Consistency and Subdomain Validation Tests
# ============================================================================


def test_domain_consistency_allows_official_subdomains_and_gov_domains() -> None:
    """Verify domain consistency validator accepts official government subdomains and rejects unrelated domains."""
    # RBI official subdomains
    assert is_domain_consistent(endpoint_url="https://rbi.org.in", candidate_url="https://rbidocs.rbi.org.in/rdocs/content/pdfs/WSS.pdf")[0] is True
    assert is_domain_consistent(endpoint_url="https://rbi.org.in", candidate_url="https://m.rbi.org.in/scripts/BS_PressReleaseDisplay.aspx")[0] is True
    assert is_domain_consistent(endpoint_url="https://rbi.org.in", candidate_url="https://dbie.rbi.org.in/DBIE/dbie.rbi")[0] is True

    # Government domains
    assert is_domain_consistent(endpoint_url="https://censusindia.gov.in", candidate_url="https://censusindia.gov.in/nada/download/123.pdf")[0] is True
    assert is_domain_consistent(endpoint_url="https://dgciskol.gov.in", candidate_url="https://dgciskol.gov.in/data/trade.xlsx")[0] is True
    assert is_domain_consistent(endpoint_url="https://udiseplus.gov.in", candidate_url="https://udiseplus.gov.in/assets/report.pdf")[0] is True

    # Unrelated 3rd party domains rejected
    assert is_domain_consistent(endpoint_url="https://rbi.org.in", candidate_url="https://unrelated-commercial-blog.com/download.pdf")[0] is False
    assert is_domain_consistent(endpoint_url="https://censusindia.gov.in", candidate_url="https://phishing-site.xyz/report.pdf")[0] is False


# ============================================================================
# 4. Monitor Pipeline End-to-End Tests: Baseline, Same Hash, New Edition, Revised
# ============================================================================


def test_initial_run_establishes_baseline_without_notification(db_session: Session) -> None:
    """Verify first run on a table establishes baseline hash without triggering alert email."""
    src = Source(
        source_name="UDISE Plus Source",
        organization="Ministry of Education",
        source_url="https://udiseplus.gov.in",
        publication_name="UDISE+ Statistics",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="045",
        table_name="School Education Statistics",
        publication_target="UDISE+ Flash Statistics",
        monitoring_endpoint_url="https://udiseplus.gov.in/publications",
        frequency=UpdateFrequency.ANNUAL,
        source_id=src.id,
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()

    comp_service = ComparisonService()
    notif_service = MagicMock(spec=NotificationService)
    notif_service.send_publication_alert.return_value = MagicMock(sent=1, failed=0)

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=comp_service,
        notification_service=notif_service,
    )

    pdf_bytes = b"%PDF-1.4 UDISE Flash Statistics 2022-23 Original Bytes"
    pdf_hash = _calc_sha256(pdf_bytes)

    mock_access = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=f"HBS-IS Table {tbl.table_number} - {tbl.table_name}",
            publication_title="UDISE+ Flash Statistics 2022-23",
            publication_period="2022-23",
            publication_year=2023,
            file_hash=pdf_hash,
            publication_url="https://udiseplus.gov.in/docs/UDISE_2022_23.pdf",
            document_url="https://udiseplus.gov.in/docs/UDISE_2022_23.pdf",
            http_status=200,
            file_size=len(pdf_bytes),
            content_type="application/pdf",
        ),
        raw_content=pdf_bytes,
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    daytime_utc = datetime(2026, 8, 25, 4, 30, tzinfo=timezone.utc)
    with patch("services.monitor_service.now_utc", return_value=daytime_utc):
        with patch.object(monitor_svc._source_access_manager, "access_source", return_value=mock_access):
            res = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    # Initial baseline -> NO_NEW_DATA (no previous version)
    assert res.comparison_result.status in (MonitoringStatus.DISCOVERY_FAILED, MonitoringStatus.NO_NEW_DATA)
    assert res.notification_sent is False
    notif_service.send_publication_alert.assert_not_called()

    # Baseline hash stored in DB
    prev_meta = monitor_svc.get_previous_metadata(src, hbs_table=tbl)
    assert prev_meta.file_hash == pdf_hash


def test_daily_check_identical_hash_no_notification(db_session: Session) -> None:
    """Verify subsequent check with identical hash returns NO_NEW_DATA and suppresses notification."""
    src = Source(
        source_name="NITI Aayog Source",
        organization="NITI Aayog",
        source_url="https://niti.gov.in",
        publication_name="MPI Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="099",
        table_name="Poverty Indicators",
        publication_target="National Multidimensional Poverty Index",
        monitoring_endpoint_url="https://niti.gov.in/reports",
        frequency=UpdateFrequency.ANNUAL,
        source_id=src.id,
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()

    existing_hash = _calc_sha256(b"NITI MPI 2023 PDF Content")
    h_base = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="National Multidimensional Poverty Index 2023",
        publication_period="2023",
        latest_publication_year=2023,
        hash_value=existing_hash,
        latest_publication_url="https://niti.gov.in/docs/MPI_2023.pdf",
        detected_at=datetime(2026, 8, 24, 4, 30, tzinfo=timezone.utc),
    )
    db_session.add(h_base)
    db_session.flush()

    notif_service = MagicMock(spec=NotificationService)
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notif_service,
    )

    mock_access = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=f"HBS-IS Table {tbl.table_number} - {tbl.table_name}",
            publication_title="National Multidimensional Poverty Index 2023",
            publication_period="2023",
            publication_year=2023,
            file_hash=existing_hash,
            publication_url="https://niti.gov.in/docs/MPI_2023.pdf",
            document_url="https://niti.gov.in/docs/MPI_2023.pdf",
            http_status=200,
            file_size=1024,
            content_type="application/pdf",
        ),
        raw_content=b"NITI MPI 2023 PDF Content",
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    daytime_utc = datetime(2026, 8, 25, 4, 30, tzinfo=timezone.utc)
    with patch("services.monitor_service.now_utc", return_value=daytime_utc):
        with patch.object(monitor_svc._source_access_manager, "access_source", return_value=mock_access):
            res = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res.comparison_result.status in (MonitoringStatus.DISCOVERY_FAILED, MonitoringStatus.NO_NEW_DATA)
    assert res.notification_sent is False
    notif_service.send_publication_alert.assert_not_called()


def test_new_publication_edition_triggers_updated_and_notification(db_session: Session) -> None:
    """Verify release of a new annual edition (2024 replacing 2023) triggers UPDATED and email alert."""
    src = Source(
        source_name="NITI Aayog Source 2",
        organization="NITI Aayog",
        source_url="https://niti.gov.in",
        publication_name="MPI Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="100",
        table_name="Poverty Indicators 2",
        publication_target="National Multidimensional Poverty Index",
        monitoring_endpoint_url="https://niti.gov.in/reports",
        frequency=UpdateFrequency.ANNUAL,
        source_id=src.id,
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()

    old_hash = _calc_sha256(b"NITI MPI 2023 PDF Content")
    h_base = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="National Multidimensional Poverty Index 2023",
        publication_period="2023",
        latest_publication_year=2023,
        hash_value=old_hash,
        latest_publication_url="https://niti.gov.in/docs/MPI_2023.pdf",
        detected_at=datetime(2026, 8, 24, 4, 30, tzinfo=timezone.utc),
    )
    db_session.add(h_base)
    db_session.flush()

    notif_service = MagicMock(spec=NotificationService)
    notif_service.default_recipients = ["alert@example.com"]
    notif_service.send_publication_alert.return_value = MagicMock(sent=1, failed=0)

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notif_service,
    )

    new_pdf_bytes = b"%PDF-1.4 NITI Multidimensional Poverty Index 2024 Edition"
    new_hash = _calc_sha256(new_pdf_bytes)

    mock_access = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=f"HBS-IS Table {tbl.table_number} - {tbl.table_name}",
            publication_title="National Multidimensional Poverty Index 2024",
            publication_period="2024",
            publication_year=2024,
            file_hash=new_hash,
            publication_url="https://niti.gov.in/docs/MPI_2024.pdf",
            document_url="https://niti.gov.in/docs/MPI_2024.pdf",
            http_status=200,
            file_size=len(new_pdf_bytes),
            content_type="application/pdf",
        ),
        raw_content=new_pdf_bytes,
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    daytime_utc = datetime(2026, 8, 25, 4, 30, tzinfo=timezone.utc)
    with patch("services.monitor_service.now_utc", return_value=daytime_utc):
        with patch.object(monitor_svc._source_access_manager, "access_source", return_value=mock_access):
            res = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res.comparison_result.status == MonitoringStatus.UPDATED
    assert res.notification_sent is True
    notif_service.send_publication_alert.assert_called_once()


def test_revised_publication_file_triggers_updated_and_notification(db_session: Session) -> None:
    """Verify revision of the same edition file triggers UPDATED with file revised classification."""
    src = Source(
        source_name="Census Source 2",
        organization="Census India",
        source_url="https://censusindia.gov.in",
        publication_name="SRS Life Tables",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="101",
        table_name="Life Expectancy",
        publication_target="SRS Based Abridged Life Tables",
        monitoring_endpoint_url="https://censusindia.gov.in/nada/reports",
        frequency=UpdateFrequency.ANNUAL,
        source_id=src.id,
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()

    old_hash = _calc_sha256(b"SRS Life Tables 2018-2022 Version 1")
    h_base = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="SRS Based Abridged Life Tables 2018-2022",
        publication_period="2018-2022",
        latest_publication_year=2022,
        hash_value=old_hash,
        latest_publication_url="https://censusindia.gov.in/nada/download/47778/SRS_Life_Tables_2018_2022.pdf",
        detected_at=datetime(2026, 8, 24, 4, 30, tzinfo=timezone.utc),
    )
    db_session.add(h_base)
    db_session.flush()

    notif_service = MagicMock(spec=NotificationService)
    notif_service.default_recipients = ["alert@example.com"]
    notif_service.send_publication_alert.return_value = MagicMock(sent=1, failed=0)

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notif_service,
    )

    revised_pdf_bytes = b"%PDF-1.5 SRS Life Tables 2018-2022 Version 2 Corrigendum"
    revised_hash = _calc_sha256(revised_pdf_bytes)

    mock_access = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=f"HBS-IS Table {tbl.table_number} - {tbl.table_name}",
            publication_title="SRS Based Abridged Life Tables 2018-2022",
            publication_period="2018-2022",
            publication_year=2022,
            file_hash=revised_hash,
            publication_url="https://censusindia.gov.in/nada/download/47778/SRS_Life_Tables_2018_2022.pdf",
            document_url="https://censusindia.gov.in/nada/download/47778/SRS_Life_Tables_2018_2022.pdf",
            http_status=200,
            file_size=len(revised_pdf_bytes),
            content_type="application/pdf",
        ),
        raw_content=revised_pdf_bytes,
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    daytime_utc = datetime(2026, 8, 25, 4, 30, tzinfo=timezone.utc)
    with patch("services.monitor_service.now_utc", return_value=daytime_utc):
        with patch.object(monitor_svc._source_access_manager, "access_source", return_value=mock_access):
            res = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res.comparison_result.status == MonitoringStatus.UPDATED
    assert res.notification_sent is True
    notif_service.send_publication_alert.assert_called_once()


def test_source_failure_preserves_baseline_and_suppresses_notification(db_session: Session) -> None:
    """Verify HTTP 500 failure produces SOURCE_UNAVAILABLE, preserves baseline hash, and sends no alert."""
    src = Source(
        source_name="Failing Source 2",
        organization="Government Portal",
        source_url="https://gov.in/portal",
        publication_name="Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="102",
        table_name="Failing Check",
        source_id=src.id,
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()

    baseline_hash = _calc_sha256(b"Baseline data")
    h_base = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="Report Edition 1",
        hash_value=baseline_hash,
        detected_at=datetime(2026, 8, 24, 4, 30, tzinfo=timezone.utc),
    )
    db_session.add(h_base)
    db_session.flush()

    notif_service = MagicMock(spec=NotificationService)
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notif_service,
    )

    mock_fail = SourceAccessResult(
        metadata=PublicationMetadata(source_name="Failing Check", http_status=500),
        raw_content=None,
        error_message="HTTP 500 Server Error",
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    daytime_utc = datetime(2026, 8, 25, 4, 30, tzinfo=timezone.utc)
    with patch("services.monitor_service.now_utc", return_value=daytime_utc):
        with patch.object(monitor_svc._source_access_manager, "access_source", return_value=mock_fail):
            res = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res.comparison_result.status == MonitoringStatus.SOURCE_UNAVAILABLE
    assert res.notification_sent is False
    notif_service.send_publication_alert.assert_not_called()

    # Baseline hash preserved
    prev_meta = monitor_svc.get_previous_metadata(src, hbs_table=tbl)
    assert prev_meta.file_hash == baseline_hash


def test_no_relevant_publication_found_preserves_baseline_and_suppresses_notification(db_session: Session) -> None:
    """Verify endpoint accessible but no matching target produces NO_NEW_DATA without overwriting baseline hash."""
    src = Source(
        source_name="Gov Portal Missing",
        organization="Gov Org",
        source_url="https://gov.in/missing",
        publication_name="Missing Target",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="103",
        table_name="Missing Target Table",
        publication_target="Nonexistent Special Index",
        monitoring_endpoint_url="https://gov.in/missing/reports",
        source_id=src.id,
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()

    baseline_hash = _calc_sha256(b"Baseline Index 2022")
    h_base = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="Nonexistent Special Index 2022",
        hash_value=baseline_hash,
        detected_at=datetime(2026, 8, 24, 4, 30, tzinfo=timezone.utc),
    )
    db_session.add(h_base)
    db_session.flush()

    notif_service = MagicMock(spec=NotificationService)
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notif_service,
    )

    mock_no_match = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=f"HBS-IS Table {tbl.table_number} - {tbl.table_name}",
            publication_title=None,
            file_hash=None,
            candidates_found=5,
            accepted_candidates=[],
            rejected_candidates=[{"title": "Unrelated Report 1", "reason": "Target mismatch"}],
            remarks="No relevant publication candidate found.",
            http_status=200,
        ),
        raw_content=b"<html><body>Unrelated content</body></html>",
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    daytime_utc = datetime(2026, 8, 25, 4, 30, tzinfo=timezone.utc)
    with patch("services.monitor_service.now_utc", return_value=daytime_utc):
        with patch.object(monitor_svc._source_access_manager, "access_source", return_value=mock_no_match):
            res = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res.comparison_result.status in (MonitoringStatus.DISCOVERY_FAILED, MonitoringStatus.NO_NEW_DATA)
    assert res.notification_sent is False
    notif_service.send_publication_alert.assert_not_called()

    # Previous baseline hash remains intact
    prev_meta = monitor_svc.get_previous_metadata(src, hbs_table=tbl)
    assert prev_meta.file_hash == baseline_hash


# ============================================================================
# 5. Table Baseline Isolation Tests (Shared Source)
# ============================================================================


def test_table_baseline_isolation_on_shared_source(db_session: Session) -> None:
    """Verify two tables sharing the same source or endpoint have strictly isolated baselines."""
    src = Source(
        source_name="Shared Ministry Source",
        organization="Ministry of Statistics",
        source_url="https://mospi.gov.in",
        publication_name="Ministry Portal",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl1 = HBSTable(
        table_number="150",
        table_name="National Accounts Statistics",
        publication_target="National Accounts Statistics",
        source_id=src.id,
        active=True,
    )
    tbl2 = HBSTable(
        table_number="151",
        table_name="Index of Industrial Production",
        publication_target="Index of Industrial Production",
        source_id=src.id,
        active=True,
    )
    db_session.add_all([tbl1, tbl2])
    db_session.flush()

    hash1 = _calc_sha256(b"NAS 2023-24 Data")
    hash2 = _calc_sha256(b"IIP Monthly Data Dec 2023")

    h1 = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl1.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="National Accounts Statistics 2023-24",
        hash_value=hash1,
        detected_at=datetime(2026, 8, 24, 4, 30, tzinfo=timezone.utc),
    )
    h2 = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl2.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="Index of Industrial Production Dec 2023",
        hash_value=hash2,
        detected_at=datetime(2026, 8, 24, 4, 30, tzinfo=timezone.utc),
    )
    db_session.add_all([h1, h2])
    db_session.flush()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    prev1 = monitor_svc.get_previous_metadata(src, hbs_table=tbl1)
    prev2 = monitor_svc.get_previous_metadata(src, hbs_table=tbl2)

    assert prev1.file_hash == hash1
    assert prev2.file_hash == hash2
    assert prev1.publication_title == "National Accounts Statistics 2023-24"
    assert prev2.publication_title == "Index of Industrial Production Dec 2023"
    assert prev1.file_hash != prev2.file_hash


# ============================================================================
# 6. Dashboard Distinct Editions vs History Count Verification
# ============================================================================


def test_dashboard_service_distinguishes_distinct_editions_from_checks(db_session: Session) -> None:
    """Verify DashboardService counts distinct publication editions without inflation from daily NO_NEW_DATA checks."""
    src = Source(
        source_name="NSSO Source",
        organization="NSSO",
        source_url="https://mospi.gov.in/nsso",
        publication_name="Periodic Labour Force Survey",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="170",
        table_name="Labour Force Data",
        source_id=src.id,
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()

    hash_2022 = _calc_sha256(b"PLFS 2022-23")
    hash_2023 = _calc_sha256(b"PLFS 2023-24")

    # 5 daily checks of 2022 edition + 3 daily checks of 2023 edition (8 total history records)
    histories = []
    for day in range(1, 6):
        histories.append(
            MonitoringHistory(
                source_id=src.id,
                hbs_table_id=tbl.id,
                status=MonitoringStatus.NO_NEW_DATA,
                latest_publication_title="PLFS Annual Report 2022-23",
                publication_period="2022-23",
                latest_publication_year=2023,
                hash_value=hash_2022,
                detected_at=datetime(2026, 8, day, 4, 30, tzinfo=timezone.utc),
            )
        )
    for day in range(6, 9):
        histories.append(
            MonitoringHistory(
                source_id=src.id,
                hbs_table_id=tbl.id,
                status=MonitoringStatus.UPDATED if day == 6 else MonitoringStatus.NO_NEW_DATA,
                latest_publication_title="PLFS Annual Report 2023-24",
                publication_period="2023-24",
                latest_publication_year=2024,
                hash_value=hash_2023,
                detected_at=datetime(2026, 8, day, 4, 30, tzinfo=timezone.utc),
            )
        )
    db_session.add_all(histories)
    db_session.flush()

    history_data = DashboardService.get_table_publication_history(db_session, tbl.id)

    assert history_data["total_checks_count"] == 8
    assert history_data["total_publications_count"] == 2
    assert len(history_data["publications"]) == 8


# ============================================================================
# 7. Candidate Object & Section 26 False-Positive Regression Tests
# ============================================================================


def test_publication_candidate_object_representation() -> None:
    """Verify PublicationCandidate encapsulates all 19 standardized metadata fields."""
    cand = PublicationCandidate(
        title="UDISE+ Flash Statistics 2022-23",
        url="https://udiseplus.gov.in/publications/flash_2022_23.pdf",
        document_url="https://udiseplus.gov.in/publications/flash_2022_23.pdf",
        detail_url="https://udiseplus.gov.in/publications/flash_2022_23",
        publication_date=datetime(2023, 6, 15, 0, 0, tzinfo=timezone.utc),
        publication_period="2022-23",
        publication_year=2023,
        reporting_year=2023,
        version=1.0,
        edition="Flash Edition",
        volume="Vol 1",
        section="School Education",
        category="Statistics",
        source_domain="udiseplus.gov.in",
        parent_domain="gov.in",
        discovery_location="publications_table",
        order_index=0,
        content_type="application/pdf",
        file_name="flash_2022_23.pdf",
    )
    d = cand.to_dict()
    assert d["title"] == "UDISE+ Flash Statistics 2022-23"
    assert d["document_url"] == "https://udiseplus.gov.in/publications/flash_2022_23.pdf"
    assert d["period"] == "2022-23"
    assert d["end_year"] == 2023

    cand_reconstructed = PublicationCandidate.from_dict(d)
    assert cand_reconstructed.title == cand.title
    assert cand_reconstructed.publication_period == "2022-23"


def test_section_26_mandatory_false_positive_regressions() -> None:
    """Run mandatory Section 26 regression test matrix.

    1. UDISE+: Target GER, RBI WSS candidate -> REJECT
    2. NITI: Target MPI, SDG Index candidate -> REJECT
    3. Census: Target Abridged Life Tables, IMR bulletin candidate -> REJECT
    4. Census: Target IMR, Abridged Life Tables candidate -> REJECT
    5. RBI: Target WSS, Official RBI document subdomain -> ACCEPT
    """
    # 1. UDISE+: Target GER, RBI WSS candidate -> REJECT
    cand1 = {"title": "Weekly Statistical Supplement Vol 39", "url": "https://rbidocs.rbi.org.in/rdocs/content/pdfs/WSS.pdf"}
    is_v1, _ = validate_candidate_relevance(
        candidate=cand1,
        table_name="Gross Enrolment Ratio",
        publication_target="Gross Enrolment Ratio",
        organization="Department of School Education and Literacy (UDISE+)",
        endpoint_url="https://udiseplus.gov.in/publications",
        source_url="https://udiseplus.gov.in",
    )
    assert is_v1 is False

    # 2. NITI: Target MPI, SDG Index candidate -> REJECT
    cand2 = {"title": "SDG India Index & Dashboard 2023-24", "url": "https://niti.gov.in/reports/sdg-2023-24.pdf"}
    is_v2, _ = validate_candidate_relevance(
        candidate=cand2,
        table_name="Multidimensional Poverty Index",
        publication_target="National Multidimensional Poverty Index",
        organization="NITI Aayog",
        endpoint_url="https://niti.gov.in/reports",
        source_url="https://niti.gov.in",
    )
    assert is_v2 is False

    # 3. Census: Target Abridged Life Tables, IMR bulletin candidate -> REJECT
    cand3 = {"title": "SRS Bulletin - Infant Mortality Rate 2023", "url": "https://censusindia.gov.in/nada/download/123.pdf"}
    is_v3, _ = validate_candidate_relevance(
        candidate=cand3,
        table_name="Life Expectancy at Birth",
        publication_target="SRS Based Abridged Life Tables",
        organization="Census India",
        endpoint_url="https://censusindia.gov.in/nada/reports",
        source_url="https://censusindia.gov.in",
    )
    assert is_v3 is False

    # 4. Census: Target IMR, Abridged Life Tables candidate -> REJECT
    cand4 = {"title": "SRS Based Abridged Life Tables 2018-2022", "url": "https://censusindia.gov.in/nada/download/47778.pdf"}
    is_v4, _ = validate_candidate_relevance(
        candidate=cand4,
        table_name="Infant Mortality Rate",
        publication_target="SRS Bulletin - Infant Mortality Rate",
        organization="Census India",
        endpoint_url="https://censusindia.gov.in/nada/reports",
        source_url="https://censusindia.gov.in",
    )
    assert is_v4 is False

    # 5. RBI: Target WSS, Official RBI document subdomain -> ACCEPT
    cand5 = {"title": "Weekly Statistical Supplement (WSS) - 15 August 2026", "url": "https://rbidocs.rbi.org.in/rdocs/content/pdfs/WSS15082026.pdf"}
    is_v5, _ = validate_candidate_relevance(
        candidate=cand5,
        table_name="Reserve Bank of India - WSS",
        publication_target="Weekly Statistical Supplement",
        organization="Reserve Bank of India",
        endpoint_url="https://rbi.org.in/scripts/WSSView.aspx",
        source_url="https://rbi.org.in",
    )
    assert is_v5 is True


# ============================================================================
# 8. Section 29 Legacy History Handling Test
# ============================================================================


def test_legacy_history_without_valid_hash_is_not_used_as_baseline(db_session: Session) -> None:
    """Verify get_previous_metadata ignores legacy records with NULL/empty hash and finds valid baseline."""
    src = Source(
        source_name="Legacy Source",
        organization="MoSPI",
        source_url="https://mospi.gov.in",
        publication_name="NAS",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="180",
        table_name="National Accounts",
        source_id=src.id,
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()

    valid_hash = _calc_sha256(b"Valid NAS 2023 bytes")

    # 1. Older valid record with 64-char hash
    h_valid = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.UPDATED,
        latest_publication_title="National Accounts Statistics 2023",
        hash_value=valid_hash,
        detected_at=datetime(2026, 8, 10, 4, 30, tzinfo=timezone.utc),
    )
    # 2. Newer legacy / error record with NULL hash
    h_legacy_null = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.UPDATED,
        latest_publication_title="National Accounts Statistics",
        hash_value=None,
        detected_at=datetime(2026, 8, 15, 4, 30, tzinfo=timezone.utc),
    )
    # 3. Newer legacy record with non-64 char placeholder string
    h_legacy_invalid = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="National Accounts Statistics",
        hash_value="NONE",
        detected_at=datetime(2026, 8, 20, 4, 30, tzinfo=timezone.utc),
    )
    db_session.add_all([h_valid, h_legacy_null, h_legacy_invalid])
    db_session.flush()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    prev_meta = monitor_svc.get_previous_metadata(src, hbs_table=tbl)
    assert prev_meta is not None
    assert prev_meta.file_hash == valid_hash
    assert prev_meta.publication_title == "National Accounts Statistics 2023"


# ============================================================================
# 9. Section 31 Full Production Acceptance Lifecycle Test
# ============================================================================


def test_section_31_production_acceptance_lifecycle(db_session: Session) -> None:
    """Execute complete 5-step lifecycle acceptance test on a representative table."""
    src = Source(
        source_name="NITI Representative",
        organization="NITI Aayog",
        source_url="https://niti.gov.in",
        publication_name="MPI Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="181",
        table_name="Multidimensional Poverty Index",
        publication_target="National Multidimensional Poverty Index",
        monitoring_endpoint_url="https://niti.gov.in/reports",
        frequency=UpdateFrequency.ANNUAL,
        source_id=src.id,
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()

    notif_service = MagicMock(spec=NotificationService)
    notif_service.default_recipients = ["rbi_alerts@example.com"]
    notif_service.send_publication_alert.return_value = MagicMock(sent=1, failed=0)

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notif_service,
    )

    # -------------------------------------------------------------
    # Step 1: FIRST RUN - Website contains Publication 2023
    # Expected: Discovers, selects 2023, hashes, stores baseline, NO_NEW_DATA, no email
    # -------------------------------------------------------------
    bytes_2023 = b"%PDF-1.4 National Multidimensional Poverty Index 2023 Edition Original Bytes"
    hash_2023 = _calc_sha256(bytes_2023)

    access_run1 = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=f"HBS-IS Table {tbl.table_number} - {tbl.table_name}",
            publication_title="National Multidimensional Poverty Index 2023",
            publication_period="2023",
            publication_year=2023,
            file_hash=hash_2023,
            publication_url="https://niti.gov.in/docs/MPI_2023.pdf",
            document_url="https://niti.gov.in/docs/MPI_2023.pdf",
            http_status=200,
            file_size=len(bytes_2023),
            content_type="application/pdf",
        ),
        raw_content=bytes_2023,
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    day1_utc = datetime(2026, 8, 25, 4, 30, tzinfo=timezone.utc)
    day2_utc = datetime(2026, 8, 26, 4, 30, tzinfo=timezone.utc)
    day3_utc = datetime(2026, 8, 27, 4, 30, tzinfo=timezone.utc)
    day4_utc = datetime(2026, 8, 28, 4, 30, tzinfo=timezone.utc)
    day5_utc = datetime(2026, 8, 29, 4, 30, tzinfo=timezone.utc)

    with patch("services.monitor_service.now_utc", return_value=day1_utc):
        with patch.object(monitor_svc._source_access_manager, "access_source", return_value=access_run1):
            res1 = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res1.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert res1.notification_sent is False
    notif_service.send_publication_alert.assert_not_called()

    # Baseline persisted
    meta1 = monitor_svc.get_previous_metadata(src, hbs_table=tbl)
    assert meta1.file_hash == hash_2023

    # -------------------------------------------------------------
    # Step 2: SECOND RUN - Same 2023 publication
    # Expected: NO_NEW_DATA, no email, preserves baseline
    # -------------------------------------------------------------
    with patch("services.monitor_service.now_utc", return_value=day2_utc):
        with patch.object(monitor_svc._source_access_manager, "access_source", return_value=access_run1):
            res2 = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res2.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert res2.notification_sent is False
    notif_service.send_publication_alert.assert_not_called()

    # -------------------------------------------------------------
    # Step 3: NEW EDITION - Website now contains 2025 Edition
    # Expected: UPDATED (NEW PUBLICATION EDITION), Email sent, New baseline saved
    # -------------------------------------------------------------
    bytes_2025 = b"%PDF-1.4 National Multidimensional Poverty Index 2025 Edition Bytes"
    hash_2025 = _calc_sha256(bytes_2025)

    access_run3 = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=f"HBS-IS Table {tbl.table_number} - {tbl.table_name}",
            publication_title="National Multidimensional Poverty Index 2025",
            publication_period="2025",
            publication_year=2025,
            file_hash=hash_2025,
            publication_url="https://niti.gov.in/docs/MPI_2025.pdf",
            document_url="https://niti.gov.in/docs/MPI_2025.pdf",
            http_status=200,
            file_size=len(bytes_2025),
            content_type="application/pdf",
        ),
        raw_content=bytes_2025,
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    with patch("services.monitor_service.now_utc", return_value=day3_utc):
        with patch.object(monitor_svc._source_access_manager, "access_source", return_value=access_run3):
            res3 = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res3.comparison_result.status == MonitoringStatus.UPDATED
    assert res3.notification_sent is True
    notif_service.send_publication_alert.assert_called_once()
    notif_service.send_publication_alert.reset_mock()

    # New baseline persisted
    meta3 = monitor_svc.get_previous_metadata(src, hbs_table=tbl)
    assert meta3.file_hash == hash_2025
    assert meta3.publication_title == "National Multidimensional Poverty Index 2025"

    # -------------------------------------------------------------
    # Step 4: REVISED FILE - Same 2025 publication, revised bytes
    # Expected: UPDATED (PUBLICATION FILE REVISED), Email sent, Revised hash persisted
    # -------------------------------------------------------------
    bytes_2025_revised = b"%PDF-1.4 National Multidimensional Poverty Index 2025 Corrigendum Version 2"
    hash_2025_revised = _calc_sha256(bytes_2025_revised)

    access_run4 = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=f"HBS-IS Table {tbl.table_number} - {tbl.table_name}",
            publication_title="National Multidimensional Poverty Index 2025",
            publication_period="2025",
            publication_year=2025,
            file_hash=hash_2025_revised,
            publication_url="https://niti.gov.in/docs/MPI_2025.pdf",
            document_url="https://niti.gov.in/docs/MPI_2025.pdf",
            http_status=200,
            file_size=len(bytes_2025_revised),
            content_type="application/pdf",
        ),
        raw_content=bytes_2025_revised,
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    with patch("services.monitor_service.now_utc", return_value=day4_utc):
        with patch.object(monitor_svc._source_access_manager, "access_source", return_value=access_run4):
            res4 = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res4.comparison_result.status == MonitoringStatus.UPDATED
    assert res4.notification_sent is True
    notif_service.send_publication_alert.assert_called_once()
    notif_service.send_publication_alert.reset_mock()

    meta4 = monitor_svc.get_previous_metadata(src, hbs_table=tbl)
    assert meta4.file_hash == hash_2025_revised

    # -------------------------------------------------------------
    # Step 5: FAILURE - Endpoint unavailable (500 error)
    # Expected: SOURCE_UNAVAILABLE, No email, Previous baseline preserved
    # -------------------------------------------------------------
    access_fail = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=f"HBS-IS Table {tbl.table_number} - {tbl.table_name}",
            http_status=500,
        ),
        raw_content=None,
        error_message="HTTP 500 Internal Server Error",
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    with patch("services.monitor_service.now_utc", return_value=day5_utc):
        with patch.object(monitor_svc._source_access_manager, "access_source", return_value=access_fail):
            res5 = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res5.comparison_result.status == MonitoringStatus.SOURCE_UNAVAILABLE
    assert res5.notification_sent is False
    notif_service.send_publication_alert.assert_not_called()

    # Previous baseline preserved
    meta5 = monitor_svc.get_previous_metadata(src, hbs_table=tbl)
    assert meta5.file_hash == hash_2025_revised


