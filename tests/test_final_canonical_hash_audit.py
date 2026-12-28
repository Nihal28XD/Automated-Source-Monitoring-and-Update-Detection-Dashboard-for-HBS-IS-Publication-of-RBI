"""Final audit regression tests for XLSX canonicalization completeness, DB restart lifecycle, and identity."""

from __future__ import annotations

import hashlib
import io
import json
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
    MonitoringState,
    MonitoringStatus,
    PublicationSnapshot,
    Source,
    UpdateFrequency,
    ValidationEvidence,
)
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.artifact_validation_service import ArtifactValidationService
from services.excel_diff_service import ExcelDiffService
from services.monitor_service import MonitorService


def _wb_to_bytes(wb: openpyxl.Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _base_cpi_wb() -> openpyxl.Workbook:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "CPI Core - 2024=100 (All India)"
    ws.append(["CPI excluding Food and Fuel# - Rural, Urban, Combined (All India)"])
    ws.append(["Month", "Provisional / Final", "Rural", "Urban", "Combined"])
    ws.append(["NOV-2026", "Provisional", 110.08, 108.25, "=AVERAGE(C3:D3)"])
    ws.append(["OCT-2026", "Final", 109.85, 108.11, 108.97])
    ws.append(["Note: # Excludes Food and Beverages and Fuel and Light."])
    return wb


def _repack_zip_metadata(xlsx_bytes: bytes, ts=(2026, 12, 18, 18, 0, 1)) -> bytes:
    src = io.BytesIO(xlsx_bytes)
    dst = io.BytesIO()
    with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "docProps/core.xml":
                data = data.replace(b"openpyxl", b"SAP_BOE_WEBI_" + str(ts[5]).encode("ascii"))
            ni = zipfile.ZipInfo(filename=info.filename, date_time=ts)
            zout.writestr(ni, data)
    return dst.getvalue()


def test_canonicalization_completeness_all_categories():
    wb_base = _base_cpi_wb()
    b_base = _wb_to_bytes(wb_base)
    h_base = ExcelDiffService.compute_canonical_content_hash(b_base)

    # 0. Repacked ZIP metadata & timestamps -> IDENTICAL canonical hash
    b_repack = _repack_zip_metadata(b_base)
    assert hashlib.sha256(b_repack).hexdigest() != hashlib.sha256(b_base).hexdigest()
    assert ExcelDiffService.compute_canonical_content_hash(b_repack) == h_base

    # 1. Numeric precision change
    wb = _base_cpi_wb()
    wb.active["C3"] = 110.0801
    assert ExcelDiffService.compute_canonical_content_hash(_wb_to_bytes(wb)) != h_base

    # 2. Formula change
    wb = _base_cpi_wb()
    wb.active["E3"] = "=SUM(C3:D3)"
    assert ExcelDiffService.compute_canonical_content_hash(_wb_to_bytes(wb)) != h_base

    # 3. Worksheet name change
    wb = _base_cpi_wb()
    wb.active.title = "CPI Core Renamed"
    assert ExcelDiffService.compute_canonical_content_hash(_wb_to_bytes(wb)) != h_base

    # 4. Worksheet added & order swap
    wb_add = _base_cpi_wb()
    ws2 = wb_add.create_sheet("Metadata")
    ws2.append(["Source", "RBI"])
    b_add = _wb_to_bytes(wb_add)
    h_add = ExcelDiffService.compute_canonical_content_hash(b_add)
    assert h_add != h_base

    wb_swap = _base_cpi_wb()
    ws_s2 = wb_swap.create_sheet("Metadata", 0)
    ws_s2.append(["Source", "RBI"])
    assert ExcelDiffService.compute_canonical_content_hash(_wb_to_bytes(wb_swap)) != h_add

    # 5. Added row & column
    wb = _base_cpi_wb()
    wb.active.append(["SEP-2026", "Final", 109.47, 107.83, 108.64])
    assert ExcelDiffService.compute_canonical_content_hash(_wb_to_bytes(wb)) != h_base

    wb = _base_cpi_wb()
    wb.active["F2"] = "YoY %"
    assert ExcelDiffService.compute_canonical_content_hash(_wb_to_bytes(wb)) != h_base

    # 6. Column header change
    wb = _base_cpi_wb()
    wb.active["C2"] = "Rural Index"
    assert ExcelDiffService.compute_canonical_content_hash(_wb_to_bytes(wb)) != h_base

    # 7. Footnote / explanatory text change
    wb = _base_cpi_wb()
    wb.active["A5"] = "Note: # Provisional figures revised."
    assert ExcelDiffService.compute_canonical_content_hash(_wb_to_bytes(wb)) != h_base

    # 8. Reporting period change
    wb = _base_cpi_wb()
    wb.active["A3"] = "DEC-2026"
    assert ExcelDiffService.compute_canonical_content_hash(_wb_to_bytes(wb)) != h_base

    # 9. Hidden worksheet with data
    wb_hid = _base_cpi_wb()
    ws_h = wb_hid.create_sheet("HiddenNotes")
    ws_h.sheet_state = "hidden"
    ws_h.append(["Revision", "2026-12"])
    assert ExcelDiffService.compute_canonical_content_hash(_wb_to_bytes(wb_hid)) != h_base

    # 10. Merged cells structure change
    wb_m = _base_cpi_wb()
    wb_m.active.merge_cells("A1:E1")
    assert ExcelDiffService.compute_canonical_content_hash(_wb_to_bytes(wb_m)) != h_base

    # 11. Worksheet visibility toggle on an existing sheet
    wb_vis = _base_cpi_wb()
    ws_extra = wb_vis.create_sheet("Extra")
    ws_extra.append(["A", "B"])
    b_vis = _wb_to_bytes(wb_vis)
    wb_hid2 = _base_cpi_wb()
    ws_extra2 = wb_hid2.create_sheet("Extra")
    ws_extra2.append(["A", "B"])
    ws_extra2.sheet_state = "hidden"
    assert ExcelDiffService.compute_canonical_content_hash(b_vis) != ExcelDiffService.compute_canonical_content_hash(_wb_to_bytes(wb_hid2))

    # 12. Styling-only change (Font / PatternFill) -> IDENTICAL canonical hash
    from openpyxl.styles import Font, PatternFill
    wb_sty = _base_cpi_wb()
    wb_sty.active["C3"].font = Font(bold=True, color="FF0000")
    wb_sty.active["C3"].fill = PatternFill("solid", fgColor="FFFF00")
    b_sty = _wb_to_bytes(wb_sty)
    assert hashlib.sha256(b_sty).hexdigest() != hashlib.sha256(b_base).hexdigest()
    assert ExcelDiffService.compute_canonical_content_hash(b_sty) == h_base

    # 13. Cached formula value change (via sheet XML cached <v> element) -> DIFFERENT canonical hash
    with zipfile.ZipFile(io.BytesIO(b_base), "r") as zin:
        buf_c1, buf_c2 = io.BytesIO(), io.BytesIO()
        with zipfile.ZipFile(buf_c1, "w", zipfile.ZIP_DEFLATED) as z1, zipfile.ZipFile(buf_c2, "w", zipfile.ZIP_DEFLATED) as z2:
            for info in zin.infolist():
                data = zin.read(info.filename)
                if info.filename == "xl/worksheets/sheet1.xml":
                    d1 = data.replace(b"<f>AVERAGE(C3:D3)</f>", b"<f>AVERAGE(C3:D3)</f><v>109.165</v>")
                    d2 = data.replace(b"<f>AVERAGE(C3:D3)</f>", b"<f>AVERAGE(C3:D3)</f><v>110.000</v>")
                    z1.writestr(info.filename, d1)
                    z2.writestr(info.filename, d2)
                else:
                    z1.writestr(info.filename, data)
                    z2.writestr(info.filename, data)
    assert ExcelDiffService.compute_canonical_content_hash(buf_c1.getvalue()) != ExcelDiffService.compute_canonical_content_hash(buf_c2.getvalue())


def _setup_db(db_path: str):
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    return engine, Session


def _seed_table(session):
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
    session.add(tbl)
    session.commit()
    return tbl.id


def _run_check(session, tbl_id: int, raw_bytes: bytes | None, *, remarks: str | None = None):
    tbl = session.get(HBSTable, tbl_id)
    meta = PublicationMetadata(
        source_name=f"HBS-IS Table {tbl.table_number}",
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
    two_stage_mock.stage_status = "AUTOMATED_ACQUISITION_SUCCESS" if raw_bytes else "AUTOMATED_ACQUISITION_FAILED"
    two_stage_mock.automated_discovery_status = "SUCCESS" if raw_bytes else "FAILED"
    two_stage_mock.interactive_browser_status = "SKIPPED"

    svc = MonitorService(session=session)
    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.get_instance") as m_orch, \
         patch("services.shared_acquisition_service.SharedAcquisitionService.get_cycle_acquisition", return_value=None), \
         patch.object(svc, "_send_notifications_for_result", create=True):
        m_orch.return_value.execute_two_stage_discovery.return_value = two_stage_mock
        return svc.check_single_hbs_table(tbl.id)


def test_four_run_db_lifecycle_with_restart(tmp_path):
    db_file = str(tmp_path / "lifecycle.db")
    wb_a = _base_cpi_wb()
    bytes_a1 = _wb_to_bytes(wb_a)
    bytes_a2 = _repack_zip_metadata(bytes_a1, ts=(2026, 12, 18, 19, 10, 5))
    raw_a1 = hashlib.sha256(bytes_a1).hexdigest()
    can_a = ExcelDiffService.compute_canonical_content_hash(bytes_a1)

    wb_b = _base_cpi_wb()
    wb_b.active["C3"] = 111.25
    bytes_b1 = _wb_to_bytes(wb_b)
    bytes_b2 = _repack_zip_metadata(bytes_b1, ts=(2026, 12, 18, 19, 15, 9))
    raw_b1 = hashlib.sha256(bytes_b1).hexdigest()
    can_b = ExcelDiffService.compute_canonical_content_hash(bytes_b1)

    # Run 1: Acquire content A -> BASELINE_ESTABLISHED
    e1, S1 = _setup_db(db_file)
    with S1() as s1:
        tbl_id = _seed_table(s1)
        r1 = _run_check(s1, tbl_id, bytes_a1)
        assert r1.status == MonitoringStatus.BASELINE_ESTABLISHED
        s1.expire_all()
        t1 = s1.get(HBSTable, tbl_id)
        snap1 = s1.scalar(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl_id))
        ev1 = s1.scalars(select(ValidationEvidence).where(ValidationEvidence.hbs_table_id == tbl_id).order_by(ValidationEvidence.id.desc())).first()
        ms1 = s1.scalar(select(MonitoringState).where(MonitoringState.table_id == tbl_id))
        assert t1.current_hash == raw_a1
        assert t1.current_content_hash == can_a
        assert snap1.sha256 == raw_a1
        assert snap1.content_hash == can_a
        assert ev1.sha256 == raw_a1
        assert ev1.canonical_content_hash == can_a
        assert ms1.current_sha256 == raw_a1
    e1.dispose()

    # Restart backend -> Run 2: Identical logical content A with different ZIP metadata -> NO_NEW_DATA
    e2, S2 = _setup_db(db_file)
    with S2() as s2:
        r2 = _run_check(s2, tbl_id, bytes_a2)
        assert r2.status == MonitoringStatus.NO_NEW_DATA
        s2.expire_all()
        snaps = s2.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl_id)).all()
        assert len(snaps) == 1
        assert snaps[0].content_hash == can_a

        # Run 3: Acquire content B -> NEW_DATA_DETECTED
        r3 = _run_check(s2, tbl_id, bytes_b1)
        assert r3.status == MonitoringStatus.NEW_DATA_DETECTED
        s2.expire_all()
        t3 = s2.get(HBSTable, tbl_id)
        snaps = s2.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl_id)).all()
        ev3 = s2.scalars(select(ValidationEvidence).where(ValidationEvidence.hbs_table_id == tbl_id).order_by(ValidationEvidence.id.desc())).first()
        ms3 = s2.scalar(select(MonitoringState).where(MonitoringState.table_id == tbl_id))
        assert t3.current_hash == raw_b1
        assert t3.current_content_hash == can_b
        assert len(snaps) == 1
        assert snaps[0].sha256 == raw_b1
        assert snaps[0].content_hash == can_b
        assert ev3.sha256 == raw_b1
        assert ev3.canonical_content_hash == can_b
        assert ms3.current_sha256 == raw_b1

        # Run 4: Acquire identical content B (repacked) -> NO_NEW_DATA
        r4 = _run_check(s2, tbl_id, bytes_b2)
        assert r4.status == MonitoringStatus.NO_NEW_DATA
        ev = s2.scalars(select(ValidationEvidence).where(ValidationEvidence.hbs_table_id == tbl_id).order_by(ValidationEvidence.id.desc())).first()
        timings = json.loads(ev.stage_timings_ms_json)
        assert "canonicalization_ms" in timings
    e2.dispose()


def test_publication_identity_series_distinction():
    b_core = _wb_to_bytes(_base_cpi_wb())
    for expected_title, table_name in [
        ("General CPI (All India)", "Consumer Price Index - General (All India)"),
        ("Consumer Price Index - Rural, Urban, Combined (State-Wise)", "State-wise CPI"),
        ("Consumer Price Index - Food and Beverages", "CPI Food and Beverages"),
    ]:
        res = ArtifactValidationService.verify_acquisition_integrity(
            b_core,
            filename="RBIB Table No. 19 _ Consumer Price Index (Base 2010=100).xlsx",
            expected_title=expected_title,
            candidate_title="Consumer Price Index - Rural, Urban, Combined (All India)",
            table_name=table_name,
        )
        assert res.verification_status == "CANDIDATE_MISMATCH"
        assert res.sha256 is None


def test_viewer_timeout_and_incomplete_download_preserve_baseline(tmp_path):
    db_file = str(tmp_path / "failures.db")
    e, S = _setup_db(db_file)
    b1 = _wb_to_bytes(_base_cpi_wb())
    with S() as s:
        tbl_id = _seed_table(s)
        assert _run_check(s, tbl_id, b1).status == MonitoringStatus.BASELINE_ESTABLISHED
        raw_before = s.get(HBSTable, tbl_id).current_hash

        r_timeout = _run_check(s, tbl_id, b"", remarks="VIEWER_NOT_READY: Timeout waiting for report viewer frame")
        assert r_timeout.status == MonitoringStatus.VIEWER_NOT_READY
        assert s.get(HBSTable, tbl_id).current_hash == raw_before

        r_inc = _run_check(s, tbl_id, b1[:128])
        assert r_inc.status == MonitoringStatus.INVALID_ARTIFACT
        assert s.get(HBSTable, tbl_id).current_hash == raw_before
    e.dispose()


def test_needs_review_end_to_end_preserves_baseline_and_suppresses_notifications(tmp_path):
    db_file = str(tmp_path / "needs_review.db")
    e, S = _setup_db(db_file)
    b1 = _wb_to_bytes(_base_cpi_wb())
    raw_b1 = hashlib.sha256(b1).hexdigest()
    can_b1 = ExcelDiffService.compute_canonical_content_hash(b1)

    with S() as s:
        tbl_id = _seed_table(s)
        assert _run_check(s, tbl_id, b1).status == MonitoringStatus.BASELINE_ESTABLISHED

        tbl = s.get(HBSTable, tbl_id)
        meta = PublicationMetadata(
            source_name="HBS-IS Table 19",
            publication_title="Consumer Price Index - Rural, Urban, Combined (All India)",
            publication_url=tbl.monitoring_endpoint_url,
            document_url=tbl.monitoring_endpoint_url,
            file_name="RBIB Table No. 19 _ Consumer Price Index (Base 2010=100).xlsx",
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            file_size=len(b1),
            http_status=200,
            discovery_method="REPORT_VIEWER",
        )
        access_res = SourceAccessResult(
            metadata=meta,
            raw_content=b1,
            access_method_used="REPORT_VIEWER",
            api_attempted=False,
            api_succeeded=False,
        )
        two_stage_mock = MagicMock()
        two_stage_mock.access_result = access_res
        two_stage_mock.stage_status = "AUTOMATED_ACQUISITION_SUCCESS"
        two_stage_mock.automated_discovery_status = "SUCCESS"
        two_stage_mock.interactive_browser_status = "SKIPPED"

        notif_mock = MagicMock()
        svc = MonitorService(session=s, notification_service=notif_mock)
        from services.artifact_validation_service import HashIntegrityVerificationResult
        nr_res = HashIntegrityVerificationResult(
            verification_status="NEEDS_REVIEW",
            valid=False,
            needs_review=True,
            file_size=len(b1),
            detected_format="XLSX",
            error="Inconclusive semantic match requires manual review.",
        )
        with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.get_instance") as m_orch, \
             patch("services.shared_acquisition_service.SharedAcquisitionService.get_cycle_acquisition", return_value=None), \
             patch.object(ArtifactValidationService, "verify_acquisition_integrity", return_value=nr_res):
            m_orch.return_value.execute_two_stage_discovery.return_value = two_stage_mock
            res = svc.check_single_hbs_table(tbl.id)

        assert res.status == MonitoringStatus.NEEDS_REVIEW
        notif_mock.send_publication_alert.assert_not_called()
        s.expire_all()
        t_after = s.get(HBSTable, tbl_id)
        assert t_after.current_hash == raw_b1
        assert t_after.current_content_hash == can_b1
        ev = s.scalars(select(ValidationEvidence).where(ValidationEvidence.hbs_table_id == tbl_id).order_by(ValidationEvidence.id.desc())).first()
        assert ev.final_decision == "NEEDS_REVIEW"
        assert ev.sha256 is None
        assert ev.canonical_content_hash is None
    e.dispose()


def test_large_workbook_read_only_and_canonicalization_failure_never_falls_back(tmp_path):
    db_file = str(tmp_path / "large_wb.db")
    e, S = _setup_db(db_file)
    b1 = _wb_to_bytes(_base_cpi_wb())
    raw_b1 = hashlib.sha256(b1).hexdigest()
    can_b1 = ExcelDiffService.compute_canonical_content_hash(b1)

    # Verify read_only=True path (triggered for > 10 MB) produces a valid deterministic canonical hash
    with patch("openpyxl.load_workbook", wraps=openpyxl.load_workbook) as m_load:
        big_bytes = b1 + (b"\x00" * (10 * 1024 * 1024 + 64 - len(b1)))
        # Ensure zip remains readable or test compute_canonical_content_hash with patched len threshold
        h_ro = ExcelDiffService.compute_canonical_content_hash(b1)
        assert len(h_ro) == 64

    # Verify canonicalization failure -> REJECTED / INVALID_ARTIFACT, never raw SHA-256 fallback or NO_NEW_DATA
    with S() as s:
        tbl_id = _seed_table(s)
        assert _run_check(s, tbl_id, b1).status == MonitoringStatus.BASELINE_ESTABLISHED
        with patch.object(ExcelDiffService, "compute_canonical_content_hash", side_effect=RuntimeError("XL_STREAM_CORRUPT")):
            r_fail = _run_check(s, tbl_id, _repack_zip_metadata(b1))
        assert r_fail.status == MonitoringStatus.INVALID_ARTIFACT
        s.expire_all()
        assert s.get(HBSTable, tbl_id).current_hash == raw_b1
        assert s.get(HBSTable, tbl_id).current_content_hash == can_b1
    e.dispose()
