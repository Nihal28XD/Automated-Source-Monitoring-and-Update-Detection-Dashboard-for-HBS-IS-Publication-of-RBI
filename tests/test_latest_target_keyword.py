"""Comprehensive regression tests for reserved publication_target keyword 'latest'."""

from __future__ import annotations

import hashlib
from unittest.mock import MagicMock, patch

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
from scrapers.base_scraper import PublicationMetadata
from scrapers.discovery import (
    PublicationFamilyMatcher,
    is_latest_target,
    rank_and_select_latest_candidate,
    rank_latest_mode_candidates,
)
from scrapers.source_access import SourceAccessManager
from scrapers.universal_discovery import UniversalDiscoveryEngine
from services.acquisition_orchestrator import AcquisitionOrchestrator, AcquisitionRequest
from services.dynamic_dashboard_service import DashboardAcquisitionOrchestrator
from services.interactive_browser_service import (
    InteractiveBrowserManager,
    InteractiveBrowserSession,
    InteractiveSessionState,
)
from services.monitor_service import MonitorService
from services.onboarding_service import OnboardingService
from utils.exceptions import AccessDeniedError

PDF_V1 = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n% v1\n%%EOF\n"
PDF_V2 = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n% v2-updated\n%%EOF\n"
SHA_V1 = hashlib.sha256(PDF_V1).hexdigest()
SHA_V2 = hashlib.sha256(PDF_V2).hexdigest()


def _make_src_tbl(target="latest", url="https://data.gov.in/reports"):
    src = Source(
        id=1,
        source_name="Open Data Portal",
        source_url="https://data.gov.in",
        organization="Data Org",
        publication_name="Daily Releases",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.DAILY,
    )
    tbl = HBSTable(
        id=1,
        table_number="501",
        table_name="Daily Statistical Release",
        organization="Data Org",
        website_url="https://data.gov.in",
        monitoring_endpoint_url=url,
        publication_target=target,
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.AUTO,
        current_hash=SHA_V1,
        source_id=1,
    )
    return src, tbl


# ---------------------------------------------------------------------------
# 1 & 2: Detection of 'latest' vs ordinary targets containing 'latest'
# ---------------------------------------------------------------------------


def test_01_latest_case_insensitive_and_whitespace_detection():
    assert is_latest_target("latest") is True
    assert is_latest_target("LATEST") is True
    assert is_latest_target("Latest") is True
    assert is_latest_target("  latest  ") is True
    assert is_latest_target("\tLaTeSt\n") is True


def test_02_ordinary_targets_containing_latest_do_not_activate_latest_mode():
    assert is_latest_target("Latest Annual Report") is False
    assert is_latest_target("latest data release") is False
    assert is_latest_target("RBI Latest Bulletin") is False
    assert is_latest_target("") is False
    assert is_latest_target(None) is False


# ---------------------------------------------------------------------------
# 3-7, 10-12: Latest-candidate ranking rules
# ---------------------------------------------------------------------------


def test_03_daily_data_with_different_observation_dates():
    cands = [
        {"title": "Daily Bulletin", "url": "https://ex.gov.in/d1.csv", "observation_date": "2026-12-01"},
        {"title": "Daily Bulletin", "url": "https://ex.gov.in/d3.csv", "observation_date": "2026-12-03"},
        {"title": "Daily Bulletin", "url": "https://ex.gov.in/d2.csv", "observation_date": "2026-12-02"},
    ]
    res = rank_latest_mode_candidates(cands)
    assert res["ambiguous"] is False
    assert res["selected"]["url"].endswith("d3.csv")


def test_04_monthly_datasets_with_different_reporting_periods():
    cands = [
        {"title": "Monthly Trade Data January 2026", "url": "https://ex.gov.in/jan.xlsx"},
        {"title": "Monthly Trade Data March 2026", "url": "https://ex.gov.in/mar.xlsx"},
        {"title": "Monthly Trade Data February 2026", "url": "https://ex.gov.in/feb.xlsx"},
    ]
    res = rank_latest_mode_candidates(cands)
    assert res["selected"]["url"].endswith("mar.xlsx")


def test_05_annual_publications_with_different_edition_years():
    cands = [
        {"title": "Annual Statistical Abstract 2023-24", "url": "https://ex.gov.in/23.pdf"},
        {"title": "Annual Statistical Abstract 2025-26", "url": "https://ex.gov.in/25.pdf"},
        {"title": "Annual Statistical Abstract 2024-25", "url": "https://ex.gov.in/24.pdf"},
    ]
    res = rank_latest_mode_candidates(cands)
    assert res["selected"]["url"].endswith("25.pdf")


def test_06_dataset_with_no_title_or_publication_year():
    cands = [
        {"title": "dataset.csv", "url": "https://ex.gov.in/dataset.csv"},
    ]
    res = rank_latest_mode_candidates(cands)
    assert res["ambiguous"] is False
    assert res["selected"]["url"].endswith("dataset.csv")
    assert res["date_established"] is False
    assert "could not be independently established" in res["reason"]


def test_07_dataset_with_explicit_last_updated_timestamp():
    cands = [
        {"title": "Dataset A", "url": "https://ex.gov.in/a.csv", "last_updated": "2026-11-20T10:00:00Z"},
        {"title": "Dataset B", "url": "https://ex.gov.in/b.csv", "last_updated": "2026-12-02T10:00:00Z"},
    ]
    res = rank_latest_mode_candidates(cands)
    assert res["selected"]["url"].endswith("b.csv")
    assert res["date_established"] is True


def test_10_multiple_candidates_with_reliable_date_ranking_and_keywords_and_nav_rejection():
    cands = [
        {"title": "FAQ", "url": "https://ex.gov.in/faq.pdf", "publication_date": "2026-12-03"},
        {"title": "Glossary of Terms", "url": "https://ex.gov.in/glossary.pdf", "publication_date": "2026-12-03"},
        {"title": "Telecom Subscribers Report Nov 2026", "url": "https://ex.gov.in/t1.pdf", "publication_date": "2026-11-15"},
        {"title": "Telecom Subscribers Report Dec 2026", "url": "https://ex.gov.in/t2.pdf", "publication_date": "2026-12-01"},
        {"title": "Unrelated Fisheries Report Dec 2026", "url": "https://ex.gov.in/fish.pdf", "publication_date": "2026-12-03"},
    ]
    res = rank_latest_mode_candidates(cands, publication_keywords="telecom")
    assert res["ambiguous"] is False
    assert res["selected"]["url"].endswith("t2.pdf")


def test_11_multiple_candidates_with_ambiguous_recency():
    cands = [
        {"title": "Dataset Alpha", "url": "https://ex.gov.in/alpha.csv"},
        {"title": "Dataset Beta", "url": "https://ex.gov.in/beta.csv"},
    ]
    res = rank_latest_mode_candidates(cands)
    assert res["ambiguous"] is True
    assert res["selected"] is None
    assert "AMBIGUOUS_LATEST_CANDIDATE" in res["reason"]


def test_12_no_matching_candidate():
    cands = [
        {"title": "Login", "url": "https://ex.gov.in/login"},
        {"title": "Tender RFP 2026", "url": "https://ex.gov.in/tender.pdf"},
    ]
    res = rank_latest_mode_candidates(cands)
    assert res["selected"] is None
    assert res["ambiguous"] is False


# ---------------------------------------------------------------------------
# 8 & 9: Dashboard with accessible public API vs chart-only dashboard
# ---------------------------------------------------------------------------


def test_08_dashboard_with_accessible_public_api_data():
    from services.dynamic_dashboard_service import (
        BrowserNetworkResponseCollector,
        CapturedNetworkResponse,
    )

    payload = {"records": [{"date": "2026-12-02", "value": 100}, {"date": "2026-12-03", "value": 105}]}
    collector = BrowserNetworkResponseCollector("https://data.gov.in/dashboard")
    collector.responses.append(
        CapturedNetworkResponse(
            request_url="https://data.gov.in/api/public/daily-prices",
            http_method="GET",
            status_code=200,
            content_type="application/json",
            response_size=90,
            resource_type="fetch",
            initiating_page_url="https://data.gov.in/dashboard",
            json_payload=payload,
        )
    )
    res = DashboardAcquisitionOrchestrator.evaluate_captured_state(
        page_url="https://data.gov.in/dashboard",
        target_title="latest",
        html_text="<html><body>Daily Prices Dashboard</body></html>",
        dom_text="Daily Prices Dashboard",
        collector=collector,
    )
    assert res.success is True
    assert res.canonical_sha256 is not None
    assert res.dataset is not None and res.dataset.record_count >= 2


def test_09_dashboard_without_accessible_export_or_data_endpoint():
    from services.dynamic_dashboard_service import BrowserNetworkResponseCollector

    collector = BrowserNetworkResponseCollector("https://data.gov.in/dashboard")
    res = DashboardAcquisitionOrchestrator.evaluate_captured_state(
        page_url="https://data.gov.in/dashboard",
        target_title="latest",
        html_text="<html><body><div class='highcharts-container'></div></body></html>",
        dom_text="Interactive chart only",
        collector=collector,
        dom_metrics={"has_chart": True},
    )
    assert res.success is False
    assert res.canonical_sha256 is None


# ---------------------------------------------------------------------------
# 13-16: Exception handling & interactive fallback in latest mode
# ---------------------------------------------------------------------------


def test_13_14_16_latest_mode_403_and_invalid_artifact_fall_through_to_later_strategy():
    src, tbl = _make_src_tbl(target="latest", url="https://data.gov.in/report.pdf")
    html_resp = MagicMock(status_code=200, content=b"<html>Error</html>", headers={"Content-Type": "text/html"})

    scraper = AutoScraper(src, target_url="https://data.gov.in/report.pdf", hbs_table=tbl)
    with patch.object(scraper, "safe_request", return_value=html_resp), \
         patch("scrapers.html_scraper.HTMLScraper.fetch", side_effect=AccessDeniedError("403", status_code=403)), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", side_effect=TimeoutError("timeout")), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.fetch", return_value=PDF_V2), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.extract_metadata") as mock_pw_meta, \
         patch("scrapers.playwright_scraper.PlaywrightScraper.validate", return_value=True):
        mock_pw_meta.return_value = PublicationMetadata(
            source_name="Open Data Portal",
            publication_title="Daily Release 2026-12-03",
            file_hash=SHA_V2,
            artifact_type="PDF",
        )
        out = scraper.fetch()

    assert out == PDF_V2
    assert scraper.successful_acquisition_method == "BROWSER"
    attempts = {a["method"]: a for a in scraper.attempted_methods}
    assert attempts["Direct HTTP"]["category"] == "INVALID_ARTIFACT"
    assert attempts["Static HTML"]["category"] == "ACCESS_RESTRICTED"
    assert attempts["SPA/API discovery"]["category"] == "TIMEOUT"
    assert attempts["Headless browser"]["status"] == "SUCCESS"


def test_15_integration_orchestrator_interactive_fallback_only_after_exhaustion():
    src, tbl = _make_src_tbl(target="Latest", url="https://data.gov.in/portal")
    orch = AcquisitionOrchestrator.get_instance()
    mgr = SourceAccessManager()

    browser_mock = MagicMock()
    browser_mock.auto_discover_and_acquire.return_value = {
        "success": True,
        "status": DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value,
        "raw_content": PDF_V2,
        "sha256": SHA_V2,
        "document_url": "https://data.gov.in/files/daily_2026_12_03.pdf",
        "reporting_period": "2026-12-03",
        "selected_candidate": {"title": "Daily Statistical Release 2026-12-03", "format": "PDF"},
        "candidates": [{"title": "Daily Statistical Release 2026-12-03"}],
        "diagnostics": [],
    }

    with patch("scrapers.source_access.resolve_to_english") as mock_lang, \
         patch("scrapers.html_scraper.HTMLScraper.fetch", side_effect=AccessDeniedError("403", status_code=403)), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", side_effect=RuntimeError("SPA fail")), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.fetch", side_effect=RuntimeError("Headless fail")), \
         patch("services.two_stage_discovery_orchestrator.InteractiveBrowserManager.get_instance", return_value=browser_mock):
        mock_lang.return_value = MagicMock(status="OK", switched=False, content=None, resolved_url=None)
        res = orch.acquire_for_monitoring(
            table=tbl,
            source=src,
            previous_metadata=None,
            source_access_manager=mgr,
        )

    assert browser_mock.auto_discover_and_acquire.call_count == 1
    assert res.success is True
    assert res.sha256 == SHA_V2
    assert res.matched_publication == "Daily Statistical Release 2026-12-03"
    assert res.structured_diagnostics["latest_mode"] is True


def test_interactive_browser_latest_mode_ranks_and_preserves_target():
    mgr = InteractiveBrowserManager()
    sess = InteractiveBrowserSession(
        session_id="sess-latest-1",
        initial_url="https://data.gov.in/reports",
        target_publication="latest",
        mode="monitor_specific",
        status=InteractiveSessionState.ACTIVE.value,
        current_url="https://data.gov.in/reports",
        page_title="Reports",
        resolve_dns=False,
    )
    mgr._sessions[sess.session_id] = sess

    fake_worker = MagicMock()
    fake_worker.is_alive.return_value = True
    fake_worker.browser_crashed = False
    fake_worker.page_closed_unexpectedly = False
    fake_worker.submit.return_value = {
        "closed": False,
        "crashed": False,
        "elements": [
            {"href": "https://data.gov.in/faq.pdf", "text": "FAQ", "title": "", "aria": "", "parent_text": ""},
            {"href": "https://data.gov.in/r_nov.pdf", "text": "Report Nov 2026", "title": "", "aria": "", "parent_text": ""},
            {"href": "https://data.gov.in/r_dec.pdf", "text": "Report Dec 2026", "title": "", "aria": "", "parent_text": ""},
        ],
        "spa_clickables": [],
        "headings": [],
        "pagination_links": [],
        "has_challenge": False,
        "has_pdf_viewer": False,
    }
    mgr._workers[sess.session_id] = fake_worker

    insp = mgr.inspect_current_page(sess.session_id, auto_acquire=False)
    assert insp["selected_candidate"] is not None
    assert insp["selected_candidate"]["document_url"].endswith("r_dec.pdf")
    assert insp["proposed_configuration"]["publication_target"] == "latest"


# ---------------------------------------------------------------------------
# 17-20: Baseline preservation, unchanged hash, changed hash, named target
# ---------------------------------------------------------------------------


def test_17_18_19_baseline_preservation_unchanged_and_changed_hashes():
    csv_v1 = b"date,value\n2026-12-02,100\n"
    csv_v2 = b"date,value\n2026-12-03,200\n"
    sha_csv_v1 = hashlib.sha256(csv_v1).hexdigest()
    sha_csv_v2 = hashlib.sha256(csv_v2).hexdigest()

    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    src = Source(
        source_name="Open Data Portal",
        source_url="https://data.gov.in/reports",
        organization="Data Org",
        publication_name="Daily Releases",
        frequency=UpdateFrequency.DAILY,
    )
    db.add(src)
    db.flush()
    tbl = HBSTable(
        table_number="501",
        table_name="Daily Statistical Release",
        organization="Data Org",
        website_url="https://data.gov.in/reports",
        monitoring_endpoint_url="https://data.gov.in/reports",
        publication_target="latest",
        current_hash=sha_csv_v1,
        source_id=src.id,
    )
    db.add(tbl)
    db.flush()
    db.add(MonitoringState(table_id=tbl.id, table_number="501", current_sha256=sha_csv_v1))
    db.commit()

    svc = MonitorService(db)
    from scrapers.source_access import SourceAccessResult
    from services.two_stage_discovery_orchestrator import TwoStageDiscoveryResult

    # 17. Failed acquisition preserves baseline
    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.execute_two_stage_discovery") as m_orch:
        m_orch.return_value = TwoStageDiscoveryResult(
            access_result=SourceAccessResult(
                metadata=PublicationMetadata(source_name="Open Data Portal", remarks="Failed"),
                raw_content=None,
                access_method_used="AUTO",
                api_attempted=False,
                api_succeeded=False,
                error_message="Failed",
            ),
            stage_status=DiscoveryStageStatus.MONITORING_FAILED,
            automated_discovery_status="FAILED",
            interactive_browser_status="SKIPPED",
            final_classification="DISCOVERY_FAILED",
        )
        res_fail = svc.check_single_hbs_table(tbl.id)
        assert res_fail.status != "NO_CHANGE"

    db_f1 = Session()
    assert db_f1.query(MonitoringState).filter(MonitoringState.table_number == "501").first().current_sha256 == sha_csv_v1
    db_f1.close()

    # 18. Identical latest dataset -> NO_CHANGE / NO_NEW_DATA (no false change)
    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.execute_two_stage_discovery") as m_orch:
        m_orch.return_value = TwoStageDiscoveryResult(
            access_result=SourceAccessResult(
                metadata=PublicationMetadata(
                    source_name="Open Data Portal",
                    publication_title="Daily Release 2026-12-02",
                    document_url="https://data.gov.in/d2.csv",
                    file_hash=sha_csv_v1,
                    file_size=len(csv_v1),
                    artifact_type="CSV",
                    content_type="text/csv",
                ),
                raw_content=csv_v1,
                access_method_used="HTML",
                api_attempted=False,
                api_succeeded=False,
            ),
            stage_status=DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS,
            automated_discovery_status="SUCCESS",
            interactive_browser_status="SKIPPED",
            final_classification="SUCCESS",
        )
        res_same = svc.check_single_hbs_table(tbl.id)
        assert res_same.status in ("NO_CHANGE", "NO_NEW_DATA")

    # 19. New daily/monthly dataset -> changed hash saved & publication_target remains 'latest'
    from services.shared_acquisition_service import SharedAcquisitionService
    SharedAcquisitionService.get_instance().clear_cycle_cache()
    svc2 = MonitorService(db)
    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.execute_two_stage_discovery") as m_orch:
        m_orch.return_value = TwoStageDiscoveryResult(
            access_result=SourceAccessResult(
                metadata=PublicationMetadata(
                    source_name="Open Data Portal",
                    publication_title="Daily Release 2026-12-03",
                    document_url="https://data.gov.in/d3.csv",
                    publication_period="2026-12-03",
                    file_hash=sha_csv_v2,
                    file_size=len(csv_v2),
                    artifact_type="CSV",
                    content_type="text/csv",
                ),
                raw_content=csv_v2,
                access_method_used="HTML",
                api_attempted=False,
                api_succeeded=False,
            ),
            stage_status=DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS,
            automated_discovery_status="SUCCESS",
            interactive_browser_status="SKIPPED",
            final_classification="SUCCESS",
        )
        res_new = svc2.check_single_hbs_table(tbl.id)
        assert res_new.status in ("NEW_PUBLICATION", "CHANGE_DETECTED", "NEW_DATA_DETECTED")

    db_f2 = Session()
    t2 = db_f2.query(HBSTable).filter(HBSTable.table_number == "501").first()
    ms2 = db_f2.query(MonitoringState).filter(MonitoringState.table_number == "501").first()
    assert t2.current_hash == sha_csv_v2
    assert ms2.current_sha256 == sha_csv_v2
    assert t2.publication_target == "latest"
    db.close()
    db_f2.close()


def test_20_existing_named_publication_targets_unchanged():
    m_good = PublicationFamilyMatcher.match_candidate(
        "Annual Report of DoT",
        "Annual Report of DoT 2025-26",
        "https://www.dot.gov.in/ar.pdf",
    )
    m_bad = PublicationFamilyMatcher.match_candidate(
        "Annual Report of DoT",
        "5G BTS status as on 31-Nov-2026",
        "https://www.dot.gov.in/5g.pdf",
    )
    assert m_good.is_match is True
    assert m_bad.is_match is False
