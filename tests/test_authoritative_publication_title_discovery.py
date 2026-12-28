"""Regression tests ensuring Publication Title & Website URL are authoritative over custom table_name."""

from __future__ import annotations

import hashlib
import io
import os
import sys
import types
from unittest.mock import MagicMock, patch

import openpyxl
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.adapters.report_viewer_adapter import InteractiveReportViewerAdapter
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.monitor_service import MonitorService
from services.two_stage_discovery_orchestrator import TwoStageDiscoveryOrchestrator


def _make_xlsx(title_row: str, sheet_name: str) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws.append([title_row])
    ws.append(["Month", "Status", "Rural", "Urban", "Combined"])
    ws.append(["NOV-2026", "Provisional", 110.08, 108.25, 109.16])
    ws.append(["OCT-2026", "Final", 109.85, 108.11, 108.97])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _mock_page_with_listings(listings: list[str]):
    page = MagicMock()
    page.is_closed.return_value = False
    page.url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages"
    page.locator.return_value.count.return_value = 0
    page.eval_on_selector_all.return_value = [{"text": t, "tag": "A", "cells": []} for t in listings]
    return page


def test_different_custom_table_names_same_publication_title_discover_same_target():
    listings = [
        "Diffusion Indices based on CPI data",
        "Consumer Price Index for Agricultural Labourer - Monthly",
        "Consumer Price Index - Rural, Urban, Combined (All India)",
        "Consumer Price Index - Rural, Urban, Combined (State-Wise)",
    ]
    url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages"
    src = types.SimpleNamespace(source_name="RBI DBIE", source_url=url, organization="RBI")

    tbl_a = types.SimpleNamespace(
        table_number="109",
        table_name="State-wise Average Inflation (CPI) - Food and Beverages",
        publication_target="Consumer Price Index - Rural, Urban, Combined (All India)",
        publication_keywords="",
    )
    tbl_b = types.SimpleNamespace(
        table_number="999",
        table_name="Completely Unrelated Custom User Label",
        publication_target="Consumer Price Index - Rural, Urban, Combined (All India)",
        publication_keywords="",
    )

    sel_a, _ = InteractiveReportViewerAdapter(src, tbl_a, url)._select_matching_report(
        _mock_page_with_listings(listings), tbl_a.publication_target
    )
    sel_b, _ = InteractiveReportViewerAdapter(src, tbl_b, url)._select_matching_report(
        _mock_page_with_listings(listings), tbl_b.publication_target
    )
    assert sel_a == "Consumer Price Index - Rural, Urban, Combined (All India)"
    assert sel_b == "Consumer Price Index - Rural, Urban, Combined (All India)"


def test_same_custom_table_name_different_publication_titles_discover_different_targets():
    listings = [
        "Consumer Price Index - Rural, Urban, Combined (All India)",
        "Consumer Price Index - Rural, Urban, Combined (State-Wise)",
        "Consumer Price Index for Agricultural Labourer - Monthly",
    ]
    url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages"
    src = types.SimpleNamespace(source_name="RBI DBIE", source_url=url, organization="RBI")

    tbl_1 = types.SimpleNamespace(
        table_number="109",
        table_name="My Custom CPI Label",
        publication_target="Consumer Price Index - Rural, Urban, Combined (All India)",
        publication_keywords="",
    )
    tbl_2 = types.SimpleNamespace(
        table_number="109",
        table_name="My Custom CPI Label",
        publication_target="Consumer Price Index - Rural, Urban, Combined (State-Wise)",
        publication_keywords="",
    )

    sel_1, _ = InteractiveReportViewerAdapter(src, tbl_1, url)._select_matching_report(
        _mock_page_with_listings(listings), tbl_1.publication_target
    )
    sel_2, _ = InteractiveReportViewerAdapter(src, tbl_2, url)._select_matching_report(
        _mock_page_with_listings(listings), tbl_2.publication_target
    )
    assert sel_1 == "Consumer Price Index - Rural, Urban, Combined (All India)"
    assert sel_2 == "Consumer Price Index - Rural, Urban, Combined (State-Wise)"


def test_generic_similarity_rejected_and_ambiguous_tie_requests_review():
    listings = [
        "Diffusion Indices based on CPI data",
        "Consumer Price Index for Agricultural Labourer - Monthly",
        "Consumer Price Index - Rural, Urban, Combined (All India)",
        "Consumer Price Index - Rural, Urban, Combined (State-Wise)",
    ]
    url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages"
    src = types.SimpleNamespace(source_name="RBI DBIE", source_url=url, organization="RBI")

    # Ambiguous target omitting All India vs State-Wise should NOT silently guess
    tbl_ambig = types.SimpleNamespace(
        table_number="109",
        table_name="My Custom Label",
        publication_target="Consumer Price Index - Rural, Urban, Combined",
        publication_keywords="",
    )
    adapter = InteractiveReportViewerAdapter(src, tbl_ambig, url)
    sel, _ = adapter._select_matching_report(_mock_page_with_listings(listings), tbl_ambig.publication_target)
    assert sel is None
    assert len(adapter._ambiguous_candidates) == 2

    # Generic unrelated CPI listings only -> no match
    adapter2 = InteractiveReportViewerAdapter(src, tbl_ambig, url)
    sel_none, _ = adapter2._select_matching_report(
        _mock_page_with_listings([
            "Diffusion Indices based on CPI data",
            "Consumer Price Index for Agricultural Labourer - Monthly",
            "Wholesale Price Index - Monthly Data",
        ]),
        "Consumer Price Index - Rural, Urban, Combined (All India)",
    )
    assert sel_none is None


def test_custom_table_name_does_not_cause_false_candidate_mismatch_during_validation(tmp_path):
    db_file = str(tmp_path / "pub_title.db")
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    all_india_bytes = _make_xlsx(
        "CPI excluding Food and Fuel# - Rural, Urban, Combined (All India)",
        "CPI Core - 2024=100 (All India)",
    )
    expected_sha = hashlib.sha256(all_india_bytes).hexdigest()

    with Session() as s:
        url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages"
        src = Source(source_name="RBI DBIE", publication_name="RBI DBIE", source_url=url, organization="RBI", frequency=UpdateFrequency.MONTHLY, active=True)
        s.add(src)
        s.flush()
        # Custom table_name says Food and Beverages, but authoritative publication_target is All India
        tbl = HBSTable(
            table_number="109",
            table_name="State-wise Average Inflation (CPI) - Food and Beverages",
            source_id=src.id,
            publication_name="Consumer Price Index - Rural, Urban, Combined (All India)",
            publication_target="Consumer Price Index - Rural, Urban, Combined (All India)",
            monitoring_endpoint_url=url,
            frequency=UpdateFrequency.MONTHLY,
            active=True,
        )
        s.add(tbl)
        s.commit()

        meta = PublicationMetadata(
            source_name="HBS-IS Table 109",
            publication_title="Consumer Price Index - Rural, Urban, Combined (All India)",
            publication_url=url,
            document_url=url,
            file_name="RBIB Table No. 19 _ Consumer Price Index (Base 2010=100).xlsx",
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            file_size=len(all_india_bytes),
            http_status=200,
            discovery_method="REPORT_VIEWER",
        )
        two_stage_mock = MagicMock()
        two_stage_mock.access_result = SourceAccessResult(metadata=meta, raw_content=all_india_bytes, access_method_used="REPORT_VIEWER", api_attempted=False, api_succeeded=False)
        two_stage_mock.stage_status = "AUTOMATED_ACQUISITION_SUCCESS"
        two_stage_mock.automated_discovery_status = "SUCCESS"
        two_stage_mock.interactive_browser_status = "SKIPPED"

        svc = MonitorService(session=s)
        with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.get_instance") as m_orch, \
             patch("services.shared_acquisition_service.SharedAcquisitionService.get_cycle_acquisition", return_value=None), \
             patch.object(svc, "_send_notifications_for_result", create=True):
            m_orch.return_value.execute_two_stage_discovery.return_value = two_stage_mock
            res = svc.check_single_hbs_table(tbl.id)

        assert res.status == MonitoringStatus.BASELINE_ESTABLISHED
        s.expire_all()
        assert s.get(HBSTable, tbl.id).current_hash == expected_sha
    engine.dispose()


def test_interactive_fallback_uses_visible_browser_and_publication_title(tmp_path):
    url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages"
    src = Source(source_name="RBI DBIE", publication_name="RBI DBIE", source_url=url, organization="RBI", frequency=UpdateFrequency.MONTHLY, active=True)
    tbl = HBSTable(
        id=109,
        table_number="109",
        table_name="Custom User Label That Must Not Be Used",
        source_id=1,
        publication_name="Consumer Price Index - Rural, Urban, Combined (All India)",
        publication_target="Consumer Price Index - Rural, Urban, Combined (All India)",
        publication_section="Prices & Wages",
        monitoring_endpoint_url=url,
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.MONTHLY,
        active=True,
    )

    all_india_bytes = _make_xlsx(
        "CPI excluding Food and Fuel# - Rural, Urban, Combined (All India)",
        "CPI Core - 2024=100 (All India)",
    )
    sha = hashlib.sha256(all_india_bytes).hexdigest()

    sam_mock = MagicMock()
    sam_mock.access_source.return_value = SourceAccessResult(
        metadata=PublicationMetadata(source_name="RBI DBIE", remarks="DISCOVERY_FAILED"),
        raw_content=None,
        access_method_used="AUTO",
        api_attempted=False,
        api_succeeded=False,
        error_message="Automated discovery failed",
    )

    mgr_mock = MagicMock()
    mgr_mock.auto_discover_and_acquire.return_value = {
        "success": True,
        "status": "SUCCESS",
        "raw_content": all_india_bytes,
        "sha256": sha,
        "detected_format": "XLSX",
        "file_size": len(all_india_bytes),
        "selected_publication": "Consumer Price Index - Rural, Urban, Combined (All India)",
        "selected_candidate": {"title": "Consumer Price Index - Rural, Urban, Combined (All India)", "url": url, "document_url": url},
        "document_url": url,
        "candidates": [{"title": "Consumer Price Index - Rural, Urban, Combined (All India)", "url": url}],
        "diagnostics": [],
    }

    orch = TwoStageDiscoveryOrchestrator()
    with patch("services.interactive_browser_service.InteractiveBrowserManager.get_instance", return_value=mgr_mock):
        res = orch.execute_two_stage_discovery(table=tbl, source=src, previous_metadata=None, source_access_manager=sam_mock)

    call_kw = mgr_mock.auto_discover_and_acquire.call_args.kwargs
    assert call_kw["headless"] is False
    assert call_kw["target_publication"] == "Consumer Price Index - Rural, Urban, Combined (All India)"
    assert call_kw["table_name"] is None
    assert res.access_result.raw_content == all_india_bytes


def test_incorrect_document_rejected_and_preserves_baseline(tmp_path):
    db_file = str(tmp_path / "wrong_doc.db")
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    prev_raw = "e" * 64
    prev_can = "f" * 64
    wrong_bytes = _make_xlsx("Wholesale Price Index - Monthly Data", "WPI Data")

    with Session() as s:
        url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages"
        src = Source(source_name="RBI DBIE", publication_name="RBI DBIE", source_url=url, organization="RBI", frequency=UpdateFrequency.MONTHLY, active=True)
        s.add(src)
        s.flush()
        tbl = HBSTable(
            table_number="109",
            table_name="My Custom Label",
            source_id=src.id,
            publication_name="Consumer Price Index - Rural, Urban, Combined (All India)",
            publication_target="Consumer Price Index - Rural, Urban, Combined (All India)",
            monitoring_endpoint_url=url,
            frequency=UpdateFrequency.MONTHLY,
            active=True,
            current_hash=prev_raw,
            current_content_hash=prev_can,
        )
        s.add(tbl)
        s.commit()

        meta = PublicationMetadata(
            source_name="HBS-IS Table 109",
            publication_title="Wholesale Price Index - Monthly Data",
            publication_url=url,
            document_url=url,
            file_name="wpi.xlsx",
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            file_size=len(wrong_bytes),
            http_status=200,
            discovery_method="REPORT_VIEWER",
        )
        two_stage_mock = MagicMock()
        two_stage_mock.access_result = SourceAccessResult(metadata=meta, raw_content=wrong_bytes, access_method_used="REPORT_VIEWER", api_attempted=False, api_succeeded=False)
        two_stage_mock.stage_status = "AUTOMATED_ACQUISITION_SUCCESS"
        two_stage_mock.automated_discovery_status = "SUCCESS"
        two_stage_mock.interactive_browser_status = "SKIPPED"

        svc = MonitorService(session=s)
        with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.get_instance") as m_orch, \
             patch("services.shared_acquisition_service.SharedAcquisitionService.get_cycle_acquisition", return_value=None), \
             patch.object(svc, "_send_notifications_for_result", create=True):
            m_orch.return_value.execute_two_stage_discovery.return_value = two_stage_mock
            res = svc.check_single_hbs_table(tbl.id)

        assert res.status in (MonitoringStatus.INVALID_ARTIFACT, MonitoringStatus.CANDIDATE_MISMATCH)
        s.expire_all()
        assert s.get(HBSTable, tbl.id).current_hash == prev_raw
        assert s.get(HBSTable, tbl.id).current_content_hash == prev_can
    engine.dispose()
