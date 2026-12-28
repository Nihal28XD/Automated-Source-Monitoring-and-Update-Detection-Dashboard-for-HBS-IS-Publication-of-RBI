"""Comprehensive tests for Playwright browser automation, Layered Acquisition Strategy,
granular monitoring statuses, and baseline preservation.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, Mock, patch

import pytest
import requests
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringHistory,
    MonitoringState,
    MonitoringStatus,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.base_scraper import BaseScraper, PublicationMetadata, ScraperError
from scrapers.playwright_scraper import PlaywrightScraper
from scrapers.scraper_factory import get_scraper
from scrapers.source_access import SourceAccessManager, SourceAccessResult
from services.browser_manager import BrowserManager
from services.comparison_service import ComparisonResult, ComparisonService
from services.monitor_service import MonitorResult, MonitorService
from services.notification_service import NotificationService


# ============================================================================
# Fixtures
# ============================================================================

@pytest.fixture
def db_session() -> Session:
    """Create an isolated in-memory SQLite database session for unit testing."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


def _create_mock_table(
    session: Session,
    table_num: str = "001",
    official_api: Optional[str] = None,
    access_method: str = "AUTO",
    monitoring_endpoint: str = "https://example.gov.in/publications",
    pub_target: str = "Annual Educational Report",
    pub_section: Optional[str] = "Reports and Statistics",
    target_type: Optional[str] = None,
) -> tuple[Source, HBSTable]:
    source = Source(
        id=100 + int(table_num),
        source_name=f"Source {table_num}",
        organization="Ministry of Education",
        frequency=UpdateFrequency.ANNUAL,
        source_url=monitoring_endpoint,
        api_url=official_api,
        publication_name="Test Publication",
        publication_type=PublicationType.HTML,
        access_method=AccessMethod.AUTO,
        active=True,
    )
    session.add(source)
    session.flush()

    resolved_target_type = target_type or ("API" if official_api else "DOCUMENT")

    table = HBSTable(
        id=200 + int(table_num),
        table_number=table_num,
        table_name=f"Table {table_num} - Test Stats",
        source_id=source.id,
        frequency=UpdateFrequency.ANNUAL,
        monitoring_endpoint_url=monitoring_endpoint,
        official_api_endpoint=official_api,
        access_method=access_method,
        target_type=resolved_target_type,
        publication_target=pub_target,
        publication_section=pub_section,
        active=True,
    )
    session.add(table)
    session.commit()
    return source, table


# ============================================================================
# 1. Playwright BrowserManager Lifecycle Tests
# ============================================================================

def test_browser_manager_singleton_and_concurrency_limits():
    """BrowserManager enforces singleton pattern and bounded concurrency limits."""
    mgr1 = BrowserManager.get_instance()
    mgr2 = BrowserManager.get_instance()
    assert mgr1 is mgr2
    assert mgr1.max_concurrency == 2
    assert mgr1._semaphore._value <= 2


def test_browser_manager_safe_session_cleanup():
    """BrowserManager guarantees context and page closure on error and normal exit."""
    mgr = BrowserManager.get_instance()

    mock_page = MagicMock()
    mock_context = MagicMock()

    with patch.object(mgr, "_ensure_browser") as mock_get_browser:
        mock_browser = MagicMock()
        mock_browser.is_connected.return_value = True
        mock_browser.new_context.return_value = mock_context
        mock_context.new_page.return_value = mock_page
        mock_get_browser.return_value = mock_browser

        # Normal session
        with mgr.page_session("https://example.gov.in/test") as (page, ctx):
            assert page is mock_page
            assert ctx is mock_context

        mock_page.close.assert_called_once()
        mock_context.close.assert_called_once()

        # Exception session
        mock_page.reset_mock()
        mock_context.reset_mock()
        try:
            with mgr.page_session("https://example.gov.in/test-error") as (page, ctx):
                raise RuntimeError("Simulated crash")
        except RuntimeError:
            pass

        mock_page.close.assert_called_once()
        mock_context.close.assert_called_once()


# ============================================================================
# 2. Playwright Scraper Candidate Discovery, Interactions & Downloads
# ============================================================================

def test_playwright_scraper_dom_candidate_extraction(db_session: Session):
    """Playwright scraper discovers and filters rendered DOM publication links."""
    source, table = _create_mock_table(db_session, "001", pub_target="Gross Enrolment Ratio")

    scraper = PlaywrightScraper(
        source=source,
        hbs_table=table,
        target_url="https://example.gov.in/publications",
    )

    mock_page = MagicMock()
    mock_context = MagicMock()

    # Mock locator for section check and body check
    mock_section_loc = MagicMock()
    mock_section_loc.count.return_value = 1
    mock_page.locator.return_value = mock_section_loc
    mock_page.inner_text.return_value = "Reports and Statistics UDISE+ Data"

    mock_candidates = [
        {
            "title": "Gross Enrolment Ratio 2024-25 Report",
            "url": "https://example.gov.in/downloads/ger_2024_25.pdf",
            "display_text": "Gross Enrolment Ratio 2024-25 Report PDF",
            "section": "Reports and Statistics",
            "selector": "a[href='ger_2024_25.pdf']",
        },
        {
            "title": "Unrelated Census Overview 2011",
            "url": "https://example.gov.in/downloads/census_2011.pdf",
            "display_text": "Census Overview 2011",
            "section": "Other",
            "selector": "a[href='census_2011.pdf']",
        },
    ]

    mock_pdf_bytes = b"%PDF-1.4 Mock valid PDF document payload"
    with patch.object(scraper.browser_manager, "page_session") as mock_session, \
         patch.object(scraper, "_extract_dom_candidates", return_value=mock_candidates), \
         patch.object(scraper, "_download_via_http", return_value=(mock_pdf_bytes, "ger_2024_25.pdf", "PDF")):
        mock_session.return_value.__enter__.return_value = (mock_page, mock_context)
        mock_session.return_value.__exit__.return_value = False

        content = scraper.fetch()
        assert content == mock_pdf_bytes

        meta = scraper.extract_metadata(content)
        assert meta.publication_title == "Gross Enrolment Ratio 2024-25 Report"
        assert meta.file_hash == hashlib.sha256(mock_pdf_bytes).hexdigest()
        assert meta.artifact_type == "PDF"
        assert scraper.validate(meta) is True


def test_playwright_scraper_section_not_found(db_session: Session):
    """Playwright scraper returns SECTION_NOT_FOUND when configured section is missing on rendered page."""
    source, table = _create_mock_table(
        db_session,
        "001",
        pub_target="Target Doc",
        pub_section="Nonexistent Section Label",
    )

    scraper = PlaywrightScraper(
        source=source,
        hbs_table=table,
        target_url="https://example.gov.in/publications",
    )

    mock_page = MagicMock()
    mock_context = MagicMock()

    def mock_locator(sel: str):
        loc = MagicMock()
        if sel == "body":
            loc.count.return_value = 1
        else:
            loc.count.return_value = 0
        return loc

    mock_page.locator.side_effect = mock_locator
    mock_page.inner_text.return_value = "Page content without the required section that is sufficiently long for rendering."

    with patch.object(scraper.browser_manager, "page_session") as mock_session:
        mock_session.return_value.__enter__.return_value = (mock_page, mock_context)
        mock_session.return_value.__exit__.return_value = False

        content = scraper.fetch()
        assert content == b""

        meta = scraper.extract_metadata(content)
        assert "SECTION_NOT_FOUND" in (meta.remarks or "")
        assert meta.section_found is False
        assert scraper.validate(meta) is False


def test_playwright_scraper_invalid_artifact_rejected(db_session: Session):
    """Corrupted HTML error payload returned instead of valid PDF fails artifact validation."""
    source, table = _create_mock_table(db_session, "001")

    scraper = PlaywrightScraper(
        source=source,
        hbs_table=table,
        target_url="https://example.gov.in/publications",
    )

    mock_page = MagicMock()
    mock_context = MagicMock()
    mock_page.locator.return_value.count.return_value = 1
    mock_page.inner_text.return_value = "Reports and Statistics Annual Educational Report 2024"

    mock_candidates = [
        {
            "title": "Annual Educational Report 2024",
            "url": "https://example.gov.in/error_doc.pdf",
            "display_text": "Annual Educational Report 2024",
            "section": "Reports and Statistics",
            "selector": "a[href='error_doc.pdf']",
        }
    ]

    # Server returned HTML error page instead of binary PDF
    error_html = b"<html><body>404 Not Found or Access Denied</body></html>"

    with patch.object(scraper.browser_manager, "page_session") as mock_session, \
         patch.object(scraper, "_extract_dom_candidates", return_value=mock_candidates), \
         patch.object(scraper, "_download_via_http", return_value=(error_html, "error_doc.pdf", "PDF")):
        mock_session.return_value.__enter__.return_value = (mock_page, mock_context)
        mock_session.return_value.__exit__.return_value = False

        content = scraper.fetch()
        assert content == b""

        meta = scraper.extract_metadata(content)
        assert "INVALID_ARTIFACT" in (meta.remarks or "")
        assert meta.file_hash is None
        assert scraper.validate(meta) is False


# ============================================================================
# 3. Layered Acquisition Strategy (API -> HTTP Scraper -> Playwright Browser)
# ============================================================================

def test_layered_acquisition_step1_official_api_success(db_session: Session):
    """Step 1: If official API succeeds with valid data, browser and scraper are never invoked."""
    source, table = _create_mock_table(
        db_session,
        "001",
        official_api="https://example.gov.in/api/v1/publications",
    )

    access_mgr = SourceAccessManager()
    pdf_bytes = b"%PDF-1.4 Official API document"

    mock_api_scraper = MagicMock()
    mock_api_scraper.fetch.return_value = json.dumps({"status": "ok"}).encode("utf-8")
    mock_api_scraper.extract_metadata.return_value = PublicationMetadata(
        source_name=source.source_name,
        publication_title="Annual Educational Report 2024",
        publication_url="https://example.gov.in/api/v1/publications",
        document_url="https://example.gov.in/api/v1/doc.pdf",
        file_hash=hashlib.sha256(pdf_bytes).hexdigest(),
        artifact_type="PDF",
    )
    mock_api_scraper.validate.return_value = True

    with patch("scrapers.source_access.APIScraper", return_value=mock_api_scraper), \
         patch.object(access_mgr.scraper_factory, "get_scraper") as mock_get_scraper:
        res = access_mgr.access_source(source=source, hbs_table=table)
        assert res.access_method_used == "API"
        assert res.api_attempted is True
        assert res.api_succeeded is True
        assert res.metadata.publication_title == "Annual Educational Report 2024"
        mock_get_scraper.assert_not_called()


def test_layered_acquisition_step2_api_failure_fallback_to_http(db_session: Session):
    """Step 2: If official API fails, layered manager transitions to HTTP scraper."""
    source, table = _create_mock_table(
        db_session,
        "001",
        official_api="https://example.gov.in/api/v1/fail",
        monitoring_endpoint="https://example.gov.in/publications",
    )

    access_mgr = SourceAccessManager()
    valid_pdf = b"%PDF-1.4 Scraped document payload"

    mock_api_scraper = MagicMock()
    mock_api_scraper.fetch.side_effect = Exception("API connection refused")

    mock_http_scraper = MagicMock()
    mock_http_scraper.fetch.return_value = valid_pdf
    mock_http_scraper.extract_metadata.return_value = PublicationMetadata(
        source_name=source.source_name,
        publication_title="Annual Educational Report 2024",
        publication_url="https://example.gov.in/publications",
        file_hash=hashlib.sha256(valid_pdf).hexdigest(),
        artifact_type="PDF",
        remarks=None,
    )
    mock_http_scraper.validate.return_value = True

    mock_lang_res = MagicMock()
    mock_lang_res.status = "ENGLISH"
    mock_lang_res.switched = False
    mock_lang_res.resolved_url = "https://example.gov.in/publications"
    mock_lang_res.response = None
    mock_lang_res.diagnostics = {}

    with patch("scrapers.source_access.APIScraper", return_value=mock_api_scraper), \
         patch("scrapers.language_resolver.LanguageResolver.resolve_to_english", return_value=mock_lang_res), \
         patch.object(access_mgr.scraper_factory, "get_scraper", return_value=mock_http_scraper):
        res = access_mgr.access_source(source=source, hbs_table=table, fallback_on_api_error=True)
        assert res.api_attempted is True
        assert res.api_succeeded is False
        assert res.access_method_used in ("HTML", "PUBLICATION_LISTING")
        assert res.metadata.publication_title == "Annual Educational Report 2024"


def test_layered_acquisition_step3_http_js_shell_fallback_to_playwright(db_session: Session):
    """Step 3: If HTTP scraper encounters dynamic JavaScript shell, fallback executes Playwright."""
    source, table = _create_mock_table(
        db_session,
        "001",
        official_api=None,
        monitoring_endpoint="https://example.gov.in/spa_portal",
    )

    access_mgr = SourceAccessManager()
    pw_pdf = b"%PDF-1.4 Browser acquired document payload"

    # HTTP scraper returns JS shell failure
    mock_http_scraper = MagicMock(spec=BaseScraper)
    mock_http_scraper.fetch.return_value = b"<app-root></app-root>"
    mock_http_scraper.extract_metadata.return_value = PublicationMetadata(
        source_name=source.source_name,
        publication_url="https://example.gov.in/spa_portal",
        remarks="DYNAMIC_PAGE_UNRESOLVED: Monitored page is a client-side JavaScript application shell.",
    )
    mock_http_scraper.validate.return_value = False

    # Playwright browser fallback succeeds
    mock_pw_scraper = MagicMock(spec=BaseScraper)
    mock_pw_scraper.fetch.return_value = pw_pdf
    mock_pw_scraper.extract_metadata.return_value = PublicationMetadata(
        source_name=source.source_name,
        publication_title="Annual Educational Report 2024",
        publication_url="https://example.gov.in/spa_portal",
        document_url="https://example.gov.in/downloads/aer_2024.pdf",
        file_hash=hashlib.sha256(pw_pdf).hexdigest(),
        artifact_type="PDF",
        remarks=None,
    )
    mock_pw_scraper.validate.return_value = True

    def scraper_factory_side_effect(src, **kwargs):
        if kwargs.get("use_browser") is True:
            return mock_pw_scraper
        return mock_http_scraper

    mock_lang_res = MagicMock()
    mock_lang_res.status = "ENGLISH"
    mock_lang_res.switched = False
    mock_lang_res.resolved_url = "https://example.gov.in/spa_portal"
    mock_lang_res.response = None
    mock_lang_res.diagnostics = {}

    with patch("scrapers.language_resolver.LanguageResolver.resolve_to_english", return_value=mock_lang_res), \
         patch.object(access_mgr.scraper_factory, "get_scraper", side_effect=scraper_factory_side_effect):
        res = access_mgr.access_source(source=source, hbs_table=table)
        assert res.access_method_used == "BROWSER"
        assert res.metadata.publication_title == "Annual Educational Report 2024"
        assert res.metadata.file_hash == hashlib.sha256(pw_pdf).hexdigest()


# ============================================================================
# 4. Granular Monitoring Statuses, Deduplication & Baseline Preservation
# ============================================================================

def test_granular_status_new_publication_and_content_changed():
    """ComparisonService distinguishes NEW_PUBLICATION (edition/year) vs CONTENT_CHANGED (hash)."""
    comp_svc = ComparisonService()

    prev_meta = PublicationMetadata(
        source_name="Test Source",
        publication_title="UDISE+ Report 2023-24",
        publication_period="2023-24",
        publication_year=2024,
        file_hash="hash_alpha",
    )

    # 1. New Edition -> NEW_PUBLICATION
    curr_new_edition = PublicationMetadata(
        source_name="Test Source",
        publication_title="UDISE+ Report 2024-25",
        publication_period="2024-25",
        publication_year=2025,
        file_hash="hash_beta",
    )
    res_edition = comp_svc.compare(prev_meta, curr_new_edition)
    assert res_edition.status == MonitoringStatus.NEW_PUBLICATION
    assert res_edition.status.is_updated is True
    # Compatibility equivalence
    assert res_edition.status == MonitoringStatus.UPDATED

    # 2. Same Edition, revised file content -> CONTENT_CHANGED
    curr_content_revised = PublicationMetadata(
        source_name="Test Source",
        publication_title="UDISE+ Report 2023-24",
        publication_period="2023-24",
        publication_year=2024,
        file_hash="hash_alpha_revised",
    )
    res_content = comp_svc.compare(prev_meta, curr_content_revised)
    assert res_content.status == MonitoringStatus.CONTENT_CHANGED
    assert res_content.status.is_updated is True
    assert res_content.status == MonitoringStatus.UPDATED

    # 3. Unchanged -> NO_NEW_DATA (NO_CHANGE)
    res_no_change = comp_svc.compare(prev_meta, prev_meta)
    assert res_no_change.status == MonitoringStatus.NO_NEW_DATA
    assert res_no_change.status.is_no_change is True


def test_failure_never_converts_to_no_new_data_and_preserves_baseline(db_session: Session):
    """Failure statuses (DISCOVERY_FAILED, SECTION_NOT_FOUND, etc.) are never NO_NEW_DATA and preserve baseline."""
    source, table = _create_mock_table(db_session, "001")
    baseline_hash = "valid_baseline_sha256_hash_9999"

    # Pre-establish valid baseline
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )
    monitor_svc.update_table_monitoring_state(table, baseline_hash, is_baseline=True)
    snap = monitor_svc.save_publication_snapshot(
        table,
        PublicationMetadata(
            source_name="Table 001",
            publication_title="Annual Educational Report 2024",
            publication_period="2023-24",
            file_hash=baseline_hash,
        ),
    )
    assert snap is not None

    # Verify baseline recorded
    state = monitor_svc.get_table_monitoring_state(table.table_number)
    assert state is not None
    assert state.current_sha256 == baseline_hash

    # Simulate acquisition failure: Discovery Failed / No candidate matched
    mock_failed_access = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=source.source_name,
            publication_url="https://example.gov.in/publications",
            remarks="No relevant publication candidate found.",
        ),
        raw_content=b"<html>No relevant target found</html>",
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
        error_message=None,
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=mock_failed_access):
        res = monitor_svc.monitor_hbs_table(table, force_check=True)

        # 1. Status MUST be DISCOVERY_FAILED, NEVER NO_NEW_DATA
        assert res.status == MonitoringStatus.DISCOVERY_FAILED
        assert res.status != MonitoringStatus.NO_NEW_DATA
        assert res.status.is_failure is True

        # 2. Baseline MUST be preserved in both MonitoringState and PublicationSnapshot
        db_session.refresh(state)
        assert state.current_sha256 == baseline_hash

        current_snap = db_session.scalar(
            select(PublicationSnapshot).where(
                PublicationSnapshot.hbs_table_id == table.id,
                PublicationSnapshot.is_current.is_(True),
            )
        )
        assert current_snap is not None
        assert current_snap.sha256 == baseline_hash

        # 3. Notification MUST NOT be sent on failure
        assert res.notification_sent is False


def test_notification_suppression_and_deduplication(db_session: Session):
    """Notification is sent on new update, but deduplicated on duplicate hash."""
    source, table = _create_mock_table(db_session, "001")
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    prev_meta = PublicationMetadata(
        source_name="Source 001",
        publication_title="Report 2023",
        publication_period="2023",
        file_hash="hash_old",
    )
    new_meta = PublicationMetadata(
        source_name="Source 001",
        publication_title="Report 2024",
        publication_period="2024",
        file_hash="hash_new",
    )

    comp_res = ComparisonResult(
        status=MonitoringStatus.NEW_PUBLICATION,
        changed_fields=["publication_title", "file_hash"],
        old_values={"file_hash": "hash_old"},
        new_values={"file_hash": "hash_new"},
        summary="New publication edition detected.",
        timestamp=datetime.now(timezone.utc),
    )

    # First delivery succeeds
    with patch.object(monitor_svc.notification_service, "send_publication_alert") as mock_alert:
        mock_alert.return_value = MagicMock(sent=1, duplicate_skipped=False)
        delivered = monitor_svc.process_notification(
            source=source,
            comparison_result=comp_res,
            metadata=new_meta,
            hbs_table=table,
            previous_metadata=prev_meta,
        )
        assert delivered is True
        assert monitor_svc.last_notification_status == "SENT"

    # Second delivery with same hash is skipped as duplicate
    with patch.object(monitor_svc.notification_service, "send_publication_alert") as mock_alert:
        mock_alert.return_value = MagicMock(sent=0, duplicate_skipped=True)
        delivered_dup = monitor_svc.process_notification(
            source=source,
            comparison_result=comp_res,
            metadata=new_meta,
            hbs_table=table,
            previous_metadata=prev_meta,
        )
        assert delivered_dup is False
        assert monitor_svc.last_notification_status == "SKIPPED (DUPLICATE)"


def test_manual_monitoring_workflow_bypasses_window(db_session: Session):
    """Manual monitoring run with force_check=True bypasses quiet hours and time window guards."""
    source, table = _create_mock_table(db_session, "001")
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    # Test outside window: with force_check=False, check is deferred
    with patch("services.monitor_service.is_within_monitoring_window", return_value=False):
        res_deferred = monitor_svc.monitor_hbs_table(table, force_check=False)
        assert "Outside allowed monitoring window" in (res_deferred.comparison_result.summary or "")

        # With force_check=True, execution proceeds immediately to acquisition
        with patch.object(monitor_svc._source_access_manager, "access_source") as mock_access:
            mock_access.return_value = SourceAccessResult(
                metadata=PublicationMetadata(
                    source_name="Source 001",
                    publication_title="Report 2024",
                    file_hash="hash_forced_123",
                    http_status=200,
                ),
                raw_content=b"content",
                access_method_used="HTML",
                api_attempted=False,
                api_succeeded=False,
                error_message=None,
            )
            res_forced = monitor_svc.monitor_hbs_table(table, force_check=True)
            assert res_forced.comparison_result is not None
            assert res_forced.status == MonitoringStatus.NO_NEW_DATA or res_forced.status.is_updated
            mock_access.assert_called_once()
