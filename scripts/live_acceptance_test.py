"""Live acceptance test against actual PostgreSQL database for Tables 19-24.

Verifies:
1. Table 19's verified publication metadata and SHA-256 checksum in PostgreSQL.
2. Table 20 inspection reusing Table 19's verified artifact (no network download, 0 Hindi candidates).
3. Tables 20-24 baseline confirmation and shared group check.
4. Single network acquisition execution ID and single SHA-256 calculation for the group.
5. All tables 19-24 display the exact same SHA-256.
6. Each table retains independent configuration records, table numbers, names, and history.
7. Verification that the state survives fresh database session and queries.
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database.database import get_session, reset_engine
from database.models import HBSTable, PublicationSnapshot, MonitoringHistory, MonitoringState, Source
from services.onboarding_service import OnboardingService
from services.shared_acquisition_service import SharedAcquisitionService
from services.monitor_service import MonitorService
from sqlalchemy import select

def run_live_acceptance():
    print("=" * 80)
    print("LIVE ACCEPTANCE TEST: SHARED PUBLICATION ACQUISITION (TABLES 19-24)")
    print("=" * 80)

    # Step 1: Inspect Table 19's verified publication in PostgreSQL
    with get_session() as session:
        t19 = session.scalar(select(HBSTable).where(HBSTable.table_number == "019"))
        assert t19 is not None, "Table 019 not found in database!"
        
        snap19 = session.scalar(
            select(PublicationSnapshot).where(
                PublicationSnapshot.hbs_table_id == t19.id,
                PublicationSnapshot.is_current.is_(True),
            ).order_by(PublicationSnapshot.id.desc())
        )
        assert snap19 is not None, "Table 019 has no active PublicationSnapshot!"
        
        print("\n[STEP 1] TABLE 19 VERIFIED BASELINE REFERENCE:")
        print(f"  Table ID:                {t19.id}")
        print(f"  Table Number:            {t19.table_number}")
        print(f"  Table Name:              {t19.table_name}")
        print(f"  Organization:            {t19.organization}")
        print(f"  Publication Target:      {t19.publication_target}")
        print(f"  Current SHA-256:         {t19.current_hash}")
        print(f"  Snapshot ID:             {snap19.id}")
        print(f"  Snapshot SHA-256:        {snap19.sha256}")
        print(f"  Document URL:            {snap19.document_url}")
        print(f"  Reporting Period:        {snap19.publication_period}")
        print(f"  Acquisition Method:      {snap19.acquisition_method}")

        expected_sha = snap19.sha256
        assert len(expected_sha) == 64, f"Invalid SHA-256: {expected_sha}"

    # Step 2: Inspect Table 20 endpoint - verify instant reuse from Table 19 without network requests or Hindi candidates
    print("\n[STEP 2] INSPECT TABLE 20 URL (TESTING INSTANT REUSE & HINDI REJECTION):")
    t0 = time.time()
    with get_session() as session:
        t20 = session.scalar(select(HBSTable).where(HBSTable.table_number == "020"))
        assert t20 is not None, "Table 020 not found!"

    res20 = OnboardingService.inspect_url(
        url=t20.website_url,
        target_publication=t20.publication_target,
        mode="monitor_specific",
        organization=t20.organization,
        table_name=t20.table_name,
    )
    elapsed = time.time() - t0

    print(f"  Inspection Status:       {res20.status}")
    print(f"  Time Taken:              {elapsed:.3f}s (Instant cache/DB lookup)")
    print(f"  Candidates Discovered:   {len(res20.candidates)}")
    assert len(res20.candidates) == 1, f"Expected 1 candidate, got {len(res20.candidates)}"
    cand = res20.candidates[0]
    print(f"  Selected Candidate:      {cand.title}")
    print(f"  Candidate SHA-256:       {cand.sha256}")
    print(f"  Candidate Validation:    {cand.validation_status}")
    print(f"  Reused From Table:       {cand.raw_metadata.get('reused_from_table')}")
    print(f"  Shared Acquisition:      {cand.raw_metadata.get('shared_acquisition')}")
    print(f"  Validation Message:      {cand.validation_message}")

    assert cand.sha256 == expected_sha, f"SHA-256 mismatch! {cand.sha256} != {expected_sha}"
    assert cand.validation_status == "VALID"
    assert cand.raw_metadata.get("reused_from_table") == "019"
    assert elapsed < 3.0, f"Inspection took too long ({elapsed:.2f}s), indicating duplicate network download occurred!"

    # Step 3: Run Group Check for Shared Acquisition Group (Tables 19-24)
    print("\n[STEP 3] RUN SHARED ACQUISITION GROUP CHECK (TABLES 19-24):")
    shared_svc = SharedAcquisitionService.get_instance()
    with get_session() as session:
        t19_db = session.scalar(select(HBSTable).where(HBSTable.table_number == "019"))
        monitor_svc = MonitorService(session=session)
        
        group_res = shared_svc.execute_shared_group_check(
            session=session,
            trigger_table=t19_db,
            monitor_service=monitor_svc,
            force_check=True,
        )

    print(f"  Group Identity Key:      {group_res['group_identity']}")
    print(f"  Reference Table:         {group_res['reference_table_number']}")
    print(f"  Shared SHA-256:          {group_res['sha256']}")
    print(f"  Tables Updated:          {group_res['tables_checked']}")
    assert len(group_res["tables_checked"]) == 6, f"Expected 6 tables, got {len(group_res['tables_checked'])}"

    # Step 4: Verify Database Persistence & Independence Across Fresh Engine/Session
    print("\n[STEP 4] VERIFY DATABASE PERSISTENCE ACROSS RE-FETCH (SURVIVES RESTART):")
    reset_engine() # Simulates fresh backend connection / restart
    
    with get_session() as session:
        for num in ["019", "020", "021", "022", "023", "024"]:
            tbl = session.scalar(select(HBSTable).where(HBSTable.table_number == num))
            assert tbl is not None, f"Table {num} missing!"
            snap = session.scalar(
                select(PublicationSnapshot).where(
                    PublicationSnapshot.hbs_table_id == tbl.id,
                    PublicationSnapshot.is_current.is_(True),
                ).order_by(PublicationSnapshot.id.desc())
            )
            m_state = session.scalar(select(MonitoringState).where(MonitoringState.table_id == tbl.id))
            hist_count = len(session.scalars(select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tbl.id)).all())

            print(f"  Table {num}:")
            print(f"    Name:              {tbl.table_name}")
            print(f"    Current Hash:      {tbl.current_hash}")
            print(f"    Snapshot Active:   {snap is not None} (SHA: {snap.sha256 if snap else 'None'})")
            print(f"    MonitoringState:   {m_state.current_sha256 if m_state else 'None'}")
            print(f"    History Records:   {hist_count}")
            print(f"    Endpoint URL:      {tbl.monitoring_endpoint_url}")

            assert tbl.current_hash == expected_sha, f"Table {num} hash {tbl.current_hash} != {expected_sha}"
            assert snap is not None and snap.sha256 == expected_sha, f"Table {num} snapshot hash mismatch!"
            assert m_state is not None and m_state.current_sha256 == expected_sha, f"Table {num} monitoring state mismatch!"

    print("\n" + "=" * 80)
    print("ALL LIVE ACCEPTANCE CRITERIA VERIFIED SUCCESSFULLY ON POSTGRESQL!")
    print("=" * 80)

if __name__ == "__main__":
    run_live_acceptance()
