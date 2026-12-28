"""Regression tests for Done button save flow at WAITING_FOR_CONFIRMATION."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend.app import app, get_db
from database.models import (
    Base,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationSnapshot,
    Source,
)
from services.onboarding_service import OnboardingService


def _make_sqlite_session_factory(tmp_path):
    db_path = tmp_path / "test_done_save.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(bind=engine, autoflush=False, autocommit=False)


def test_done_save_validated_candidate_persists_across_fresh_session(tmp_path):
    engine, SessionLocal = _make_sqlite_session_factory(tmp_path)
    sha_v1 = "a" * 64
    content_sha = "b" * 64

    with SessionLocal() as db:
        src = Source(
            source_name="Unified Portal for Agricultural Statistics",
            organization="Unified Portal for Agricultural Statistics",
            source_url="https://upag.gov.in/area-productivity",
            publication_name="UPAg",
            frequency="DAILY",
        )
        db.add(src)
        db.flush()
        tbl = HBSTable(
            table_number="063",
            table_name="State-wise Production of Non-Foodgrains - Oilseeds",
            organization="Unified Portal for Agricultural Statistics",
            website_url="https://upag.gov.in/area-productivity",
            monitoring_endpoint_url="https://upag.gov.in/area-productivity",
            publication_title="Total Oilseeds",
            publication_name="Total Oilseeds",
            publication_target="Total Oilseeds",
            publication_keywords="production",
            frequency="DAILY",
            source_id=src.id,
        )
        other_tbl = HBSTable(
            table_number="058",
            table_name="State-wise Production of Foodgrains - Rice",
            organization="Unified Portal for Agricultural Statistics",
            website_url="https://upag.gov.in/area-productivity",
            monitoring_endpoint_url="https://upag.gov.in/area-productivity",
            publication_title="Rice",
            publication_name="Rice",
            publication_target="Rice",
            frequency="DAILY",
            source_id=src.id,
            current_hash="c" * 64,
        )
        db.add_all([tbl, other_tbl])
        db.commit()
        tbl_id = tbl.id

    def override_get_db():
        with SessionLocal() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        # Ensure Done does NOT restart acquisition (no HTTP calls made)
        with patch("scrapers.http_client.ProductionHTTPClient.get", side_effect=AssertionError("Must not re-fetch")), \
             patch("scrapers.http_client.ProductionHTTPClient.post", side_effect=AssertionError("Must not re-fetch")):
            resp = client.post(
                "/api/onboarding/save",
                json={
                    "table_id": tbl_id,
                    "is_reconfiguration": True,
                    "table_number": "063",
                    "table_name": "State-wise Production of Non-Foodgrains - Oilseeds",
                    "organization": "Unified Portal for Agricultural Statistics",
                    "source_url": "https://upag.gov.in/area-productivity",
                    "website_url": "https://upag.gov.in/area-productivity",
                    "monitoring_endpoint_url": "https://upag.gov.in/area-productivity",
                    "publication_target": "Total Oilseeds",
                    "publication_title": "Total Oilseeds",
                    "publication_keywords": "production",
                    "publication_type": "CSV",
                    "access_method": "API",
                    "frequency": "DAILY",
                    "reporting_period": "2026-27",
                    "dashboard_parameters": {"crop": "Total Oil Seeds", "metric": "Production", "year": "2026-27"},
                    "execution_id": "exec_test_063",
                    "selected_candidate": {
                        "id": "cand_adapter_1",
                        "title": "UPAg Area & Productivity - Total Oil Seeds (Production, Total, 2026-27)",
                        "document_url": "https://upag.gov.in/area-productivity",
                        "format": "CSV",
                        "sha256": sha_v1,
                        "validation_status": "VALID",
                        "discovery_method": "ADAPTER_DASHBOARD_DATA_API",
                        "acquisition_method": "API",
                        "publication_period": "2026-27",
                        # Missing upload date must NOT block saving
                        "publication_date": "",
                        "raw_metadata": {
                            "content_hash": content_sha,
                            "effective_filters": {"crop": "Total Oil Seeds", "metric": "Production", "year": "2026-27"},
                        },
                    },
                },
            )
        assert resp.status_code == 201
        body = resp.json()
        assert body["success"] is True
        assert body["data"]["workflow_stage"] == "CONFIGURATION_SAVED"
        assert body["data"]["table_id"] == tbl_id
        assert body["data"]["table_number"] == "063"
        assert body["data"]["current_hash"] == sha_v1
        assert body["data"]["current_content_hash"] == content_sha

        # Retry Done with identical candidate must NOT create duplicate snapshots
        resp_retry = client.post(
            "/api/onboarding/save",
            json={
                "table_id": tbl_id,
                "is_reconfiguration": True,
                "table_number": "063",
                "table_name": "State-wise Production of Non-Foodgrains - Oilseeds",
                "organization": "Unified Portal for Agricultural Statistics",
                "source_url": "https://upag.gov.in/area-productivity",
                "publication_target": "Total Oilseeds",
                "publication_keywords": "production",
                "selected_candidate": {
                    "id": "cand_adapter_1",
                    "title": "UPAg Area & Productivity - Total Oil Seeds (Production, Total, 2026-27)",
                    "document_url": "https://upag.gov.in/area-productivity",
                    "format": "CSV",
                    "sha256": sha_v1,
                    "validation_status": "VALID",
                    "discovery_method": "ADAPTER_DASHBOARD_DATA_API",
                },
            },
        )
        assert resp_retry.status_code == 201
    finally:
        app.dependency_overrides.pop(get_db, None)

    # Fresh session verification
    with SessionLocal() as fresh_db:
        saved_063 = fresh_db.scalar(select(HBSTable).where(HBSTable.table_number == "063"))
        assert saved_063 is not None
        assert saved_063.current_hash == sha_v1
        assert saved_063.current_content_hash == content_sha
        assert saved_063.reporting_period == "2026-27"
        assert json.loads(saved_063.dashboard_parameters)["metric"] == "Production"

        snaps = fresh_db.scalars(
            select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl_id)
        ).all()
        assert len(snaps) == 1
        assert snaps[0].is_current is True
        assert snaps[0].sha256 == sha_v1

        other_058 = fresh_db.scalar(select(HBSTable).where(HBSTable.table_number == "058"))
        assert other_058.current_hash == "c" * 64


def test_done_save_db_commit_failure_rolls_back_and_preserves_baseline(tmp_path):
    _, SessionLocal = _make_sqlite_session_factory(tmp_path)
    prev_sha = "d" * 64

    with SessionLocal() as db:
        src = Source(
            source_name="UPAg",
            organization="Unified Portal for Agricultural Statistics",
            source_url="https://upag.gov.in/area-productivity",
            publication_name="UPAg",
            frequency="DAILY",
        )
        db.add(src)
        db.flush()
        tbl = HBSTable(
            table_number="063",
            table_name="State-wise Production of Non-Foodgrains - Oilseeds",
            organization="Unified Portal for Agricultural Statistics",
            website_url="https://upag.gov.in/area-productivity",
            monitoring_endpoint_url="https://upag.gov.in/area-productivity",
            publication_target="Total Oilseeds",
            publication_keywords="production",
            frequency="DAILY",
            source_id=src.id,
            current_hash=prev_sha,
        )
        db.add(tbl)
        db.flush()
        db.add(
            MonitoringHistory(
                source_id=src.id,
                hbs_table_id=tbl.id,
                status=MonitoringStatus.NO_NEW_DATA,
                hash_value=prev_sha,
                remarks="Existing history",
            )
        )
        db.commit()
        tbl_id = tbl.id

    with SessionLocal() as db:
        with patch.object(db, "commit", side_effect=RuntimeError("Simulated DB failure")):
            ok, msg, data = OnboardingService.save_onboarded_table(
                session=db,
                config={
                    "table_id": tbl_id,
                    "is_reconfiguration": True,
                    "table_number": "063",
                    "table_name": "State-wise Production of Non-Foodgrains - Oilseeds",
                    "organization": "Unified Portal for Agricultural Statistics",
                    "source_url": "https://upag.gov.in/area-productivity",
                    "publication_target": "Total Oilseeds",
                    "publication_keywords": "production",
                },
                initial_snapshot={
                    "title": "UPAg Area & Productivity - Total Oil Seeds (Production, Total, 2026-27)",
                    "document_url": "https://upag.gov.in/area-productivity",
                    "format": "CSV",
                    "sha256": "e" * 64,
                    "validation_status": "VALID",
                    "discovery_method": "ADAPTER_DASHBOARD_DATA_API",
                },
            )
        assert ok is False
        assert "DATABASE_COMMIT_FAILED" in msg
        assert data is None

    with SessionLocal() as fresh_db:
        tbl_after = fresh_db.scalar(select(HBSTable).where(HBSTable.id == tbl_id))
        assert tbl_after.current_hash == prev_sha
        hist_count = len(fresh_db.scalars(select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tbl_id)).all())
        assert hist_count == 1


def test_done_save_shared_acquisition_and_invalid_checksum_rejection(tmp_path):
    _, SessionLocal = _make_sqlite_session_factory(tmp_path)
    shared_sha = "f" * 64

    with SessionLocal() as db:
        ok_bad, msg_bad, _ = OnboardingService.save_onboarded_table(
            session=db,
            config={
                "table_number": "063",
                "table_name": "State-wise Production of Non-Foodgrains - Oilseeds",
                "organization": "Unified Portal for Agricultural Statistics",
                "source_url": "https://upag.gov.in/area-productivity",
                "publication_target": "Total Oilseeds",
            },
            initial_snapshot={
                "title": "UPAg Area & Productivity - Total Oil Seeds (Production, Total, 2026-27)",
                "document_url": "https://upag.gov.in/area-productivity",
                "format": "CSV",
                "sha256": "invalid_short_sha",
                "validation_status": "VALID",
                "discovery_method": "ADAPTER_DASHBOARD_DATA_API",
            },
        )
        assert ok_bad is False
        assert "CHECKSUM_INVALID" in msg_bad

        ok_shared, msg_shared, data_shared = OnboardingService.save_onboarded_table(
            session=db,
            config={
                "table_number": "964",
                "table_name": "State-wise Production of Non-Foodgrains - Oilseeds (Shared)",
                "organization": "Unified Portal for Agricultural Statistics",
                "source_url": "https://upag.gov.in/area-productivity",
                "publication_target": "Total Oilseeds",
                "publication_keywords": "production",
            },
            initial_snapshot={
                "title": "UPAg Area & Productivity - Total Oil Seeds (Production, Total, 2026-27)",
                "document_url": "https://upag.gov.in/area-productivity",
                "format": "CSV",
                "sha256": shared_sha,
                "validation_status": "VALID",
                "discovery_method": "SHARED_ACQUISITION_REUSE",
                "acquisition_method": "ADAPTER_API",
            },
        )
        assert ok_shared is True, msg_shared
        assert data_shared["current_hash"] == shared_sha
        assert data_shared["workflow_stage"] == "CONFIGURATION_SAVED"
