"""End-to-end regression tests for RBI CPI All India discovery, multi-sheet validation, and change detection."""

from __future__ import annotations

import hashlib
import io
import os
import sys
import types
import zipfile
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
    PublicationSnapshot,
    Source,
    UpdateFrequency,
)
from scrapers.adapters.report_viewer_adapter import InteractiveReportViewerAdapter
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.artifact_validation_service import ArtifactValidationService
from services.monitor_service import MonitorService


def _make_all_india_workbook(
    *,
    val: float = 110.08,
    period: str = "NOV-2026",
    include_second_sheet: bool = True,
) -> bytes:
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "CPI Core - 2024=100 (All India)"
    ws1.append(["CPI excluding Food and Fuel# - Rural, Urban, Combined (All India)"])
    ws1.append(["Month", "Provisional / Final", "Rural", "Urban", "Combined"])
    ws1.append([period, "Provisional", val, 108.25, 109.16])
    ws1.append(["OCT-2026", "Final", 109.85, 108.11, 108.97])

    if include_second_sheet:
        ws2 = wb.create_sheet("CPI General - 2024=100")
        ws2.append(["Consumer Price Index - Rural, Urban, Combined (All India)"])
        ws2.append(["Month", "Rural", "Urban", "Combined"])
        ws2.append([period, 112.40, 110.15, 111.30])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _repack_zip_metadata(xlsx_bytes: bytes) -> bytes:
    src = io.BytesIO(xlsx_bytes)
    dst = io.BytesIO()
    with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "docProps/core.xml":
                data = data.replace(b"openpyxl", b"SAP_BOE_WEBI_77")
            ni = zipfile.ZipInfo(filename=info.filename, date_time=(2026, 12, 18, 22, 10, 5))
            zout.writestr(ni, data)
    return dst.getvalue()


def _setup_db(db_path: str):
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine)


def _seed_table(session):
    url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages"
    src = Source(source_name="RBI DBIE", publication_name="RBI DBIE", source_url=url, organization="RBI", frequency=UpdateFrequency.MONTHLY, active=True)
    session.add(src)
    session.flush()
    tbl = HBSTable(
        table_number="109",
        table_name="User Custom Table Label",
        source_id=src.id,
        publication_name="Consumer Price Index - Rural, Urban, Combined (All India)",
        publication_target="Consumer Price Index - Rural, Urban, Combined (All India)",
        publication_section="Prices & Wages",
        monitoring_endpoint_url=url,
        access_method=AccessMethod.AUTO,
        frequency=UpdateFrequency.MONTHLY,
        active=True,
    )
    session.add(tbl)
    session.commit()
    return tbl.id


def _run_check(session, tbl_id: int, raw_bytes: bytes | None, *, remarks: str | None = None):
    tbl = session.get(HBSTable, tbl_id)
    meta = PublicationMetadata(
        source_name="HBS-IS Table 109",
        publication_title="Consumer Price Index - Rural, Urban, Combined (All India)",
        publication_url=tbl.monitoring_endpoint_url,
        document_url=tbl.monitoring_endpoint_url,
        file_name="RBIB Table No. 19 _ Consumer Price Index (Base 2010=100).xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        file_size=len(raw_bytes) if raw_bytes is not None else 0,
        http_status=200,
        discovery_method="REPORT_VIEWER",
        remarks=remarks,
    )
    access_res = SourceAccessResult(
        metadata=meta,
        raw_content=raw_bytes,
        access_method_used="REPORT_VIEWER",
        api_attempted=False,
        api_succeeded=False,
    )
    two_stage_mock = MagicMock()
    two_stage_mock.access_result = access_res
    two_stage_mock.stage_status = "AUTOMATED_ACQUISITION_SUCCESS" if raw_bytes else "NO_RELEVANT_PUBLICATION"
    two_stage_mock.automated_discovery_status = "SUCCESS" if raw_bytes else "FAILED"
    two_stage_mock.interactive_browser_status = "SKIPPED"

    svc = MonitorService(session=session)
    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.get_instance") as m_orch, \
         patch("services.shared_acquisition_service.SharedAcquisitionService.get_cycle_acquisition", return_value=None), \
         patch.object(svc, "_send_notifications_for_result", create=True):
        m_orch.return_value.execute_two_stage_discovery.return_value = two_stage_mock
        return svc.check_single_hbs_table(tbl.id)


def test_1_to_3_all_india_discovered_and_core_does_not_reject_workbook():
    url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages"
    src = types.SimpleNamespace(source_name="RBI DBIE", source_url=url, organization="RBI")
    tbl = types.SimpleNamespace(
        table_number="109",
        table_name="User Custom Table Label",
        publication_target="Consumer Price Index - Rural, Urban, Combined (All India)",
        publication_keywords="",
    )
    page = MagicMock()
    page.is_closed.return_value = False
    page.url = url
    page.locator.return_value.count.return_value = 0
    page.eval_on_selector_all.return_value = [
        {"text": "Consumer Price Index - Rural, Urban, Combined (All India)", "tag": "A", "cells": []},
        {"text": "Consumer Price Index - Rural, Urban, Combined (State-Wise)", "tag": "A", "cells": []},
    ]
    sel, _ = InteractiveReportViewerAdapter(src, tbl, url)._select_matching_report(page, tbl.publication_target)
    assert sel == "Consumer Price Index - Rural, Urban, Combined (All India)"

    # Both single-sheet (CPI Core) and multi-sheet (CPI Core + CPI General) validate cleanly
    for multi in (False, True):
        b = _make_all_india_workbook(include_second_sheet=multi)
        iv = ArtifactValidationService.verify_acquisition_integrity(
            b,
            filename="RBIB Table No. 19 _ Consumer Price Index (Base 2010=100).xlsx",
            expected_title="Consumer Price Index - Rural, Urban, Combined (All India)",
            candidate_title=sel,
        )
        assert iv.verification_status == "VALIDATED"
        assert "Rural" in iv.evidence["relevant_headers"]
        assert "Combined" in iv.evidence["relevant_headers"]


def test_4_to_8_periods_values_unchanged_and_missing_candidate_failure(tmp_path):
    db_file = str(tmp_path / "all_india_e2e.db")
    e, Session = _setup_db(db_file)
    b1 = _make_all_india_workbook(val=110.08, period="NOV-2026")
    b1_repacked = _repack_zip_metadata(b1)
    b2_new_period = _make_all_india_workbook(val=110.08, period="DEC-2026")
    b3_new_val = _make_all_india_workbook(val=111.50, period="DEC-2026")

    with Session() as s:
        tbl_id = _seed_table(s)
        # Baseline
        assert _run_check(s, tbl_id, b1).status == MonitoringStatus.BASELINE_ESTABLISHED
        # Unchanged data (different ZIP metadata) -> NO_NEW_DATA
        assert _run_check(s, tbl_id, b1_repacked).status == MonitoringStatus.NO_NEW_DATA
        # Newly released reporting period -> NEW_DATA_DETECTED
        assert _run_check(s, tbl_id, b2_new_period).status == MonitoringStatus.NEW_DATA_DETECTED
        # Changed value -> NEW_DATA_DETECTED
        assert _run_check(s, tbl_id, b3_new_val).status == MonitoringStatus.NEW_DATA_DETECTED

        s.expire_all()
        raw_before = s.get(HBSTable, tbl_id).current_hash
        can_before = s.get(HBSTable, tbl_id).current_content_hash

        # Missing export candidates -> DISCOVERY_FAILED, NOT NO_NEW_DATA, baseline preserved
        r_fail = _run_check(s, tbl_id, None, remarks="No relevant publication candidate found")
        assert r_fail.status == MonitoringStatus.DISCOVERY_FAILED
        # Even if remarks contain NEEDS_REVIEW from an earlier stage, raw_content=None must NEVER be NEEDS_REVIEW
        r_no_links = _run_check(
            s,
            tbl_id,
            None,
            remarks="Stage 1 failed (NEEDS_REVIEW); Stage 2 failed (No downloadable publication links or candidate documents discovered on page.)",
        )
        assert r_no_links.status == MonitoringStatus.DISCOVERY_FAILED
        s.expire_all()
        assert s.get(HBSTable, tbl_id).current_hash == raw_before
        assert s.get(HBSTable, tbl_id).current_content_hash == can_before
    e.dispose()
