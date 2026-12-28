"""Tests for same-request acquisition grouping and run-scoped response caching.

Verifies:
1. Identical requests are fetched once.
2. Multiple tables can consume the same response.
3. Different endpoints on the same domain are fetched separately.
4. Different query parameters are fetched separately.
5. Different POST bodies are fetched separately.
6. Shared response does not mix table identities.
7. Table-specific candidate filtering still occurs independently.
8. Cache is scoped correctly (run/day scoped, no stale leaks).
9. A failed shared request records failure for relevant tables without corrupting unrelated tables.
10. Scheduler reconciles group schedules strictly within 08:00–20:00 IST.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from config.settings import settings
from database.models import (
    AccessMethod,
    DailyTableExecution,
    DailyTableSchedule,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.acquisition_group import (
    AcquisitionRequestKey,
    AcquisitionResponse,
    AcquisitionResponseCache,
    canonicalize_body,
    canonicalize_headers,
    canonicalize_parameters,
    compute_request_key,
    normalize_url,
)
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessManager, SourceAccessResult
from services.acquisition_group_service import (
    AcquisitionGroup,
    AcquisitionGroupService,
    group_tables_by_request,
    reconcile_group_schedules,
)
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorService
from utils.helpers import calculate_sha256, now_utc
from utils.schedule_helper import (
    IST,
    generate_daily_table_schedules,
    get_current_ist,
    get_monitoring_window,
)


# ============================================================================
# Helper Mock Scraper
# ============================================================================


class MockTrackingScraper:
    """Mock scraper that tracks fetch calls and produces table-specific metadata."""

    def __init__(
        self,
        source: Source,
        raw_content: bytes = b"<html>Sample Content</html>",
        target_url: str = "",
        hbs_table: Optional[HBSTable] = None,
        landing_content: Optional[bytes] = None,
        status_code: int = 200,
        fail_with: Optional[Exception] = None,
        shared_fetch_counter: Optional[Dict[str, int]] = None,
        **kwargs: Any,
    ) -> None:
        self.source = source
        self.raw_content = raw_content
        self.target_url = target_url
        self.hbs_table = hbs_table
        self.landing_content = landing_content
        self.status_code = status_code
        self.fail_with = fail_with
        self.shared_counter = shared_fetch_counter if shared_fetch_counter is not None else {"calls": 0}

        # Mock requests.Response
        mock_resp = MagicMock()
        mock_resp.status_code = status_code
        mock_resp.content = raw_content
        mock_resp.url = target_url
        mock_resp.headers = {"Content-Type": "text/html; charset=utf-8"}
        mock_resp.elapsed.total_seconds.return_value = 0.12
        self._response = mock_resp

    @property
    def fetch_calls(self) -> int:
        return self.shared_counter["calls"]

    def fetch(self) -> bytes:
        if self.landing_content is not None:
            return self.landing_content
        self.shared_counter["calls"] += 1
        if self.fail_with is not None:
            raise self.fail_with
        return self.raw_content

    def extract_metadata(self, raw_content: bytes) -> PublicationMetadata:
        target = getattr(self.hbs_table, "publication_target", None)
        table_num = getattr(self.hbs_table, "table_number", "Unknown")

        # Table-specific candidate matching logic
        content_str = raw_content.decode("utf-8", errors="ignore")
        pub_title = f"{target} 2026" if target else f"Publication for Table {table_num}"

        # If publication_target is specified but not in content, simulate no match
        if target and target not in content_str:
            return PublicationMetadata(
                source_name=self.source.source_name,
                publication_title=None,
                publication_url=self.target_url,
                http_status=self.status_code,
                remarks=f"No relevant publication candidate found for {target}",
                file_hash=None,
            )

        pub_hash = calculate_sha256(pub_title.encode("utf-8"))
        return PublicationMetadata(
            source_name=self.source.source_name,
            publication_title=pub_title,
            publication_url=self.target_url,
            document_url=f"{self.target_url}/doc.pdf",
            file_hash=pub_hash,
            http_status=self.status_code,
            publication_target=target,
            response_time_ms=120,
        )

    def validate(self, metadata: PublicationMetadata) -> bool:
        return bool(metadata and metadata.publication_title and metadata.file_hash)


# ============================================================================
# Test 1: Identical requests are fetched once
# ============================================================================


def test_identical_requests_fetched_once() -> None:
    """Verify that multiple tables with identical request endpoints trigger exactly ONE network fetch."""
    source = Source(id=1, source_name="Central Bank", source_url="https://example.gov/portal")
    table_1 = HBSTable(id=1, table_number="001", table_name="Table 1", source_id=1, monitoring_endpoint_url="https://example.gov/shared-catalog")
    table_2 = HBSTable(id=2, table_number="002", table_name="Table 2", source_id=1, monitoring_endpoint_url="https://example.gov/shared-catalog")

    raw_html = b"<html>Shared Catalog Content</html>"
    mock_scraper = MockTrackingScraper(source=source, raw_content=raw_html, target_url="https://example.gov/shared-catalog")

    manager = SourceAccessManager()
    cache = AcquisitionResponseCache()

    with patch.object(manager.scraper_factory, "get_scraper", return_value=mock_scraper):
        # First table check: cache miss -> fetch runs
        res1 = manager.access_source(source, hbs_table=table_1, cache=cache)
        assert mock_scraper.fetch_calls == 1
        assert res1.raw_content == raw_html

        # Second table check with identical endpoint: cache hit -> fetch is NOT called again
        res2 = manager.access_source(source, hbs_table=table_2, cache=cache)
        assert mock_scraper.fetch_calls == 1  # Still 1, NOT 2!
        assert res2.raw_content == raw_html


# ============================================================================
# Test 2: Multiple tables can consume the same response
# ============================================================================


def test_multiple_tables_consume_same_response() -> None:
    """Verify that 3 distinct tables can all successfully consume the exact same response."""
    source = Source(id=1, source_name="Statistical Office", source_url="https://example.gov/stats")
    shared_url = "https://example.gov/api/v1/publications"

    t1 = HBSTable(id=1, table_number="001", table_name="Table 1", source_id=1, monitoring_endpoint_url=shared_url)
    t2 = HBSTable(id=2, table_number="002", table_name="Table 2", source_id=1, monitoring_endpoint_url=shared_url)
    t3 = HBSTable(id=3, table_number="003", table_name="Table 3", source_id=1, monitoring_endpoint_url=shared_url)

    raw_payload = b'{"data": "Shared Publications Data"}'
    mock_scraper = MockTrackingScraper(source=source, raw_content=raw_payload, target_url=shared_url)

    manager = SourceAccessManager()
    cache = AcquisitionResponseCache()

    with patch.object(manager.scraper_factory, "get_scraper", return_value=mock_scraper):
        res1 = manager.access_source(source, hbs_table=t1, cache=cache)
        res2 = manager.access_source(source, hbs_table=t2, cache=cache)
        res3 = manager.access_source(source, hbs_table=t3, cache=cache)

        # Fetched exactly once across all 3 tables
        assert mock_scraper.fetch_calls == 1
        assert res1.raw_content == raw_payload
        assert res2.raw_content == raw_payload
        assert res3.raw_content == raw_payload
        assert res1.metadata.publication_title is not None
        assert res2.metadata.publication_title is not None
        assert res3.metadata.publication_title is not None


# ============================================================================
# Test 3: Different endpoints on the same domain are fetched separately
# ============================================================================


def test_different_endpoints_same_domain_fetched_separately() -> None:
    """DO NOT group tables merely because they share a domain. Verify different endpoints are separate."""
    source = Source(id=1, source_name="Government Portal", source_url="https://example.gov")

    table_a = HBSTable(id=1, table_number="001", table_name="Page 1", source_id=1, monitoring_endpoint_url="https://example.gov/page1")
    table_b = HBSTable(id=2, table_number="002", table_name="Page 2", source_id=1, monitoring_endpoint_url="https://example.gov/page2")

    scraper_a = MockTrackingScraper(source=source, raw_content=b"Page 1 Content", target_url="https://example.gov/page1")
    scraper_b = MockTrackingScraper(source=source, raw_content=b"Page 2 Content", target_url="https://example.gov/page2")

    def scraper_factory_side_effect(src: Source, **kwargs: Any) -> MockTrackingScraper:
        url = kwargs.get("target_url", "")
        if "page1" in url:
            return scraper_a
        return scraper_b

    manager = SourceAccessManager()
    cache = AcquisitionResponseCache()

    with patch.object(manager.scraper_factory, "get_scraper", side_effect=scraper_factory_side_effect):
        res_a = manager.access_source(source, hbs_table=table_a, cache=cache)
        res_b = manager.access_source(source, hbs_table=table_b, cache=cache)

        # Both endpoints must be fetched separately
        assert scraper_a.fetch_calls == 1
        assert scraper_b.fetch_calls == 1
        assert res_a.raw_content == b"Page 1 Content"
        assert res_b.raw_content == b"Page 2 Content"


# ============================================================================
# Test 4: Different query parameters are fetched separately & ordering invariance
# ============================================================================


def test_different_query_params_fetched_separately_and_order_invariance() -> None:
    """Verify distinct query parameters create distinct request keys, while reordered params match."""
    key_t1 = compute_request_key(endpoint_url="https://example.gov/api?table=1")
    key_t2 = compute_request_key(endpoint_url="https://example.gov/api?table=2")
    assert key_t1 != key_t2
    assert key_t1.canonical_string() != key_t2.canonical_string()

    # Reordered parameters produce IDENTICAL canonical request key
    key_order_1 = compute_request_key(endpoint_url="https://example.gov/api?a=1&b=2")
    key_order_2 = compute_request_key(endpoint_url="https://example.gov/api?b=2&a=1")
    assert key_order_1 == key_order_2
    assert key_order_1.canonical_string() == key_order_2.canonical_string()

    # Execute with SourceAccessManager
    source = Source(id=1, source_name="API Source", source_url="https://example.gov")
    t1 = HBSTable(id=1, table_number="001", source_id=1, monitoring_endpoint_url="https://example.gov/api?table=1")
    t2 = HBSTable(id=2, table_number="002", source_id=1, monitoring_endpoint_url="https://example.gov/api?table=2")

    scraper_1 = MockTrackingScraper(source=source, raw_content=b'{"table": 1}', target_url="https://example.gov/api?table=1")
    scraper_2 = MockTrackingScraper(source=source, raw_content=b'{"table": 2}', target_url="https://example.gov/api?table=2")

    def factory_side_effect(src: Source, **kwargs: Any) -> MockTrackingScraper:
        url = kwargs.get("target_url", "")
        if "table=1" in url:
            return scraper_1
        return scraper_2

    manager = SourceAccessManager()
    cache = AcquisitionResponseCache()

    with patch.object(manager.scraper_factory, "get_scraper", side_effect=factory_side_effect):
        res1 = manager.access_source(source, hbs_table=t1, cache=cache)
        res2 = manager.access_source(source, hbs_table=t2, cache=cache)

        assert scraper_1.fetch_calls == 1
        assert scraper_2.fetch_calls == 1
        assert res1.raw_content == b'{"table": 1}'
        assert res2.raw_content == b'{"table": 2}'


# ============================================================================
# Test 5: Different POST bodies are fetched separately & JSON key canonicalization
# ============================================================================


def test_different_post_bodies_fetched_separately_and_json_canonicalization() -> None:
    """Verify different POST bodies yield distinct request keys, and key ordering is canonicalized."""
    key_body_1 = compute_request_key(endpoint_url="https://example.gov/api/data", method="POST", body={"id": 1})
    key_body_2 = compute_request_key(endpoint_url="https://example.gov/api/data", method="POST", body={"id": 2})
    assert key_body_1 != key_body_2
    assert key_body_1.canonical_string() != key_body_2.canonical_string()

    # Reordered JSON dictionary keys produce identical canonical body
    key_json_a = compute_request_key(endpoint_url="https://example.gov/api/data", method="POST", body={"b": 2, "a": 1})
    key_json_b = compute_request_key(endpoint_url="https://example.gov/api/data", method="POST", body={"a": 1, "b": 2})
    assert key_json_a == key_json_b
    assert key_json_a.body == '{"a":1,"b":2}'
    assert key_json_b.body == '{"a":1,"b":2}'

    # Method distinction: GET vs POST to same URL are distinct
    key_get = compute_request_key(endpoint_url="https://example.gov/api/data", method="GET")
    key_post = compute_request_key(endpoint_url="https://example.gov/api/data", method="POST")
    assert key_get != key_post


# ============================================================================
# Test 6: Shared response does not mix table identities
# ============================================================================


def test_shared_response_does_not_mix_table_identities(db_session: Session) -> None:
    """Verify that Table 001 and Table 002 keep separate histories, execution records, and table IDs."""
    source = Source(
        id=1,
        source_name="RBI Press Office",
        organization="RBI",
        source_url="https://rbi.org.in",
        publication_name="Press Releases",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(source)

    table_1 = HBSTable(
        id=10,
        table_number="010",
        table_name="Money Market Operations",
        source_id=1,
        monitoring_endpoint_url="https://rbi.org.in/press/releases",
        publication_target="Money Market",
        active=True,
    )
    table_2 = HBSTable(
        id=20,
        table_number="020",
        table_name="Liquidity Operations",
        source_id=1,
        monitoring_endpoint_url="https://rbi.org.in/press/releases",
        publication_target="Liquidity",
        active=True,
    )
    db_session.add(table_1)
    db_session.add(table_2)
    db_session.commit()

    shared_html = b"<html>Money Market Operations 2026 and Liquidity Operations 2026</html>"
    mock_scraper = MockTrackingScraper(source=source, raw_content=shared_html, target_url="https://rbi.org.in/press/releases")

    mon_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    with patch.object(mon_svc._source_access_manager.scraper_factory, "get_scraper", return_value=mock_scraper):
        res1 = mon_svc.monitor_hbs_table(table_1, source, force_check=True)
        res2 = mon_svc.monitor_hbs_table(table_2, source, force_check=True)

    # 1. Fetch was executed exactly once
    assert mock_scraper.fetch_calls == 1

    # 2. Both tables completed successfully
    assert res1.comparison_result is not None
    assert res2.comparison_result is not None

    # 3. Check persisted MonitoringHistory records
    hist_1 = db_session.scalars(
        select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == 10)
    ).all()
    hist_2 = db_session.scalars(
        select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == 20)
    ).all()

    assert len(hist_1) == 1
    assert len(hist_2) == 1
    assert hist_1[0].hbs_table_id == 10
    assert hist_2[0].hbs_table_id == 20

    # 4. Check DailyTableExecution records
    exec_1 = db_session.scalars(
        select(DailyTableExecution).where(DailyTableExecution.table_id == 10)
    ).all()
    exec_2 = db_session.scalars(
        select(DailyTableExecution).where(DailyTableExecution.table_id == 20)
    ).all()

    assert len(exec_1) == 1
    assert len(exec_2) == 1
    assert exec_1[0].table_id == 10
    assert exec_2[0].table_id == 20


# ============================================================================
# Test 7: Table-specific candidate filtering still occurs independently
# ============================================================================


def test_table_specific_candidate_filtering_independent() -> None:
    """Verify that despite consuming the same HTML payload, Table A and Table B select their own candidates."""
    source = Source(id=1, source_name="MoSPI Publications", source_url="https://mospi.gov.in")
    shared_url = "https://mospi.gov.in/reports-catalog"

    table_a = HBSTable(
        id=1,
        table_number="101",
        table_name="CPI Report",
        source_id=1,
        monitoring_endpoint_url=shared_url,
        publication_target="Consumer Price Index",
    )
    table_b = HBSTable(
        id=2,
        table_number="102",
        table_name="IIP Report",
        source_id=1,
        monitoring_endpoint_url=shared_url,
        publication_target="Index of Industrial Production",
    )

    # HTML page containing both CPI and IIP publications
    page_content = (
        b"<html><body>"
        b"<a href='/cpi.pdf'>Consumer Price Index 2026</a>"
        b"<a href='/iip.pdf'>Index of Industrial Production 2026</a>"
        b"</body></html>"
    )

    fetch_counter = {"calls": 0}

    def factory_side_effect(src: Source, **kwargs: Any) -> MockTrackingScraper:
        return MockTrackingScraper(
            source=src,
            raw_content=page_content,
            target_url=shared_url,
            hbs_table=kwargs.get("hbs_table"),
            landing_content=kwargs.get("landing_content"),
            shared_fetch_counter=fetch_counter,
        )

    manager = SourceAccessManager()
    cache = AcquisitionResponseCache()

    with patch.object(manager.scraper_factory, "get_scraper", side_effect=factory_side_effect):
        res_a = manager.access_source(source, hbs_table=table_a, cache=cache)
        res_b = manager.access_source(source, hbs_table=table_b, cache=cache)

    # 1. Fetch executed once
    assert fetch_counter["calls"] == 1

    # 2. Candidate filtering is table-specific and distinct
    assert res_a.metadata.publication_target == "Consumer Price Index"
    assert res_a.metadata.publication_title == "Consumer Price Index 2026"

    assert res_b.metadata.publication_target == "Index of Industrial Production"
    assert res_b.metadata.publication_title == "Index of Industrial Production 2026"

    # 3. Hashes are distinct
    assert res_a.metadata.file_hash != res_b.metadata.file_hash


# ============================================================================
# Test 8: Cache is scoped correctly (run / day scoped, no leaks)
# ============================================================================


def test_cache_scoped_correctly() -> None:
    """Verify that the cache is properly scoped to the run/day and does not serve stale responses."""
    cache = AcquisitionResponseCache(run_id="RUN_001", run_date=date(2026, 8, 25))

    key = compute_request_key(endpoint_url="https://example.gov/api/data")
    cache.set_success(key, raw_content=b"Run 1 Content", http_status=200)

    # Cache hit within same run
    assert cache.get(key) is not None
    assert cache.get_raw_content(key) == b"Run 1 Content"

    # Start Run 2 on same day: cache resets
    cache.start_run(run_id="RUN_002", run_date=date(2026, 8, 25))
    assert cache.get(key) is None
    assert len(cache) == 0

    # Cache set for Run 2
    cache.set_success(key, raw_content=b"Run 2 Content", http_status=200)
    assert cache.get_raw_content(key) == b"Run 2 Content"

    # Change date to next day: cache resets
    cache.start_run(run_id="RUN_002", run_date=date(2026, 8, 26))
    assert cache.get(key) is None
    assert len(cache) == 0


# ============================================================================
# Test 9: Failed shared request records failure without corrupting others
# ============================================================================


def test_failed_shared_request_records_failure_without_corrupting_others(db_session: Session) -> None:
    """Verify that a failing shared endpoint records failure for grouped tables, but leaves other tables unaffected."""
    source = Source(
        id=1,
        source_name="Ministry Portal",
        publication_name="Ministry Publications",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        organization="Gov",
        source_url="https://example.gov",
    )
    db_session.add(source)

    # Table A and B share failing endpoint
    broken_url = "https://example.gov/api/broken"
    table_a = HBSTable(id=1, table_number="001", table_name="Table A", source_id=1, monitoring_endpoint_url=broken_url, active=True)
    table_b = HBSTable(id=2, table_number="002", table_name="Table B", source_id=1, monitoring_endpoint_url=broken_url, active=True)

    # Table C uses healthy endpoint
    healthy_url = "https://example.gov/api/healthy"
    table_c = HBSTable(id=3, table_number="003", table_name="Table C", source_id=1, monitoring_endpoint_url=healthy_url, active=True)

    db_session.add_all([table_a, table_b, table_c])
    db_session.commit()

    failing_scraper = MockTrackingScraper(
        source=source,
        raw_content=b"",
        target_url=broken_url,
        fail_with=RuntimeError("500 Internal Server Error"),
    )
    healthy_scraper = MockTrackingScraper(
        source=source,
        raw_content=b"<html>Healthy Table C Content</html>",
        target_url=healthy_url,
    )

    def factory_side_effect(src: Source, **kwargs: Any) -> MockTrackingScraper:
        url = kwargs.get("target_url", "")
        if "broken" in url:
            return failing_scraper
        return healthy_scraper

    mon_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    with patch.object(mon_svc._source_access_manager.scraper_factory, "get_scraper", side_effect=factory_side_effect), patch(
        "services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire",
        return_value={"success": False, "status": "FAILED", "error": "500 Internal Server Error"},
    ):
        res_a = mon_svc.monitor_hbs_table(table_a, source, force_check=True)
        res_b = mon_svc.monitor_hbs_table(table_b, source, force_check=True)
        res_c = mon_svc.monitor_hbs_table(table_c, source, force_check=True)

    # Table A: failed
    assert res_a.error_message is not None
    assert "500 Internal Server Error" in str(res_a.error_message)
    assert res_a.status in (MonitoringStatus.ERROR, MonitoringStatus.SOURCE_UNAVAILABLE)

    # Table B: failed via cached failure without repeating network call
    assert res_b.error_message is not None
    assert "500 Internal Server Error" in str(res_b.error_message)
    assert res_b.status in (MonitoringStatus.ERROR, MonitoringStatus.SOURCE_UNAVAILABLE)
    assert failing_scraper.fetch_calls == 1  # Called only once!

    # Table C: completely unaffected and succeeded normally!
    assert res_c.error_message is None
    assert res_c.status in (MonitoringStatus.UPDATED, MonitoringStatus.NO_NEW_DATA)
    assert res_c.comparison_result is not None
    assert healthy_scraper.fetch_calls == 1


# ============================================================================
# Test 10: Scheduler reconciles group schedule within 08:00–20:00 IST window
# ============================================================================


def test_scheduler_reconciles_group_schedule_within_window(db_session: Session) -> None:
    """Verify that tables sharing the same request key reconcile to one scheduled time inside 08:00-20:00 IST."""
    shared_url = "https://example.gov/shared-feed"
    t1 = HBSTable(id=1, table_number="001", table_name="Table 1", monitoring_endpoint_url=shared_url, active=True)
    t2 = HBSTable(id=2, table_number="002", table_name="Table 2", monitoring_endpoint_url=shared_url, active=True)
    t3 = HBSTable(id=3, table_number="003", table_name="Table 3", monitoring_endpoint_url="https://example.gov/other-feed", active=True)

    target_d = date(2026, 8, 25)
    schedules = generate_daily_table_schedules([t1, t2, t3], target_date=target_d)

    sched_map = {item["table_id"]: item["scheduled_time"] for item in schedules}

    # 1. Tables 1 and 2 share the same request -> reconciled to the EXACT same scheduled_time
    assert sched_map[1] == sched_map[2]

    # 2. Table 3 has a different request -> scheduled separately
    assert sched_map[3] != sched_map[1]

    # 3. All scheduled times remain strictly within 08:00–20:00 IST
    w_start, w_end = get_monitoring_window(target_d)
    for tid, stime in sched_map.items():
        assert w_start <= stime <= w_end
