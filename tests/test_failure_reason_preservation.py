"""Regression tests ensuring specific failure reasons are preserved from backend to API."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from utils.security import classify_failure_category, sanitize_failure_reason


def test_specific_failure_reasons_preserved_and_not_overwritten():
    cases = [
        (
            "DISCOVERY_FAILED",
            "No matching publication found on the source page.",
            "No matching publication found on the source page.",
            "CANDIDATE_NOT_FOUND",
        ),
        (
            "DISCOVERY_FAILED",
            "Could not locate report 'Consumer Price Index - Rural, Urban, Combined (All India)' on https://data.rbi.org.in/DBIE/",
            "Could not locate report 'Consumer Price Index - Rural, Urban, Combined (All India)' on https://data.rbi.org.in/DBIE/",
            "CANDIDATE_NOT_FOUND",
        ),
        (
            "EXPORT_CONTROL_NOT_READY",
            "EXPORT_CONTROL_NOT_READY: Export/download option not found in report viewer.",
            "Export/download option not found in report viewer.",
            "EXPORT_CONTROL_NOT_READY",
        ),
        (
            "DOWNLOAD_FAILED",
            "DOWNLOAD_FAILED: Timed out waiting for Excel download after clicking Export.",
            "Timed out waiting for Excel download after clicking Export.",
            "DOWNLOAD_FAILED",
        ),
        (
            "ACQUISITION_FAILED",
            "POPUP_CLOSED_BEFORE_DOWNLOAD: Report viewer closed before the document was acquired.",
            "Report viewer closed before the document was acquired.",
            "ACQUISITION_FAILED",
        ),
        (
            "ACQUISITION_FAILED",
            "BROWSER_DISCONNECTED: Browser session disconnected during acquisition.",
            "Browser session disconnected during acquisition.",
            "ACQUISITION_FAILED",
        ),
        (
            "ACCESS_RESTRICTED",
            "ACCESS_RESTRICTED: Source returned HTTP 403.",
            "Source returned HTTP 403.",
            "ACCESS_RESTRICTED",
        ),
        (
            "SOURCE_UNAVAILABLE",
            "Source returned HTTP 503 Service Unavailable.",
            "Source returned HTTP 503 Service Unavailable.",
            "SOURCE_UNAVAILABLE",
        ),
        (
            "INVALID_ARTIFACT",
            "INVALID_ARTIFACT: Downloaded document failed XLSX structural validation.",
            "Downloaded document failed XLSX structural validation.",
            "INVALID_ARTIFACT",
        ),
    ]

    for status_val, raw_msg, expected_msg, expected_cat in cases:
        sanitized = sanitize_failure_reason(raw_msg, status_val)
        category = classify_failure_category(status_val, raw_msg, raw_msg)
        assert sanitized == expected_msg
        assert category == expected_cat


def test_unexpected_exception_strips_traceback_and_secrets_while_preserving_reason():
    tb = (
        "Traceback (most recent call last):\n"
        '  File "D:\\RBI_Monitor\\services\\monitor_service.py", line 123, in check_table\n'
        "    raise RuntimeError('Unexpected parser failure for token=secret_xyz_123')\n"
        "RuntimeError: Unexpected parser failure for token=secret_xyz_123"
    )
    sanitized = sanitize_failure_reason(tb, "TECHNICAL_FAILURE")
    assert "Unexpected parser failure" in sanitized
    assert "secret_xyz_123" not in sanitized
    assert "Traceback" not in sanitized
    assert "monitor_service.py" not in sanitized


def test_bare_enum_codes_map_to_human_readable_messages():
    assert sanitize_failure_reason("ACQUISITION_FAILED", "ACQUISITION_FAILED") == "Document acquisition could not be completed."
    assert sanitize_failure_reason("POPUP_CLOSED_BEFORE_DOWNLOAD", "ACQUISITION_FAILED") == "Report viewer closed before the document was acquired."
    assert sanitize_failure_reason("DISCOVERY_FAILED", "DISCOVERY_FAILED") == "No matching publication found on the source page."


def test_specific_adapter_timeout_preserved_end_to_end_through_db_and_api_format(tmp_path):
    from unittest.mock import MagicMock, patch
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker
    from database.models import Base, HBSTable, MonitoringHistory, Source, UpdateFrequency, ValidationEvidence
    from scrapers.base_scraper import PublicationMetadata
    from scrapers.source_access import SourceAccessResult
    from services.monitor_service import MonitorService

    db_file = str(tmp_path / "err_e2e.db")
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    specific_msg = "Timed out waiting for Excel download after clicking Export"
    with Session() as s:
        url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages"
        src = Source(source_name="RBI DBIE", publication_name="RBI DBIE", source_url=url, organization="RBI", frequency=UpdateFrequency.MONTHLY, active=True)
        s.add(src); s.flush()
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
        s.add(tbl); s.commit()

        meta = PublicationMetadata(
            source_name="HBS-IS Table 109",
            publication_url=url,
            remarks=f"DOWNLOAD_FAILED: {specific_msg}",
        )
        two_stage = MagicMock()
        two_stage.access_result = SourceAccessResult(
            metadata=meta,
            raw_content=None,
            access_method_used="REPORT_VIEWER",
            api_attempted=False,
            api_succeeded=False,
            error_message="DOWNLOAD_FAILED",  # bare enum in error_message, specific reason in remarks!
        )
        two_stage.stage_status = "MONITORING_FAILED"
        two_stage.automated_discovery_status = "FAILED"
        two_stage.interactive_browser_status = "FAILED"

        svc = MonitorService(session=s)
        with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.get_instance") as m_orch, \
             patch("services.shared_acquisition_service.SharedAcquisitionService.get_cycle_acquisition", return_value=None), \
             patch.object(svc, "_send_notifications_for_result", create=True):
            m_orch.return_value.execute_two_stage_discovery.return_value = two_stage
            res = svc.check_single_hbs_table(tbl.id)

        hist = s.scalars(select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tbl.id).order_by(MonitoringHistory.id.desc())).first()
        ev = s.scalars(select(ValidationEvidence).where(ValidationEvidence.hbs_table_id == tbl.id).order_by(ValidationEvidence.id.desc())).first()
        assert specific_msg in (res.error_message or "")
        assert specific_msg in (hist.remarks or "")
        assert specific_msg in (ev.diagnostics_redacted or "")
        assert sanitize_failure_reason(hist.remarks, res.status.value) == specific_msg
    engine.dispose()


def test_dashboard_service_get_all_tables_diagnostic_reason_safe(tmp_path):
    """DashboardService.get_all_tables() must import sanitize_failure_reason and handle null/empty/non-empty remarks."""
    from datetime import datetime, timezone
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from database.models import (
        AccessMethod,
        Base,
        HBSTable,
        MonitoringHistory,
        MonitoringStatus,
        PublicationType,
        Source,
        UpdateFrequency,
    )
    from services.dashboard_service import DashboardService

    db_file = str(tmp_path / "test_dash.db")
    engine = create_engine(f"sqlite:///{db_file}", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)

    with Session() as s:
        src = Source(
            source_name="RBI DBIE",
            organization="RBI",
            source_url="https://data.rbi.org.in/DBIE/",
            publication_name="RBI DBIE",
            publication_type=PublicationType.AUTO,
            frequency=UpdateFrequency.MONTHLY,
            access_method=AccessMethod.AUTO,
            active=True,
        )
        s.add(src)
        s.flush()

        t_no_hist = HBSTable(table_number="001", table_name="No History", source_id=src.id, active=True)
        t_null_rem = HBSTable(table_number="002", table_name="Null Remarks", source_id=src.id, active=True)
        t_empty_rem = HBSTable(table_number="003", table_name="Empty Remarks", source_id=src.id, active=True)
        t_with_rem = HBSTable(table_number="004", table_name="With Remarks", source_id=src.id, active=True)
        s.add_all([t_no_hist, t_null_rem, t_empty_rem, t_with_rem])
        s.flush()

        now = datetime.now(timezone.utc)
        s.add_all([
            MonitoringHistory(hbs_table_id=t_null_rem.id, source_id=src.id, status=MonitoringStatus.NO_NEW_DATA, remarks=None, detected_at=now),
            MonitoringHistory(hbs_table_id=t_empty_rem.id, source_id=src.id, status=MonitoringStatus.NO_NEW_DATA, remarks="", detected_at=now),
            MonitoringHistory(
                hbs_table_id=t_with_rem.id,
                source_id=src.id,
                status=MonitoringStatus.DOWNLOAD_FAILED,
                remarks="DOWNLOAD_FAILED: Timed out waiting for Excel download after clicking Export",
                detected_at=now,
            ),
        ])
        s.commit()

        rows = DashboardService.get_all_tables(s)
        by_num = {r["table_number"]: r for r in rows}
        assert by_num["001"]["diagnostic_reason"] is None
        assert by_num["002"]["diagnostic_reason"] is None
        assert by_num["003"]["diagnostic_reason"] is None
        assert by_num["004"]["diagnostic_reason"] == "Timed out waiting for Excel download after clicking Export"

    engine.dispose()
