"""Mandatory regression tests for Run Monitoring baseline comparison and persistence.

Tests A-F against a real file-backed SQLite database (with engine/session disposal
to simulate full backend restarts):
- Test A: HASH_A -> HASH_B => NEW_DATA_DETECTED, DB stores HASH_B
- Test B: Fresh run acquiring HASH_B => NO_NEW_DATA, DB stores HASH_B, no notification
- Test C: Acquire HASH_C => NEW_DATA_DETECTED, baseline replaced with HASH_C
- Test D: Full backend restart (engine dispose + new session) between Run 1 and Run 2 => NO_NEW_DATA
- Test E: Simulated DB commit failure => old baseline preserved, table not reported updated
- Test F: Repeated runs => exactly one current PublicationSnapshot and one MonitoringState per table
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Tuple
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringState,
    MonitoringStatus,
    NotificationOutbox,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService
from services.shared_acquisition_service import SharedAcquisitionService
from services.two_stage_discovery_orchestrator import TwoStageDiscoveryResult, DiscoveryStageStatus


def _make_pdf_bytes(marker: str) -> bytes:
    """Create valid non-trivial PDF bytes for SHA-256 and ArtifactValidationService."""
    body = (
        f"%PDF-1.4\n"
        f"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        f"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        f"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >> endobj\n"
        f"% Reserve Bank of India Handbook of Statistics {marker} " + ("0123456789" * 60) + "\n"
        f"%%EOF\n"
    )
    return body.encode("utf-8")


def _make_session_factory(db_path: Path):
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def _seed_table_with_baseline(
    session: Session,
    baseline_hash: str,
    table_number: str = "005",
) -> Tuple[Source, HBSTable]:
    src = Source(
        source_name="Reserve Bank of India",
        organization="Reserve Bank of India",
        publication_name="Handbook of Statistics on the Indian Economy",
        source_url="https://rbi.org.in/hbs/table005",
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.MONTHLY,
        access_method=AccessMethod.AUTO,
        active=True,
    )
    session.add(src)
    session.flush()

    tbl = HBSTable(
        source_id=src.id,
        table_number=table_number,
        table_name="Monetary Aggregates",
        organization="Reserve Bank of India",
        website_url="https://rbi.org.in/hbs/table005",
        monitoring_endpoint_url="https://rbi.org.in/hbs/table005",
        publication_title="Monetary Aggregates",
        publication_target="Monetary Aggregates",
        current_hash=baseline_hash,
        last_check_status="NO_NEW_DATA",
        last_data_change_at=datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc),
        active=True,
    )
    session.add(tbl)
    session.flush()

    m_state = MonitoringState(
        table_id=tbl.id,
        table_number=table_number,
        current_sha256=baseline_hash,
    )
    session.add(m_state)

    snap = PublicationSnapshot(
        hbs_table_id=tbl.id,
        publication_label="Monetary Aggregates",
        publication_period="2026-01",
        document_url="https://rbi.org.in/hbs/table005.pdf",
        document_type="PDF",
        file_size=1024,
        sha256=baseline_hash,
        is_current=True,
    )
    session.add(snap)
    session.commit()
    return src, tbl


def _make_orchestrator_result(pdf_bytes: bytes, period: str = "2026-02") -> TwoStageDiscoveryResult:
    sha = hashlib.sha256(pdf_bytes).hexdigest().lower()
    meta = PublicationMetadata(
        source_name="Reserve Bank of India",
        publication_title="Monetary Aggregates",
        publication_period=period,
        publication_url="https://rbi.org.in/hbs/table005.pdf",
        document_url="https://rbi.org.in/hbs/table005.pdf",
        file_name="table005.pdf",
        content_type="application/pdf",
        artifact_type="PDF",
        file_size=len(pdf_bytes),
        file_hash=sha,
        http_status=200,
    )
    acc = SourceAccessResult(
        metadata=meta,
        raw_content=pdf_bytes,
        access_method_used="STATIC_HTTP",
        api_attempted=False,
        api_succeeded=False,
    )
    return TwoStageDiscoveryResult(
        access_result=acc,
        stage_status=DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS,
        automated_discovery_status="SUCCESS",
        interactive_browser_status="SKIPPED",
        candidates_discovered_count=1,
    )


def _run_monitoring(session: Session, table_id: int, pdf_bytes: bytes, period: str = "2026-02"):
    SharedAcquisitionService.get_instance().clear_cycle_cache()
    notif_svc = NotificationService()
    notif_svc.default_recipients = ["ops@example.com"]
    notif_svc.dispatch_outbox_entry = MagicMock(return_value=MagicMock(sent=1, failed=0, skipped=0))

    svc = MonitorService(
        session=session,
        comparison_service=ComparisonService(),
        notification_service=notif_svc,
    )
    orch_res = _make_orchestrator_result(pdf_bytes, period=period)
    with patch(
        "services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.execute_two_stage_discovery",
        return_value=orch_res,
    ):
        results = svc.run(table_ids=[table_id], bypass_lock=True)
    return results, svc


def test_a_b_c_f_baseline_lifecycle_and_single_snapshot(tmp_path: Path):
    """Tests A, B, C, and F: HASH_A -> HASH_B -> HASH_B -> HASH_C with single snapshot invariant."""
    db_path = tmp_path / "test_lifecycle.db"
    engine, SessionLocal = _make_session_factory(db_path)

    bytes_a = _make_pdf_bytes("VERSION_A")
    bytes_b = _make_pdf_bytes("VERSION_B")
    bytes_c = _make_pdf_bytes("VERSION_C")
    hash_a = hashlib.sha256(bytes_a).hexdigest().lower()
    hash_b = hashlib.sha256(bytes_b).hexdigest().lower()
    hash_c = hashlib.sha256(bytes_c).hexdigest().lower()

    with SessionLocal() as s:
        _, tbl = _seed_table_with_baseline(s, hash_a)
        table_id = tbl.id

    # Test A: First run acquires HASH_B -> NEW_DATA_DETECTED, DB stores HASH_B
    with SessionLocal() as s1:
        res_a, svc_a = _run_monitoring(s1, table_id, bytes_b, period="2026-02")
        assert len(res_a) == 1
        assert res_a[0].comparison_result.status == MonitoringStatus.NEW_DATA_DETECTED
        assert svc_a.last_run_summary["new_data_detected_count"] == 1

    with SessionLocal() as verify1:
        tbl1 = verify1.scalar(select(HBSTable).where(HBSTable.id == table_id))
        ms1 = verify1.scalar(select(MonitoringState).where(MonitoringState.table_id == table_id))
        snaps1 = verify1.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == table_id)).all()
        outbox1 = verify1.scalars(select(NotificationOutbox)).all()
        assert tbl1.current_hash == hash_b
        assert ms1.current_sha256 == hash_b
        assert len(snaps1) == 1
        assert snaps1[0].sha256 == hash_b
        assert snaps1[0].is_current is True
        assert len(outbox1) == 1

    # Test B: Second run acquires HASH_B -> NO_NEW_DATA, DB still stores HASH_B, no new notification
    with SessionLocal() as s2:
        res_b, svc_b = _run_monitoring(s2, table_id, bytes_b, period="2026-02")
        assert len(res_b) == 1
        assert res_b[0].comparison_result.status == MonitoringStatus.NO_NEW_DATA
        assert svc_b.last_run_summary["new_data_detected_count"] == 0
        assert svc_b.last_run_summary["no_new_data_count"] == 1

    with SessionLocal() as verify2:
        tbl2 = verify2.scalar(select(HBSTable).where(HBSTable.id == table_id))
        ms2 = verify2.scalar(select(MonitoringState).where(MonitoringState.table_id == table_id))
        snaps2 = verify2.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == table_id)).all()
        outbox2 = verify2.scalars(select(NotificationOutbox)).all()
        assert tbl2.current_hash == hash_b
        assert ms2.current_sha256 == hash_b
        assert len(snaps2) == 1
        assert len(outbox2) == 1  # No new notification created

    # Test C & F: Third run acquires HASH_C -> NEW_DATA_DETECTED, baseline replaced with HASH_C, 1 snapshot
    with SessionLocal() as s3:
        res_c, svc_c = _run_monitoring(s3, table_id, bytes_c, period="2026-03")
        assert len(res_c) == 1
        assert res_c[0].comparison_result.status == MonitoringStatus.NEW_DATA_DETECTED
        assert svc_c.last_run_summary["new_data_detected_count"] == 1

    with SessionLocal() as verify3:
        tbl3 = verify3.scalar(select(HBSTable).where(HBSTable.id == table_id))
        ms3 = verify3.scalar(select(MonitoringState).where(MonitoringState.table_id == table_id))
        snaps3 = verify3.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == table_id)).all()
        outbox3 = verify3.scalars(select(NotificationOutbox)).all()
        assert tbl3.current_hash == hash_c
        assert ms3.current_sha256 == hash_c
        assert len(snaps3) == 1
        assert snaps3[0].sha256 == hash_c
        assert snaps3[0].is_current is True
        assert len(outbox3) == 2

    engine.dispose()


def test_d_restart_persistence_between_runs(tmp_path: Path):
    """Test D: Simulate full backend restart (dispose engine + new engine/session) between Run 1 and Run 2."""
    db_path = tmp_path / "test_restart.db"
    bytes_a = _make_pdf_bytes("RESTART_A")
    bytes_b = _make_pdf_bytes("RESTART_B")
    hash_a = hashlib.sha256(bytes_a).hexdigest().lower()
    hash_b = hashlib.sha256(bytes_b).hexdigest().lower()

    # Boot 1: Seed HASH_A and run monitoring acquiring HASH_B
    engine1, Session1 = _make_session_factory(db_path)
    with Session1() as s:
        _, tbl = _seed_table_with_baseline(s, hash_a)
        table_id = tbl.id
    with Session1() as s_run1:
        res1, _ = _run_monitoring(s_run1, table_id, bytes_b)
        assert res1[0].comparison_result.status == MonitoringStatus.NEW_DATA_DETECTED
    engine1.dispose()

    # Boot 2 (simulated complete backend restart): Brand new engine & session factory
    engine2, Session2 = _make_session_factory(db_path)
    with Session2() as s_run2:
        res2, svc2 = _run_monitoring(s_run2, table_id, bytes_b)
        assert res2[0].comparison_result.status == MonitoringStatus.NO_NEW_DATA
        assert svc2.last_run_summary["new_data_detected_count"] == 0
        assert svc2.last_run_summary["no_new_data_count"] == 1

    with Session2() as verify:
        tbl_after = verify.scalar(select(HBSTable).where(HBSTable.id == table_id))
        assert tbl_after.current_hash == hash_b
        outbox = verify.scalars(select(NotificationOutbox)).all()
        assert len(outbox) == 1
    engine2.dispose()


def test_e_commit_failure_preserves_old_baseline_and_reports_failure(tmp_path: Path):
    """Test E: Simulate DB commit failure -> old baseline HASH_A preserved, not reported as updated."""
    db_path = tmp_path / "test_commit_fail.db"
    engine, SessionLocal = _make_session_factory(db_path)

    bytes_a = _make_pdf_bytes("COMMIT_FAIL_A")
    bytes_b = _make_pdf_bytes("COMMIT_FAIL_B")
    hash_a = hashlib.sha256(bytes_a).hexdigest().lower()

    with SessionLocal() as s:
        _, tbl = _seed_table_with_baseline(s, hash_a)
        table_id = tbl.id

    with SessionLocal() as s_fail:
        SharedAcquisitionService.get_instance().clear_cycle_cache()
        notif_svc = NotificationService()
        notif_svc.default_recipients = ["ops@example.com"]
        notif_svc.dispatch_outbox_entry = MagicMock(return_value=MagicMock(sent=1, failed=0, skipped=0))

        svc = MonitorService(
            session=s_fail,
            comparison_service=ComparisonService(),
            notification_service=notif_svc,
        )
        tbl_obj = s_fail.scalar(select(HBSTable).where(HBSTable.id == table_id))
        src_obj = s_fail.scalar(select(Source).where(Source.id == tbl_obj.source_id))
        orch_res = _make_orchestrator_result(bytes_b)

        orig_commit = s_fail.commit

        def failing_commit():
            raise OperationalError("COMMIT", {}, Exception("Simulated disk I/O error"))

        with (
            patch(
                "services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.execute_two_stage_discovery",
                return_value=orch_res,
            ),
            patch.object(s_fail, "commit", side_effect=failing_commit),
        ):
            res = svc.monitor_hbs_table(tbl_obj, src_obj, force_check=True, defer_notification=False)

        assert res.comparison_result.status == MonitoringStatus.ERROR
        assert res.notification_sent is False
        assert res.error_message is not None
        s_fail.commit = orig_commit

    # Verify DB still has HASH_A everywhere
    with SessionLocal() as verify:
        tbl_v = verify.scalar(select(HBSTable).where(HBSTable.id == table_id))
        ms_v = verify.scalar(select(MonitoringState).where(MonitoringState.table_id == table_id))
        snap_v = verify.scalar(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == table_id))
        outbox_v = verify.scalars(select(NotificationOutbox)).all()
        assert tbl_v.current_hash == hash_a
        assert ms_v.current_sha256 == hash_a
        assert snap_v.sha256 == hash_a
        assert len(outbox_v) == 0

    engine.dispose()
