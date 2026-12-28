"""Acceptance tests for consolidated monitoring, latest-only baseline replacement, and SMTP email outbox."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
from unittest.mock import patch

import openpyxl
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from database.models import (
    Base,
    HBSTable,
    MonitoringState,
    NotificationOutbox,
    PublicationSnapshot,
    Source,
    UpdateFrequency,
)
from email_notifications.email_service import BulkEmailReportItem
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.monitor_service import MonitorService
from services.notification_service import NotificationService
from services.scheduler_status_service import SchedulerStatusService
from services.two_stage_discovery_orchestrator import (
    DiscoveryStageStatus,
    TwoStageDiscoveryOrchestrator,
    TwoStageDiscoveryResult,
)


def _make_xlsx(val: str) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Sr. No.", "State", "Value"])
    ws.append(["1", "Andhra Pradesh", val])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _setup_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    return Session()


def test_consolidated_run_latest_only_baseline_and_one_smtp_email():
    db = _setup_db()
    try:
        src = Source(
            source_name="RBI DBIE",
            organization="RBI",
            source_url="https://data.rbi.org.in/DBIE/",
            publication_name="Stats",
            frequency=UpdateFrequency.DAILY,
            active=True,
        )
        db.add(src)
        db.flush()

        b1_old = _make_xlsx("100")
        h1_old = hashlib.sha256(b1_old).hexdigest()
        b1_new = _make_xlsx("101")
        h1_new = hashlib.sha256(b1_new).hexdigest()

        b2_old = _make_xlsx("200")
        h2_old = hashlib.sha256(b2_old).hexdigest()
        b2_new = _make_xlsx("202")
        h2_new = hashlib.sha256(b2_new).hexdigest()

        b3_same = _make_xlsx("300")
        h3_same = hashlib.sha256(b3_same).hexdigest()

        b4_keep = _make_xlsx("400")
        h4_keep = hashlib.sha256(b4_keep).hexdigest()

        t1 = HBSTable(table_number="101", table_name="T1", source_id=src.id, organization="RBI", monitoring_endpoint_url="https://data.rbi.org.in/1.xlsx", publication_target="T1", current_hash=h1_old, active=True)
        t2 = HBSTable(table_number="102", table_name="T2", source_id=src.id, organization="RBI", monitoring_endpoint_url="https://data.rbi.org.in/2.xlsx", publication_target="T2", current_hash=h2_old, active=True)
        t3 = HBSTable(table_number="103", table_name="T3", source_id=src.id, organization="RBI", monitoring_endpoint_url="https://data.rbi.org.in/3.xlsx", publication_target="T3", current_hash=h3_same, active=True)
        t4 = HBSTable(table_number="104", table_name="T4", source_id=src.id, organization="RBI", monitoring_endpoint_url="https://data.rbi.org.in/4.xlsx", publication_target="T4", current_hash=h4_keep, active=True)
        db.add_all([t1, t2, t3, t4])
        db.commit()

        db.add(PublicationSnapshot(hbs_table_id=t1.id, publication_label="T1", publication_period="Old", document_url=t1.monitoring_endpoint_url, document_type="XLSX", sha256=h1_old, is_current=True))
        db.commit()

        payload_map = {
            "101": (b1_new, h1_new),
            "102": (b2_new, h2_new),
            "103": (b3_same, h3_same),
            "104": (b"PK\x03\x04corrupt_xl/", "deadbeef" * 8),  # Invalid Excel must preserve h4_keep
        }

        def fake_discover(table, source, previous_metadata=None, source_access_manager=None, source_cache=None, **kwargs):
            raw, sha = payload_map[table.table_number]
            meta = PublicationMetadata(
                source_name="RBI DBIE",
                publication_title=table.table_name,
                publication_url=table.monitoring_endpoint_url,
                document_url=table.monitoring_endpoint_url,
                file_name=f"{table.table_number}.xlsx",
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                file_hash=sha,
                file_size=len(raw),
                http_status=200,
            )
            return TwoStageDiscoveryResult(
                access_result=SourceAccessResult(metadata=meta, raw_content=raw, access_method_used="AUTO", api_attempted=False, api_succeeded=False),
                stage_status=DiscoveryStageStatus.AUTOMATED_SUCCESS,
                automated_discovery_status="SUCCESS",
                interactive_browser_status="SKIPPED",
            )

        notif_svc = NotificationService(default_recipients=["ops@example.org"])
        sent_calls = []

        def fake_smtp_send(recipients, subject, body, attachments=None, html_body=None):
            sent_calls.append({"recipients": recipients, "subject": subject, "body": body, "html_body": html_body})
            return [BulkEmailReportItem(recipient=r, success=True) for r in recipients]

        svc = MonitorService(db, notification_service=notif_svc)
        with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", side_effect=fake_discover), patch.object(
            notif_svc._email_service, "send_bulk_email", side_effect=fake_smtp_send
        ):
            results = svc.run(force_all=True, schedule_type="MANUAL_ALL")

        assert len(results) == 4
        # 1. Exactly ONE consolidated SMTP email sent for both changed tables (101, 102)
        assert len(sent_calls) == 1
        assert "101" in sent_calls[0]["body"] and "102" in sent_calls[0]["body"]
        assert "103" not in sent_calls[0]["body"] and "104" not in sent_calls[0]["body"]
        assert "1 table check(s) failed" in sent_calls[0]["body"]

        # 2. Baselines replaced in-place (latest-only) and failed table preserved
        db.expire_all()
        assert db.scalar(select(HBSTable).where(HBSTable.id == t1.id)).current_hash == h1_new
        assert db.scalar(select(HBSTable).where(HBSTable.id == t2.id)).current_hash == h2_new
        assert db.scalar(select(HBSTable).where(HBSTable.id == t3.id)).current_hash == h3_same
        assert db.scalar(select(HBSTable).where(HBSTable.id == t4.id)).current_hash == h4_keep

        # 3. Only ONE PublicationSnapshot row remains for t1 with new hash
        snaps_t1 = db.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == t1.id)).all()
        assert len(snaps_t1) == 1 and snaps_t1[0].sha256 == h1_new
        ms_t1 = db.scalar(select(MonitoringState).where(MonitoringState.table_id == t1.id))
        assert ms_t1 is not None and ms_t1.current_sha256 == h1_new

        # 4. Second run with unchanged bytes generates NO email
        sent_calls.clear()
        payload_map["101"] = (b1_new, h1_new)
        payload_map["102"] = (b2_new, h2_new)
        with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", side_effect=fake_discover), patch.object(
            notif_svc._email_service, "send_bulk_email", side_effect=fake_smtp_send
        ):
            svc.run(force_all=True, schedule_type="MANUAL_ALL")
        assert len(sent_calls) == 0

        # 5. Third run with another content change on t1 detects change
        b1_v3 = _make_xlsx("999")
        h1_v3 = hashlib.sha256(b1_v3).hexdigest()
        payload_map["101"] = (b1_v3, h1_v3)
        with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", side_effect=fake_discover), patch.object(
            notif_svc._email_service, "send_bulk_email", side_effect=fake_smtp_send
        ):
            svc.run(force_all=True, schedule_type="MANUAL_ALL")
        assert len(sent_calls) == 1
        assert db.scalar(select(HBSTable).where(HBSTable.id == t1.id)).current_hash == h1_v3
    finally:
        db.close()


def test_outbox_retry_without_reacquisition_and_dedup():
    db = _setup_db()
    try:
        notif_svc = NotificationService(default_recipients=["ops@example.org"])
        outbox = notif_svc.enqueue_consolidated_outbox(
            db,
            run_id="run-xyz-1",
            changed_tables=[
                {"table_number": "150", "table_name": "PMGSY", "publication_title": "PMGSY", "reporting_period": "2026-12"},
                {"table_number": "150", "table_name": "PMGSY", "publication_title": "PMGSY", "reporting_period": "2026-12"},
            ],
            failed_count=0,
        )
        assert outbox is not None
        assert outbox.status == "PENDING"
        items = json.loads(outbox.changed_tables_json)
        assert len(items) == 1
        assert "sha256" not in outbox.changed_tables_json.lower()

        # First attempt fails -> remains PENDING, retry_count=1
        with patch.object(
            notif_svc._email_service,
            "send_bulk_email",
            return_value=[BulkEmailReportItem(recipient="ops@example.org", success=False, error_message="SMTP 421 temporary failure")],
        ):
            res1 = notif_svc.dispatch_outbox_entry(db, outbox)
        assert res1.sent == 0 and outbox.status == "PENDING" and outbox.retry_count == 1

        # Retry succeeds without document acquisition -> status SENT
        with patch.object(
            notif_svc._email_service,
            "send_bulk_email",
            return_value=[BulkEmailReportItem(recipient="ops@example.org", success=True)],
        ) as mock_send:
            retry_res = notif_svc.retry_pending_outbox(db)
        assert len(retry_res) == 1 and retry_res[0].sent == 1
        assert outbox.status == "SENT" and outbox.sent_at is not None
        assert mock_send.called

        # Duplicate dispatch prevention: already-SENT outbox entry must be skipped
        with patch.object(notif_svc._email_service, "send_bulk_email") as mock_dup:
            dup_res = notif_svc.dispatch_outbox_entry(db, outbox)
        assert dup_res.duplicate_skipped is True
        mock_dup.assert_not_called()
    finally:
        db.close()


def test_outbox_recovery_after_restart(tmp_path):
    db_file = tmp_path / "outbox_restart.db"
    engine1 = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine1)
    S1 = sessionmaker(bind=engine1)
    s1 = S1()
    notif1 = NotificationService(default_recipients=["ops@example.org"])
    outbox1 = notif1.enqueue_consolidated_outbox(
        s1,
        run_id="run-restart-001",
        changed_tables=[{"table_number": "108", "table_name": "CPI", "publication_title": "CPI", "reporting_period": "Oct 2026"}],
        failed_count=0,
    )
    assert outbox1 is not None and outbox1.status == "PENDING"
    s1.commit()
    s1.close()
    engine1.dispose()

    engine2 = create_engine(f"sqlite:///{db_file}")
    S2 = sessionmaker(bind=engine2)
    s2 = S2()
    try:
        notif2 = NotificationService(default_recipients=["ops@example.org"])
        with patch.object(
            notif2._email_service,
            "send_bulk_email",
            return_value=[BulkEmailReportItem(recipient="ops@example.org", success=True)],
        ) as mock_send:
            res = notif2.retry_pending_outbox(s2)
            s2.commit()
        assert len(res) == 1 and res[0].sent == 1
        assert mock_send.called
        persisted = s2.scalar(select(NotificationOutbox).where(NotificationOutbox.monitoring_run_id == "run-restart-001"))
        assert persisted is not None and persisted.status == "SENT"
    finally:
        s2.close()
        engine2.dispose()


def test_concurrent_run_lock():
    db = _setup_db()
    try:
        assert SchedulerStatusService.acquire_run_lock(db) is True
        svc2 = MonitorService(db)
        res = svc2.run(force_all=True, bypass_lock=False)
        assert res == []
        SchedulerStatusService.release_run_lock(db)
    finally:
        db.close()
