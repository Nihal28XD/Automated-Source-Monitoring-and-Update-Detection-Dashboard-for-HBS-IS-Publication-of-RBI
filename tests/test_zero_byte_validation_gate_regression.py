"""Mandatory regression tests for strict pre-baseline validation gate & RBI DBIE acquisition."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
from unittest.mock import MagicMock, patch

import openpyxl
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from database.models import (
    Base,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationSnapshot,
    Source,
    UpdateFrequency,
    ValidationEvidence,
)
from scrapers.adapters.report_viewer_adapter import ReportViewerExportHelper
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.monitor_service import MonitorService


def _make_cpi_xlsx_bytes(val: str = "110.08") -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "CPI Core - 2024=100 (All India)"
    ws.append(["CPI excluding Food and Fuel# - Rural, Urban, Combined (All India)"])
    ws.append(["Month", "Provisional / Final", "Rural", "Urban", "Combined"])
    ws.append(["NOV-2026", "Provisional", val, "108.25", "109.16"])
    ws.append(["OCT-2026", "Final", "109.85", "108.11", "108.97"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _setup_db(db_path: str):
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    return engine, Session


def _seed_cpi_table(session, initial_hash: str | None = None):
    src = Source(
        source_name="RBI DBIE",
        publication_name="RBI DBIE",
        source_url="https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages",
        organization="RBI",
        frequency=UpdateFrequency.MONTHLY,
        active=True,
    )
    session.add(src)
    session.flush()

    tbl = HBSTable(
        table_number="19",
        table_name="Consumer Price Index - Rural, Urban, Combined (All India)",
        source_id=src.id,
        publication_name="Consumer Price Index - Rural, Urban, Combined (All India)",
        publication_target="Consumer Price Index - Rural, Urban, Combined (All India)",
        publication_section="Prices & Wages",
        monitoring_endpoint_url=src.source_url,
        frequency=UpdateFrequency.MONTHLY,
        active=True,
    )
    if initial_hash:
        tbl.current_hash = initial_hash
        tbl.last_check_status = "BASELINE_ESTABLISHED"
    session.add(tbl)
    session.flush()

    if initial_hash:
        snap = PublicationSnapshot(
            hbs_table_id=tbl.id,
            publication_label="Consumer Price Index - Rural, Urban, Combined (All India)",
            publication_period="OCT-2026",
            document_url=src.source_url,
            document_type="XLSX",
            file_size=7068,
            sha256=initial_hash,
            acquisition_method="REPORT_VIEWER",
            is_current=True,
        )
        session.add(snap)

    session.commit()
    return src, tbl


def _run_check(session, tbl_id: int, raw_bytes: bytes | None, *, remarks: str | None = None, file_hash: str | None = None, file_name: str = "RBIB Table No. 19 _ Consumer Price Index (Base 2010=100).xlsx", content_type: str | None = None, http_status: int = 200, error_message: str | None = None):
    tbl = session.get(HBSTable, tbl_id)
    src = session.get(Source, tbl.source_id)

    meta = PublicationMetadata(
        source_name=f"HBS-IS Table {tbl.table_number}",
        publication_title="Consumer Price Index - Rural, Urban, Combined (All India)",
        publication_url=tbl.monitoring_endpoint_url,
        document_url=tbl.monitoring_endpoint_url,
        file_name=file_name,
        content_type=content_type,
        file_size=len(raw_bytes) if raw_bytes is not None else 0,
        file_hash=file_hash,
        http_status=http_status,
        discovery_method="REPORT_VIEWER",
        remarks=remarks,
    )
    access_res = SourceAccessResult(
        metadata=meta,
        raw_content=raw_bytes,
        access_method_used="REPORT_VIEWER",
        api_attempted=False,
        api_succeeded=False,
        error_message=error_message,
    )
    two_stage_mock = MagicMock()
    two_stage_mock.access_result = access_res
    two_stage_mock.stage_status = "AUTOMATED_ACQUISITION_SUCCESS" if raw_bytes else "AUTOMATED_ACQUISITION_FAILED"
    two_stage_mock.automated_discovery_status = "SUCCESS" if raw_bytes else "FAILED"
    two_stage_mock.interactive_browser_status = "SKIPPED"

    svc = MonitorService(session=session)
    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.get_instance") as m_orch, \
         patch.object(svc, "_send_notifications_for_result", create=True):
        m_orch.return_value.execute_two_stage_discovery.return_value = two_stage_mock
        return svc.check_single_hbs_table(tbl.id)


def test_a_zero_byte_artifact_rejected_and_baseline_preserved(tmp_path):
    db_file = str(tmp_path / "test_a.db")
    _, Session = _setup_db(db_file)
    prev_hash = "e231151e2792b6cb226c0997d1ce66c4c22e7e79026030187a08382c6802ecc0"
    with Session() as s:
        _, tbl = _seed_cpi_table(s, initial_hash=prev_hash)
        res = _run_check(s, tbl.id, b"", file_hash=hashlib.sha256(b"").hexdigest())
        assert res.status == MonitoringStatus.INVALID_ARTIFACT
        s.expire_all()
        tbl_after = s.get(HBSTable, tbl.id)
        snap = s.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).first()
        ev = s.scalars(select(ValidationEvidence).where(ValidationEvidence.hbs_table_id == tbl.id).order_by(ValidationEvidence.id.desc())).first()
        assert tbl_after.current_hash == prev_hash
        assert snap.sha256 == prev_hash
        assert ev.file_size == 0
        assert ev.sha256 is None
        assert ev.final_decision == "INVALID_ARTIFACT"


def test_b_unknown_format_artifact_rejected_and_baseline_preserved(tmp_path):
    db_file = str(tmp_path / "test_b.db")
    _, Session = _setup_db(db_file)
    prev_hash = "e231151e2792b6cb226c0997d1ce66c4c22e7e79026030187a08382c6802ecc0"
    with Session() as s:
        _, tbl = _seed_cpi_table(s, initial_hash=prev_hash)
        res = _run_check(s, tbl.id, b"\x00\x01\x02\x03RANDOM_GARBAGE_BYTES")
        assert res.status == MonitoringStatus.INVALID_ARTIFACT
        s.expire_all()
        tbl_after = s.get(HBSTable, tbl.id)
        ev = s.scalars(select(ValidationEvidence).where(ValidationEvidence.hbs_table_id == tbl.id).order_by(ValidationEvidence.id.desc())).first()
        assert tbl_after.current_hash == prev_hash
        assert ev.sha256 is None
        assert ev.final_decision == "INVALID_ARTIFACT"


def test_c_invalid_xlsx_workbook_validation_fails(tmp_path):
    db_file = str(tmp_path / "test_c.db")
    _, Session = _setup_db(db_file)
    prev_hash = "e231151e2792b6cb226c0997d1ce66c4c22e7e79026030187a08382c6802ecc0"
    corrupt_xlsx = b"PK\x03\x04CORRUPT_ZIP_PAYLOAD_NOT_A_REAL_XLSX"
    with Session() as s:
        _, tbl = _seed_cpi_table(s, initial_hash=prev_hash)
        res = _run_check(s, tbl.id, corrupt_xlsx)
        assert res.status == MonitoringStatus.INVALID_ARTIFACT
        s.expire_all()
        assert s.get(HBSTable, tbl.id).current_hash == prev_hash


def test_d_valid_xlsx_changed_content_updates_baseline_transactionally(tmp_path):
    db_file = str(tmp_path / "test_d.db")
    _, Session = _setup_db(db_file)
    prev_hash = "e231151e2792b6cb226c0997d1ce66c4c22e7e79026030187a08382c6802ecc0"
    xlsx_bytes = _make_cpi_xlsx_bytes("111.50")
    expected_sha = hashlib.sha256(xlsx_bytes).hexdigest()
    with Session() as s:
        _, tbl = _seed_cpi_table(s, initial_hash=prev_hash)
        res = _run_check(s, tbl.id, xlsx_bytes, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        assert res.status == MonitoringStatus.NEW_DATA_DETECTED
        s.expire_all()
        tbl_after = s.get(HBSTable, tbl.id)
        snap = s.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).first()
        ev = s.scalars(select(ValidationEvidence).where(ValidationEvidence.hbs_table_id == tbl.id).order_by(ValidationEvidence.id.desc())).first()
        assert tbl_after.current_hash == expected_sha
        assert snap.sha256 == expected_sha
        assert ev.file_size == len(xlsx_bytes)
        assert ev.detected_format == "XLSX"
        assert ev.sha256 == expected_sha
        assert json.loads(ev.worksheet_names_or_page_info_json).get("sheets") == ["CPI Core - 2024=100 (All India)"]


def test_e_valid_xlsx_identical_content_reports_no_new_data(tmp_path):
    db_file = str(tmp_path / "test_e.db")
    _, Session = _setup_db(db_file)
    xlsx_bytes = _make_cpi_xlsx_bytes("110.08")
    expected_sha = hashlib.sha256(xlsx_bytes).hexdigest()
    with Session() as s:
        _, tbl = _seed_cpi_table(s, initial_hash=expected_sha)
        res = _run_check(s, tbl.id, xlsx_bytes, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        assert res.status == MonitoringStatus.NO_NEW_DATA
        s.expire_all()
        snaps = s.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).all()
        assert len(snaps) == 1
        assert snaps[0].sha256 == expected_sha


def test_f_rbi_viewer_export_failure_classifies_properly_and_preserves_baseline(tmp_path):
    db_file = str(tmp_path / "test_f.db")
    _, Session = _setup_db(db_file)
    prev_hash = "e231151e2792b6cb226c0997d1ce66c4c22e7e79026030187a08382c6802ecc0"
    with Session() as s:
        _, tbl = _seed_cpi_table(s, initial_hash=prev_hash)
        res1 = _run_check(s, tbl.id, b"", remarks="EXPORT_CONTROL_NOT_READY: Viewer export button disabled", error_message="EXPORT_CONTROL_NOT_READY")
        assert res1.status == MonitoringStatus.EXPORT_CONTROL_NOT_READY
        res2 = _run_check(s, tbl.id, b"", remarks="DOWNLOAD_FAILED: Timeout waiting for download", error_message="DOWNLOAD_FAILED")
        assert res2.status == MonitoringStatus.DOWNLOAD_FAILED
        s.expire_all()
        assert s.get(HBSTable, tbl.id).current_hash == prev_hash
        evs = s.scalars(select(ValidationEvidence).where(ValidationEvidence.hbs_table_id == tbl.id)).all()
        assert all(ev.sha256 is None for ev in evs)


def test_g_actual_report_viewer_export_capture_validates_and_persists(tmp_path):
    db_file = str(tmp_path / "test_g.db")
    _, Session = _setup_db(db_file)
    xlsx_bytes = _make_cpi_xlsx_bytes("112.00")
    expected_sha = hashlib.sha256(xlsx_bytes).hexdigest()

    fake_dl = MagicMock()
    fake_dl.suggested_filename = "RBIB Table No. 19 _ Consumer Price Index (Base 2010=100).xlsx"
    fake_dl.url = "https://data.rbi.org.in/BOE/export.xlsx"
    def _save_as(path):
        with open(path, "wb") as fh:
            fh.write(xlsx_bytes)
    fake_dl.save_as.side_effect = _save_as

    fake_dl_ctx = MagicMock()
    fake_dl_ctx.__enter__.return_value = MagicMock(value=fake_dl)
    fake_dl_ctx.__exit__.return_value = False

    fake_btn = MagicMock()
    fake_btn.is_visible.return_value = True
    fake_btn.is_enabled.return_value = True

    fake_frame = MagicMock()
    fake_frame.locator.return_value.first = fake_btn
    fake_frame.evaluate.return_value = {"tag": "BUTTON", "title": "Export", "aria": "Export", "text": "Export", "selector": '[title="Export"]'}

    fake_page = MagicMock()
    fake_page.expect_download.return_value = fake_dl_ctx

    cap = ReportViewerExportHelper.execute_export_and_capture(fake_page, fake_frame, preferred_format="XLSX")
    assert cap["success"] is True
    assert cap["file_size"] == len(xlsx_bytes)
    assert cap["sha256"] == expected_sha
    assert cap["artifact_type"] == "XLSX"
    assert "spreadsheetml" in cap["content_type"]

    with Session() as s:
        _, tbl = _seed_cpi_table(s, initial_hash=None)
        res = _run_check(s, tbl.id, cap["raw_bytes"], content_type=cap["content_type"], file_name=cap["filename"])
        assert res.status == MonitoringStatus.BASELINE_ESTABLISHED
        s.expire_all()
        assert s.get(HBSTable, tbl.id).current_hash == expected_sha


def test_h_backend_restart_between_runs_reports_no_new_data(tmp_path):
    db_file = str(tmp_path / "test_h.db")
    xlsx_bytes = _make_cpi_xlsx_bytes("110.08")
    expected_sha = hashlib.sha256(xlsx_bytes).hexdigest()

    engine1, Session1 = _setup_db(db_file)
    with Session1() as s1:
        _, tbl = _seed_cpi_table(s1, initial_hash=None)
        tbl_id = tbl.id
        res1 = _run_check(s1, tbl_id, xlsx_bytes, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        assert res1.status == MonitoringStatus.BASELINE_ESTABLISHED
    engine1.dispose()

    # Simulate fresh process / backend restart with new SQLAlchemy engine & session
    engine2, Session2 = _setup_db(db_file)
    with Session2() as s2:
        res2 = _run_check(s2, tbl_id, xlsx_bytes, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        assert res2.status == MonitoringStatus.NO_NEW_DATA
        s2.expire_all()
        assert s2.get(HBSTable, tbl_id).current_hash == expected_sha
    engine2.dispose()
