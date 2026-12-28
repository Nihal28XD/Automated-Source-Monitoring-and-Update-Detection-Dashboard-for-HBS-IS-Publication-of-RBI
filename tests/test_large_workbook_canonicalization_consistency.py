"""Regression tests for cross-mode (<=10MB vs >10MB) XLSX canonicalization consistency."""

from __future__ import annotations

import hashlib
import io
import os
import sys
import zipfile
from unittest.mock import MagicMock, patch

import openpyxl
from openpyxl.styles import Font, PatternFill
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from database.models import Base, HBSTable, MonitoringStatus, Source, UpdateFrequency
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.artifact_validation_service import ArtifactValidationService
from services.excel_diff_service import ExcelDiffService
from services.monitor_service import MonitorService


def _build_complex_wb(*, merged_header: str = "A1:E1", styled: bool = False) -> bytes:
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "CPI Core - 2024=100 (All India)"
    ws1.append(["CPI excluding Food and Fuel# - Rural, Urban, Combined (All India)"])
    ws1.append(["Month", "Status", "Rural", "Urban", "Combined"])
    ws1.append(["NOV-2026", "Provisional", 110.08, 108.25, "=AVERAGE(C3:D3)"])
    ws1.append(["OCT-2026", "Final", 109.85, 108.11, 108.97])
    ws1.merge_cells(merged_header)
    ws1.merge_cells("B4:B4")

    ws2 = wb.create_sheet("HiddenNotes")
    ws2.sheet_state = "hidden"
    ws2.append(["Note", "Value"])
    ws2.append(["Base Year", "2024=100"])
    ws2.merge_cells("A1:B1")

    if styled:
        ws1["C3"].font = Font(bold=True, color="FF0000")
        ws1["C3"].fill = PatternFill("solid", fgColor="FFFF00")

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _repack_with_zip_metadata(xlsx_bytes: bytes, *, extra_padding_bytes: int = 0) -> bytes:
    src = io.BytesIO(xlsx_bytes)
    dst = io.BytesIO()
    with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_STORED) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "docProps/core.xml":
                data = data.replace(b"openpyxl", b"SAP_BOE_WEBI_99")
            ni = zipfile.ZipInfo(filename=info.filename, date_time=(2026, 12, 18, 20, 30, 0))
            zout.writestr(ni, data)
        if extra_padding_bytes > 0:
            zout.writestr("docProps/custom_padding.bin", b"X" * extra_padding_bytes)
    return dst.getvalue()


def test_cross_mode_identical_canonical_hash_with_metadata_and_styling():
    b_base = _build_complex_wb(merged_header="A1:E1", styled=False)
    b_styled_repacked = _repack_with_zip_metadata(_build_complex_wb(merged_header="A1:E1", styled=True))

    assert hashlib.sha256(b_base).hexdigest() != hashlib.sha256(b_styled_repacked).hexdigest()

    h_normal_base = ExcelDiffService.compute_canonical_content_hash(b_base, _force_read_only=False)
    h_ro_base = ExcelDiffService.compute_canonical_content_hash(b_base, _force_read_only=True)
    h_ro_styled = ExcelDiffService.compute_canonical_content_hash(b_styled_repacked, _force_read_only=True)

    assert h_normal_base == h_ro_base
    assert h_normal_base == h_ro_styled


def test_over_10mb_workbook_matches_under_10mb_canonical_hash():
    b_small = _build_complex_wb(merged_header="A1:E1", styled=False)
    b_large = _repack_with_zip_metadata(b_small, extra_padding_bytes=10 * 1024 * 1024 + 4096)
    assert len(b_small) < 10 * 1024 * 1024
    assert len(b_large) > 10 * 1024 * 1024

    h_small = ExcelDiffService.compute_canonical_content_hash(b_small)
    h_large = ExcelDiffService.compute_canonical_content_hash(b_large)
    assert h_small == h_large


def test_merged_cell_range_change_detected_in_both_modes():
    b1 = _build_complex_wb(merged_header="A1:E1")
    b2 = _build_complex_wb(merged_header="A1:D1")

    for ro in (False, True):
        h1 = ExcelDiffService.compute_canonical_content_hash(b1, _force_read_only=ro)
        h2 = ExcelDiffService.compute_canonical_content_hash(b2, _force_read_only=ro)
        assert h1 != h2


def test_max_download_size_validation_preserved():
    b_large = _repack_with_zip_metadata(_build_complex_wb(), extra_padding_bytes=10 * 1024 * 1024 + 4096)
    res = ArtifactValidationService.verify_acquisition_integrity(
        b_large,
        filename="large.xlsx",
        max_bytes=5 * 1024 * 1024,
    )
    assert res.verification_status == "REJECTED"
    assert res.sha256 is None
    assert res.canonical_content_hash is None


def test_read_only_merged_cell_failure_preserves_baseline_and_never_substitutes_raw_hash(tmp_path):
    b1 = _build_complex_wb(merged_header="A1:E1")
    raw_b1 = hashlib.sha256(b1).hexdigest()
    can_b1 = ExcelDiffService.compute_canonical_content_hash(b1)

    # Corrupt xl/_rels/workbook.xml.rels in a repacked archive so streaming merged-cell extraction fails explicitly
    src = io.BytesIO(b1)
    corrupt_buf = io.BytesIO()
    with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(corrupt_buf, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            if info.filename == "xl/_rels/workbook.xml.rels":
                continue
            zout.writestr(info.filename, zin.read(info.filename))
    b_missing_rels = corrupt_buf.getvalue()

    with pytest.raises((ValueError, KeyError), match="workbook.xml.rels"):
        ExcelDiffService.compute_canonical_content_hash(b_missing_rels, _force_read_only=True)
    with pytest.raises(ValueError, match="workbook.xml.rels"):
        ExcelDiffService._extract_merged_cells_streaming(b_missing_rels, ["CPI Core - 2024=100 (All India)"])

    db_file = str(tmp_path / "ro_fail.db")
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    with Session() as s:
        src_row = Source(
            source_name="RBI DBIE",
            publication_name="RBI DBIE",
            source_url="https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages",
            organization="RBI",
            frequency=UpdateFrequency.MONTHLY,
            active=True,
        )
        s.add(src_row)
        s.flush()
        tbl = HBSTable(
            table_number="19",
            table_name="Consumer Price Index - Rural, Urban, Combined (All India)",
            source_id=src_row.id,
            publication_name="Consumer Price Index - Rural, Urban, Combined (All India)",
            publication_target="Consumer Price Index - Rural, Urban, Combined (All India)",
            monitoring_endpoint_url=src_row.source_url,
            frequency=UpdateFrequency.MONTHLY,
            active=True,
            current_hash=raw_b1,
            current_content_hash=can_b1,
        )
        s.add(tbl)
        s.commit()

        meta = PublicationMetadata(
            source_name="HBS-IS Table 19",
            publication_title="Consumer Price Index - Rural, Urban, Combined (All India)",
            publication_url=tbl.monitoring_endpoint_url,
            document_url=tbl.monitoring_endpoint_url,
            file_name="table19.xlsx",
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            file_size=len(b1),
            http_status=200,
            discovery_method="REPORT_VIEWER",
        )
        two_stage_mock = MagicMock()
        two_stage_mock.access_result = SourceAccessResult(metadata=meta, raw_content=b1, access_method_used="REPORT_VIEWER", api_attempted=False, api_succeeded=False)
        two_stage_mock.stage_status = "AUTOMATED_ACQUISITION_SUCCESS"
        two_stage_mock.automated_discovery_status = "SUCCESS"
        two_stage_mock.interactive_browser_status = "SKIPPED"

        svc = MonitorService(session=s)
        with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.get_instance") as m_orch, \
             patch("services.shared_acquisition_service.SharedAcquisitionService.get_cycle_acquisition", return_value=None), \
             patch.object(ExcelDiffService, "compute_canonical_content_hash", side_effect=ValueError("Missing xl/_rels/workbook.xml.rels")), \
             patch.object(svc, "_send_notifications_for_result", create=True):
            m_orch.return_value.execute_two_stage_discovery.return_value = two_stage_mock
            res = svc.check_single_hbs_table(tbl.id)

        assert res.status == MonitoringStatus.INVALID_ARTIFACT
        s.expire_all()
        assert s.get(HBSTable, tbl.id).current_hash == raw_b1
        assert s.get(HBSTable, tbl.id).current_content_hash == can_b1
    engine.dispose()
