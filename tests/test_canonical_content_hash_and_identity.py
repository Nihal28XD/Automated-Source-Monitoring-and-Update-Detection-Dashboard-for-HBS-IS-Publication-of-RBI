"""Mandatory regression tests for dual-hash canonical XLSX fingerprinting & RBI CPI identity."""

from __future__ import annotations

import hashlib
import io
import os
import sys
import zipfile
from unittest.mock import MagicMock, patch

import openpyxl
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from database.models import (
    Base,
    HBSTable,
    MonitoringStatus,
    PublicationSnapshot,
    Source,
    UpdateFrequency,
    ValidationEvidence,
)
from scrapers.adapters.report_viewer_adapter import ReportViewerExportHelper
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.excel_diff_service import ExcelDiffService
from services.monitor_service import MonitorService


def _make_cpi_core_xlsx(val: str = "110.08", period_label: str = "NOV-2026") -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "CPI Core - 2024=100 (All India)"
    ws.append(["CPI excluding Food and Fuel# - Rural, Urban, Combined (All India)"])
    ws.append(["Month", "Provisional / Final", "Rural", "Urban", "Combined"])
    ws.append([period_label, "Provisional", float(val), 108.25, 109.16])
    ws.append(["OCT-2026", "Final", 109.85, 108.11, 108.97])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _repack_xlsx_with_different_zip_metadata(xlsx_bytes: bytes, timestamp=(2026, 12, 18, 12, 34, 56)) -> bytes:
    """Repackage XLSX zip with altered ZIP timestamps and docProps/core.xml to simulate SAP WebI export."""
    src_buf = io.BytesIO(xlsx_bytes)
    dst_buf = io.BytesIO()
    with zipfile.ZipFile(src_buf, "r") as zin, zipfile.ZipFile(dst_buf, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "docProps/core.xml":
                data = data.replace(b"openpyxl", b"SAP_BOE_WEBI_" + str(timestamp[5]).encode("ascii"))
            new_info = zipfile.ZipInfo(filename=info.filename, date_time=timestamp)
            zout.writestr(new_info, data)
    return dst_buf.getvalue()


def _setup_db(db_path: str):
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    return engine, Session


def _seed_table(
    session,
    *,
    table_name: str = "Consumer Price Index - Rural, Urban, Combined (All India)",
    publication_target: str = "Consumer Price Index - Rural, Urban, Combined (All India)",
    initial_raw_hash: str | None = None,
    initial_content_hash: str | None = None,
):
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
        table_name=table_name,
        source_id=src.id,
        publication_name=publication_target,
        publication_target=publication_target,
        publication_section="Prices & Wages",
        monitoring_endpoint_url=src.source_url,
        frequency=UpdateFrequency.MONTHLY,
        active=True,
    )
    if initial_raw_hash:
        tbl.current_hash = initial_raw_hash
        tbl.current_content_hash = initial_content_hash
        tbl.last_check_status = "BASELINE_ESTABLISHED"
    session.add(tbl)
    session.flush()

    if initial_raw_hash:
        snap = PublicationSnapshot(
            hbs_table_id=tbl.id,
            publication_label=publication_target,
            publication_period="NOV-2026",
            document_url=src.source_url,
            document_type="XLSX",
            file_size=7069,
            sha256=initial_raw_hash,
            content_hash=initial_content_hash,
            acquisition_method="REPORT_VIEWER",
            is_current=True,
        )
        session.add(snap)

    session.commit()
    return src, tbl


def _run_check(
    session,
    tbl_id: int,
    raw_bytes: bytes | None,
    *,
    remarks: str | None = None,
    error_message: str | None = None,
    file_name: str = "RBIB Table No. 19 _ Consumer Price Index (Base 2010=100).xlsx",
):
    tbl = session.get(HBSTable, tbl_id)
    meta = PublicationMetadata(
        source_name=f"HBS-IS Table {tbl.table_number}",
        publication_title="Consumer Price Index - Rural, Urban, Combined (All India)",
        publication_url=tbl.monitoring_endpoint_url,
        document_url=tbl.monitoring_endpoint_url,
        file_name=file_name,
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
        error_message=error_message,
    )
    two_stage_mock = MagicMock()
    two_stage_mock.access_result = access_res
    two_stage_mock.stage_status = "AUTOMATED_ACQUISITION_SUCCESS" if raw_bytes else "AUTOMATED_ACQUISITION_FAILED"
    two_stage_mock.automated_discovery_status = "SUCCESS" if raw_bytes else "FAILED"
    two_stage_mock.interactive_browser_status = "SKIPPED"

    svc = MonitorService(session=session)
    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.get_instance") as m_orch, \
         patch("services.shared_acquisition_service.SharedAcquisitionService.get_cycle_acquisition", return_value=None), \
         patch.object(svc, "_send_notifications_for_result", create=True):
        m_orch.return_value.execute_two_stage_discovery.return_value = two_stage_mock
        return svc.check_single_hbs_table(tbl.id)


def test_a_and_i_identical_logical_content_different_zip_metadata_no_new_data(tmp_path):
    db_file = str(tmp_path / "test_a.db")
    _, Session = _setup_db(db_file)
    b1 = _make_cpi_core_xlsx("110.08")
    b2 = _repack_xlsx_with_different_zip_metadata(b1, timestamp=(2026, 12, 18, 14, 15, 22))
    assert hashlib.sha256(b1).hexdigest() != hashlib.sha256(b2).hexdigest()
    assert ExcelDiffService.compute_canonical_content_hash(b1) == ExcelDiffService.compute_canonical_content_hash(b2)

    with Session() as s:
        _, tbl = _seed_table(s)
        r1 = _run_check(s, tbl.id, b1)
        assert r1.status == MonitoringStatus.BASELINE_ESTABLISHED
        r2 = _run_check(s, tbl.id, b2)
        assert r2.status == MonitoringStatus.NO_NEW_DATA
        s.expire_all()
        ev = s.scalars(select(ValidationEvidence).where(ValidationEvidence.hbs_table_id == tbl.id).order_by(ValidationEvidence.id.desc())).first()
        assert ev.canonical_content_hash is not None
        assert ev.final_decision == "NO_NEW_DATA"


def test_b_and_j_meaningful_cell_or_period_change_detected(tmp_path):
    db_file = str(tmp_path / "test_b.db")
    _, Session = _setup_db(db_file)
    b1 = _make_cpi_core_xlsx("110.08", period_label="NOV-2026")
    b2 = _make_cpi_core_xlsx("110.09", period_label="NOV-2026")
    b3 = _make_cpi_core_xlsx("110.09", period_label="DEC-2026")
    assert ExcelDiffService.compute_canonical_content_hash(b1) != ExcelDiffService.compute_canonical_content_hash(b2)
    assert ExcelDiffService.compute_canonical_content_hash(b2) != ExcelDiffService.compute_canonical_content_hash(b3)

    with Session() as s:
        _, tbl = _seed_table(s)
        assert _run_check(s, tbl.id, b1).status == MonitoringStatus.BASELINE_ESTABLISHED
        assert _run_check(s, tbl.id, b2).status == MonitoringStatus.NEW_DATA_DETECTED
        assert _run_check(s, tbl.id, b3).status == MonitoringStatus.NEW_DATA_DETECTED


def test_c_same_workbook_after_backend_restart_no_new_data(tmp_path):
    db_file = str(tmp_path / "test_c.db")
    b1 = _make_cpi_core_xlsx("110.08")
    b2 = _repack_xlsx_with_different_zip_metadata(b1, timestamp=(2026, 12, 18, 16, 0, 1))

    e1, S1 = _setup_db(db_file)
    with S1() as s1:
        _, tbl = _seed_table(s1)
        tbl_id = tbl.id
        assert _run_check(s1, tbl_id, b1).status == MonitoringStatus.BASELINE_ESTABLISHED
    e1.dispose()

    e2, S2 = _setup_db(db_file)
    with S2() as s2:
        assert _run_check(s2, tbl_id, b2).status == MonitoringStatus.NO_NEW_DATA
    e2.dispose()


def test_d_incorrect_cpi_series_classified_as_candidate_mismatch(tmp_path):
    db_file = str(tmp_path / "test_d.db")
    _, Session = _setup_db(db_file)
    prev_raw = "a" * 64
    prev_can = "b" * 64
    core_xlsx = _make_cpi_core_xlsx("110.08")
    with Session() as s:
        _, tbl = _seed_table(
            s,
            table_name="Custom User Label",
            publication_target="Consumer Price Index - Food and Beverages (State-Wise)",
            initial_raw_hash=prev_raw,
            initial_content_hash=prev_can,
        )
        res = _run_check(s, tbl.id, core_xlsx)
        assert res.status == MonitoringStatus.CANDIDATE_MISMATCH
        s.expire_all()
        tbl_after = s.get(HBSTable, tbl.id)
        assert tbl_after.current_hash == prev_raw
        assert tbl_after.current_content_hash == prev_can


def test_e_zero_byte_download_invalid_artifact(tmp_path):
    db_file = str(tmp_path / "test_e.db")
    _, Session = _setup_db(db_file)
    prev_raw = "a" * 64
    with Session() as s:
        _, tbl = _seed_table(s, initial_raw_hash=prev_raw, initial_content_hash="b" * 64)
        res = _run_check(s, tbl.id, b"")
        assert res.status == MonitoringStatus.INVALID_ARTIFACT
        s.expire_all()
        assert s.get(HBSTable, tbl.id).current_hash == prev_raw


def test_f_incomplete_download_rejected_and_preserves_baseline(tmp_path):
    db_file = str(tmp_path / "test_f.db")
    _, Session = _setup_db(db_file)
    prev_raw = "a" * 64
    b1 = _make_cpi_core_xlsx("110.08")
    truncated = b1[:256]
    with Session() as s:
        _, tbl = _seed_table(s, initial_raw_hash=prev_raw, initial_content_hash="b" * 64)
        res = _run_check(s, tbl.id, truncated)
        assert res.status in (MonitoringStatus.INVALID_ARTIFACT, MonitoringStatus.DOWNLOAD_FAILED)
        s.expire_all()
        assert s.get(HBSTable, tbl.id).current_hash == prev_raw


def test_g_viewer_export_control_not_ready(tmp_path):
    db_file = str(tmp_path / "test_g.db")
    _, Session = _setup_db(db_file)
    prev_raw = "a" * 64
    with Session() as s:
        _, tbl = _seed_table(s, initial_raw_hash=prev_raw, initial_content_hash="b" * 64)
        res = _run_check(s, tbl.id, b"", remarks="EXPORT_CONTROL_NOT_READY: Export button disabled", error_message="EXPORT_CONTROL_NOT_READY")
        assert res.status in (MonitoringStatus.EXPORT_CONTROL_NOT_READY, MonitoringStatus.VIEWER_NOT_READY)
        s.expire_all()
        assert s.get(HBSTable, tbl.id).current_hash == prev_raw


def test_h_captured_export_persists_both_hashes_and_evidence(tmp_path):
    db_file = str(tmp_path / "test_h.db")
    _, Session = _setup_db(db_file)
    b1 = _make_cpi_core_xlsx("110.08")
    raw_sha = hashlib.sha256(b1).hexdigest()
    can_sha = ExcelDiffService.compute_canonical_content_hash(b1)

    with Session() as s:
        _, tbl = _seed_table(s)
        res = _run_check(s, tbl.id, b1)
        assert res.status == MonitoringStatus.BASELINE_ESTABLISHED
        s.expire_all()
        tbl_after = s.get(HBSTable, tbl.id)
        snap = s.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).first()
        ev = s.scalars(select(ValidationEvidence).where(ValidationEvidence.hbs_table_id == tbl.id).order_by(ValidationEvidence.id.desc())).first()
        assert tbl_after.current_hash == raw_sha
        assert tbl_after.current_content_hash == can_sha
        assert snap.sha256 == raw_sha
        assert snap.content_hash == can_sha
        assert ev.sha256 == raw_sha
        assert ev.canonical_content_hash == can_sha
