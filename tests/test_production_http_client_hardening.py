"""Tests for Task 5: Production HTTP Client Hardening.

Covers the 12 required test cases:
1. User-Agent is sent (and browser impersonation rejected)
2. Timeout works (and indefinite requests disallowed)
3. 503 retries with bounded backoff
4. 429 respects Retry-After
5. 403 is not bypassed (recorded as SOURCE_UNAVAILABLE/ACCESS_DENIED)
6. ETag is stored
7. If-None-Match is sent
8. 304 preserves baseline and records NO_NEW_DATA
9. Last-Modified is stored
10. If-Modified-Since is sent
11. Request reuse works
12. Different requests remain separate
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Optional
from unittest.mock import MagicMock, call, patch

import pytest
import requests
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from config.settings import settings
from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringHistory,
    MonitoringState,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.acquisition_group import AcquisitionResponseCache
from scrapers.base_scraper import BaseScraper, PublicationMetadata
from scrapers.html_scraper import HTMLScraper
from scrapers.http_client import (
    HostRateLimiter,
    ProductionHTTPClient,
    parse_retry_after,
)
from scrapers.source_access import SourceAccessManager
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorService
from utils.constants import FORBIDDEN_USER_AGENT_TOKENS, validate_user_agent
from utils.exceptions import AccessDeniedError, ScraperError


# ---------------------------------------------------------------------------
# Helpers and Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def db_session():
    """In-memory SQLite database session for tests."""
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


@pytest.fixture
def sample_source(db_session: Session) -> Source:
    source = Source(
        source_name="Reserve Bank of India",
        organization="RBI",
        source_url="https://rbi.org.in/scripts/publications.aspx",
        publication_name="Handbook of Statistics on Indian States",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.HTML,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)
    return source


@pytest.fixture
def sample_table(db_session: Session, sample_source: Source) -> HBSTable:
    table = HBSTable(
        source_id=sample_source.id,
        table_number="001",
        table_name="State-wise Population",
        publication_name="Handbook of Statistics on Indian States",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        monitoring_endpoint_url="https://rbi.org.in/scripts/publications.aspx",
        publication_target="State-wise Population",
        access_method=AccessMethod.HTML,
        active=True,
    )
    db_session.add(table)
    db_session.commit()
    db_session.refresh(table)
    return table


def _make_mock_response(
    status_code: int = 200,
    content: bytes = b"<html><body>Candidate data</body></html>",
    headers: dict = None,
    url: str = "https://rbi.org.in/scripts/publications.aspx",
) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = content
    resp.headers.update(headers or {})
    resp.url = url
    return resp


def _create_test_monitor_service(db_session: Session) -> MonitorService:
    return MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )


# ---------------------------------------------------------------------------
# Test 1: User-Agent is sent and browser impersonation is rejected
# ---------------------------------------------------------------------------


def test_user_agent_sent_and_browser_impersonation_rejected():
    """Test 1: Descriptive User-Agent is sent in requests and browser impersonation is rejected."""
    # Part A: Verify valid descriptive User-Agent is configured and sent
    custom_ua = "Source-Monitor/1.0 (RBI-Source-Monitor; +https://github.com/rbi-monitor)"
    mock_session = MagicMock()
    mock_session.request.return_value = _make_mock_response(200)

    client = ProductionHTTPClient(user_agent=custom_ua, session=mock_session)
    client.send_request("GET", "https://example.gov/data")

    assert mock_session.request.called
    called_kwargs = mock_session.request.call_args[1]
    assert called_kwargs["headers"]["User-Agent"] == custom_ua

    # Part B: Impersonation must be rejected
    impersonation_agents = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/115.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/115.0",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/16.5 Safari/605.1.15",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Edg/115.0.1901.183",
        "Googlebot/2.1 (+http://www.google.com/bot.html)",
        "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)",
        "Mozilla/5.0 (compatible; Baiduspider/2.0; +http://www.baidu.com/search/spider.html)",
        "Mozilla/5.0 (compatible; YandexBot/3.0; +http://yandex.com/bots)",
        "",
        "   ",
    ]

    for bad_ua in impersonation_agents:
        with pytest.raises(ValueError) as exc_info:
            validate_user_agent(bad_ua)
        assert "User-Agent" in str(exc_info.value)

        with pytest.raises(ValueError):
            ProductionHTTPClient(user_agent=bad_ua)


# ---------------------------------------------------------------------------
# Test 2: Timeout works and indefinite requests are disallowed
# ---------------------------------------------------------------------------


def test_timeout_works_and_indefinite_disallowed():
    """Test 2: Explicit timeouts are configured and indefinite requests are prohibited."""
    mock_session = MagicMock()
    mock_session.request.return_value = _make_mock_response(200)

    client = ProductionHTTPClient(
        connect_timeout=5.0,
        read_timeout=15.0,
        total_timeout=20.0,
        session=mock_session,
    )

    # 1. Normal timeout usage
    client.send_request("GET", "https://example.gov/data", timeout=(4.0, 12.0))
    called_timeout = mock_session.request.call_args[1]["timeout"]
    assert called_timeout == (4.0, 12.0)

    # 2. Timeout handling when requests.Timeout occurs
    timeout_session = MagicMock()
    timeout_session.request.side_effect = requests.exceptions.Timeout("Connection timed out")
    timeout_client = ProductionHTTPClient(
        connect_timeout=2.0,
        read_timeout=5.0,
        max_retries=1,
        backoff_factor=0.01,
        session=timeout_session,
    )

    with pytest.raises(ScraperError) as exc_info:
        timeout_client.send_request("GET", "https://example.gov/data")
    assert "timed out" in str(exc_info.value).lower()

    # 3. Indefinite requests prohibited
    invalid_timeouts = [0, -5, (0, 10), (10, 0), (-1, -1)]
    for bad_timeout in invalid_timeouts:
        with pytest.raises(ValueError):
            client.send_request("GET", "https://example.gov/data", timeout=bad_timeout)

    with pytest.raises(ValueError):
        ProductionHTTPClient(connect_timeout=0)


# ---------------------------------------------------------------------------
# Test 3: 503 retries with bounded backoff
# ---------------------------------------------------------------------------


def test_503_retries_with_bounded_backoff():
    """Test 3: HTTP 503 triggers retries with exponential backoff and halts after max_retries."""
    mock_session = MagicMock()
    # Fails with 503 twice, succeeds on third attempt
    mock_session.request.side_effect = [
        _make_mock_response(503),
        _make_mock_response(503),
        _make_mock_response(200, content=b"Success after 503"),
    ]

    sleep_calls = []
    client = ProductionHTTPClient(
        max_retries=3,
        backoff_factor=1.0,
        max_backoff_seconds=10.0,
        session=mock_session,
    )

    with patch("time.sleep", side_effect=lambda s: sleep_calls.append(s)):
        resp = client.send_request("GET", "https://example.gov/service")

    assert resp.status_code == 200
    assert mock_session.request.call_count == 3
    # Exponential backoff: attempt 1 -> 1.0s, attempt 2 -> 2.0s
    assert len(sleep_calls) == 2
    assert sleep_calls[0] == 1.0
    assert sleep_calls[1] == 2.0

    # Test that persistent 503 does NOT retry endlessly
    fail_session = MagicMock()
    fail_session.request.return_value = _make_mock_response(503)
    fail_client = ProductionHTTPClient(
        max_retries=2,
        backoff_factor=0.01,
        session=fail_session,
    )
    with patch("time.sleep"):
        with pytest.raises((requests.HTTPError, ScraperError)):
            fail_client.send_request("GET", "https://example.gov/service")
    # 1 initial + 2 retries = 3 calls total
    assert fail_session.request.call_count == 3


# ---------------------------------------------------------------------------
# Test 4: 429 respects Retry-After
# ---------------------------------------------------------------------------


def test_429_respects_retry_after():
    """Test 4: HTTP 429 respects Retry-After header and bounds retry attempts."""
    # Part A: Retry-After as integer seconds
    mock_session = MagicMock()
    resp_429 = _make_mock_response(429, headers={"Retry-After": "4"})
    resp_200 = _make_mock_response(200, content=b"Success after 429")
    mock_session.request.side_effect = [resp_429, resp_200]

    sleep_calls = []
    client = ProductionHTTPClient(
        max_retries=3,
        backoff_factor=1.0,
        max_backoff_seconds=30.0,
        session=mock_session,
    )

    with patch("time.sleep", side_effect=lambda s: sleep_calls.append(s)):
        resp = client.send_request("GET", "https://example.gov/rate-limited")

    assert resp.status_code == 200
    assert mock_session.request.call_count == 2
    assert len(sleep_calls) == 1
    assert sleep_calls[0] == 4.0

    # Part B: Retry-After parser handles HTTP-date format
    future_date_str = "Fri, 31 Dec 2027 23:59:59 GMT"
    delay = parse_retry_after(future_date_str)
    assert delay > 0

    # Part C: Persistent 429 does NOT loop endlessly
    persistent_session = MagicMock()
    persistent_session.request.return_value = _make_mock_response(429, headers={"Retry-After": "1"})
    persistent_client = ProductionHTTPClient(
        max_retries=2,
        backoff_factor=0.01,
        session=persistent_session,
    )

    with patch("time.sleep"):
        with pytest.raises(ScraperError) as exc_info:
            persistent_client.send_request("GET", "https://example.gov/rate-limited")
    assert "429" in str(exc_info.value)
    # 1 initial + 2 retries = 3 calls total
    assert persistent_session.request.call_count == 3


# ---------------------------------------------------------------------------
# Test 5: 403 is not bypassed (recorded as SOURCE_UNAVAILABLE/ACCESS_DENIED)
# ---------------------------------------------------------------------------


def test_403_not_bypassed_records_access_denied(db_session: Session, sample_source: Source, sample_table: HBSTable):
    """Test 5: HTTP 403 is not bypassed, not retried, and recorded as SOURCE_UNAVAILABLE/ACCESS_DENIED."""
    mock_session = MagicMock()
    mock_session.request.return_value = _make_mock_response(403, content=b"Forbidden")

    client = ProductionHTTPClient(max_retries=3, session=mock_session)

    # 1. Verify client immediately raises AccessDeniedError without retries
    with pytest.raises(AccessDeniedError) as exc_info:
        client.send_request("GET", "https://example.gov/forbidden")

    assert "SOURCE_UNAVAILABLE/ACCESS_DENIED" in str(exc_info.value)
    assert mock_session.request.call_count == 1  # Absolutely no retries

    # 2. Verify integration with MonitorService records SOURCE_UNAVAILABLE/ACCESS_DENIED
    service = _create_test_monitor_service(db_session)
    with patch(
        "scrapers.base_scraper.BaseScraper.safe_request",
        side_effect=AccessDeniedError("SOURCE_UNAVAILABLE/ACCESS_DENIED: Access denied (HTTP 403 Forbidden)"),
    ), patch(
        "services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire",
        return_value={"success": False, "status": "ACCESS_DENIED", "error": "SOURCE_UNAVAILABLE/ACCESS_DENIED: Access denied (HTTP 403 Forbidden)"},
    ):
        result = service.monitor_hbs_table(sample_table, sample_source, force_check=True)

    assert result.comparison_result.status == MonitoringStatus.SOURCE_UNAVAILABLE
    assert "ACCESS_DENIED" in result.comparison_result.summary
    assert result.notification_sent is False  # Suppressed


# ---------------------------------------------------------------------------
# Test 6: ETag is stored
# ---------------------------------------------------------------------------


def test_etag_is_stored(db_session: Session, sample_source: Source, sample_table: HBSTable):
    """Test 6: ETag received in HTTP 200 response is extracted and stored in database."""
    etag_value = '"9a8b7c6d5e4f"'
    html_content = b"""
    <html><body>
      <a href="https://rbi.org.in/scripts/publications.aspx?view=data">State-wise Population 2026</a>
    </body></html>
    """
    mock_resp = _make_mock_response(200, content=html_content, headers={"ETag": etag_value})

    scraper = HTMLScraper(source=sample_source, hbs_table=sample_table)
    scraper._response = mock_resp

    def mock_safe(url, *args, **kwargs):
        return mock_resp

    service = _create_test_monitor_service(db_session)
    with patch.object(HTMLScraper, "safe_request", side_effect=mock_safe):
        result = service.monitor_hbs_table(sample_table, sample_source, force_check=True)

    # Verify stored in MonitoringHistory
    hist = db_session.scalar(
        select(MonitoringHistory)
        .where(MonitoringHistory.hbs_table_id == sample_table.id)
        .order_by(MonitoringHistory.id.desc())
    )
    assert hist is not None
    assert hist.etag == etag_value

    # Verify stored in MonitoringState
    state = db_session.scalar(
        select(MonitoringState).where(MonitoringState.table_id == sample_table.id)
    )
    assert state is not None
    assert state.etag == etag_value


# ---------------------------------------------------------------------------
# Test 7: If-None-Match is sent
# ---------------------------------------------------------------------------


def test_if_none_match_is_sent(db_session: Session, sample_source: Source, sample_table: HBSTable):
    """Test 7: Stored ETag is automatically sent in If-None-Match header on subsequent requests."""
    stored_etag = '"existing-etag-12345"'

    # Establish baseline with ETag
    hist = MonitoringHistory(
        source_id=sample_source.id,
        hbs_table_id=sample_table.id,
        status=MonitoringStatus.UPDATED,
        latest_publication_title="State-wise Population",
        latest_publication_url=sample_table.monitoring_endpoint_url,
        hash_value="abc123hash",
        etag=stored_etag,
    )
    db_session.add(hist)
    state = MonitoringState(
        table_id=sample_table.id,
        table_number=sample_table.table_number,
        current_sha256="abc123hash",
        etag=stored_etag,
    )
    db_session.add(state)
    db_session.commit()

    service = _create_test_monitor_service(db_session)
    prev_meta = service.get_previous_metadata(sample_source, hbs_table=sample_table)
    assert prev_meta is not None
    assert prev_meta.etag == stored_etag

    # When scraper executes safe_request with previous_metadata, verify header is sent
    mock_session = MagicMock()
    mock_session.request.return_value = _make_mock_response(200)

    scraper = HTMLScraper(source=sample_source, hbs_table=sample_table)
    scraper.previous_metadata = prev_meta
    scraper.http_client._session = mock_session

    scraper.safe_request("https://rbi.org.in/scripts/publications.aspx")

    assert mock_session.request.called
    sent_headers = mock_session.request.call_args[1]["headers"]
    assert sent_headers.get("If-None-Match") == stored_etag


# ---------------------------------------------------------------------------
# Test 8: 304 preserves baseline and records NO_NEW_DATA
# ---------------------------------------------------------------------------


def test_304_preserves_baseline_and_records_no_new_data(
    db_session: Session, sample_source: Source, sample_table: HBSTable
):
    """Test 8: HTTP 304 Not Modified preserves baseline hash, does not re-hash, and records NO_NEW_DATA."""
    baseline_hash = "known_good_baseline_hash_98765"
    stored_etag = '"etag-version-1"'

    # Establish baseline
    hist = MonitoringHistory(
        source_id=sample_source.id,
        hbs_table_id=sample_table.id,
        status=MonitoringStatus.UPDATED,
        latest_publication_title="State-wise Population",
        latest_publication_url="https://rbi.org.in/scripts/publications.aspx",
        hash_value=baseline_hash,
        etag=stored_etag,
    )
    db_session.add(hist)
    state = MonitoringState(
        table_id=sample_table.id,
        table_number=sample_table.table_number,
        current_sha256=baseline_hash,
        etag=stored_etag,
    )
    db_session.add(state)
    db_session.commit()

    service = _create_test_monitor_service(db_session)
    resp_304 = _make_mock_response(304, content=b"", headers={"ETag": stored_etag})

    with patch.object(HTMLScraper, "safe_request", return_value=resp_304), \
         patch.object(HTMLScraper, "calculate_hash") as mock_calc_hash:

        result = service.monitor_hbs_table(sample_table, sample_source, force_check=True)

        # 1. SHA-256 calculation must NOT have been called
        mock_calc_hash.assert_not_called()

        # 2. Result status must be NO_NEW_DATA
        assert result.comparison_result.status == MonitoringStatus.NO_NEW_DATA
        assert "304" in result.comparison_result.summary

        # 3. Baseline is preserved in MonitoringState
        db_session.refresh(state)
        assert state.current_sha256 == baseline_hash

        # 4. Notification suppressed
        assert result.notification_sent is False


# ---------------------------------------------------------------------------
# Test 9: Last-Modified is stored
# ---------------------------------------------------------------------------


def test_last_modified_is_stored(db_session: Session, sample_source: Source, sample_table: HBSTable):
    """Test 9: Last-Modified received in HTTP 200 response is extracted and stored in database."""
    last_mod_value = "Wed, 21 Oct 2026 07:28:00 GMT"
    html_content = b"""
    <html><body>
      <a href="https://rbi.org.in/scripts/publications.aspx?view=data">State-wise Population 2026</a>
    </body></html>
    """
    mock_resp = _make_mock_response(200, content=html_content, headers={"Last-Modified": last_mod_value})

    scraper = HTMLScraper(source=sample_source, hbs_table=sample_table)
    scraper._response = mock_resp

    def mock_safe(url, *args, **kwargs):
        return mock_resp

    service = _create_test_monitor_service(db_session)
    with patch.object(HTMLScraper, "safe_request", side_effect=mock_safe):
        result = service.monitor_hbs_table(sample_table, sample_source, force_check=True)

    hist = db_session.scalar(
        select(MonitoringHistory)
        .where(MonitoringHistory.hbs_table_id == sample_table.id)
        .order_by(MonitoringHistory.id.desc())
    )
    assert hist is not None
    assert hist.last_modified == last_mod_value

    state = db_session.scalar(
        select(MonitoringState).where(MonitoringState.table_id == sample_table.id)
    )
    assert state is not None
    assert state.last_modified == last_mod_value


# ---------------------------------------------------------------------------
# Test 10: If-Modified-Since is sent
# ---------------------------------------------------------------------------


def test_if_modified_since_is_sent(db_session: Session, sample_source: Source, sample_table: HBSTable):
    """Test 10: Stored Last-Modified is automatically sent in If-Modified-Since header."""
    last_mod_value = "Wed, 21 Oct 2026 07:28:00 GMT"

    hist = MonitoringHistory(
        source_id=sample_source.id,
        hbs_table_id=sample_table.id,
        status=MonitoringStatus.UPDATED,
        latest_publication_title="State-wise Population",
        latest_publication_url=sample_table.monitoring_endpoint_url,
        hash_value="abc123hash",
        last_modified=last_mod_value,
    )
    db_session.add(hist)
    state = MonitoringState(
        table_id=sample_table.id,
        table_number=sample_table.table_number,
        current_sha256="abc123hash",
        last_modified=last_mod_value,
    )
    db_session.add(state)
    db_session.commit()

    service = _create_test_monitor_service(db_session)
    prev_meta = service.get_previous_metadata(sample_source, hbs_table=sample_table)
    assert prev_meta is not None
    assert prev_meta.last_modified == last_mod_value

    mock_session = MagicMock()
    mock_session.request.return_value = _make_mock_response(200)

    scraper = HTMLScraper(source=sample_source, hbs_table=sample_table)
    scraper.previous_metadata = prev_meta
    scraper.http_client._session = mock_session

    scraper.safe_request("https://rbi.org.in/scripts/publications.aspx")

    assert mock_session.request.called
    sent_headers = mock_session.request.call_args[1]["headers"]
    assert sent_headers.get("If-Modified-Since") == last_mod_value


# ---------------------------------------------------------------------------
# Test 11: Request reuse works
# ---------------------------------------------------------------------------


def test_request_reuse_works(db_session: Session, sample_source: Source):
    """Test 11: Tables sharing identical HTTP request reuse one acquisition in a cycle."""
    table1 = HBSTable(
        source_id=sample_source.id,
        table_number="001",
        table_name="Table 1",
        publication_name=sample_source.publication_name,
        monitoring_endpoint_url="https://example.gov/common_landing.html",
        publication_target="Table 1",
        publication_type=PublicationType.HTML,
        access_method=AccessMethod.HTML,
        active=True,
    )
    table2 = HBSTable(
        source_id=sample_source.id,
        table_number="002",
        table_name="Table 2",
        publication_name=sample_source.publication_name,
        monitoring_endpoint_url="https://example.gov/common_landing.html",
        publication_target="Table 2",
        publication_type=PublicationType.HTML,
        access_method=AccessMethod.HTML,
        active=True,
    )
    db_session.add_all([table1, table2])
    db_session.commit()

    cache = AcquisitionResponseCache()
    service = _create_test_monitor_service(db_session)

    html_bytes = b"""
    <html><body>
      <a href="https://example.gov/common_landing.html">Table 1 Population</a>
      <a href="https://example.gov/common_landing.html">Table 2 Literacy</a>
    </body></html>
    """

    mock_safe = MagicMock(return_value=_make_mock_response(200, content=html_bytes))
    with patch.object(HTMLScraper, "safe_request", mock_safe):
        res1 = service.monitor_hbs_table(table1, sample_source, source_cache=cache, force_check=True)
        res2 = service.monitor_hbs_table(table2, sample_source, source_cache=cache, force_check=True)

    # Exactly 1 HTTP fetch occurred; second table reused the cached response
    assert mock_safe.call_count == 1
    assert res1.comparison_result is not None
    assert res2.comparison_result is not None


# ---------------------------------------------------------------------------
# Test 12: Different requests remain separate
# ---------------------------------------------------------------------------


def test_different_requests_remain_separate(db_session: Session, sample_source: Source):
    """Test 12: Tables with different endpoints or parameters trigger separate HTTP requests."""
    table_a = HBSTable(
        source_id=sample_source.id,
        table_number="101",
        table_name="Table A",
        publication_name=sample_source.publication_name,
        monitoring_endpoint_url="https://example.gov/data?category=population",
        publication_target="Table A",
        publication_type=PublicationType.HTML,
        access_method=AccessMethod.HTML,
        active=True,
    )
    table_b = HBSTable(
        source_id=sample_source.id,
        table_number="102",
        table_name="Table B",
        publication_name=sample_source.publication_name,
        monitoring_endpoint_url="https://example.gov/data?category=literacy",
        publication_target="Table B",
        publication_type=PublicationType.HTML,
        access_method=AccessMethod.HTML,
        active=True,
    )
    db_session.add_all([table_a, table_b])
    db_session.commit()

    cache = AcquisitionResponseCache()
    service = _create_test_monitor_service(db_session)

    mock_safe = MagicMock(return_value=_make_mock_response(200, content=b"<html><body><a href='https://example.gov/a.html'>Table A</a><a href='https://example.gov/b.html'>Table B</a></body></html>"))
    with patch.object(HTMLScraper, "safe_request", mock_safe):
        service.monitor_hbs_table(table_a, sample_source, source_cache=cache, force_check=True)
        service.monitor_hbs_table(table_b, sample_source, source_cache=cache, force_check=True)

    # 2 separate HTTP requests occurred because the request identities differed
    assert mock_safe.call_count == 2
