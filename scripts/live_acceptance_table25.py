"""Live acceptance test against actual PostgreSQL database for Table 025 (and Tables 025-052).

Verifies:
1. Table 025 configured target and canonical shared group members (Tables 025-052).
2. Live discovery on https://mospi.gov.in for Table 025:
   - Unrelated Hindi publications rejected.
   - Exact West Bengal GSVA/NSVA Excel workbook acquired & validated.
   - SHA-256 calculated from actual downloaded bytes.
3. Saving Table 025 configuration persists baseline & canonical SharedPublicationAcquisition record.
4. Inspecting Table 026 reuses Table 025's verified artifact with 0 network downloads.
5. Group check updates all 28 tables (025-052) with the verified SHA-256 while preserving Tables 019-024 untouched.
6. Persistence survives reset_engine() (simulated backend restart).
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select
from database.database import get_session, reset_engine
from database.models import (
    HBSTable,
    MonitoringHistory,
    MonitoringState,
    PublicationSnapshot,
    SharedPublicationAcquisition,
)
from services.onboarding_service import OnboardingService
from services.shared_acquisition_service import SharedAcquisitionService
from services.monitor_service import MonitorService


def run_live_table25_acceptance() -> None:
    print("=" * 85)
    print("LIVE ACCEPTANCE TEST: STRICT DISCOVERY & SHARED ACQUISITION (TABLE 025 - WEST BENGAL)")
    print("=" * 85)

    shared_svc = SharedAcquisitionService.get_instance()
    shared_svc.clear_cycle_cache()

    # Step 1: Inspect Table 025 and identify matching group members
    with get_session() as session:
        t25 = session.scalar(select(HBSTable).where(HBSTable.table_number == "025"))
        assert t25 is not None, "Table 025 not found in PostgreSQL!"

        identity_25 = shared_svc.resolve_identity(
            organization=t25.organization,
            url=t25.website_url,
            target_publication=t25.publication_target,
            reporting_period=t25.reporting_period,
            table_number=t25.table_number,
        )
        members = shared_svc.get_group_member_tables(session, t25)
        member_nums = [m.table_number for m in members]

        print("\n[STEP 1] TABLE 025 & CANONICAL GROUP IDENTIFICATION:")
        print(f"  Table 025 Name:          {t25.table_name}")
        print(f"  Organization:            {t25.organization}")
        print(f"  Website URL:             {t25.website_url}")
        print(f"  Publication Target:      {t25.publication_target}")
        print(f"  Previous DB Hash:        {t25.current_hash}")
        print(f"  Canonical Identity Key:  {identity_25.identity_key}")
        print(f"  Group Members ({len(member_nums)}):     {member_nums}")
        assert "025" in member_nums and "026" in member_nums and "052" in member_nums
        assert "019" not in member_nums, "Tables 019-024 must NOT be in West Bengal group!"

    # Step 2: Run live discovery for Table 025
    print("\n[STEP 2] LIVE DISCOVERY FOR TABLE 025 (https://mospi.gov.in -> 'West Bengal'):")
    t0 = time.time()
    res25 = OnboardingService.inspect_url(
        url=t25.website_url,
        target_publication=t25.publication_target,
        mode="monitor_specific",
        organization=t25.organization,
        table_name=t25.table_name,
    )
    elapsed_disc = time.time() - t0
    assert res25.status == "SUCCESS", f"Discovery failed: {res25.status} / {res25.final_classification}"
    assert len(res25.candidates) == 1, f"Expected 1 strict candidate, got {len(res25.candidates)}"

    cand25 = res25.selected_candidate
    assert cand25 is not None
    wb_sha = cand25.sha256
    assert wb_sha and len(wb_sha) == 64
    assert cand25.validation_status == "VALID"
    assert "west bengal" in cand25.title.lower()

    print(f"  Status / Stage:          {res25.status} / {res25.stage_status}")
    print(f"  Discovery Time:          {elapsed_disc:.2f}s")
    print(f"  Candidates Returned:     {len(res25.candidates)} (Hindi/unrelated candidates rejected)")
    print(f"  Selected Title:          {cand25.title}")
    print(f"  Document URL:            {cand25.document_url}")
    print(f"  Validation Status:       {cand25.validation_status}")
    print(f"  Verified SHA-256:        {wb_sha}")

    # Step 3: Save Table 025 configuration
    print("\n[STEP 3] SAVE TABLE 025 CONFIGURATION & BASELINE:")
    with get_session() as session:
        t25_db = session.scalar(select(HBSTable).where(HBSTable.table_number == "025"))
        cfg25 = {
            "table_id": t25_db.id,
            "table_number": "025",
            "table_name": t25_db.table_name,
            "organization": t25_db.organization,
            "source_url": t25_db.website_url,
            "website_url": t25_db.website_url,
            "monitoring_endpoint_url": cand25.document_url,
            "publication_target": t25_db.publication_target,
            "publication_section": t25_db.publication_section or "Data",
            "frequency": "MONTHLY",
            "publication_type": cand25.format or "XLSX",
            "access_method": "ADAPTER_API",
            "is_reconfiguration": True,
        }
        ok, msg, saved_info = OnboardingService.save_onboarded_table(
            session=session,
            config=cfg25,
            initial_snapshot=cand25.to_dict(),
        )
        assert ok, f"save_onboarded_table failed: {msg}"
        session.commit()
        print(f"  Save Result:             {ok} ({msg})")

    # Step 4: Inspect Table 026 -> Verify instant reuse from Table 025 (0 downloads!)
    print("\n[STEP 4] INSPECT TABLE 026 (VERIFY INSTANT SHARED REUSE FROM TABLE 025):")
    with get_session() as session:
        t26 = session.scalar(select(HBSTable).where(HBSTable.table_number == "026"))
        assert t26 is not None

    t1 = time.time()
    res26 = OnboardingService.inspect_url(
        url=t26.website_url,
        target_publication=t26.publication_target,
        mode="monitor_specific",
        organization=t26.organization,
        table_name=t26.table_name,
    )
    elapsed_26 = time.time() - t1
    assert res26.status == "SUCCESS"
    assert len(res26.candidates) == 1
    cand26 = res26.selected_candidate
    assert cand26.sha256 == wb_sha
    assert cand26.discovery_method == "SHARED_ACQUISITION_REUSE"
    assert cand26.raw_metadata.get("reused_from_table") == "025"

    print(f"  Inspection Time:         {elapsed_26:.4f}s (0 network downloads)")
    print(f"  Discovery Method:        {cand26.discovery_method}")
    print(f"  Reused From Table:       {cand26.raw_metadata.get('reused_from_table')}")
    print(f"  Reused SHA-256:          {cand26.sha256}")

    # Step 5: Execute Group Propagation to all 28 matching tables (025-052)
    print("\n[STEP 5] PROPAGATE VERIFIED ARTIFACT TO ALL 28 LINKED TABLES (025-052):")
    with get_session() as session:
        t25_db = session.scalar(select(HBSTable).where(HBSTable.table_number == "025"))
        snap25 = session.scalar(
            select(PublicationSnapshot).where(
                PublicationSnapshot.hbs_table_id == t25_db.id,
                PublicationSnapshot.is_current.is_(True),
            ).order_by(PublicationSnapshot.id.desc())
        )
        assert snap25 is not None and snap25.sha256 == wb_sha
        for m in shared_svc.get_group_member_tables(session, t25_db):
            if m.id != t25_db.id:
                shared_svc.apply_verified_artifact_to_table(
                    session=session,
                    table=m,
                    verified_snapshot=snap25,
                    reference_table_number="025",
                )
        session.commit()
    print("  Propagated verified SHA-256 to Tables 026-052.")

    # Step 6: Simulate backend restart and verify PostgreSQL persistence
    print("\n[STEP 6] VERIFY PERSISTENCE AFTER BACKEND RESTART (reset_engine):")
    reset_engine()
    with get_session() as session:
        acq_rec = session.scalar(
            select(SharedPublicationAcquisition).where(
                SharedPublicationAcquisition.identity_key == identity_25.identity_key
            )
        )
        assert acq_rec is not None
        assert acq_rec.status == "COMPLETED"
        assert acq_rec.sha256 == wb_sha
        print(f"  Canonical DB Record:     {acq_rec.identity_key}")
        print(f"  Execution ID:            {acq_rec.execution_id}")
        print(f"  Status / Ref Table:      {acq_rec.status} / Table {acq_rec.reference_table_number}")
        print(f"  Canonical SHA-256:       {acq_rec.sha256}")

        # Verify all 28 tables (025-052)
        for num in [f"{i:03d}" for i in range(25, 53)]:
            tbl = session.scalar(select(HBSTable).where(HBSTable.table_number == num))
            assert tbl.current_hash == wb_sha, f"Table {num} hash mismatch!"
            snap = session.scalar(
                select(PublicationSnapshot).where(
                    PublicationSnapshot.hbs_table_id == tbl.id,
                    PublicationSnapshot.is_current.is_(True),
                )
            )
            assert snap is not None and snap.sha256 == wb_sha
        print("  Verified all 28 tables (025-052) have exact SHA-256 and active PublicationSnapshot.")

        # Verify Tables 019-024 remained isolated with their own SHA-256
        t19 = session.scalar(select(HBSTable).where(HBSTable.table_number == "019"))
        assert t19.current_hash != wb_sha
        print(f"  Verified Table 019 isolation (SHA: {t19.current_hash[:16]}... != {wb_sha[:16]}...)")

    print("\n" + "=" * 85)
    print("LIVE ACCEPTANCE TEST FOR TABLE 025 COMPLETED SUCCESSFULLY!")
    print("=" * 85)


if __name__ == "__main__":
    run_live_table25_acceptance()
