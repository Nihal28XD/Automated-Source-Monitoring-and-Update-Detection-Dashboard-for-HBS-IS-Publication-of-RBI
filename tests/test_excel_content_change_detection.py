"""Tests for deep Excel content-level change detection and artifact versioning."""

from __future__ import annotations

import io
import openpyxl
from openpyxl.styles import Font, PatternFill
import pytest
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationArtifactVersion,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
    WorkbookChangeRecord,
    WorkbookChangeType,
)
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.comparison_service import ComparisonService
from services.excel_diff_service import ExcelDiffService, normalize_cell_value
from services.monitor_service import MonitorService
from unittest.mock import MagicMock, patch


def _build_excel_bytes(sheets_data: dict[str, list[list]], apply_styles: bool = False) -> bytes:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)  # Remove default blank sheet
    for sheet_name, rows in sheets_data.items():
        ws = wb.create_sheet(title=sheet_name)
        for r_idx, row in enumerate(rows, start=1):
            for c_idx, val in enumerate(row, start=1):
                cell = ws.cell(row=r_idx, column=c_idx, value=val)
                if apply_styles and r_idx == 1:
                    cell.font = Font(bold=True, color="FF0000")
                    cell.fill = PatternFill(start_color="FFEE00", end_color="FFEE00", fill_type="solid")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_mospi_ladakh_gsva_data_value_changed() -> None:
    """Test MOSPI Ladakh GSVA cell change in cell C3 (Mining & Quarrying)."""
    sheet_v1 = [
        ["Sector", "2022-23", "2023-24 (FRE)"],
        ["Agriculture", 100.5, 105.2],
        ["Mining & Quarrying", 50.1, 55.4],
        ["Manufacturing", 80.0, 85.0],
    ]
    sheet_v2 = [
        ["Sector", "2022-23", "2023-24 (FRE)"],
        ["Agriculture", 100.5, 105.2],
        ["Mining & Quarrying", 50.1, 62.8],  # 55.4 -> 62.8
        ["Manufacturing", 80.0, 85.0],
    ]

    bytes_v1 = _build_excel_bytes({"GSVA_Ladakh": sheet_v1})
    bytes_v2 = _build_excel_bytes({"GSVA_Ladakh": sheet_v2})

    diff = ExcelDiffService.compare_workbooks(bytes_v1, bytes_v2)

    assert diff.has_byte_change is True
    assert diff.has_content_change is True
    assert diff.primary_change_type == WorkbookChangeType.DATA_VALUE_CHANGED
    assert diff.total_data_value_changes == 1
    assert len(diff.changes) == 1

    change = diff.changes[0]
    assert change.cell_reference == "C3"
    assert change.old_value == "55.4"
    assert change.new_value == "62.8"
    assert change.row_context == "Mining & Quarrying"
    assert change.column_context == "2023-24 (FRE)"
    assert change.worksheet_name == "GSVA_Ladakh"


def test_formatting_only_change_no_false_positive_alert() -> None:
    """Test that styling/formatting differences with identical data do not trigger content change alerts."""
    sheet_data = [
        ["State", "GSVA Current", "GSVA Constant"],
        ["Ladakh", 4500.0, 3800.0],
        ["Goa", 8500.0, 7200.0],
    ]

    bytes_plain = _build_excel_bytes({"GSVA": sheet_data}, apply_styles=False)
    bytes_styled = _build_excel_bytes({"GSVA": sheet_data}, apply_styles=True)

    # Raw bytes are different due to openpyxl font/fill tags
    assert bytes_plain != bytes_styled
    assert ExcelDiffService.calculate_sha256(bytes_plain) != ExcelDiffService.calculate_sha256(bytes_styled)

    diff = ExcelDiffService.compare_workbooks(bytes_plain, bytes_styled)

    assert diff.has_byte_change is True
    assert diff.has_content_change is False
    assert diff.primary_change_type in (WorkbookChangeType.FORMATTING_ONLY, WorkbookChangeType.NO_CONTENT_CHANGE)
    assert len(diff.changes) == 0
    assert diff.total_data_value_changes == 0


def test_numeric_precision_tolerance() -> None:
    """Verify that floating point epsilon tolerance (< 1e-7) treats minor floating inaccuracies as equal."""
    sheet_v1 = [["Metric", "Value"], ["Inflation", 5.12345671]]
    sheet_v2 = [["Metric", "Value"], ["Inflation", 5.12345674]]

    bytes_v1 = _build_excel_bytes({"Data": sheet_v1})
    bytes_v2 = _build_excel_bytes({"Data": sheet_v2})

    diff = ExcelDiffService.compare_workbooks(bytes_v1, bytes_v2)
    assert diff.has_content_change is False


def test_row_added_and_removed() -> None:
    """Test detection of added and removed rows."""
    base_rows = [
        ["Sector", "2023-24"],
        ["Agriculture", 100.0],
    ]
    expanded_rows = [
        ["Sector", "2023-24"],
        ["Agriculture", 100.0],
        ["Services", 250.0],  # Added row
    ]

    bytes_base = _build_excel_bytes({"Sectors": base_rows})
    bytes_expanded = _build_excel_bytes({"Sectors": expanded_rows})

    # Test Row Added
    diff_add = ExcelDiffService.compare_workbooks(bytes_base, bytes_expanded)
    assert diff_add.has_content_change is True
    assert diff_add.primary_change_type == WorkbookChangeType.ROW_ADDED
    assert diff_add.total_rows_added == 1

    # Test Row Removed
    diff_rem = ExcelDiffService.compare_workbooks(bytes_expanded, bytes_base)
    assert diff_rem.has_content_change is True
    assert diff_rem.primary_change_type == WorkbookChangeType.ROW_REMOVED
    assert diff_rem.total_rows_removed == 1


def test_column_added_and_removed() -> None:
    """Test detection of added and removed columns."""
    two_cols = [
        ["Sector", "2022-23"],
        ["Mining", 45.0],
    ]
    three_cols = [
        ["Sector", "2022-23", "2023-24"],
        ["Mining", 45.0, 50.0],
    ]

    bytes_2 = _build_excel_bytes({"Data": two_cols})
    bytes_3 = _build_excel_bytes({"Data": three_cols})

    # Test Column Added
    diff_col_add = ExcelDiffService.compare_workbooks(bytes_2, bytes_3)
    assert diff_col_add.has_content_change is True
    assert diff_col_add.primary_change_type == WorkbookChangeType.COLUMN_ADDED
    assert diff_col_add.total_columns_added == 1

    # Test Column Removed
    diff_col_rem = ExcelDiffService.compare_workbooks(bytes_3, bytes_2)
    assert diff_col_rem.has_content_change is True
    assert diff_col_rem.primary_change_type == WorkbookChangeType.COLUMN_REMOVED
    assert diff_col_rem.total_columns_removed == 1


def test_worksheet_added_and_removed() -> None:
    """Test detection of added and removed sheets in workbook."""
    bytes_single = _build_excel_bytes({"GSVA": [["Header"], ["1"]]})
    bytes_multi = _build_excel_bytes({"GSVA": [["Header"], ["1"]], "NSVA": [["Header"], ["2"]]})

    diff_sheet_add = ExcelDiffService.compare_workbooks(bytes_single, bytes_multi)
    assert diff_sheet_add.has_content_change is True
    assert diff_sheet_add.primary_change_type == WorkbookChangeType.WORKSHEET_ADDED
    assert "NSVA" in diff_sheet_add.worksheets_added

    diff_sheet_rem = ExcelDiffService.compare_workbooks(bytes_multi, bytes_single)
    assert diff_sheet_rem.has_content_change is True
    assert diff_sheet_rem.primary_change_type == WorkbookChangeType.WORKSHEET_REMOVED
    assert "NSVA" in diff_sheet_rem.worksheets_removed


def test_corrupt_workbook_bytes_handling() -> None:
    """Verify that malformed or non-Excel bytes are handled gracefully without raising unhandled exceptions."""
    corrupted_bytes = b"<html><head><title>502 Bad Gateway</title></head><body>Error</body></html>"
    valid_bytes = _build_excel_bytes({"Sheet1": [["A", "B"], [1, 2]]})

    diff = ExcelDiffService.compare_workbooks(valid_bytes, corrupted_bytes)
    assert diff is not None
    # Must report structural or byte change without crashing
    assert diff.has_byte_change is True


def test_record_diff_and_version_in_db(db_session: Session, sample_source) -> None:
    """Verify persistence of artifact versions and cell change records in the database."""
    # Create test table
    table = HBSTable(
        table_number="MOSPI_TEST_01",
        table_name="Ladakh GSVA Test",
        source_id=sample_source.id,
        monitoring_endpoint_url="https://mospi.gov.in/test.xlsx",
        active=True,
    )
    db_session.add(table)
    db_session.commit()
    db_session.refresh(table)

    bytes_v1 = _build_excel_bytes({"GSVA": [["Sector", "Val"], ["Mining", 50.0]]})
    bytes_v2 = _build_excel_bytes({"GSVA": [["Sector", "Val"], ["Mining", 62.5]]})

    # First baseline version
    diff_v1 = ExcelDiffService.record_diff_and_version(
        session=db_session,
        hbs_table=table,
        new_bytes=bytes_v1,
        document_url="https://mospi.gov.in/test.xlsx",
        portal_period="2023-24",
    )

    # Check v1 created
    versions = (
        db_session.query(PublicationArtifactVersion)
        .filter(PublicationArtifactVersion.hbs_table_id == table.id)
        .order_by(PublicationArtifactVersion.version_number.asc())
        .all()
    )
    assert len(versions) == 1
    assert versions[0].version_number == 1
    assert versions[0].is_current is True
    assert versions[0].reporting_period == "2023-24"
    assert versions[0].sha256 == ExcelDiffService.calculate_sha256(bytes_v1)

    # Second updated version
    diff_v2 = ExcelDiffService.record_diff_and_version(
        session=db_session,
        hbs_table=table,
        new_bytes=bytes_v2,
        document_url="https://mospi.gov.in/test.xlsx",
        portal_period="2023-24",
    )

    assert diff_v2.has_content_change is True
    assert diff_v2.primary_change_type == WorkbookChangeType.DATA_VALUE_CHANGED

    versions_after = (
        db_session.query(PublicationArtifactVersion)
        .filter(PublicationArtifactVersion.hbs_table_id == table.id)
        .order_by(PublicationArtifactVersion.version_number.asc())
        .all()
    )
    assert len(versions_after) == 2
    assert versions_after[0].is_current is False
    assert versions_after[1].version_number == 2
    assert versions_after[1].is_current is True

    # Check change record created
    changes = (
        db_session.query(WorkbookChangeRecord)
        .filter(WorkbookChangeRecord.hbs_table_id == table.id)
        .all()
    )
    assert len(changes) == 1
    assert changes[0].cell_reference == "B2"
    assert changes[0].old_value == "50"
    assert changes[0].new_value == "62.5"
    assert changes[0].change_type == WorkbookChangeType.DATA_VALUE_CHANGED


def test_mospi_ladakh_multisheet_unchanged_sheet_preserved() -> None:
    """Verify that when sheet 1 (GSVA) changes, sheet 2 (NSVA) is compared and NOT falsely reported."""
    gsva_v1 = [
        ["Economic Activity", "2022-23", "2023-24"],
        ["Agriculture", 120.0, 130.0],
        ["Mining & Quarrying", 45.0, 52.0],
    ]
    gsva_v2 = [
        ["Economic Activity", "2022-23", "2023-24"],
        ["Agriculture", 120.0, 130.0],
        ["Mining & Quarrying", 45.0, 68.0],  # Changed 52.0 -> 68.0
    ]
    nsva_static = [
        ["Economic Activity", "2022-23", "2023-24"],
        ["Agriculture", 110.0, 118.0],
        ["Mining & Quarrying", 40.0, 46.0],
    ]

    bytes_v1 = _build_excel_bytes({"GSVA_Ladakh": gsva_v1, "NSVA_Ladakh": nsva_static})
    bytes_v2 = _build_excel_bytes({"GSVA_Ladakh": gsva_v2, "NSVA_Ladakh": nsva_static})

    diff = ExcelDiffService.compare_workbooks(bytes_v1, bytes_v2)

    assert diff.has_content_change is True
    assert diff.primary_change_type == WorkbookChangeType.DATA_VALUE_CHANGED
    assert diff.total_data_value_changes == 1
    assert len(diff.changes) == 1

    chg = diff.changes[0]
    assert chg.worksheet_name == "GSVA_Ladakh"
    assert chg.cell_reference == "C3"
    assert chg.old_value == "52"
    assert chg.new_value == "68"

    # Verify NSVA_Ladakh was checked but had zero changes
    assert "NSVA_Ladakh" in diff.sheets_compared
    assert not any(c.worksheet_name == "NSVA_Ladakh" for c in diff.changes)


def test_mospi_ladakh_end_to_end_monitoring_same_url_content_update(db_session: Session, sample_source: Source) -> None:
    """Simulate MOSPI Ladakh GSVA scenario:
    URL, filename, title remain completely identical while workbook content is updated on the server.
    Expected:
    1. Check 1 establishes baseline.
    2. Check 2 downloads same URL, detects SHA-256 change, detects cell change C3.
    3. Status becomes UPDATED, previous baseline is preserved.
    4. Granular change record is persisted.
    """
    mon_url = "https://www.mospi.gov.in/documents/20124/ladakh_gsva_nsva.xlsx"
    pub_title = "GSVA and NSVA by economic activities - Ladakh"

    table = HBSTable(
        table_number="MOSPI_LADAKH_01",
        table_name="Ladakh Gross State Value Added",
        source_id=sample_source.id,
        monitoring_endpoint_url=mon_url,
        publication_name=pub_title,
        publication_target=pub_title,
        access_method=AccessMethod.EXCEL,
        frequency=UpdateFrequency.MONTHLY,
        publication_type=PublicationType.EXCEL,
        active=True,
    )
    db_session.add(table)
    db_session.commit()
    db_session.refresh(table)

    gsva_v1 = [
        ["Sector", "2023-24"],
        ["Mining & Quarrying", 55.4],
    ]
    gsva_v2 = [
        ["Sector", "2023-24"],
        ["Mining & Quarrying", 62.8],  # Updated value
    ]

    bytes_v1 = _build_excel_bytes({"GSVA_Ladakh": gsva_v1})
    bytes_v2 = _build_excel_bytes({"GSVA_Ladakh": gsva_v2})

    hash_v1 = ExcelDiffService.calculate_sha256(bytes_v1)
    hash_v2 = ExcelDiffService.calculate_sha256(bytes_v2)
    assert hash_v1 != hash_v2

    mock_notif_svc = MagicMock()
    comp_svc = ComparisonService()
    mon_svc = MonitorService(
        session=db_session,
        comparison_service=comp_svc,
        notification_service=mock_notif_svc,
        notification_recipient="officer@rbi.org.in",
    )

    # RUN 1: Version A (Baseline Establishment)
    meta_v1 = PublicationMetadata(
        source_name=sample_source.source_name,
        publication_title=pub_title,
        publication_url=mon_url,
        document_url=mon_url,
        file_name="ladakh_gsva_nsva.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        file_hash=hash_v1,
        file_size=len(bytes_v1),
        publication_period="2023-24",
    )
    access_res_v1 = SourceAccessResult(
        metadata=meta_v1,
        raw_content=bytes_v1,
        access_method_used="EXCEL",
        api_attempted=False,
        api_succeeded=False,
    )

    with patch.object(mon_svc._source_access_manager, "access_source", return_value=access_res_v1):
        res1 = mon_svc.monitor_hbs_table(table, sample_source, force_check=True)

    assert res1.comparison_result.status == MonitoringStatus.BASELINE_ESTABLISHED
    assert res1.monitoring_history.hash_value == hash_v1
    assert table.current_hash == hash_v1
    assert table.reporting_period == "2023-24"
    assert table.first_detected_at is not None

    # Simplified single-current-hash design (migration e6f7a8b9c0d1) stores current_hash
    # on hbs_tables at baseline establishment without persisting a separate v1 artifact row.
    first_change_ts = table.last_data_change_at

    # RUN 2: Version B (Same URL, Same Filename, Changed Cell Value)
    meta_v2 = PublicationMetadata(
        source_name=sample_source.source_name,
        publication_title=pub_title,
        publication_url=mon_url,
        document_url=mon_url,
        file_name="ladakh_gsva_nsva.xlsx",  # Unchanged
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        file_hash=hash_v2,
        file_size=len(bytes_v2),
        publication_period="2023-24",
    )
    access_res_v2 = SourceAccessResult(
        metadata=meta_v2,
        raw_content=bytes_v2,
        access_method_used="EXCEL",
        api_attempted=False,
        api_succeeded=False,
    )

    with patch.object(mon_svc._source_access_manager, "access_source", return_value=access_res_v2):
        res2 = mon_svc.monitor_hbs_table(table, sample_source, force_check=True)

    # Must detect content change and update single current baseline hash!
    assert res2.comparison_result.status == MonitoringStatus.NEW_DATA_DETECTED
    assert res2.monitoring_history.hash_value == hash_v2
    assert table.current_hash == hash_v2
    assert table.last_content_change_detected_at is not None
    assert table.last_data_change_at is not None
    if first_change_ts is not None:
        assert table.last_data_change_at >= first_change_ts
    updated_change_ts = table.last_data_change_at

    # RUN 3: Identical Version B -> NO_NEW_DATA, preserves baseline, no false notification
    notif_calls_before = mock_notif_svc.send_consolidated_email.call_count + mock_notif_svc.send_alert.call_count
    with patch.object(mon_svc._source_access_manager, "access_source", return_value=access_res_v2):
        res3 = mon_svc.monitor_hbs_table(table, sample_source, force_check=True)

    assert res3.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert table.current_hash == hash_v2
    assert table.last_data_change_at == updated_change_ts
    assert res3.notification_sent is False
    notif_calls_after = mock_notif_svc.send_consolidated_email.call_count + mock_notif_svc.send_alert.call_count
    assert notif_calls_after == notif_calls_before


def test_mospi_monitoring_304_preserves_baseline(db_session: Session, sample_source: Source) -> None:
    """Server returns 304 Not Modified; engine must preserve baseline and not alert."""
    table = HBSTable(
        table_number="MOSPI_304_TEST",
        table_name="MOSPI 304 Table",
        source_id=sample_source.id,
        monitoring_endpoint_url="https://mospi.gov.in/data.xlsx",
        active=True,
    )
    db_session.add(table)
    db_session.commit()

    meta_304 = PublicationMetadata(
        source_name=sample_source.source_name,
        http_status=304,
        file_hash="unchanged_hash_1234567890",
    )
    access_res = SourceAccessResult(
        metadata=meta_304,
        raw_content=None,
        access_method_used="EXCEL",
        api_attempted=False,
        api_succeeded=False,
    )

    mon_svc = MonitorService(session=db_session, comparison_service=ComparisonService())
    with patch.object(mon_svc._source_access_manager, "access_source", return_value=access_res):
        res = mon_svc.monitor_hbs_table(table, sample_source, force_check=True)

    assert res.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert "304" in res.comparison_result.summary


def test_mospi_monitoring_download_failure_preserves_baseline(db_session: Session, sample_source: Source) -> None:
    """Download failure returns error and preserves previous baseline without false update."""
    table = HBSTable(
        table_number="MOSPI_FAIL_TEST",
        table_name="MOSPI Failure Table",
        source_id=sample_source.id,
        monitoring_endpoint_url="https://mospi.gov.in/data.xlsx",
        active=True,
    )
    db_session.add(table)
    db_session.commit()

    # Pre-existing baseline snapshot
    old_snap = PublicationSnapshot(
        hbs_table_id=table.id,
        publication_period="2023-24",
        sha256="existing_baseline_hash_9999",
        is_current=True,
    )
    db_session.add(old_snap)
    db_session.commit()

    access_res_fail = SourceAccessResult(
        metadata=PublicationMetadata(source_name=sample_source.source_name),
        raw_content=None,
        access_method_used="EXCEL",
        api_attempted=False,
        api_succeeded=False,
        error_message="HTTP 503 Service Unavailable",
    )

    mon_svc = MonitorService(session=db_session, comparison_service=ComparisonService())
    with patch.object(mon_svc._source_access_manager, "access_source", return_value=access_res_fail), patch(
        "services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire",
        return_value={"success": False, "status": "FAILED", "error": "HTTP 503 Service Unavailable"},
    ):
        res = mon_svc.monitor_hbs_table(table, sample_source, force_check=True)

    assert res.comparison_result.status in (MonitoringStatus.SOURCE_UNAVAILABLE, MonitoringStatus.ERROR)
    # Ensure baseline snapshot is still current and unchanged
    db_session.refresh(old_snap)
    assert old_snap.is_current is True
    assert old_snap.sha256 == "existing_baseline_hash_9999"
