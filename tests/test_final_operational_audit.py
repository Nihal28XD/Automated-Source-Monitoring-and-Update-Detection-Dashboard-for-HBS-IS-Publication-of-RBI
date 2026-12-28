"""Final Operational Audit tests: multi-table consolidated outbox and run lifecycle."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from database.models import (
    Base,
    MonitoringRun,
    NotificationOutbox,
)
from services.monitoring_job_manager import MonitoringJobManager
from services.notification_service import NotificationService


def test_multi_table_consolidated_notification_restart_and_dedup(tmp_path):
    """2 changed + 1 unchanged + 1 failed -> 1 consolidated outbox with only the 2 changed tables, survives restart."""
    db_file = str(tmp_path / "multi_notif.db")
    engine = create_engine(f"sqlite:///{db_file}", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)

    with Session() as s1:
        run = MonitoringRun(run_id="run-multi-1", status="COMPLETED", schedule_type="MANUAL_SELECTIVE")
        s1.add(run)
        s1.commit()

        # Simulate run results: 2 changed, 1 unchanged, 1 failed
        run_results = [
            {"table_id": 10, "table_number": "010", "table_name": "Table 10", "status": "NEW_DATA_DETECTED"},
            {"table_id": 11, "table_number": "011", "table_name": "Table 11", "status": "NEW_DATA_DETECTED"},
            {"table_id": 12, "table_number": "012", "table_name": "Table 12", "status": "NO_NEW_DATA"},
            {"table_id": 13, "table_number": "013", "table_name": "Table 13", "status": "ACQUISITION_FAILED"},
        ]
        changed_only = [r for r in run_results if r["status"] == "NEW_DATA_DETECTED"]
        failed_count = sum(1 for r in run_results if r["status"] == "ACQUISITION_FAILED")

        failing_email = MagicMock()
        failing_email.send_bulk_email.return_value = [
            SimpleNamespace(recipient="audit@example.org", success=False, error_message="Temporary SMTP 421")
        ]
        notif1 = NotificationService(email_service=failing_email)
        outbox = notif1.enqueue_consolidated_outbox(
            s1,
            run_id="run-multi-1",
            recipients=["audit@example.org"],
            changed_tables=changed_only,
            failed_count=failed_count,
        )
        # Duplicate enqueue for same run_id must reuse existing row
        outbox_dup = notif1.enqueue_consolidated_outbox(
            s1,
            run_id="run-multi-1",
            recipients=["audit@example.org"],
            changed_tables=changed_only,
            failed_count=failed_count,
        )
        assert outbox.id == outbox_dup.id
        res_fail = notif1.dispatch_outbox_entry(s1, outbox)
        assert res_fail.sent == 0
        assert outbox.status == "PENDING"
        s1.commit()

    engine.dispose()

    # Simulate backend restart: brand-new engine, session, and NotificationService instance
    engine2 = create_engine(f"sqlite:///{db_file}", future=True)
    Session2 = sessionmaker(bind=engine2, future=True)
    with Session2() as s2:
        ok_email = MagicMock()
        ok_email.send_bulk_email.return_value = [
            SimpleNamespace(recipient="audit@example.org", success=True, error_message=None)
        ]
        notif2 = NotificationService(email_service=ok_email)
        retries = notif2.retry_pending_outbox(s2, max_items=10)
        assert len(retries) == 1
        assert retries[0].sent == 1
        s2.commit()

        rows = s2.scalars(select(NotificationOutbox)).all()
        assert len(rows) == 1
        assert rows[0].status == "SENT"
        payload_tables = json.loads(rows[0].changed_tables_json)
        assert [t["table_number"] for t in payload_tables] == ["010", "011"]
    engine2.dispose()


def test_run_lifecycle_queue_cancellation_heartbeat_and_restart_reconciliation(tmp_path):
    """Verify MonitoringRun cooperative cancellation, heartbeat, and restart reconciliation."""
    from datetime import timedelta

    db_file = str(tmp_path / "run_lifecycle.db")
    engine = create_engine(f"sqlite:///{db_file}", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)

    with Session() as s:
        old_hb = datetime.now(timezone.utc) - timedelta(seconds=30)
        run = MonitoringRun(
            run_id="run-life-1",
            status="RUNNING",
            schedule_type="MANUAL_SELECTIVE",
            tables_total=2,
            tables_checked=1,
            started_at=old_hb,
            last_heartbeat_at=old_hb,
            current_table_number="002",
            current_stage="ACQUIRING",
        )
        s.add(run)
        s.commit()

        # Cooperative cancellation request
        cancel_res = MonitoringJobManager.request_cancellation(s, "run-life-1")
        assert cancel_res is not None
        s.refresh(run)
        assert run.cancel_requested is True

        # Simulated backend restart (no live worker thread + stale heartbeat >= 15s) -> reconciled cleanly
        reconciled = MonitoringJobManager.inspect_and_reconcile_run(s, "run-life-1")
        assert reconciled is not None
        assert reconciled.status in ("FAILED", "CANCELLED")
    engine.dispose()
