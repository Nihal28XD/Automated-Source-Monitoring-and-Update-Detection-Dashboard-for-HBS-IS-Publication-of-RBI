"""Regression tests for independent automated strategy execution, exception isolation,
premature interactive fallback prevention, structured diagnostics, and baseline preservation.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
from unittest.mock import MagicMock, patch

import pytest
import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import (
    AccessMethod,
    Base,
    DiscoveryStageStatus,
    HBSTable,
    MonitoringState,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.auto_scraper import AutoScraper
from scrapers.source_access import SourceAccessManager
from scrapers.universal_discovery import UniversalDiscoveryEngine
from services.acquisition_orchestrator import AcquisitionOrchestrator
from services.automated_strategy_runner import (
    AutomatedStrategyOutcome,
    AutomatedStrategyRunner,
    AutomatedStrategySpec,
)
from services.monitor_service import MonitorService
from services.two_stage_discovery_orchestrator import TwoStageDiscoveryOrchestrator
from utils.exceptions import AccessDeniedError

VALID_PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
VALID_PDF_SHA = hashlib.sha256(VALID_PDF_BYTES).hexdigest()


def _make_source_and_table(
    *,
    table_number: str = "999",
    url: str = "https://example.gov.in/report.pdf",
    access_method: AccessMethod = AccessMethod.AUTO,
    pub_type: PublicationType = PublicationType.AUTO,
    api_url: str | None = None,
) -> tuple[Source, HBSTable]:
    src = Source(
        id=1,
        source_name="Test Gov Source",
        source_url="https://example.gov.in",
        organization="Test Org",
        publication_name="Annual Report",
        publication_type=pub_type,
        frequency=UpdateFrequency.DAILY,
    )
    tbl = HBSTable(
        id=1,
        table_number=table_number,
        table_name="Test Report Table",
        organization="Test Org",
        website_url="https://example.gov.in",
        monitoring_endpoint_url=url,
        official_api_endpoint=api_url,
        publication_target="Annual Report",
        access_method=access_method,
        publication_type=pub_type,
        current_hash=VALID_PDF_SHA,
        source_id=1,
    )
    return src, tbl


# ---------------------------------------------------------------------------
# 1-4, 9-12: AutomatedStrategyRunner unit tests
# ---------------------------------------------------------------------------


def test_01_strategy1_http_403_strategy2_succeeds():
    def s1():
        raise AccessDeniedError("HTTP 403 Forbidden", url="https://example.gov.in/a.pdf", status_code=403)

    def s2():
        return AutomatedStrategyOutcome(
            succeeded=True,
            artifact=VALID_PDF_BYTES,
            candidate_discovered=True,
            artifact_acquired=True,
            validation_passed=True,
            http_status=200,
        )

    res = AutomatedStrategyRunner("test").run([
        AutomatedStrategySpec(name="Direct HTTP", execute=s1),
        AutomatedStrategySpec(name="Configured API", execute=s2),
    ])
    assert res.success is True
    assert res.winning_strategy == "Configured API"
    assert res.attempts[0].status == "FAILED"
    assert res.attempts[0].failure_category == "ACCESS_RESTRICTED"
    assert res.attempts[0].exception_type == "AccessDeniedError"
    assert res.attempts[1].status == "SUCCESS"


def test_02_strategy1_timeout_strategy2_succeeds():
    def s1():
        raise requests.exceptions.ReadTimeout("Read timed out")

    def s2():
        return AutomatedStrategyOutcome(
            succeeded=True,
            artifact=VALID_PDF_BYTES,
            candidate_discovered=True,
            artifact_acquired=True,
            validation_passed=True,
        )

    res = AutomatedStrategyRunner("test").run([
        AutomatedStrategySpec(name="Direct HTTP", execute=s1),
        AutomatedStrategySpec(name="Static HTML", execute=s2),
    ])
    assert res.success is True
    assert res.attempts[0].failure_category == "TIMEOUT"
    assert res.attempts[1].status == "SUCCESS"


def test_03_strategy1_parser_exception_strategy2_succeeds():
    def s1():
        raise ValueError("HTML parser error: malformed document")

    def s2():
        return AutomatedStrategyOutcome(
            succeeded=True,
            artifact=VALID_PDF_BYTES,
            candidate_discovered=True,
            artifact_acquired=True,
            validation_passed=True,
        )

    res = AutomatedStrategyRunner("test").run([
        AutomatedStrategySpec(name="Static HTML", execute=s1),
        AutomatedStrategySpec(name="Headless browser", execute=s2),
    ])
    assert res.success is True
    assert res.attempts[0].failure_category == "PARSER_ERROR"
    assert res.attempts[1].status == "SUCCESS"


def test_04_first_three_fail_fourth_succeeds():
    calls = []

    def make_fail(name, exc):
        def _fn():
            calls.append(name)
            raise exc
        return _fn

    def s4():
        calls.append("s4")
        return AutomatedStrategyOutcome(
            succeeded=True,
            artifact=VALID_PDF_BYTES,
            candidate_discovered=True,
            artifact_acquired=True,
            validation_passed=True,
        )

    res = AutomatedStrategyRunner("test").run([
        AutomatedStrategySpec(name="Direct HTTP", execute=make_fail("s1", AccessDeniedError("403", status_code=403))),
        AutomatedStrategySpec(name="Configured API", execute=make_fail("s2", TimeoutError("timed out"))),
        AutomatedStrategySpec(name="Static HTML", execute=make_fail("s3", RuntimeError("unexpected boom"))),
        AutomatedStrategySpec(name="Headless browser", execute=s4),
        AutomatedStrategySpec(name="Dashboard", execute=lambda: pytest.fail("Should not run after success")),
    ])
    assert res.success is True
    assert calls == ["s1", "s2", "s3", "s4"]
    assert res.winning_strategy == "Headless browser"
    assert len(res.attempts) == 4


def test_09_valid_artifact_stops_later_strategies():
    ran = []

    def s1():
        ran.append("s1")
        return AutomatedStrategyOutcome(
            succeeded=True,
            artifact=VALID_PDF_BYTES,
            candidate_discovered=True,
            artifact_acquired=True,
            validation_passed=True,
        )

    def s2():
        ran.append("s2")
        return AutomatedStrategyOutcome(succeeded=False)

    res = AutomatedStrategyRunner("test").run([
        AutomatedStrategySpec(name="Direct HTTP", execute=s1),
        AutomatedStrategySpec(name="Static HTML", execute=s2),
    ])
    assert res.success is True
    assert ran == ["s1"]


def test_10_non_applicable_strategies_recorded_as_skipped():
    res = AutomatedStrategyRunner("test").run([
        AutomatedStrategySpec(
            name="Portal adapter",
            is_applicable=lambda: (False, "not applicable"),
            not_applicable_status="SKIPPED",
            execute=lambda: pytest.fail("Should not execute skipped strategy"),
        ),
        AutomatedStrategySpec(
            name="Static HTML",
            execute=lambda: AutomatedStrategyOutcome(
                succeeded=True,
                artifact=VALID_PDF_BYTES,
                candidate_discovered=True,
                artifact_acquired=True,
                validation_passed=True,
            ),
        ),
    ])
    assert res.success is True
    assert res.attempts[0].status == "SKIPPED"
    assert res.attempts[1].status == "SUCCESS"
    summary = res.format_summary("NOT_REQUIRED")
    assert "SKIPPED - not applicable" in summary
    assert "Interactive browser: NOT_REQUIRED" in summary


def test_11_unexpected_exception_does_not_stop_later_strategies():
    def s1():
        raise KeyError("unexpected missing key")

    def s2():
        return AutomatedStrategyOutcome(
            succeeded=True,
            artifact=VALID_PDF_BYTES,
            candidate_discovered=True,
            artifact_acquired=True,
            validation_passed=True,
        )

    res = AutomatedStrategyRunner("test").run([
        AutomatedStrategySpec(name="Configured API", execute=s1),
        AutomatedStrategySpec(name="Static HTML", execute=s2),
    ])
    assert res.success is True
    assert res.attempts[0].exception_type == "KeyError"
    assert res.attempts[1].status == "SUCCESS"


@pytest.mark.parametrize("exc_cls", [asyncio.CancelledError, concurrent.futures.CancelledError])
def test_12_cancellation_propagates(exc_cls):
    def s1():
        raise exc_cls("cancelled")

    with pytest.raises(exc_cls):
        AutomatedStrategyRunner("test").run([
            AutomatedStrategySpec(name="Direct HTTP", execute=s1),
            AutomatedStrategySpec(name="Static HTML", execute=lambda: pytest.fail("Should not run")),
        ])


# ---------------------------------------------------------------------------
# 5-8: End-to-end Orchestrator, AutoScraper, SourceAccessManager, UniversalDiscovery
# ---------------------------------------------------------------------------


def test_05_interactive_fallback_starts_only_once_after_all_automated_strategies_fail():
    src, tbl = _make_source_and_table(url="https://example.gov.in/report.pdf")
    mgr = SourceAccessManager()
    orch = TwoStageDiscoveryOrchestrator()

    browser_mock = MagicMock()
    browser_mock.auto_discover_and_acquire.return_value = {
        "success": False,
        "status": DiscoveryStageStatus.MONITORING_FAILED.value,
        "error": "Interactive failed",
        "candidates": [],
        "diagnostics": [],
    }

    with patch.object(AutoScraper, "safe_request", side_effect=AccessDeniedError("403 Forbidden", status_code=403)), \
         patch("scrapers.html_scraper.HTMLScraper.fetch", side_effect=AccessDeniedError("403 Forbidden", status_code=403)), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", side_effect=RuntimeError("SPA failed")), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.fetch", side_effect=RuntimeError("Playwright failed")), \
         patch("services.two_stage_discovery_orchestrator.InteractiveBrowserManager.get_instance", return_value=browser_mock), \
         patch("scrapers.source_access.resolve_to_english") as mock_lang:
        mock_lang.return_value = MagicMock(status="OK", switched=False, content=None, resolved_url=None)
        res = orch.execute_two_stage_discovery(
            table=tbl,
            source=src,
            previous_metadata=None,
            source_access_manager=mgr,
        )

    assert browser_mock.auto_discover_and_acquire.call_count == 1
    assert res.automated_discovery_status == "FAILED"


def test_06_all_strategies_fail_and_interactive_unavailable():
    src, tbl = _make_source_and_table(url="https://example.gov.in/report.pdf")
    mgr = SourceAccessManager()
    orch = TwoStageDiscoveryOrchestrator()

    with patch.object(AutoScraper, "safe_request", side_effect=AccessDeniedError("403 Forbidden", status_code=403)), \
         patch("scrapers.html_scraper.HTMLScraper.fetch", side_effect=AccessDeniedError("403 Forbidden", status_code=403)), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", side_effect=RuntimeError("SPA failed")), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.fetch", side_effect=RuntimeError("Playwright failed")), \
         patch("services.two_stage_discovery_orchestrator.settings.allow_browser_fallback", False, create=True), \
         patch("services.two_stage_discovery_orchestrator.InteractiveBrowserManager.get_instance") as mock_bm, \
         patch("scrapers.source_access.resolve_to_english") as mock_lang:
        mock_lang.return_value = MagicMock(status="OK", switched=False, content=None, resolved_url=None)
        res = orch.execute_two_stage_discovery(
            table=tbl,
            source=src,
            previous_metadata=None,
            source_access_manager=mgr,
        )

    mock_bm.assert_not_called()
    assert res.stage_status == DiscoveryStageStatus.MONITORING_FAILED
    assert res.interactive_browser_status == "SKIPPED"
    assert res.acquisition_status == "AUTOMATED_EXHAUSTED"


def test_07_http_200_html_instead_of_pdf_rejected_and_next_strategy_runs():
    src, tbl = _make_source_and_table(url="https://example.gov.in/report.pdf")
    html_resp = MagicMock(status_code=200, content=b"<html><body>Not a PDF</body></html>", headers={"Content-Type": "text/html"})

    scraper = AutoScraper(src, target_url="https://example.gov.in/report.pdf", hbs_table=tbl)
    with patch.object(scraper, "safe_request", return_value=html_resp), \
         patch("scrapers.html_scraper.HTMLScraper.fetch", return_value=b"<html><body>Empty</body></html>"), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", side_effect=RuntimeError("No match")), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.fetch", return_value=VALID_PDF_BYTES), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.extract_metadata") as mock_pw_meta, \
         patch("scrapers.playwright_scraper.PlaywrightScraper.validate", return_value=True):
        from scrapers.base_scraper import PublicationMetadata
        mock_pw_meta.return_value = PublicationMetadata(
            source_name="Test",
            publication_title="Annual Report",
            file_hash=VALID_PDF_SHA,
            artifact_type="PDF",
        )
        out = scraper.fetch()

    assert out == VALID_PDF_BYTES
    assert scraper.successful_acquisition_method == "BROWSER"
    direct_attempt = next(a for a in scraper.attempted_methods if a["method"] == "Direct HTTP")
    assert direct_attempt["status"] == "FAILED"
    assert direct_attempt["category"] == "INVALID_ARTIFACT"


def test_08_candidate_discovered_download_fails_next_strategy_runs():
    src, tbl = _make_source_and_table(url="https://example.gov.in/publications")
    mock_adapter = MagicMock()
    mock_adapter.discover.return_value = MagicMock(
        success=True,
        selected_candidate={"title": "Annual Report", "document_url": "https://example.gov.in/missing.pdf"},
        candidates=[{"title": "Annual Report"}],
        raw_content=None,
        discovery_method="API",
        diagnostics=None,
    )
    resp_404 = MagicMock(status_code=404, content=b"", headers={})

    scraper = AutoScraper(src, target_url="https://example.gov.in/publications", hbs_table=tbl)
    with patch("scrapers.auto_scraper.get_discovery_adapter", return_value=mock_adapter), \
         patch.object(scraper, "safe_request", return_value=resp_404), \
         patch("scrapers.html_scraper.HTMLScraper.fetch", return_value=b""), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", side_effect=RuntimeError("No match")), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.fetch", return_value=VALID_PDF_BYTES), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.extract_metadata") as mock_pw_meta, \
         patch("scrapers.playwright_scraper.PlaywrightScraper.validate", return_value=True):
        from scrapers.base_scraper import PublicationMetadata
        mock_pw_meta.return_value = PublicationMetadata(
            source_name="Test",
            publication_title="Annual Report",
            file_hash=VALID_PDF_SHA,
            artifact_type="PDF",
        )
        out = scraper.fetch()

    assert out == VALID_PDF_BYTES
    adapter_attempt = next(a for a in scraper.attempted_methods if a["method"] == "Portal adapter")
    assert adapter_attempt["status"] == "FAILED"
    assert adapter_attempt["details"]["candidate_discovered"] is True
    assert adapter_attempt["details"]["artifact_acquired"] is False
    assert scraper.successful_acquisition_method == "BROWSER"


def test_source_access_manager_primary_403_falls_through_to_autoscraper():
    src, tbl = _make_source_and_table(
        url="https://example.gov.in/docs",
        access_method=AccessMethod.HTML,
        pub_type=PublicationType.HTML,
    )
    mgr = SourceAccessManager()

    with patch("scrapers.source_access.resolve_to_english") as mock_lang, \
         patch("scrapers.html_scraper.HTMLScraper.fetch", side_effect=AccessDeniedError("403 Forbidden", status_code=403)), \
         patch("scrapers.auto_scraper.AutoScraper.fetch", return_value=VALID_PDF_BYTES), \
         patch("scrapers.auto_scraper.AutoScraper.extract_metadata") as mock_auto_meta, \
         patch("scrapers.auto_scraper.AutoScraper.validate", return_value=True):
        from scrapers.base_scraper import PublicationMetadata
        mock_lang.return_value = MagicMock(status="OK", switched=False, content=None, resolved_url=None)
        mock_auto_meta.return_value = PublicationMetadata(
            source_name="Test",
            publication_title="Annual Report",
            file_hash=VALID_PDF_SHA,
            artifact_type="PDF",
        )
        res = mgr.access_source(src, hbs_table=tbl, endpoint_url="https://example.gov.in/docs")

    assert res.raw_content == VALID_PDF_BYTES
    assert res.error_message is None


def test_universal_discovery_parser_error_does_not_abort_playwright_fallback():
    mock_client = MagicMock()
    mock_client.send_request.return_value = MagicMock(
        status_code=200,
        content=b"<html><body><a href='/ar.pdf'>Annual Report</a></body></html>",
        headers={"Content-Type": "text/html"},
    )
    engine = UniversalDiscoveryEngine(
        url="https://example.gov.in/docs",
        target_publication="Annual Report",
        mode="monitor_specific",
        http_client=mock_client,
        resolve_dns=False,
    )
    with patch.object(engine, "_check_direct_document", return_value=None), \
         patch.object(engine, "_extract_static_html_candidates", side_effect=ValueError("HTML parser crashed")), \
         patch.object(engine, "_discover_via_playwright", return_value=([], "Docs", None, {"http_status": 200, "navigated": True})):
        res = engine.inspect()

    stages = [d.stage for d in res.diagnostics]
    assert "STATIC_HTML_EXTRACTION" in stages
    assert "PLAYWRIGHT_BROWSER_FALLBACK" in stages


# ---------------------------------------------------------------------------
# 13 & 15: Baseline preservation (fresh DB session) & DoT Table 149
# ---------------------------------------------------------------------------


def test_13_failed_automated_run_preserves_existing_baseline_fresh_session():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    src = Source(
        source_name="DoT",
        source_url="https://www.dot.gov.in/documents?page=1",
        organization="Ministry of Communications",
        publication_name="DoT Reports",
        frequency=UpdateFrequency.DAILY,
    )
    db.add(src)
    db.flush()
    tbl = HBSTable(
        table_number="149",
        table_name="State-wise Telephones per 100 Population",
        organization="Ministry of Communications",
        website_url="https://www.dot.gov.in/documents?page=1",
        monitoring_endpoint_url="https://www.dot.gov.in/static/uploads/2025/old_ar.pdf",
        publication_target="Annual Report of DoT",
        current_hash=VALID_PDF_SHA,
        source_id=src.id,
    )
    db.add(tbl)
    db.flush()
    db.add(MonitoringState(table_id=tbl.id, table_number="149", current_sha256=VALID_PDF_SHA))
    db.commit()

    svc = MonitorService(db)
    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.execute_two_stage_discovery") as mock_orch:
        from scrapers.base_scraper import PublicationMetadata
        from scrapers.source_access import SourceAccessResult
        from services.two_stage_discovery_orchestrator import TwoStageDiscoveryResult

        mock_orch.return_value = TwoStageDiscoveryResult(
            access_result=SourceAccessResult(
                metadata=PublicationMetadata(source_name="DoT", remarks="All strategies failed"),
                raw_content=None,
                access_method_used="AUTO",
                api_attempted=False,
                api_succeeded=False,
                error_message="All strategies failed",
            ),
            stage_status=DiscoveryStageStatus.MONITORING_FAILED,
            automated_discovery_status="FAILED",
            interactive_browser_status="SKIPPED",
            final_classification="DISCOVERY_FAILED",
        )
        res = svc.check_single_hbs_table(tbl.id)
        assert res.status != "NO_CHANGE"

    db_fresh = Session()
    ms_fresh = db_fresh.query(MonitoringState).filter(MonitoringState.table_number == "149").first()
    tbl_fresh = db_fresh.query(HBSTable).filter(HBSTable.table_number == "149").first()
    assert ms_fresh is not None and ms_fresh.current_sha256 == VALID_PDF_SHA
    assert tbl_fresh is not None and tbl_fresh.current_hash == VALID_PDF_SHA
    db.close()
    db_fresh.close()


def test_15_dot_table_149_succeeds_when_early_strategy_fails():
    src, tbl = _make_source_and_table(
        table_number="149",
        url="https://www.dot.gov.in/documents?page=1",
    )
    tbl.publication_target = "Annual Report of DoT"
    orch = AcquisitionOrchestrator.get_instance()
    mgr = SourceAccessManager()

    with patch("scrapers.source_access.resolve_to_english") as mock_lang, \
         patch("scrapers.html_scraper.HTMLScraper.fetch", side_effect=AccessDeniedError("403 Forbidden", status_code=403)), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", side_effect=TimeoutError("SPA timeout")), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.fetch", return_value=VALID_PDF_BYTES), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.extract_metadata") as mock_pw_meta, \
         patch("scrapers.playwright_scraper.PlaywrightScraper.validate", return_value=True):
        from scrapers.base_scraper import PublicationMetadata
        mock_lang.return_value = MagicMock(status="OK", switched=False, content=None, resolved_url=None)
        mock_pw_meta.return_value = PublicationMetadata(
            source_name="DoT",
            publication_title="Annual Report of DoT 2025-26",
            document_url="https://www.dot.gov.in/static/uploads/2026/ar.pdf",
            file_hash=VALID_PDF_SHA,
            artifact_type="PDF",
        )
        res = orch.acquire_for_monitoring(
            table=tbl,
            source=src,
            previous_metadata=None,
            source_access_manager=mgr,
        )

    assert res.success is True
    assert res.sha256 == VALID_PDF_SHA
    assert res.actual_acquisition_method == "BROWSER"
    assert res.structured_diagnostics.get("pipeline_summary") is not None
