"""Comprehensive 20-test regression suite verifying architectural resolution,
table-level configuration isolation, candidate deduplication, diagnostic reporting,
10:00-17:00 IST scheduling, request caching, and baseline preservation.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from config.settings import settings
from database.models import (
    AccessMethod,
    Base,
    DeliveryStatus,
    HBSTable,
    MonitoringHistory,
    MonitoringState,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.base_scraper import BaseScraper, PublicationMetadata
from scrapers.discovery import (
    deduplicate_candidates,
    filter_and_validate_candidates,
    get_candidate_dedup_key,
    rank_and_select_latest_candidate,
    validate_candidate_relevance,
)
from scrapers.source_access import (
    AcquisitionPlan,
    SourceAccessManager,
    SourceAccessResult,
    resolve_acquisition_endpoint,
)
from services.comparison_service import ComparisonResult, ComparisonService
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorResult, MonitorService
from services.notification_service import NotificationService
from utils.schedule_helper import (
    IST,
    calculate_jitter_offset,
    calculate_table_next_check,
    get_monitoring_window,
    get_table_nominal_time,
    is_within_monitoring_window,
)


# ============================================================================
# TEST FIXTURES & MOCKS
# ============================================================================

class MockResponseScraper(BaseScraper):
    """Mock scraper simulating configurable fetch and extraction behavior."""

    def __init__(
        self,
        source: Source,
        raw_bytes: Optional[bytes] = None,
        metadata: Optional[PublicationMetadata] = None,
        should_fail_fetch: bool = False,
        error_msg: str = "Fetch failed",
        target_url: Optional[str] = None,
        hbs_table: Optional[Any] = None,
        http_status: int = 200,
    ) -> None:
        super().__init__(source)
        self._raw_bytes = raw_bytes or b"<html><body>Sample Content</body></html>"
        self._metadata = metadata
        self._should_fail_fetch = should_fail_fetch
        self._error_msg = error_msg
        self.target_url = target_url or source.source_url
        self.hbs_table = hbs_table
        self.http_status = http_status
        self.fetch_call_count = 0

    def fetch(self) -> bytes:
        self.fetch_call_count += 1
        if self._should_fail_fetch:
            raise RuntimeError(self._error_msg)
        return self._raw_bytes

    def extract_metadata(self, raw_content: bytes) -> PublicationMetadata:
        if self._metadata:
            return self._metadata
        h = hashlib.sha256(raw_content).hexdigest()
        return PublicationMetadata(
            source_name=self.source.source_name,
            publication_title=getattr(self.hbs_table, "publication_name", None) or self.source.publication_name or "Test Publication",
            publication_url=self.target_url,
            document_url=self.target_url,
            file_hash=h,
            publication_date=datetime(2024, 6, 1, tzinfo=timezone.utc),
            publication_year=2024,
            http_status=self.http_status,
            candidates_found=1,
            accepted_candidates=[{"title": "Test Publication", "url": self.target_url, "is_valid": True}],
        )

    def validate(self, metadata: PublicationMetadata) -> bool:
        return not self._should_fail_fetch


# ============================================================================
# 20 REQUIRED REGRESSION TESTS
# ============================================================================

def test_01_table_001_resolution_does_not_use_census_or_any_api_when_empty() -> None:
    """TEST 1: Table 001 resolution does NOT use Census API or any API when its official_api_endpoint is empty."""
    source = Source(
        id=24,
        source_name="UDISE+ Data Source",
        organization="Ministry of Education",
        source_url="https://udiseplus.gov.in/",
        api_url=None,
    )
    table_001 = HBSTable(
        id=1,
        table_number="001",
        table_name="Gross Enrolment Ratio - Schools",
        source_id=24,
        monitoring_endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        api_url=None,
        access_method=AccessMethod.AUTO,
    )

    plan = resolve_acquisition_endpoint(table=table_001, source=source)
    assert plan.should_attempt_api is False
    assert plan.official_api_endpoint is None
    assert plan.has_api_configured is False
    assert plan.scraper_target_url == "https://udiseplus.gov.in/#/en/page/publications"
    assert "censusindia" not in (plan.official_api_endpoint or "").lower()


def test_02_table_001_uses_configured_scraper_directly_on_monitoring_endpoint() -> None:
    """TEST 2: Table 001 with monitoring_endpoint_url uses configured scraper directly on monitoring_endpoint_url."""
    source = Source(
        id=24,
        source_name="UDISE+ Data Source",
        organization="Ministry of Education",
        source_url="https://udiseplus.gov.in/",
        api_url=None,
    )
    table_001 = HBSTable(
        id=1,
        table_number="001",
        table_name="Gross Enrolment Ratio - Schools",
        source_id=24,
        monitoring_endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        api_url=None,
        publication_target="UDISE+ Flash Statistics",
        access_method=AccessMethod.AUTO,
    )

    manager = SourceAccessManager()
    mock_scraper = MockResponseScraper(
        source=source,
        raw_bytes=b"<html>UDISE Flash Statistics 2023-24</html>",
        hbs_table=table_001,
        target_url=table_001.monitoring_endpoint_url,
    )

    with patch.object(manager.scraper_factory, "get_scraper", return_value=mock_scraper):
        res = manager.access_source(source=source, hbs_table=table_001)

    assert res.api_attempted is False
    assert res.api_succeeded is False
    assert res.access_method_used in ("HTML", "SCRAPER")
    assert mock_scraper.target_url == "https://udiseplus.gov.in/#/en/page/publications"
    assert mock_scraper.fetch_call_count == 1


def test_03_table_with_configured_official_api_attempts_api_first() -> None:
    """TEST 3: Table with configured official_api_endpoint attempts API first."""
    source = Source(
        id=10,
        source_name="Census Data Source",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in/",
        api_url=None,
    )
    table = HBSTable(
        id=2,
        table_number="002",
        table_name="Census Population and Vital Statistics",
        source_id=10,
        monitoring_endpoint_url="https://censusindia.gov.in/census.website/data/census-tables",
        api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/",
        access_method=AccessMethod.AUTO,
    )

    plan = resolve_acquisition_endpoint(table=table, source=source)
    assert plan.should_attempt_api is True
    assert plan.official_api_endpoint == "https://censusindia.gov.in/nada/index.php/api/catalog/search/"

    manager = SourceAccessManager()
    mock_api_scraper = MockResponseScraper(
        source=source,
        raw_bytes=b'{"status":"success","catalog":[]}',
        target_url=table.api_url,
        hbs_table=table,
    )
    with patch.object(manager.scraper_factory, "get_scraper", return_value=mock_api_scraper):
        res = manager.access_source(source=source, hbs_table=table)

    assert res.api_attempted is True
    assert res.api_succeeded is True
    assert res.access_method_used == "API"


def test_04_table_with_configured_official_api_falls_back_to_scraper_on_failure() -> None:
    """TEST 4: Table with configured official_api_endpoint falls back to scraper on failure."""
    source = Source(
        id=10,
        source_name="Census Data Source",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in/",
        api_url=None,
    )
    table = HBSTable(
        id=2,
        table_number="002",
        table_name="Census Vital Statistics",
        source_id=10,
        monitoring_endpoint_url="https://censusindia.gov.in/census.website/data/tables",
        api_url="https://censusindia.gov.in/failing-api-endpoint",
        access_method=AccessMethod.AUTO,
    )

    manager = SourceAccessManager()

    def mock_scraper_factory(src: Source, target_url: Optional[str] = None, hbs_table: Optional[Any] = None) -> BaseScraper:
        if target_url and "failing-api-endpoint" in target_url:
            return MockResponseScraper(src, should_fail_fetch=True, target_url=target_url, hbs_table=hbs_table)
        return MockResponseScraper(src, raw_bytes=b"<html>Fallback HTML Content</html>", target_url=target_url, hbs_table=hbs_table)

    with patch.object(manager.scraper_factory, "get_scraper", side_effect=mock_scraper_factory):
        res = manager.access_source(source=source, hbs_table=table, fallback_on_api_error=True)

    assert res.api_attempted is True
    assert res.api_succeeded is False
    assert res.access_method_used in ("HTML", "SCRAPER")
    assert res.raw_content == b"<html>Fallback HTML Content</html>"


def test_05_table_with_empty_official_api_never_attempts_api_even_if_parent_source_has_api_url() -> None:
    """TEST 5: Table with empty official_api_endpoint NEVER attempts API even if parent source has api_url."""
    source = Source(
        id=24,
        source_name="Parent Source",
        organization="Shared Ministry",
        source_url="https://example.gov.in/",
        api_url="https://unrelated-census-api.gov.in/catalog/search/",
    )
    table = HBSTable(
        id=1,
        table_number="001",
        table_name="Table Without API",
        source_id=24,
        monitoring_endpoint_url="https://example.gov.in/reports",
        api_url=None,
        access_method=AccessMethod.AUTO,
    )

    plan = resolve_acquisition_endpoint(table=table, source=source)
    assert plan.should_attempt_api is False
    assert plan.official_api_endpoint is None
    assert plan.has_api_configured is False

    manager = SourceAccessManager()
    mock_scraper = MockResponseScraper(source=source, hbs_table=table, target_url=table.monitoring_endpoint_url)
    with patch.object(manager.scraper_factory, "get_scraper", return_value=mock_scraper):
        res = manager.access_source(source=source, hbs_table=table)

    assert res.api_attempted is False
    assert res.access_method_used != "API"


def test_06_table_level_official_api_endpoint_overrides_source_level_api_url() -> None:
    """TEST 6: Table-level official_api_endpoint overrides source-level api_url."""
    source = Source(
        id=5,
        source_name="Source Generic",
        source_url="https://parent.gov.in/",
        api_url="https://source-generic-api.gov.in/catalog/",
    )
    table = HBSTable(
        id=99,
        table_number="099",
        table_name="Custom API Table",
        source_id=5,
        monitoring_endpoint_url="https://parent.gov.in/table99",
        api_url="https://table-specific-api.gov.in/v2/catalog",
        access_method=AccessMethod.AUTO,
    )

    plan = resolve_acquisition_endpoint(table=table, source=source)
    assert plan.should_attempt_api is True
    assert plan.official_api_endpoint == "https://table-specific-api.gov.in/v2/catalog"
    assert plan.official_api_endpoint != source.api_url


def test_07_source_api_url_does_not_leak_to_other_tables_under_same_source(db_session: Session) -> None:
    """TEST 7: Source api_url does not leak to other tables under the same source."""
    source = Source(
        source_name="Multi-table Source",
        organization="Test Org",
        source_url="https://multi.gov.in/",
        api_url="https://api.multi.gov.in/",
        publication_name="Annual Pub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)

    table_a = HBSTable(
        table_number="101",
        table_name="Table A (Has API)",
        source_id=source.id,
        monitoring_endpoint_url="https://multi.gov.in/a",
        api_url="https://api.multi.gov.in/endpoint-a",
        active=True,
    )
    table_b = HBSTable(
        table_number="102",
        table_name="Table B (No API)",
        source_id=source.id,
        monitoring_endpoint_url="https://multi.gov.in/b",
        api_url=None,
        active=True,
    )
    db_session.add_all([table_a, table_b])
    db_session.commit()

    rows = DashboardService.get_all_tables(db_session)
    row_b = next(r for r in rows if r["table_number"] == "102")
    row_a = next(r for r in rows if r["table_number"] == "101")

    assert row_b["api_url"] == ""
    assert row_b["api_status"] == "NOT CONFIGURED"
    assert row_a["api_url"] == "https://api.multi.gov.in/endpoint-a"


def test_08_table_edit_in_dashboard_does_not_update_parent_source_api_url(db_session: Session) -> None:
    """TEST 8: Table edit in dashboard does not update parent Source.api_url."""
    source = Source(
        source_name="Independent Org Source",
        organization="Independent Org",
        source_url="https://independent.gov.in/",
        api_url=None,
        publication_name="Independent Pub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)

    table = HBSTable(
        table_number="150",
        table_name="Editable Table",
        source_id=source.id,
        monitoring_endpoint_url="https://independent.gov.in/tbl",
        api_url=None,
        active=True,
    )
    db_session.add(table)
    db_session.commit()
    db_session.refresh(table)

    # Officer updates table-level configuration
    DashboardService.update_table_configuration(
        session=db_session,
        table_id=table.id,
        table_name="Editable Table Updated",
        frequency="ANNUAL",
        access_method="AUTO",
        api_url="https://table-new-api.gov.in/",
        expected_release_month=0,
        expected_release_day=0,
        active=True,
    )

    # Dashboard source url update called on table save
    DashboardService.update_source_url(
        session=db_session,
        source_id=source.id,
        source_url="https://independent.gov.in/new-home",
        organization="Independent Org Renamed",
    )

    db_session.refresh(source)
    db_session.refresh(table)

    assert table.api_url == "https://table-new-api.gov.in/"
    assert source.api_url is None  # Must remain None, not overwritten by table edit!


def test_09_candidate_deduplication_removes_duplicates_by_source_title_document_url() -> None:
    """TEST 9: Candidate deduplication removes duplicate candidates by source + title + document URL."""
    candidates = [
        {
            "title": "UDISE+ Flash Statistics 2023-24",
            "url": "https://udiseplus.gov.in/documents/flash_2023_24.pdf",
            "document_url": "https://udiseplus.gov.in/documents/flash_2023_24.pdf",
            "source_domain": "udiseplus.gov.in",
            "order_index": 0,
        },
        {
            "title": "UDISE+ Flash Statistics 2023-24",
            "url": "https://udiseplus.gov.in/documents/flash_2023_24.pdf/",  # trailing slash
            "document_url": "https://udiseplus.gov.in/documents/flash_2023_24.pdf",
            "source_domain": "udiseplus.gov.in",
            "order_index": 1,
        },
        {
            "title": "UDISE+ Flash Statistics 2022-23",
            "url": "https://udiseplus.gov.in/documents/flash_2022_23.pdf",
            "document_url": "https://udiseplus.gov.in/documents/flash_2022_23.pdf",
            "source_domain": "udiseplus.gov.in",
            "order_index": 2,
        },
    ]

    deduped = deduplicate_candidates(candidates)
    assert len(deduped) == 2
    assert deduped[0]["title"] == "UDISE+ Flash Statistics 2023-24"
    assert deduped[1]["title"] == "UDISE+ Flash Statistics 2022-23"


def test_10_duplicate_candidate_evaluation_does_not_produce_duplicate_log_entries(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TEST 10: Duplicate candidate evaluation does not produce duplicate log entries."""
    candidates = [
        {
            "title": "Vital Statistics Report 2024",
            "url": "https://censusindia.gov.in/vital_2024.pdf",
            "document_url": "https://censusindia.gov.in/vital_2024.pdf",
            "source_domain": "censusindia.gov.in",
            "order_index": 0,
        },
        {
            "title": "Vital Statistics Report 2024",
            "url": "https://censusindia.gov.in/vital_2024.pdf",
            "document_url": "https://censusindia.gov.in/vital_2024.pdf",
            "source_domain": "censusindia.gov.in",
            "order_index": 1,
        },
    ]

    with caplog.at_level(logging.INFO):
        accepted, _ = filter_and_validate_candidates(
            candidates,
            table_name="Vital Statistics",
            publication_name="Vital Statistics Report",
            publication_target="Vital Statistics",
            organization="Office of the Registrar General & Census Commissioner",
            endpoint_url="https://censusindia.gov.in/vital",
        )
        # Pass already validated candidates into rank_and_select_latest_candidate
        rank_and_select_latest_candidate(
            accepted,
            table_name="Vital Statistics",
            publication_name="Vital Statistics Report",
            publication_target="Vital Statistics",
            organization="Office of the Registrar General & Census Commissioner",
            endpoint_url="https://censusindia.gov.in/vital",
        )

    # Verify that "Decision: ACCEPTED" log appears exactly once for this candidate title
    accepted_logs = [rec.message for rec in caplog.records if "Decision: ACCEPTED" in rec.message and "Vital Statistics Report 2024" in rec.message]
    assert len(accepted_logs) == 1


def test_11_candidate_relevance_rejects_mismatched_organization_domain_topic() -> None:
    """TEST 11: Candidate relevance rejects mismatched organization/domain/topic."""
    mismatched_candidate = {
        "title": "Sample Registration System (SRS) Special Bulletin on Maternal Mortality in India 2018-20",
        "url": "https://censusindia.gov.in/nada/index.php/catalog/44377",
        "document_url": "https://censusindia.gov.in/nada/index.php/catalog/44377/download/pdf",
        "source_domain": "censusindia.gov.in",
    }

    # Evaluating Census Maternal Mortality candidate against UDISE+ School Education table
    is_valid, reason = validate_candidate_relevance(
        candidate=mismatched_candidate,
        table_name="Gross Enrolment Ratio - Schools",
        publication_name="UDISE+ Flash Statistics",
        publication_target="UDISE+ Flash Statistics",
        organization="Ministry of Education",
        endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        source_url="https://udiseplus.gov.in/",
    )

    assert is_valid is False
    assert any(m in reason.lower() for m in ["domain", "organization", "topic", "identity", "mismatch"])


def test_12_rank_and_select_picks_latest_edition_by_date_period_version_order_index() -> None:
    """TEST 12: Rank and select picks latest edition by date > period > version > order index."""
    c1 = {"title": "Annual Report 2021-22", "url": "https://example.com/1", "period": "2021-22", "end_year": 2022, "order_index": 0}
    c2 = {"title": "Annual Report 2023-24", "url": "https://example.com/2", "period": "2023-24", "end_year": 2024, "order_index": 1}
    c3 = {"title": "Annual Report 2022-23", "url": "https://example.com/3", "period": "2022-23", "end_year": 2023, "order_index": 2}

    selected = rank_and_select_latest_candidate([c1, c2, c3])
    assert selected is not None
    assert selected["title"] == "Annual Report 2023-24"

    # Version tie break
    v1 = {"title": "Manual Vol 1.0", "url": "https://example.com/v1", "end_year": 2024, "version": 1.0, "order_index": 1}
    v2 = {"title": "Manual Vol 2.0", "url": "https://example.com/v2", "end_year": 2024, "version": 2.0, "order_index": 0}
    assert rank_and_select_latest_candidate([v1, v2])["title"] == "Manual Vol 2.0"


def test_13_variant_selection_returns_none_if_configured_variant_not_in_latest_edition() -> None:
    """TEST 13: Variant selection returns None if configured variant not in latest edition."""
    candidates = [
        # Latest edition 2024 only has State variant
        {"title": "Health Statistics 2024 State Tables", "url": "https://example.com/2024_state", "end_year": 2024, "variant": "State", "is_valid": True},
        # Older edition 2023 has National variant
        {"title": "Health Statistics 2023 National Summary", "url": "https://example.com/2023_national", "end_year": 2023, "variant": "National", "is_valid": True},
    ]

    # Searching for National variant must NOT fall back to older 2023 edition!
    selected = rank_and_select_latest_candidate(
        candidates,
        publication_variant="National",
    )
    assert selected is None


def test_14_diagnostic_report_displays_none_and_na_on_failure(
    caplog: pytest.LogCaptureFixture,
    db_session: Session,
) -> None:
    """TEST 14: Diagnostic report displays SELECTED PUBLICATION = NONE, DOCUMENT URL = NONE, SHA-256 = N/A on failure."""
    source = Source(
        source_name="Failing Source",
        organization="Test Org",
        source_url="https://fail.gov.in/",
        publication_name="Test Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)

    table = HBSTable(
        table_number="099",
        table_name="Failing Table",
        source_id=source.id,
        monitoring_endpoint_url="https://fail.gov.in/data",
        publication_target="Target Pub",
        active=True,
    )
    db_session.add(table)
    db_session.commit()
    db_session.refresh(table)

    comp_service = ComparisonService()
    notif_service = NotificationService()
    monitor_service = MonitorService(
        session=db_session,
        comparison_service=comp_service,
        notification_service=notif_service,
    )

    failing_scraper = MockResponseScraper(source=source, should_fail_fetch=True, error_msg="HTTP 500 Internal Server Error")
    with patch.object(monitor_service._source_access_manager.scraper_factory, "get_scraper", return_value=failing_scraper):
        with caplog.at_level(logging.INFO):
            res = monitor_service.monitor_hbs_table(table, source, force_check=True)

    log_text = "\n".join(rec.message for rec in caplog.records)
    assert "SELECTED PUBLICATION: NONE" in log_text
    assert "DOCUMENT URL: NONE" in log_text
    assert "SHA-256: N/A" in log_text


def test_15_diagnostic_report_displays_all_required_fields(
    caplog: pytest.LogCaptureFixture,
    db_session: Session,
) -> None:
    """TEST 15: Diagnostic report displays all required fields:
    Table number, name, org, endpoint, api configured, method, section, target, variant,
    keywords, exclude keywords, candidate count, selected pub, document url, sha256, final status.
    """
    source = Source(
        source_name="Diagnostic Source",
        organization="Ministry of Statistics",
        source_url="https://mospi.gov.in/",
        publication_name="Statistical Year Book",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)

    table = HBSTable(
        table_number="045",
        table_name="State Domestic Product",
        source_id=source.id,
        monitoring_endpoint_url="https://mospi.gov.in/sdp",
        publication_target="State Domestic Product 2024",
        publication_section="National Accounts",
        publication_variant="State",
        publication_keywords="Gross, Net, Per Capita",
        publication_exclude_keywords="Quarterly",
        publication_type=PublicationType.HTML,
        active=True,
    )
    db_session.add(table)
    db_session.commit()
    db_session.refresh(table)

    comp_service = ComparisonService()
    notif_service = NotificationService()
    monitor_service = MonitorService(
        session=db_session,
        comparison_service=comp_service,
        notification_service=notif_service,
    )

    raw_bytes = b"<html>State Domestic Product 2024 Data</html>"
    h = hashlib.sha256(raw_bytes).hexdigest()
    meta = PublicationMetadata(
        source_name=source.source_name,
        publication_title="State Domestic Product 2024",
        publication_url="https://mospi.gov.in/sdp",
        document_url="https://mospi.gov.in/sdp/table045.xlsx",
        file_hash=h,
        candidates_found=3,
        accepted_candidates=[{"title": "State Domestic Product 2024", "url": "https://mospi.gov.in/sdp/table045.xlsx", "is_valid": True}],
    )
    scraper = MockResponseScraper(source=source, raw_bytes=raw_bytes, metadata=meta)

    with patch.object(monitor_service._source_access_manager.scraper_factory, "get_scraper", return_value=scraper):
        with caplog.at_level(logging.INFO):
            monitor_service.monitor_hbs_table(table, source, force_check=True)

    log_text = "\n".join(rec.message for rec in caplog.records)

    required_fields = [
        "TABLE NUMBER: 045",
        "TABLE NAME: State Domestic Product",
        "ORGANIZATION: Ministry of Statistics",
        "MONITORING ENDPOINT: https://mospi.gov.in/sdp",
        "API ENDPOINT CONFIGURED?: NO",
        "ACTUAL ACQUISITION METHOD: HTML",
        "PUBLICATION SECTION: National Accounts",
        "PUBLICATION TARGET: State Domestic Product 2024",
        "PUBLICATION VARIANT: State",
        "KEYWORDS: Gross, Net, Per Capita",
        "EXCLUDE KEYWORDS: Quarterly",
        "CANDIDATE COUNT: 3",
        "SELECTED PUBLICATION: State Domestic Product 2024",
        "ACTUAL DOCUMENT URL: https://mospi.gov.in/sdp/table045.xlsx",
        f"SHA-256: {h}",
        "FINAL STATUS:",
    ]

    for req in required_fields:
        assert req in log_text, f"Diagnostic log missing required entry: '{req}'"


def test_16_scheduler_window_enforces_10_to_17_ist(monkeypatch: pytest.MonkeyPatch) -> None:
    """TEST 16: Scheduler window enforces 10:00 - 17:00 IST when configured."""
    monkeypatch.setattr(settings, "scheduler_window_start", "10:00")
    monkeypatch.setattr(settings, "scheduler_window_end", "17:00")
    assert settings.scheduler_window_start == "10:00"
    assert settings.scheduler_window_end == "17:00"

    ref_date = date(2026, 9, 7)
    # 09:59 IST (before window)
    dt_before = datetime.combine(ref_date, dtime(9, 59, 0), tzinfo=IST)
    # 10:00 IST (start of window)
    dt_start = datetime.combine(ref_date, dtime(10, 0, 0), tzinfo=IST)
    # 16:59 IST (inside window)
    dt_inside = datetime.combine(ref_date, dtime(16, 59, 0), tzinfo=IST)
    # 17:01 IST (after window)
    dt_after = datetime.combine(ref_date, dtime(17, 1, 0), tzinfo=IST)

    assert is_within_monitoring_window(dt_before) is False
    assert is_within_monitoring_window(dt_start) is True
    assert is_within_monitoring_window(dt_inside) is True
    assert is_within_monitoring_window(dt_after) is False


def test_17_jitter_offset_distributes_182_tables_across_420_minute_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """TEST 17: Jitter offset distributes 182 tables across the 420-minute window when configured to 10:00-17:00."""
    monkeypatch.setattr(settings, "scheduler_window_start", "10:00")
    monkeypatch.setattr(settings, "scheduler_window_end", "17:00")
    ref_date = date(2026, 9, 7)
    window_start, window_end = get_monitoring_window(ref_date)
    duration_min = (window_end - window_start).total_seconds() / 60.0
    assert duration_min == 420.0

    scheduled_times: List[datetime] = []
    for num in range(1, 183):
        tbl_num = f"{num:03d}"
        nominal = get_table_nominal_time(tbl_num, ref_date)
        jitter = calculate_jitter_offset(tbl_num, ref_date)
        raw_scheduled = nominal + timedelta(minutes=jitter)
        bounded_scheduled = max(window_start, min(window_end, raw_scheduled))
        scheduled_times.append(bounded_scheduled)

        assert window_start <= bounded_scheduled <= window_end

    # Verify spreading across the full 420-minute duration
    min_time = min(scheduled_times)
    max_time = max(scheduled_times)
    span_minutes = (max_time - min_time).total_seconds() / 60.0
    assert span_minutes >= 380.0, f"Spread of {span_minutes} minutes should cover most of the 420-minute window"


def test_18_request_caching_reuses_landing_content_for_identical_requests_within_same_run() -> None:
    """TEST 18: Request caching reuses landing content for identical requests within same run."""
    source = Source(
        id=30,
        source_name="Shared Portal Source",
        source_url="https://portal.gov.in/",
        api_url=None,
    )
    table_1 = HBSTable(
        id=301,
        table_number="301",
        table_name="Table 301",
        source_id=30,
        monitoring_endpoint_url="https://portal.gov.in/same-catalog",
        api_url=None,
        access_method=AccessMethod.AUTO,
    )
    table_2 = HBSTable(
        id=302,
        table_number="302",
        table_name="Table 302",
        source_id=30,
        monitoring_endpoint_url="https://portal.gov.in/same-catalog",
        api_url=None,
        access_method=AccessMethod.AUTO,
    )

    manager = SourceAccessManager()
    landing_cache: Dict[str, bytes] = {}
    mock_scraper = MockResponseScraper(
        source=source,
        raw_bytes=b"<html>Catalog HTML Bytes</html>",
        target_url="https://portal.gov.in/same-catalog",
    )

    with patch.object(manager.scraper_factory, "get_scraper", return_value=mock_scraper):
        # First table access: executes scraper and caches content
        res1 = manager.access_source(source, hbs_table=table_1, cache=landing_cache)
        assert mock_scraper.fetch_call_count == 1
        assert "https://portal.gov.in/same-catalog" in landing_cache

        # Second table access with same cache: reuses cached bytes
        res2 = manager.access_source(source, hbs_table=table_2, cache=landing_cache)
        # Fetch call count on the network scraper MUST remain 1
        assert mock_scraper.fetch_call_count == 1
        assert res2.raw_content == b"<html>Catalog HTML Bytes</html>"


def test_19_http_304_not_modified_preserves_baseline_without_redownload_or_rehash(
    db_session: Session,
) -> None:
    """TEST 19: HTTP 304 Not Modified preserves baseline without redownloading/rehashing bytes."""
    source = Source(
        source_name="ETag Source",
        organization="RBI",
        source_url="https://rbi.org.in/etag-source",
        publication_name="Weekly Statistical Supplement",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.WEEKLY,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)

    initial_hash = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    table = HBSTable(
        table_number="010",
        table_name="WSS Table",
        source_id=source.id,
        monitoring_endpoint_url="https://rbi.org.in/etag-source",
        publication_target="Weekly Statistical Supplement",
        publication_type=PublicationType.HTML,
        active=True,
    )
    db_session.add(table)
    db_session.commit()
    db_session.refresh(table)

    m_state = MonitoringState(
        table_id=table.id,
        table_number=table.table_number,
        current_sha256=initial_hash,
    )
    db_session.add(m_state)

    hist = MonitoringHistory(
        hbs_table_id=table.id,
        source_id=source.id,
        status=MonitoringStatus.NO_NEW_DATA,
        hash_value=initial_hash,
        etag='"etag-12345"',
        last_modified="Mon, 01 Sep 2026 10:00:00 GMT",
        http_status=200,
    )
    db_session.add(hist)
    db_session.commit()

    comp_service = ComparisonService()
    notif_service = NotificationService()
    monitor_service = MonitorService(
        session=db_session,
        comparison_service=comp_service,
        notification_service=notif_service,
    )

    # Scraper receives HTTP 304 (Not Modified)
    meta_304 = PublicationMetadata(
        source_name=source.source_name,
        publication_title="Weekly Statistical Supplement",
        publication_url=table.monitoring_endpoint_url,
        http_status=304,
        etag='"etag-12345"',
        file_hash=initial_hash,
        remarks="HTTP 304 Not Modified",
    )
    scraper_304 = MockResponseScraper(
        source=source,
        raw_bytes=b"",
        metadata=meta_304,
        http_status=304,
    )

    with patch.object(monitor_service._source_access_manager.scraper_factory, "get_scraper", return_value=scraper_304):
        res = monitor_service.monitor_hbs_table(table, source, force_check=True)

    assert res.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert res.notification_sent is False

    # Baseline hash in database must NOT be cleared or overwritten
    db_session.refresh(m_state)
    assert m_state.current_sha256 == initial_hash


def test_20_failed_check_preserves_baseline_history_and_hash_no_overwrite(
    db_session: Session,
) -> None:
    """TEST 20: Failed check preserves baseline history and hash (no overwrite)."""
    source = Source(
        source_name="Resilient Source",
        organization="Labour Bureau",
        source_url="https://labourbureau.gov.in/",
        publication_name="CPI-IW Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.MONTHLY,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)

    golden_baseline_hash = "a" * 64
    table = HBSTable(
        table_number="088",
        table_name="CPI Numbers for Industrial Workers",
        source_id=source.id,
        monitoring_endpoint_url="https://labourbureau.gov.in/cpi-iw",
        publication_target="CPI-IW Report",
        publication_type=PublicationType.HTML,
        active=True,
    )
    db_session.add(table)
    db_session.commit()
    db_session.refresh(table)

    m_state = MonitoringState(
        table_id=table.id,
        table_number=table.table_number,
        current_sha256=golden_baseline_hash,
    )
    db_session.add(m_state)

    prev_history = MonitoringHistory(
        hbs_table_id=table.id,
        source_id=source.id,
        status=MonitoringStatus.NO_NEW_DATA,
        hash_value=golden_baseline_hash,
        http_status=200,
    )
    db_session.add(prev_history)
    db_session.commit()

    comp_service = ComparisonService()
    notif_service = NotificationService()
    monitor_service = MonitorService(
        session=db_session,
        comparison_service=comp_service,
        notification_service=notif_service,
    )

    # Scraper encounters an SSL or connection error
    failing_scraper = MockResponseScraper(
        source=source,
        should_fail_fetch=True,
        error_msg="SSLError: certificate verify failed",
    )

    with patch.object(monitor_service._source_access_manager.scraper_factory, "get_scraper", return_value=failing_scraper):
        res = monitor_service.monitor_hbs_table(table, source, force_check=True)

    assert res.comparison_result.status == MonitoringStatus.SOURCE_UNAVAILABLE
    assert res.notification_sent is False

    # Verify baseline in monitoring state is preserved
    db_session.refresh(m_state)
    assert m_state.current_sha256 == golden_baseline_hash

    # Verify previous successful history is intact
    histories = db_session.scalars(
        select(MonitoringHistory)
        .where(MonitoringHistory.hbs_table_id == table.id)
        .order_by(MonitoringHistory.id.desc())
    ).all()
    assert any(h.status == MonitoringStatus.NO_NEW_DATA and h.hash_value == golden_baseline_hash for h in histories)
