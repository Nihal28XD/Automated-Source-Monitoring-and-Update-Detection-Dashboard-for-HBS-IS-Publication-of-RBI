"""Backend tests for manual candidate selection, Done save acquisition, SHA-256 baseline, and copy isolation."""

from __future__ import annotations

import hashlib
import io
import os
import sys
from unittest.mock import patch

import openpyxl
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from database.models import Base, HBSTable, MonitoringState, PublicationSnapshot, Source, UpdateFrequency
from services.onboarding_service import OnboardingService


def _make_xlsx(label: str) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Table 2.1"
    ws.append(["Table No. 2.1", label, "March 2026"])
    ws.append(["Sr. No.", "Category", "Outstanding Loans"])
    ws.append(["1", "Up to Rs. 25,000", "12345"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_manual_selected_candidate_acquired_verified_and_persisted():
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

        old_sha = "0" * 64
        tbl = HBSTable(
            table_number="156",
            table_name="State-wise Credit by Scheduled Commercial Banks in India",
            source_id=src.id,
            organization="RBI",
            monitoring_endpoint_url="https://data.rbi.org.in/DBIE/",
            publication_target="Table No. 2.1 Credit Limit of SCBs",
            current_hash=old_sha,
            active=True,
        )
        db.add(tbl)
        db.commit()

        cand2_bytes = _make_xlsx("Candidate 2 SCBs March 2026")
        cand2_sha = hashlib.sha256(cand2_bytes).hexdigest()

        # Candidate 2 passed from frontend without sha256 -> backend must acquire & validate exact candidate 2 URL
        cand2_snap = {
            "id": "cand-2",
            "title": "Table No. 2.1 Credit Limit of SCBs - Edition 2",
            "document_url": "https://data.rbi.org.in/DBIE/cand2.xlsx",
            "format": "XLSX",
            "reporting_period": "March 2026",
            "validation_status": "UNVALIDATED",
            "discovery_method": "INTERACTIVE_BROWSER",
            "acquisition_method": "INTERACTIVE_BROWSER",
        }

        with patch.object(
            OnboardingService,
            "validate_candidate_document",
            return_value={
                "valid": True,
                "sha256": cand2_sha,
                "file_size": len(cand2_bytes),
                "artifact_type": "XLSX",
                "reporting_period": "March 2026",
                "publication_year": 2026,
                "candidate": {
                    "id": "cand-2",
                    "title": cand2_snap["title"],
                    "document_url": cand2_snap["document_url"],
                    "format": "XLSX",
                    "sha256": cand2_sha,
                    "file_size": len(cand2_bytes),
                    "reporting_period": "March 2026",
                    "validation_status": "VALID",
                },
            },
        ) as mock_val:
            ok, msg, data = OnboardingService.save_onboarded_table(
                db,
                {
                    "table_id": tbl.id,
                    "table_number": "156",
                    "table_name": tbl.table_name,
                    "organization": "RBI",
                    "source_url": src.source_url,
                    "monitoring_endpoint_url": cand2_snap["document_url"],
                    "publication_target": tbl.publication_target,
                    "publication_keywords": "",
                    "reporting_period": "March 2026",
                    "is_reconfiguration": True,
                },
                initial_snapshot=cand2_snap,
            )

        assert ok is True, f"Expected save success, got: {msg}"
        mock_val.assert_called_once()
        assert mock_val.call_args.kwargs["candidate_url"] == "https://data.rbi.org.in/DBIE/cand2.xlsx"

        db.expire_all()
        persisted = db.scalar(select(HBSTable).where(HBSTable.id == tbl.id))
        assert persisted.current_hash == cand2_sha
        m_state = db.scalar(select(MonitoringState).where(MonitoringState.table_id == tbl.id))
        assert m_state is not None and m_state.current_sha256 == cand2_sha
        snap = db.scalar(
            select(PublicationSnapshot).where(
                PublicationSnapshot.hbs_table_id == tbl.id,
                PublicationSnapshot.is_current == True,  # noqa: E712
            )
        )
        assert snap is not None and snap.sha256 == cand2_sha
    finally:
        db.close()


def test_failed_selected_candidate_acquisition_preserves_baseline_and_copy_isolation():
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

        baseline_152 = "a" * 64
        t152 = HBSTable(
            table_number="152",
            table_name="Table 152 Source",
            source_id=src.id,
            organization="RBI",
            monitoring_endpoint_url="https://data.rbi.org.in/DBIE/t152",
            publication_target="Table 152 Target",
            current_hash=baseline_152,
            active=True,
        )
        t153 = HBSTable(
            table_number="153",
            table_name="Table 153 Dest",
            source_id=src.id,
            organization="RBI",
            monitoring_endpoint_url="https://data.rbi.org.in/DBIE/",
            publication_target="Table 153 Target",
            current_hash=None,
            active=True,
        )
        db.add_all([t152, t153])
        db.commit()

        # Failed acquisition on t152 must preserve baseline_152
        with patch.object(
            OnboardingService,
            "validate_candidate_document",
            return_value={"valid": False, "error": "HTTP 404 Not Found", "sha256": None},
        ):
            ok_fail, msg_fail, _ = OnboardingService.save_onboarded_table(
                db,
                {
                    "table_id": t152.id,
                    "table_number": "152",
                    "table_name": t152.table_name,
                    "organization": "RBI",
                    "source_url": src.source_url,
                    "monitoring_endpoint_url": "https://data.rbi.org.in/DBIE/missing.xlsx",
                    "publication_target": t152.publication_target,
                    "is_reconfiguration": True,
                },
                initial_snapshot={
                    "id": "cand-missing",
                    "title": "Table 152 Target",
                    "document_url": "https://data.rbi.org.in/DBIE/missing.xlsx",
                    "validation_status": "UNVALIDATED",
                },
            )
        assert ok_fail is False
        assert "404" in msg_fail
        db.expire_all()
        assert db.scalar(select(HBSTable).where(HBSTable.id == t152.id)).current_hash == baseline_152
        # Destination t153 remains completely isolated (no baseline copied from t152)
        assert db.scalar(select(HBSTable).where(HBSTable.id == t153.id)).current_hash is None
    finally:
        db.close()
