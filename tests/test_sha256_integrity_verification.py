"""Regression tests for SHA-256 pre-hash content validation and independent integrity verification."""

from __future__ import annotations

import hashlib
import io
import os
import sys
from unittest.mock import patch

import fitz
import openpyxl
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from database.models import Base, HBSTable, Source, UpdateFrequency
from scrapers.adapters.pmgsy_adapter import PMGSY_DASHBOARD_URL, PMGSYDashboardAdapter
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.artifact_validation_service import ArtifactValidationService
from services.monitor_service import MonitorService, MonitoringStatus


def _make_valid_pdf_bytes(text: str = "RBI Statistical Bulletin March 2026 Table 2.1") -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def _make_valid_xlsx_bytes(rows=None) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Data"
    ws.append(["Sr. No.", "Location (States)", "Completed Roads", "Road Length (Km.)"])
    for r in (
        rows
        or [
            ["1", "Andhra Pradesh", "5234", "21040"],
            ["2", "Assam", "9180", "34413"],
        ]
    ):
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_01_valid_pdf_generates_correct_hash():
    pdf_bytes = _make_valid_pdf_bytes()
    expected = hashlib.sha256(pdf_bytes).hexdigest()
    res = ArtifactValidationService.verify_acquisition_integrity(
        pdf_bytes,
        mime_type="application/pdf",
        filename="bulletin_march_2026.pdf",
        expected_title="RBI Statistical Bulletin March 2026",
        candidate_title="RBI Statistical Bulletin March 2026",
        source_url="https://data.rbi.org.in/bulletin_march_2026.pdf",
        acquisition_method="STATIC_HTTP",
    )
    assert res.verification_status == "VALIDATED"
    assert res.valid is True
    assert res.sha256 == expected
    assert res.independent_sha256 == expected
    assert res.hashes_match is True
    assert res.detected_format == "PDF"
    assert res.file_size == len(pdf_bytes)


def test_02_valid_xlsx_generates_correct_hash():
    xlsx_bytes = _make_valid_xlsx_bytes()
    expected = hashlib.sha256(xlsx_bytes).hexdigest()
    res = ArtifactValidationService.verify_acquisition_integrity(
        xlsx_bytes,
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="table2_1.xlsx",
        expected_title="Table 2.1 Road Length",
        candidate_title="Table 2.1 Road Length",
    )
    assert res.verification_status == "VALIDATED"
    assert res.sha256 == expected
    assert res.independent_sha256 == expected
    assert res.hashes_match is True
    assert res.detected_format == "XLSX"


def test_03_and_04_same_bytes_same_hash_changed_bytes_different_hash():
    b1 = _make_valid_xlsx_bytes([["1", "State A", "100", "200"]])
    b2 = bytes(b1)
    b3 = _make_valid_xlsx_bytes([["1", "State A", "101", "200"]])

    r1 = ArtifactValidationService.verify_acquisition_integrity(b1, filename="a.xlsx")
    r2 = ArtifactValidationService.verify_acquisition_integrity(b2, filename="a.xlsx")
    r3 = ArtifactValidationService.verify_acquisition_integrity(b3, filename="a.xlsx")

    assert r1.valid and r2.valid and r3.valid
    assert r1.sha256 == r2.sha256
    assert r1.sha256 != r3.sha256


def test_05_empty_bytes_rejected():
    res = ArtifactValidationService.verify_acquisition_integrity(b"", filename="empty.xlsx")
    assert res.verification_status == "REJECTED"
    assert res.valid is False
    assert res.sha256 is None


def test_06_html_error_page_rejected():
    html = b"<!DOCTYPE html><html><head><title>404 Not Found</title></head><body>Error</body></html>"
    res = ArtifactValidationService.verify_acquisition_integrity(
        html, mime_type="text/html", filename="report.xlsx"
    )
    assert res.verification_status == "REJECTED"
    assert res.valid is False
    assert res.sha256 is None


def test_07_corrupted_excel_file_rejected():
    corrupt_xlsx = b"PK\x03\x04corrupted_zip_payload_not_a_real_workbook_xl/"
    res = ArtifactValidationService.verify_acquisition_integrity(
        corrupt_xlsx,
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="corrupt.xlsx",
    )
    assert res.verification_status == "REJECTED"
    assert res.valid is False
    assert res.sha256 is None


def test_08_unrelated_publication_rejected():
    xlsx_bytes = _make_valid_xlsx_bytes()
    res = ArtifactValidationService.verify_acquisition_integrity(
        xlsx_bytes,
        filename="cpi_rural_urban.xlsx",
        expected_title="Table No. 2.1 Outstanding Loans and Advances of Scheduled Commercial Banks",
        candidate_title="Consumer Price Index Rural Urban Combined",
    )
    assert res.verification_status == "REJECTED"
    assert res.valid is False
    assert res.sha256 is None
    assert "TITLE_MISMATCH" in (res.error or "")


def test_09_incorrect_reporting_period_rejected_when_required():
    xlsx_bytes = _make_valid_xlsx_bytes([["1", "Andhra Pradesh", "5234", "21040"]])
    res_mismatch = ArtifactValidationService.verify_acquisition_integrity(
        xlsx_bytes,
        filename="table_march_2024.xlsx",
        expected_title="Table 2.1",
        candidate_title="Table 2.1 March 2024",
        expected_period="March 2026",
        require_period_match=True,
    )
    assert res_mismatch.verification_status == "REJECTED"
    assert res_mismatch.valid is False
    assert "PERIOD_MISMATCH" in (res_mismatch.error or "")

    res_missing = ArtifactValidationService.verify_acquisition_integrity(
        xlsx_bytes,
        filename="table.xlsx",
        expected_title="Table 2.1",
        candidate_title="Table 2.1",
        expected_period="March 2026",
        require_period_match=True,
    )
    assert res_missing.verification_status == "REJECTED"
    assert "PERIOD_MISSING" in (res_missing.error or "")


def test_10_and_11_failed_acquisition_preserves_baseline_and_valid_persists():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        src = Source(
            source_name="RBI DBIE",
            organization="RBI",
            source_url="https://data.rbi.org.in/DBIE/",
            publication_name="BSR-1",
            frequency=UpdateFrequency.ANNUAL,
            active=True,
        )
        db.add(src)
        db.flush()

        baseline_bytes = _make_valid_xlsx_bytes([["1", "State A", "100", "200"]])
        baseline_sha = hashlib.sha256(baseline_bytes).hexdigest()

        tbl = HBSTable(
            table_number="156",
            table_name="State-wise Credit by Scheduled Commercial Banks in India",
            source_id=src.id,
            organization="RBI",
            monitoring_endpoint_url="https://data.rbi.org.in/DBIE/table2_1.xlsx",
            publication_target="Table No. 2.1 Credit Limit of SCBs",
            current_hash=baseline_sha,
            active=True,
        )
        db.add(tbl)
        db.commit()

        # Corrupt bytes returned -> must be rejected and preserve baseline_sha
        corrupt_bytes = b"PK\x03\x04corrupt_xl/"
        bad_meta = PublicationMetadata(
            source_name="RBI DBIE",
            publication_title="Table No. 2.1 Credit Limit of SCBs",
            publication_url=tbl.monitoring_endpoint_url,
            document_url=tbl.monitoring_endpoint_url,
            file_name="table2_1.xlsx",
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            file_hash=hashlib.sha256(corrupt_bytes).hexdigest(),
            file_size=len(corrupt_bytes),
            http_status=200,
        )
        bad_access = SourceAccessResult(
            metadata=bad_meta,
            raw_content=corrupt_bytes,
            access_method_used="INTERACTIVE_BROWSER",
            api_attempted=False,
            api_succeeded=False,
        )
        svc = MonitorService(db)
        from services.two_stage_discovery_orchestrator import TwoStageDiscoveryOrchestrator, TwoStageDiscoveryResult, DiscoveryStageStatus

        bad_two_stage = TwoStageDiscoveryResult(
            access_result=bad_access,
            stage_status=DiscoveryStageStatus.AUTOMATED_SUCCESS,
            automated_discovery_status="SUCCESS",
            interactive_browser_status="SKIPPED",
        )
        with patch.object(
            TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", return_value=bad_two_stage
        ):
            res_fail = svc.monitor_hbs_table(tbl, force_check=True)

        assert res_fail.status != MonitoringStatus.NO_NEW_DATA
        db.expire_all()
        tbl_after = db.scalar(select(HBSTable).where(HBSTable.id == tbl.id))
        assert tbl_after.current_hash == baseline_sha

        # Valid unchanged bytes -> NO_NEW_DATA and independent hash matches
        good_meta = PublicationMetadata(
            source_name="RBI DBIE",
            publication_title="Table No. 2.1 Credit Limit of SCBs",
            publication_url=tbl.monitoring_endpoint_url,
            document_url=tbl.monitoring_endpoint_url,
            file_name="table2_1.xlsx",
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            file_hash=baseline_sha,
            file_size=len(baseline_bytes),
            http_status=200,
        )
        good_access = SourceAccessResult(
            metadata=good_meta,
            raw_content=baseline_bytes,
            access_method_used="INTERACTIVE_BROWSER",
            api_attempted=False,
            api_succeeded=False,
        )
        good_two_stage = TwoStageDiscoveryResult(
            access_result=good_access,
            stage_status=DiscoveryStageStatus.AUTOMATED_SUCCESS,
            automated_discovery_status="SUCCESS",
            interactive_browser_status="SKIPPED",
        )
        svc2 = MonitorService(db)
        with patch.object(
            TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", return_value=good_two_stage
        ):
            res_ok = svc2.monitor_hbs_table(tbl, force_check=True)

        assert res_ok.status == MonitoringStatus.NO_NEW_DATA
        assert tbl_after.current_hash == hashlib.sha256(baseline_bytes).hexdigest()
    finally:
        db.close()


def test_12_dynamic_dashboard_excel_export_hash_verified():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Progress Report"
    ws.append(["Sr. No.", "Location (States)", "Net Sanctioned", None, "Completed"])
    ws.append([None, None, "No. Of Roads", "Road Length (Km.)", "No. Of Roads"])
    ws.append(["1", "Andhra Pradesh", "5662", "21,040", "5234"])
    ws.append(["2", "Assam", "10024", "34,413", "9180"])
    buf = io.BytesIO()
    wb.save(buf)
    xlsx_bytes = buf.getvalue()
    expected_sha = hashlib.sha256(xlsx_bytes).hexdigest()

    src = Source(source_name="PMGSY", source_url=PMGSY_DASHBOARD_URL)
    tbl = HBSTable(
        table_number="150",
        table_name="State-wise Road Constructed under PMGSY",
        publication_target="State-wise Road Constructed under PMGSY",
        monitoring_endpoint_url=PMGSY_DASHBOARD_URL,
    )
    adapter = PMGSYDashboardAdapter(src, hbs_table=tbl, target_url=PMGSY_DASHBOARD_URL)
    with patch.object(
        PMGSYDashboardAdapter,
        "_acquire_via_playwright",
        return_value=(
            xlsx_bytes,
            "Physical_Progress_Report_10_12_2026.xlsx",
            {"table_heading": "Detailed Physical Progress Report", "effective_filters": {"state_id": "0"}},
        ),
    ):
        disc_res = adapter.discover()

    assert disc_res.success is True
    assert disc_res.selected_candidate["file_hash"] == expected_sha

    int_res = ArtifactValidationService.verify_acquisition_integrity(
        disc_res.raw_content,
        mime_type=disc_res.selected_candidate["content_type"],
        filename=disc_res.selected_candidate["file_name"],
        expected_title=tbl.publication_target,
        candidate_title=disc_res.selected_candidate["title"],
        source_url=PMGSY_DASHBOARD_URL,
        acquisition_method="PMGSY_TABLE_VIEW_EXCEL",
    )
    assert int_res.verification_status == "VALIDATED"
    assert int_res.sha256 == expected_sha
    assert int_res.hashes_match is True
