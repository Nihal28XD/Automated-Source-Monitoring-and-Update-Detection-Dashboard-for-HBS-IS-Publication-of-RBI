"""Regression tests for Source Configuration Save and Database Persistence after Publication Selection.

Validates that:
1. Selecting a publication and saving via Done endpoint persists configuration to database.
2. Database record contains all selected publication details and discovery metadata.
3. Updating an existing configuration updates the record in place.
4. Repeated Done clicks do not create duplicate records.
5. Missing selection produces a validation error.
6. Database failure produces an error response and rolls back.
7. Saved configuration remains available across database restarts.
8. Existing valid baseline hash and publication snapshot are preserved.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from typing import Generator
from unittest.mock import patch, MagicMock

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import app, get_db
from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from services.onboarding_service import OnboardingService

TEST_DOC_BYTES = b"%PDF-1.7\nSample Publication Document Content For Verification\n" + (b"0" * 256)
TEST_DOC_HASH = hashlib.sha256(TEST_DOC_BYTES).hexdigest()


@pytest.fixture
def memory_session() -> Generator[Session, None, None]:
    """Provide an isolated in-memory SQLite database session."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture
def api_client(memory_session: Session) -> Generator[TestClient, None, None]:
    """Create FastAPI test client overriding get_db with isolated session."""
    def override_get_db():
        try:
            yield memory_session
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)
    yield client
    app.dependency_overrides.clear()


# ==============================================================================
# 1 & 2. Selecting a publication and saving via Done persists details to DB
# ==============================================================================

def test_done_save_persists_publication_configuration(api_client: TestClient, memory_session: Session):
    """Req 1 & 2: Selecting a publication candidate and calling Done save endpoint persists all details to DB."""
    selected_candidate = {
        "id": "cand_cpi_2026",
        "title": "Consumer Price Index Press Release January 2026",
        "document_url": "https://mospi.gov.in/cpi/cpi_jan_2026.pdf",
        "source_page_url": "https://mospi.gov.in/cpi",
        "format": "PDF",
        "file_size": len(TEST_DOC_BYTES),
        "sha256": TEST_DOC_HASH,
        "publication_year": 2026,
        "reporting_period": "January 2026",
        "publication_date": "2026-01-15",
        "source_last_updated_at": "2026-01-15T12:00:00Z",
        "acquisition_method": "AUTO",
        "validation_status": "VALID",
    }

    payload = {
        "table_number": "142",
        "table_name": "Consumer Price Index - Rural and Urban",
        "organization": "Reserve Bank of India",
        "source_url": "https://mospi.gov.in/cpi",
        "website_url": "https://mospi.gov.in/cpi",
        "publication_title": "Consumer Price Index Press Release January 2026",
        "monitoring_endpoint_url": "https://mospi.gov.in/cpi/cpi_jan_2026.pdf",
        "publication_target": "Consumer Price Index Press Release January 2026",
        "publication_keywords": "CPI, inflation, price index",
        "frequency": "MONTHLY",
        "selected_candidate": selected_candidate,
    }

    res = api_client.post("/api/onboarding/save", json=payload)
    assert res.status_code == status.HTTP_201_CREATED
    data = res.json()
    assert data["success"] is True
    assert data["data"]["table_number"] == "142"

    # Read the record back from the database to prove real persistence
    tbl = memory_session.scalar(select(HBSTable).where(HBSTable.table_number == "142"))
    assert tbl is not None
    assert tbl.table_number == "142"
    assert tbl.table_name == "Consumer Price Index - Rural and Urban"
    assert tbl.organization == "Reserve Bank of India"
    assert tbl.website_url == "https://mospi.gov.in/cpi"
    assert tbl.publication_title == "Consumer Price Index Press Release January 2026"
    assert tbl.publication_name == "Consumer Price Index Press Release January 2026"
    assert tbl.publication_keywords == "CPI, inflation, price index"
    assert tbl.monitoring_endpoint_url == "https://mospi.gov.in/cpi/cpi_jan_2026.pdf"
    assert tbl.access_method == AccessMethod.AUTO
    assert tbl.publication_type == PublicationType.PDF
    assert tbl.current_hash == TEST_DOC_HASH
    assert tbl.reporting_period == "January 2026"

    # Verify associated Source record
    assert tbl.source_id is not None
    source = memory_session.scalar(select(Source).where(Source.id == tbl.source_id))
    assert source is not None
    assert source.organization == "Reserve Bank of India"
    assert source.source_url == "https://mospi.gov.in/cpi"


# ==============================================================================
# 3. Updating an existing configuration works
# ==============================================================================

def test_updating_existing_configuration_works(api_client: TestClient, memory_session: Session):
    """Req 3: Updating an existing table updates the record in place without changing its identity."""
    # Create initial table record
    cand_init = {
        "id": "cand_init",
        "title": "Initial Publication Title",
        "document_url": "https://example.gov.in/initial.pdf",
        "format": "PDF",
        "file_size": 1024,
        "sha256": TEST_DOC_HASH,
    }
    payload_init = {
        "table_number": "201",
        "table_name": "Initial Table Name",
        "organization": "Initial Org",
        "source_url": "https://example.gov.in/source",
        "publication_title": "Initial Publication Title",
        "monitoring_endpoint_url": "https://example.gov.in/initial.pdf",
        "selected_candidate": cand_init,
    }
    res_init = api_client.post("/api/onboarding/save", json=payload_init)
    assert res_init.status_code == 201
    created_id = res_init.json()["data"]["table_id"]

    # Now update the configuration with new publication candidate
    cand_updated = {
        "id": "cand_updated",
        "title": "Updated Publication Edition 2026",
        "document_url": "https://example.gov.in/updated_2026.pdf",
        "format": "PDF",
        "file_size": 2048,
        "publication_year": 2026,
    }
    payload_update = {
        "table_id": created_id,
        "table_number": "201",
        "table_name": "Updated Table Name",
        "organization": "Updated Org",
        "source_url": "https://example.gov.in/new-source",
        "website_url": "https://example.gov.in/new-source",
        "publication_title": "Updated Publication Edition 2026",
        "publication_target": "Updated Publication Edition 2026",
        "publication_keywords": "updated, test",
        "is_reconfiguration": True,
        "selected_candidate": cand_updated,
    }
    res_update = api_client.post("/api/onboarding/save", json=payload_update)
    assert res_update.status_code == 201

    # Verify database state
    tbl = memory_session.scalar(select(HBSTable).where(HBSTable.id == created_id))
    assert tbl is not None
    assert tbl.id == created_id
    assert tbl.table_number == "201"
    assert tbl.table_name == "Updated Table Name"
    assert tbl.organization == "Updated Org"
    assert tbl.website_url == "https://example.gov.in/new-source"
    assert tbl.publication_title == "Updated Publication Edition 2026"
    assert tbl.publication_keywords == "updated, test"
    assert tbl.monitoring_endpoint_url == "https://example.gov.in/updated_2026.pdf"


# ==============================================================================
# 4. Repeated Done clicks do not create duplicate records
# ==============================================================================

def test_repeated_done_clicks_do_not_create_duplicate_records(api_client: TestClient, memory_session: Session):
    """Req 4: Submitting the save request multiple times updates in place and does not create duplicate tables."""
    candidate = {
        "id": "cand_dup_test",
        "title": "Dup Test Publication",
        "document_url": "https://example.gov.in/doc.pdf",
        "format": "PDF",
        "sha256": TEST_DOC_HASH,
    }
    payload = {
        "table_number": "300",
        "table_name": "Duplicate Prevention Table",
        "organization": "Reserve Bank of India",
        "source_url": "https://example.gov.in/cpi",
        "publication_title": "Dup Test Publication",
        "monitoring_endpoint_url": "https://example.gov.in/doc.pdf",
        "selected_candidate": candidate,
    }

    # First click
    res1 = api_client.post("/api/onboarding/save", json=payload)
    assert res1.status_code == 201
    table_id = res1.json()["data"]["table_id"]

    # Second click (simulating user clicking Done again)
    res2 = api_client.post("/api/onboarding/save", json=payload)
    assert res2.status_code == 201
    assert res2.json()["data"]["table_id"] == table_id

    # Third click with table_id populated
    payload["table_id"] = table_id
    payload["is_reconfiguration"] = True
    res3 = api_client.post("/api/onboarding/save", json=payload)
    assert res3.status_code == 201
    assert res3.json()["data"]["table_id"] == table_id

    # Check total count of tables in DB matching '300'
    count = memory_session.scalar(select(func.count(HBSTable.id)).where(HBSTable.table_number == "300"))
    assert count == 1


# ==============================================================================
# 5. Missing selection produces a validation error
# ==============================================================================

def test_missing_selection_produces_validation_error(api_client: TestClient):
    """Req 5: Submitting save without candidate selection produces a 400 Bad Request."""
    payload_no_candidate = {
        "table_number": "400",
        "table_name": "No Candidate Table",
        "organization": "RBI",
        "source_url": "https://example.gov.in",
        "publication_title": "Target Publication",
        "selected_candidate": None,
    }
    res = api_client.post("/api/onboarding/save", json=payload_no_candidate)
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert "candidate must be selected" in res.json()["detail"].lower()

    # Candidate missing document_url
    payload_no_doc_url = {
        "table_number": "401",
        "table_name": "No Document URL Table",
        "organization": "RBI",
        "source_url": "https://example.gov.in",
        "publication_title": "Target Publication",
        "selected_candidate": {
            "title": "Some Publication",
            "document_url": "",
        },
    }
    res2 = api_client.post("/api/onboarding/save", json=payload_no_doc_url)
    assert res2.status_code == status.HTTP_400_BAD_REQUEST
    assert "missing a document url" in res2.json()["detail"].lower()


# ==============================================================================
# 6. Database failure produces an error response and rolls back
# ==============================================================================

def test_database_failure_produces_error_response_and_rolls_back(api_client: TestClient, memory_session: Session):
    """Req 6: A database commit exception produces an HTTP 500 and rolls back the transaction."""
    payload = {
        "table_number": "500",
        "table_name": "Failure Simulation Table",
        "organization": "RBI",
        "source_url": "https://example.gov.in",
        "publication_title": "Failure Publication",
        "selected_candidate": {
            "title": "Failure Publication",
            "document_url": "https://example.gov.in/fail.pdf",
            "sha256": TEST_DOC_HASH,
        },
    }

    # Simulate database error on commit
    with patch.object(memory_session, "commit", side_effect=Exception("Database lock acquisition timeout")):
        res = api_client.post("/api/onboarding/save", json=payload)
        assert res.status_code in (status.HTTP_400_BAD_REQUEST, status.HTTP_500_INTERNAL_SERVER_ERROR)
        assert "Database error" in res.json()["detail"] or "Failed to save configuration" in res.json()["detail"]

    # Table 500 must NOT exist in the database (rolled back)
    tbl = memory_session.scalar(select(HBSTable).where(HBSTable.table_number == "500"))
    assert tbl is None


# ==============================================================================
# 7. Saved configuration remains available across backend restarts
# ==============================================================================

def test_saved_configuration_persists_across_backend_restart():
    """Req 9: Configuration saved to persistent storage remains present after session close / restart."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp_db:
        tmp_db_path = tmp_db.name

    try:
        sqlite_url = f"sqlite:///{tmp_db_path}"
        engine = create_engine(sqlite_url, connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=engine)
        session_factory = sessionmaker(bind=engine)

        # 1. Save record in Session 1
        with session_factory() as session1:
            candidate = {
                "id": "cand_restart",
                "title": "Persistent Report 2026",
                "document_url": "https://rbi.org.in/docs/report2026.pdf",
                "format": "PDF",
                "sha256": TEST_DOC_HASH,
                "publication_year": 2026,
            }
            config = {
                "table_number": "PERSIST-101",
                "table_name": "Persistent Table Across Restart",
                "organization": "Reserve Bank of India",
                "source_url": "https://rbi.org.in/reports",
                "website_url": "https://rbi.org.in/reports",
                "publication_title": "Persistent Report 2026",
                "publication_target": "Persistent Report 2026",
                "publication_keywords": "restart, persistence",
                "frequency": "ANNUAL",
                "access_method": "PDF",
            }
            ok, msg, data = OnboardingService.save_onboarded_table(
                session=session1,
                config=config,
                initial_snapshot=candidate,
            )
            assert ok is True
            saved_id = data["table_id"]

        # 2. Simulate Backend Shutdown and Restart (dispose engine, drop references)
        engine.dispose()
        del engine

        # 3. Backend restart: initialize brand new engine and session from same storage
        restart_engine = create_engine(sqlite_url, connect_args={"check_same_thread": False})
        restart_factory = sessionmaker(bind=restart_engine)

        with restart_factory() as session2:
            tbl = session2.scalar(select(HBSTable).where(HBSTable.table_number == "PERSIST-101"))
            assert tbl is not None
            assert tbl.id == saved_id
            assert tbl.table_name == "Persistent Table Across Restart"
            assert tbl.publication_title == "Persistent Report 2026"
            assert tbl.monitoring_endpoint_url == "https://rbi.org.in/docs/report2026.pdf"
            assert tbl.current_hash == TEST_DOC_HASH
            assert tbl.access_method == AccessMethod.PDF
            assert tbl.publication_keywords == "restart, persistence"

        restart_engine.dispose()
    finally:
        if os.path.exists(tmp_db_path):
            try:
                os.remove(tmp_db_path)
            except Exception:
                pass


# ==============================================================================
# 8. Existing baseline hash and snapshot are preserved
# ==============================================================================

def test_existing_valid_baseline_hash_and_snapshot_are_preserved(memory_session: Session):
    """Req 10: Do not overwrite an existing valid baseline hash or publication snapshot during configuration saving."""
    ORIGINAL_BASELINE_HASH = "605e3e4072bf9edb00c14b6ef3b1e423849a084ba7f8cf2725f7513431f9b299"
    NEW_CANDIDATE_HASH = "1111222233334444555566667777888899990000aaaabbbbccccddddeeeeffff"

    # 1. Establish initial table with an authoritative baseline hash
    cand_baseline = {
        "id": "cand_base",
        "title": "Established Base Publication",
        "document_url": "https://rbi.org.in/docs/base.pdf",
        "format": "PDF",
        "file_size": 4096,
        "sha256": ORIGINAL_BASELINE_HASH,
        "publication_year": 2025,
    }
    config_base = {
        "table_number": "BASE-888",
        "table_name": "Base Established Table",
        "organization": "Reserve Bank of India",
        "source_url": "https://rbi.org.in/source",
        "publication_title": "Established Base Publication",
        "monitoring_endpoint_url": "https://rbi.org.in/docs/base.pdf",
        "frequency": "MONTHLY",
    }
    ok, msg, data = OnboardingService.save_onboarded_table(
        session=memory_session,
        config=config_base,
        initial_snapshot=cand_baseline,
    )
    assert ok is True
    table_id = data["table_id"]

    # Verify baseline snapshot exists and current_hash is set
    tbl_initial = memory_session.scalar(select(HBSTable).where(HBSTable.id == table_id))
    assert tbl_initial.current_hash == ORIGINAL_BASELINE_HASH
    initial_snap = memory_session.scalar(
        select(PublicationSnapshot).where(
            PublicationSnapshot.hbs_table_id == table_id,
            PublicationSnapshot.is_current.is_(True),
        )
    )
    assert initial_snap is not None
    assert initial_snap.sha256 == ORIGINAL_BASELINE_HASH

    # 2. Reconfigure table (e.g. updating publication target, keywords, and confirming configuration)
    config_update = {
        "table_id": table_id,
        "table_number": "BASE-888",
        "table_name": "Base Established Table - Renamed",
        "organization": "Reserve Bank of India",
        "source_url": "https://rbi.org.in/source",
        "website_url": "https://rbi.org.in/source",
        "publication_title": "Established Base Publication - Updated Target",
        "publication_target": "Established Base Publication - Updated Target",
        "publication_keywords": "updated keywords",
        "is_reconfiguration": True,
    }
    ok_up, msg_up, data_up = OnboardingService.save_onboarded_table(
        session=memory_session,
        config=config_update,
        initial_snapshot=cand_baseline,
    )
    assert ok_up is True

    # 3. Verify: Configuration metadata is updated...
    tbl_after = memory_session.scalar(select(HBSTable).where(HBSTable.id == table_id))
    assert tbl_after.table_name == "Base Established Table - Renamed"
    assert tbl_after.publication_title == "Established Base Publication - Updated Target"
    assert tbl_after.publication_keywords == "updated keywords"
    assert tbl_after.monitoring_endpoint_url == "https://rbi.org.in/docs/base.pdf"

    # ... AND existing valid baseline hash and snapshot MUST BE PRESERVED!
    assert tbl_after.current_hash == ORIGINAL_BASELINE_HASH
    current_snap_after = memory_session.scalar(
        select(PublicationSnapshot).where(
            PublicationSnapshot.hbs_table_id == table_id,
            PublicationSnapshot.is_current.is_(True),
        )
    )
    assert current_snap_after is not None
    assert current_snap_after.id == initial_snap.id
    assert current_snap_after.sha256 == ORIGINAL_BASELINE_HASH
    assert current_snap_after.is_current is True

    # 4. Now test reconfiguring with a new candidate edition:
    # Older snapshot must be PRESERVED in history (not deleted/overwritten), and new one becomes current
    cand_reconfig = {
        "id": "cand_reconfig",
        "title": "New Edition For Monitoring Target",
        "document_url": "https://rbi.org.in/docs/new_target.pdf",
        "format": "PDF",
        "file_size": 8192,
        "sha256": NEW_CANDIDATE_HASH,
        "publication_year": 2026,
    }
    config_new_edition = {
        "table_id": table_id,
        "table_number": "BASE-888",
        "table_name": "Base Established Table - Renamed",
        "organization": "Reserve Bank of India",
        "source_url": "https://rbi.org.in/source",
        "publication_title": "New Edition For Monitoring Target",
        "publication_target": "New Edition For Monitoring Target",
        "is_reconfiguration": True,
    }
    ok_new, _, _ = OnboardingService.save_onboarded_table(
        session=memory_session,
        config=config_new_edition,
        initial_snapshot=cand_reconfig,
    )
    assert ok_new is True

    # Existing baseline hash remains preserved
    tbl_final = memory_session.scalar(select(HBSTable).where(HBSTable.id == table_id))
    assert tbl_final.current_hash == ORIGINAL_BASELINE_HASH

    # All snapshots are preserved in history
    all_snaps = memory_session.scalars(
        select(PublicationSnapshot)
        .where(PublicationSnapshot.hbs_table_id == table_id)
        .order_by(PublicationSnapshot.id.asc())
    ).all()
    assert len(all_snaps) == 2
    assert all_snaps[0].id == initial_snap.id
    assert all_snaps[0].is_current is False
    assert all_snaps[0].sha256 == ORIGINAL_BASELINE_HASH
    assert all_snaps[1].is_current is True
    assert all_snaps[1].sha256 == NEW_CANDIDATE_HASH
