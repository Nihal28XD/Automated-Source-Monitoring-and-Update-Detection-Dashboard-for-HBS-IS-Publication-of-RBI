"""Production Readiness Audit tests: SMTP/Outbox, PDF/CSV canonical hashing, and DB integrity."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import fitz  # PyMuPDF
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringRun,
    MonitoringStatus,
    NotificationOutbox,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from email_notifications.email_service import EmailService
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.artifact_validation_service import ArtifactValidationService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService


def _make_pdf_bytes(text_lines: list[str], producer: str, creation_date: str) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    y = 72
    for ln in text_lines:
        page.insert_text((72, y), ln, fontsize=11)
        y += 18
    doc.set_metadata({"producer": producer, "creationDate": creation_date, "modDate": creation_date})
    raw = doc.tobytes()
    doc.close()
    return raw


def test_smtp_starttls_ssl_auth_and_outbox_retry_without_reacquisition(tmp_path):
    # 1. Verify STARTTLS (587) and SSL (465) + auth modes via mocked smtplib
    with patch("email_notifications.email_service.SMTP") as m_smtp, \
         patch("email_notifications.email_service.SMTP_SSL") as m_ssl:
        svc_tls = EmailService(
            smtp_server="smtp.example.org",
            smtp_port=587,
            email_username="user@example.org",
            email_password="app-password-16ch",
            smtp_use_tls=True,
        )
        svc_tls._create_server("smtp.example.org", 587, 10, True)
        m_smtp.assert_called_once()
        assert m_smtp.return_value.starttls.called
        assert m_smtp.return_value.login.called

        svc_ssl = EmailService(
            smtp_server="smtp.example.org",
            smtp_port=465,
            email_username="user@example.org",
            email_password="app-password-16ch",
            smtp_use_tls=True,
        )
        svc_ssl._create_server("smtp.example.org", 465, 10, True)
        m_ssl.assert_called_once()
        assert m_ssl.return_value.login.called

    # 2. Verify consolidated outbox deduplication, failure persistence, and retry without reacquisition
    db_file = str(tmp_path / "outbox.db")
    engine = create_engine(f"sqlite:///{db_file}", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)

    with Session() as s:
        run = MonitoringRun(run_id="run-outbox-1", status="COMPLETED", schedule_type="MANUAL_SELECTIVE")
        s.add(run)
        s.commit()

        fake_email = MagicMock()
        fake_email.send_bulk_email.side_effect = [
            [SimpleNamespace(recipient="ops@example.org", success=False, error_message="Temporary 421 timeout")],
            [SimpleNamespace(recipient="ops@example.org", success=True, error_message=None)],
        ]
        notif = NotificationService(email_service=fake_email)

        # Enqueue with duplicate table entries -> deduplicated to 1 entry
        changed = [
            {"table_id": 1, "table_number": "001", "table_name": "Table A", "status": "NEW_DATA_DETECTED"},
            {"table_id": 1, "table_number": "001", "table_name": "Table A", "status": "NEW_DATA_DETECTED"},
        ]
        outbox1 = notif.enqueue_consolidated_outbox(
            s, run_id="run-outbox-1", recipients=["ops@example.org"], changed_tables=changed, failed_count=0
        )
        outbox2 = notif.enqueue_consolidated_outbox(
            s, run_id="run-outbox-1", recipients=["ops@example.org"], changed_tables=changed, failed_count=0
        )
        assert outbox1.id == outbox2.id
        s.commit()

        # First dispatch fails -> PENDING, retry_count=1
        r1 = notif.dispatch_outbox_entry(s, outbox1)
        assert r1.sent == 0 and r1.failed == 1
        assert outbox1.status == "PENDING"
        assert outbox1.retry_count == 1
        s.commit()

        # Retry succeeds without any source re-acquisition -> SENT
        retries = notif.retry_pending_outbox(s, max_items=5)
        assert len(retries) == 1 and retries[0].sent == 1
        assert outbox1.status == "SENT"
        assert outbox1.sent_at is not None

        all_rows = s.scalars(select(NotificationOutbox)).all()
        assert len(all_rows) == 1
    engine.dispose()


def test_pdf_canonical_hashing_ignores_metadata_and_detects_content_change():
    lines_a = [
        "Consumer Price Index Bulletin",
        "Reporting Period: November 2026",
        "Rural: 185.20  Urban: 182.40  Combined: 183.90",
    ]
    lines_b = [
        "Consumer Price Index Bulletin",
        "Reporting Period: November 2026",
        "Rural: 185.99  Urban: 182.40  Combined: 183.90",
    ]
    pdf_a1 = _make_pdf_bytes(lines_a, producer="Generator v1", creation_date="D:20261201100000Z")
    pdf_a2 = _make_pdf_bytes(lines_a, producer="Generator v2", creation_date="D:20261218150000Z")
    pdf_b = _make_pdf_bytes(lines_b, producer="Generator v1", creation_date="D:20261201100000Z")

    assert hashlib.sha256(pdf_a1).hexdigest() != hashlib.sha256(pdf_a2).hexdigest()
    res_a1 = ArtifactValidationService.verify_acquisition_integrity(pdf_a1, filename="cpi.pdf", mime_type="application/pdf")
    res_a2 = ArtifactValidationService.verify_acquisition_integrity(pdf_a2, filename="cpi.pdf", mime_type="application/pdf")
    res_b = ArtifactValidationService.verify_acquisition_integrity(pdf_b, filename="cpi.pdf", mime_type="application/pdf")

    assert res_a1.valid and res_a2.valid and res_b.valid
    assert res_a1.sha256 != res_a2.sha256
    assert res_a1.canonical_content_hash is not None
    assert res_a1.canonical_content_hash == res_a2.canonical_content_hash
    assert res_b.canonical_content_hash != res_a1.canonical_content_hash


def test_csv_canonical_hashing_normalizes_encoding_and_detects_cell_or_order_change():
    csv_utf8 = b"Period,Rural,Urban,Combined\nNOV-2026,110.08,108.25,109.16\nOCT-2026,109.50,107.90,108.70\n"
    csv_bom_crlf = "\ufeffPeriod,Rural,Urban,Combined\r\nNOV-2026,110.08,108.25,109.16\r\nOCT-2026,109.50,107.90,108.70\r\n".encode("utf-8")
    csv_changed_cell = b"Period,Rural,Urban,Combined\nNOV-2026,110.09,108.25,109.16\nOCT-2026,109.50,107.90,108.70\n"
    csv_reordered = b"Period,Rural,Urban,Combined\nOCT-2026,109.50,107.90,108.70\nNOV-2026,110.08,108.25,109.16\n"

    r1 = ArtifactValidationService.verify_acquisition_integrity(csv_utf8, filename="data.csv", mime_type="text/csv")
    r2 = ArtifactValidationService.verify_acquisition_integrity(csv_bom_crlf, filename="data.csv", mime_type="text/csv")
    r3 = ArtifactValidationService.verify_acquisition_integrity(csv_changed_cell, filename="data.csv", mime_type="text/csv")
    r4 = ArtifactValidationService.verify_acquisition_integrity(csv_reordered, filename="data.csv", mime_type="text/csv")

    assert r1.valid and r2.valid and r3.valid and r4.valid
    assert r1.sha256 != r2.sha256
    assert r1.canonical_content_hash == r2.canonical_content_hash
    assert r3.canonical_content_hash != r1.canonical_content_hash
    assert r4.canonical_content_hash != r1.canonical_content_hash


def test_monitoring_integrity_pdf_lifecycle_and_single_snapshot(tmp_path):
    db_file = str(tmp_path / "integrity.db")
    engine = create_engine(f"sqlite:///{db_file}", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True)

    pdf_1 = _make_pdf_bytes(["Monthly CPI Report", "November 2026", "Combined: 183.9"], "Gen1", "D:20261201000000Z")
    pdf_2 = _make_pdf_bytes(["Monthly CPI Report", "November 2026", "Combined: 183.9"], "Gen2", "D:20261218000000Z")
    pdf_3 = _make_pdf_bytes(["Monthly CPI Report", "December 2026", "Combined: 184.5"], "Gen2", "D:20261219000000Z")

    def _mk_ts(raw_b, status="AUTOMATED_ACQUISITION_SUCCESS", err=None):
        sha = ArtifactValidationService.validate_and_hash_bytes(raw_b, filename="rep.pdf").sha256 if raw_b else None
        meta = PublicationMetadata(
            source_name="Official Portal",
            publication_title="Monthly CPI Report",
            publication_url="https://example.gov.in/cpi",
            document_url="https://example.gov.in/cpi.pdf",
            http_status=200 if raw_b else 500,
            file_hash=sha,
            file_size=len(raw_b) if raw_b else 0,
            artifact_type="PDF" if raw_b else None,
            remarks=err,
        )
        ar = SourceAccessResult(
            raw_content=raw_b, metadata=meta, access_method_used="STATIC_HTML",
            api_attempted=False, api_succeeded=False, error_message=err,
        )
        return SimpleNamespace(
            stage_status=status, access_result=ar,
            automated_discovery_status="SUCCESS" if raw_b else "FAILED",
            interactive_browser_status="NOT_REQUIRED",
            candidates_discovered_count=1 if raw_b else 0,
            diagnostics=[],
        )

    with Session() as s:
        src = Source(
            source_name="Official Portal", organization="MOSPI",
            source_url="https://example.gov.in/cpi", publication_name="Monthly CPI Report",
            publication_type=PublicationType.PDF, frequency=UpdateFrequency.MONTHLY,
            access_method=AccessMethod.AUTO, active=True,
        )
        s.add(src)
        s.flush()
        tbl = HBSTable(
            table_number="010", table_name="CPI", source_id=src.id,
            publication_name="Monthly CPI Report", publication_target="Monthly CPI Report",
            monitoring_endpoint_url="https://example.gov.in/cpi", access_method=AccessMethod.AUTO, active=True,
        )
        s.add(tbl)
        s.commit()

        svc = MonitorService(session=s)
        with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.get_instance") as m_orch, \
             patch("services.shared_acquisition_service.SharedAcquisitionService.get_cycle_acquisition", return_value=None), \
             patch.object(svc, "_send_notifications_for_result", create=True):

            # 1. First valid acquisition -> BASELINE_ESTABLISHED
            m_orch.return_value.execute_two_stage_discovery.return_value = _mk_ts(pdf_1)
            res1 = svc.check_single_hbs_table(tbl.id)
            assert res1.status == MonitoringStatus.BASELINE_ESTABLISHED
            s.refresh(tbl)
            b1 = (tbl.current_hash, tbl.current_content_hash)

            # 2. Metadata-only regenerated PDF -> NO_NEW_DATA, baseline preserved
            m_orch.return_value.execute_two_stage_discovery.return_value = _mk_ts(pdf_2)
            res2 = svc.check_single_hbs_table(tbl.id)
            assert res2.status == MonitoringStatus.NO_NEW_DATA
            s.refresh(tbl)
            assert (tbl.current_hash, tbl.current_content_hash) == b1

            # 3. Failed check / invalid payload -> NEVER NO_NEW_DATA, baseline preserved
            m_orch.return_value.execute_two_stage_discovery.return_value = _mk_ts(
                b"<html>error</html>", status="INVALID_ARTIFACT", err="INVALID_ARTIFACT: HTML error page"
            )
            res_fail = svc.check_single_hbs_table(tbl.id)
            assert res_fail.status == MonitoringStatus.INVALID_ARTIFACT
            s.refresh(tbl)
            assert (tbl.current_hash, tbl.current_content_hash) == b1

            # 4. Changed logical PDF -> NEW_DATA_DETECTED, baseline updated, 1 current snapshot
            m_orch.return_value.execute_two_stage_discovery.return_value = _mk_ts(pdf_3)
            res3 = svc.check_single_hbs_table(tbl.id)
            assert res3.status == MonitoringStatus.NEW_DATA_DETECTED
            s.refresh(tbl)
            assert (tbl.current_hash, tbl.current_content_hash) != b1

            snaps = s.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).all()
            assert len(snaps) == 1
            assert snaps[0].sha256 == tbl.current_hash
            assert snaps[0].content_hash == tbl.current_content_hash
    engine.dispose()
