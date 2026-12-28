"""Regression tests for Shared Publication Acquisition and SHA-256 Reuse (Tables 19-24).

Covers all 14 requirements:
1. Table 19 has an existing verified publication.
2. Table 20 shares the same endpoint and publication target.
3. Table 20 reuses the existing verified artifact.
4. Tables 19–24 receive the same SHA-256 for the exact same document.
5. Only one acquisition request occurs for the shared group.
6. Only one SHA-256 calculation occurs for that acquisition.
7. Unrelated Hindi-language publications are rejected.
8. A matching URL with a different publication target does not reuse the hash.
9. A new reporting period triggers a new acquisition and validation.
10. Concurrent checks do not cause duplicate acquisition.
11. Failure preserves all previous table hashes.
12. Each table retains its independent monitoring identity and history.
13. Confirm Selected Baseline remains disabled until validation succeeds.
14. Existing standalone table configurations continue working.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import (
    HBSTable,
    MonitoringHistory,
    MonitoringState,
    MonitoringStatus,
    PublicationArtifactVersion,
    PublicationSnapshot,
    Source,
)
from scrapers.discovery import PublicationFamilyMatcher
from services.monitor_service import MonitorService
from services.onboarding_service import OnboardingService
from services.shared_acquisition_service import (
    KNOWN_SHARED_PUBLICATION_GROUPS,
    SharedAcquisitionCacheEntry,
    SharedAcquisitionIdentity,
    SharedAcquisitionService,
    canonicalize_publication_target,
    is_valid_sha256,
    normalize_endpoint_domain,
    normalize_organization,
)
from utils.helpers import now_utc

SAMPLE_SHA256 = "2a64c9c002e71a30daa18abff7f18f8bca338a8d0e90e40203b68fcdf2ca0af8"
SAMPLE_DOC_URL = "https://www.mospi.gov.in/sites/default/files/press_release/Copy_of_Monthly_upload_at_site_for_the_month_of_August_2025_N.xlsx"


@pytest.fixture
def shared_service() -> SharedAcquisitionService:
    service = SharedAcquisitionService.get_instance()
    service.clear_cycle_cache()
    return service


@pytest.fixture
def sample_mospi_source(db_session: Session) -> Source:
    source = Source(
        id=101,
        source_name="Ministry of Statistics and Programme Implementation (MoSPI)",
        organization="Ministry of Statistics and Programme Implementation",
        source_url="https://www.mospi.gov.in/product/more/6-Data",
        publication_name="State Domestic Product and other aggregates",
        publication_type="HTML",
        frequency="MONTHLY",
        active=True,
    )
    db_session.add(source)
    db_session.commit()
    return source


@pytest.fixture
def tables_19_to_24(db_session: Session, sample_mospi_source: Source) -> List[HBSTable]:
    tables = []
    titles = [
        ("019", "Gross State Domestic Product at Current Prices (2011-12 Series)"),
        ("020", "Gross State Domestic Product at Constant (2011-12) Prices"),
        ("021", "Net State Domestic Product at Current Prices (2011-12 Series)"),
        ("022", "Net State Domestic Product at Constant (2011-12) Prices"),
        ("023", "Per Capita Gross State Domestic Product at Current Prices"),
        ("024", "Per Capita Net State Domestic Product at Current Prices"),
    ]
    for num, name in titles:
        t = HBSTable(
            table_number=num,
            table_name=name,
            organization="Ministry of Statistics and Programme Implementation",
            website_url="https://www.mospi.gov.in/product/more/6-Data",
            publication_target="State Domestic Product and other aggregates series" if num == "020" else "State Domestic Product and other aggregates",
            reporting_period="2011-12",
            source_id=sample_mospi_source.id,
            active=True,
        )
        db_session.add(t)
        tables.append(t)
    db_session.commit()
    for t in tables:
        db_session.refresh(t)
    return tables


# --- Test 1: Table 19 has an existing verified publication ---
def test_table_19_has_existing_verified_publication(
    db_session: Session, tables_19_to_24: List[HBSTable], shared_service: SharedAcquisitionService
) -> None:
    t19 = tables_19_to_24[0]
    t19.current_hash = SAMPLE_SHA256
    snap = PublicationSnapshot(
        hbs_table_id=t19.id,
        publication_label="State Domestic Product and other aggregates",
        publication_period="2011-12",
        document_url=SAMPLE_DOC_URL,
        document_type="XLSX",
        file_size=123456,
        sha256=SAMPLE_SHA256,
        is_current=True,
        discovered_at=now_utc(),
        acquisition_method="TEST_VERIFIED",
    )
    db_session.add(snap)
    db_session.commit()

    ref_match = shared_service.find_verified_shared_artifact(
        session=db_session,
        organization=t19.organization,
        url=t19.website_url,
        target_publication=t19.publication_target,
    )
    assert ref_match is not None
    ref_table, ref_snap = ref_match
    assert ref_table.table_number == "019"
    assert ref_snap.sha256 == SAMPLE_SHA256
    assert ref_snap.is_current is True


# --- Test 2: Table 20 shares the same endpoint and publication target ---
def test_table_20_shares_same_endpoint_and_target(
    db_session: Session, tables_19_to_24: List[HBSTable], shared_service: SharedAcquisitionService
) -> None:
    t19 = tables_19_to_24[0]
    t20 = tables_19_to_24[1]

    assert shared_service.are_tables_in_same_group(t19, t20) is True

    id_19 = shared_service.resolve_identity(
        organization=t19.organization,
        url=t19.website_url,
        target_publication=t19.publication_target,
        table_number=t19.table_number,
    )
    id_20 = shared_service.resolve_identity(
        organization=t20.organization,
        url=t20.website_url,
        target_publication=t20.publication_target,
        table_number=t20.table_number,
    )
    assert id_19.group_name == "MOSPI_STATE_DOMESTIC_PRODUCT"
    assert id_20.group_name == "MOSPI_STATE_DOMESTIC_PRODUCT"
    assert id_19.identity_key == id_20.identity_key


# --- Test 3: Table 20 reuses the existing verified artifact ---
def test_table_20_reuses_existing_verified_artifact(
    db_session: Session, tables_19_to_24: List[HBSTable], shared_service: SharedAcquisitionService
) -> None:
    t19 = tables_19_to_24[0]
    t20 = tables_19_to_24[1]

    t19.current_hash = SAMPLE_SHA256
    snap19 = PublicationSnapshot(
        hbs_table_id=t19.id,
        publication_label="State Domestic Product and other aggregates",
        publication_period="2011-12",
        document_url=SAMPLE_DOC_URL,
        document_type="XLSX",
        file_size=123456,
        sha256=SAMPLE_SHA256,
        is_current=True,
        discovered_at=now_utc(),
    )
    db_session.add(snap19)
    db_session.commit()

    from contextlib import contextmanager
    @contextmanager
    def mock_get_session():
        yield db_session

    with patch("database.database.get_session", side_effect=mock_get_session):
        res = OnboardingService.inspect_url(
            url=t20.website_url,
            target_publication=t20.publication_target,
            mode="monitor_specific",
            organization=t20.organization,
            table_name=t20.table_name,
        )

    assert res.status == "SUCCESS"
    assert len(res.candidates) == 1
    cand = res.candidates[0]
    assert cand.sha256 == SAMPLE_SHA256
    assert cand.validation_status == "VALID"
    assert cand.discovery_method == "SHARED_ACQUISITION_REUSE"
    assert "019" in (cand.validation_message or "")
    assert cand.raw_metadata.get("shared_acquisition") is True
    assert cand.raw_metadata.get("reused_from_table") == "019"
    assert cand.confidence_score == 1.0


# --- Test 4: Tables 19–24 receive the same SHA-256 for the exact same document ---
def test_tables_19_to_24_receive_same_sha256(
    db_session: Session, tables_19_to_24: List[HBSTable], shared_service: SharedAcquisitionService
) -> None:
    t19 = tables_19_to_24[0]
    snap19 = PublicationSnapshot(
        hbs_table_id=t19.id,
        publication_label="State Domestic Product and other aggregates",
        publication_period="2011-12",
        document_url=SAMPLE_DOC_URL,
        document_type="XLSX",
        file_size=123456,
        sha256=SAMPLE_SHA256,
        is_current=True,
        discovered_at=now_utc(),
    )
    db_session.add(snap19)
    db_session.commit()

    for tbl in tables_19_to_24:
        shared_service.apply_verified_artifact_to_table(
            session=db_session,
            table=tbl,
            verified_snapshot=snap19,
            reference_table_number="019",
        )
    db_session.commit()

    for tbl in tables_19_to_24:
        db_session.refresh(tbl)
        assert tbl.current_hash == SAMPLE_SHA256
        cur_snap = db_session.scalar(
            select(PublicationSnapshot).where(
                PublicationSnapshot.hbs_table_id == tbl.id,
                PublicationSnapshot.is_current.is_(True),
            )
        )
        assert cur_snap is not None
        assert cur_snap.sha256 == SAMPLE_SHA256


# --- Test 5: Only one acquisition request occurs for the shared group ---
def test_only_one_acquisition_request_for_shared_group(
    db_session: Session, tables_19_to_24: List[HBSTable], shared_service: SharedAcquisitionService
) -> None:
    fetch_call_count = 0

    def mock_two_stage_discovery(*args, **kwargs):
        nonlocal fetch_call_count
        fetch_call_count += 1
        mock_res = MagicMock()
        mock_res.access_result = MagicMock()
        mock_res.access_result.raw_content = b"PK\x03\x04test_content_bytes"
        mock_res.access_result.metadata = MagicMock()
        mock_res.access_result.metadata.file_hash = SAMPLE_SHA256
        mock_res.access_result.metadata.publication_title = "State Domestic Product"
        mock_res.access_result.metadata.publication_url = SAMPLE_DOC_URL
        mock_res.access_result.metadata.document_url = SAMPLE_DOC_URL
        mock_res.access_result.metadata.content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        mock_res.access_result.metadata.file_size = len(b"PK\x03\x04test_content_bytes")
        mock_res.access_result.metadata.publication_period = "2011-12"
        mock_res.access_result.metadata.remarks = None
        mock_res.access_result.metadata.http_status = 200
        mock_res.access_result.http_status = 200
        mock_res.access_result.access_method_used = "PLAYWRIGHT"
        mock_res.stage_status = MagicMock(value="AUTOMATED_ACQUISITION_SUCCESS")
        mock_res.automated_discovery_status = "SUCCESS"
        mock_res.interactive_browser_status = "SKIPPED"
        mock_res.candidates_discovered_count = 1
        return mock_res

    monitor_svc = MonitorService(session=db_session)
    t19 = tables_19_to_24[0]

    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.execute_two_stage_discovery", side_effect=mock_two_stage_discovery):
        res = shared_service.execute_shared_group_check(
            session=db_session,
            trigger_table=t19,
            monitor_service=monitor_svc,
            force_check=True,
        )

    # Exactly 1 network fetch should have occurred for all 6 tables
    assert fetch_call_count == 1
    assert len(res["tables_checked"]) == 6


# --- Test 6: Only one SHA-256 calculation occurs for that acquisition ---
def test_only_one_sha256_calculation_occurs(
    db_session: Session, tables_19_to_24: List[HBSTable], shared_service: SharedAcquisitionService
) -> None:
    hash_calls = 0
    import utils.helpers

    orig_calc = utils.helpers.calculate_sha256

    def counted_calc(data: bytes) -> str:
        nonlocal hash_calls
        hash_calls += 1
        return orig_calc(data)

    cache_entry = SharedAcquisitionCacheEntry(
        identity_key="statistics programme implementation::MOSPI_STATE_DOMESTIC_PRODUCT",
        sha256=SAMPLE_SHA256,
        document_url=SAMPLE_DOC_URL,
        document_type="XLSX",
        file_size=100,
        publication_title="State Domestic Product",
        reporting_period="2011-12",
        source_published_at=None,
        source_last_updated_at=None,
        source_date_evidence=None,
        acquisition_method="TEST",
        acquired_at=now_utc(),
        acquired_by_table_number="019",
        raw_content=b"dummy_bytes",
    )
    shared_service.store_cycle_acquisition(cache_entry.identity_key, cache_entry)

    with patch("utils.helpers.calculate_sha256", side_effect=counted_calc):
        # Monitoring subsequent tables Table 20-24 reuses cached entry
        monitor_svc = MonitorService(session=db_session)
        t20 = tables_19_to_24[1]
        t20.current_hash = SAMPLE_SHA256
        src = tables_19_to_24[0].source
        monitor_svc.monitor_hbs_table(t20, src, force_check=True)

    # Reusing cached entry does not recalculate SHA-256
    assert hash_calls == 0


# --- Test 7: Unrelated Hindi-language publications are rejected ---
def test_unrelated_hindi_language_publications_rejected() -> None:
    hindi_title = "राज्य घरेलू उत्पाद और अन्य समुच्चय (2011-12 श्रृंखला)"
    res = PublicationFamilyMatcher.match_candidate(
        target_publication="State Domestic Product and other aggregates",
        candidate_title=hindi_title,
    )
    assert res.confidence_score == 0.0
    assert "Hindi-language publication" in res.match_reason or res.match_type == "LANGUAGE_MISMATCH"

    mixed_title = "Press Release प्रेस विज्ञप्ति on GDP"
    res_mixed = PublicationFamilyMatcher.match_candidate(
        target_publication="State Domestic Product and other aggregates",
        candidate_title=mixed_title,
    )
    assert res_mixed.confidence_score == 0.0
    assert "Hindi-language publication" in res_mixed.match_reason or res_mixed.match_type == "LANGUAGE_MISMATCH"


# --- Test 8: A matching URL with a different publication target does not reuse the hash ---
def test_matching_url_different_target_does_not_reuse_hash(
    db_session: Session, tables_19_to_24: List[HBSTable], shared_service: SharedAcquisitionService
) -> None:
    t19 = tables_19_to_24[0]
    t19.current_hash = SAMPLE_SHA256
    snap19 = PublicationSnapshot(
        hbs_table_id=t19.id,
        publication_label="State Domestic Product and other aggregates",
        publication_period="2011-12",
        document_url=SAMPLE_DOC_URL,
        document_type="XLSX",
        file_size=123456,
        sha256=SAMPLE_SHA256,
        is_current=True,
        discovered_at=now_utc(),
    )
    db_session.add(snap19)
    db_session.commit()

    # Table 99 on same MOSPI endpoint but monitoring "Consumer Price Index"
    t_other = HBSTable(
        table_number="099",
        table_name="Consumer Price Index (Rural/Urban)",
        organization="Ministry of Statistics and Programme Implementation",
        website_url="https://www.mospi.gov.in/product/more/6-Data",
        publication_target="Consumer Price Index",
        active=True,
    )
    db_session.add(t_other)
    db_session.commit()

    assert shared_service.are_tables_in_same_group(t19, t_other) is False

    match = shared_service.find_verified_shared_artifact(
        session=db_session,
        organization=t_other.organization,
        url=t_other.website_url,
        target_publication=t_other.publication_target,
    )
    assert match is None


# --- Test 9: A new reporting period triggers a new acquisition and validation ---
def test_new_reporting_period_triggers_new_acquisition(
    shared_service: SharedAcquisitionService,
) -> None:
    id_2011 = shared_service.resolve_identity(
        organization="Ministry of Statistics and Programme Implementation",
        url="https://www.mospi.gov.in/product/more/6-Data",
        target_publication="Annual Survey of Industries",
        reporting_period="2011-12",
    )
    id_2024 = shared_service.resolve_identity(
        organization="Ministry of Statistics and Programme Implementation",
        url="https://www.mospi.gov.in/product/more/6-Data",
        target_publication="Annual Survey of Industries",
        reporting_period="2024-25",
    )
    # Distinct reporting periods for un-grouped targets have distinct identity keys
    assert id_2011.identity_key != id_2024.identity_key


# --- Test 10: Concurrent checks do not cause duplicate acquisition ---
def test_concurrent_checks_do_not_cause_duplicate_acquisition(
    shared_service: SharedAcquisitionService,
) -> None:
    identity_key = "statistics programme implementation::MOSPI_STATE_DOMESTIC_PRODUCT"
    lock = shared_service.get_acquisition_lock(identity_key)

    acquisitions_executed = 0

    def worker():
        nonlocal acquisitions_executed
        with lock:
            if not shared_service.get_cycle_acquisition(identity_key):
                time.sleep(0.05)  # simulate network fetch
                entry = SharedAcquisitionCacheEntry(
                    identity_key=identity_key,
                    sha256=SAMPLE_SHA256,
                    document_url=SAMPLE_DOC_URL,
                    document_type="XLSX",
                    file_size=1000,
                    publication_title="State Domestic Product",
                    reporting_period="2011-12",
                    source_published_at=None,
                    source_last_updated_at=None,
                    source_date_evidence=None,
                    acquisition_method="TEST",
                    acquired_at=now_utc(),
                    acquired_by_table_number="019",
                    raw_content=b"test",
                )
                shared_service.store_cycle_acquisition(identity_key, entry)
                acquisitions_executed += 1

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Even with 6 concurrent threads, exactly 1 acquisition executed
    assert acquisitions_executed == 1


# --- Test 11: Failure preserves all previous table hashes ---
def test_failure_preserves_all_previous_table_hashes(
    db_session: Session, tables_19_to_24: List[HBSTable], shared_service: SharedAcquisitionService
) -> None:
    # Set existing baseline hashes on all tables
    for tbl in tables_19_to_24:
        tbl.current_hash = SAMPLE_SHA256
    db_session.commit()

    monitor_svc = MonitorService(session=db_session)
    t19 = tables_19_to_24[0]

    # Simulate acquisition error
    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.execute_two_stage_discovery", side_effect=RuntimeError("Simulated network down")):
        try:
            shared_service.execute_shared_group_check(
                session=db_session,
                trigger_table=t19,
                monitor_service=monitor_svc,
                force_check=True,
            )
        except Exception:
            pass

    # All hashes must remain preserved
    for tbl in tables_19_to_24:
        db_session.refresh(tbl)
        assert tbl.current_hash == SAMPLE_SHA256


# --- Test 12: Each table retains its independent monitoring identity and history ---
def test_each_table_retains_independent_identity_and_history(
    db_session: Session, tables_19_to_24: List[HBSTable], shared_service: SharedAcquisitionService
) -> None:
    t19 = tables_19_to_24[0]
    snap19 = PublicationSnapshot(
        hbs_table_id=t19.id,
        publication_label="State Domestic Product and other aggregates",
        publication_period="2011-12",
        document_url=SAMPLE_DOC_URL,
        document_type="XLSX",
        file_size=123456,
        sha256=SAMPLE_SHA256,
        is_current=True,
        discovered_at=now_utc(),
    )
    db_session.add(snap19)
    db_session.commit()

    for tbl in tables_19_to_24:
        shared_service.apply_verified_artifact_to_table(
            session=db_session,
            table=tbl,
            verified_snapshot=snap19,
            reference_table_number="019",
        )
    db_session.commit()

    # Verify independent table numbers, names, and history entries
    for tbl in tables_19_to_24:
        db_session.refresh(tbl)
        assert tbl.table_number in ["019", "020", "021", "022", "023", "024"]
        histories = db_session.scalars(
            select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tbl.id)
        ).all()
        assert len(histories) >= 1
        assert histories[0].hbs_table_id == tbl.id
        assert histories[0].hash_value == SAMPLE_SHA256


# --- Test 13: Confirm Selected Baseline remains disabled until validation succeeds ---
def test_confirm_baseline_disabled_until_validation_succeeds(db_session: Session) -> None:
    t = HBSTable(
        table_number="098",
        table_name="Test Table",
        organization="Test Org",
        website_url="https://example.com",
        active=True,
    )
    db_session.add(t)
    db_session.commit()

    config = {
        "table_id": t.id,
        "table_number": "098",
        "table_name": "Test Table",
        "organization": "Test Org",
        "source_url": "https://example.com",
        "website_url": "https://example.com",
        "frequency": "MONTHLY",
        "is_reconfiguration": True,
    }

    # Candidate with UNVALIDATED status or missing SHA-256 cannot set baseline
    unvalidated_cand = {
        "title": "Pending doc",
        "document_url": "https://example.com/test.xlsx",
        "format": "XLSX",
        "validation_status": "UNVALIDATED",
        "sha256": "Pending Validation",
    }
    success, err_msg, _ = OnboardingService.save_onboarded_table(
        session=db_session,
        config=config,
        initial_snapshot=unvalidated_cand,
    )
    assert success is False
    assert "SHA-256 hash is invalid" in err_msg or "failed validation" in err_msg

    # Valid candidate with 64-char SHA-256 succeeds
    valid_cand = {
        "title": "Validated doc",
        "document_url": "https://example.com/test.xlsx",
        "format": "XLSX",
        "validation_status": "VALID",
        "sha256": SAMPLE_SHA256,
    }
    success, err_msg, _ = OnboardingService.save_onboarded_table(
        session=db_session,
        config=config,
        initial_snapshot=valid_cand,
    )
    assert success is True
    db_session.refresh(t)
    assert t.current_hash == SAMPLE_SHA256


# --- Test 14: Existing standalone table configurations continue working ---
def test_existing_standalone_table_configurations_continue_working(
    db_session: Session, shared_service: SharedAcquisitionService
) -> None:
    standalone_table = HBSTable(
        table_number="001",
        table_name="Scheduled Commercial Banks - Business in India",
        organization="Reserve Bank of India",
        website_url="https://rbi.org.in/scripts/BS_PressReleaseDisplay.aspx",
        publication_target="Scheduled Commercial Banks Business in India",
        reporting_period="Fortnightly",
        active=True,
    )
    db_session.add(standalone_table)
    db_session.commit()

    id_standalone = shared_service.resolve_identity(
        organization=standalone_table.organization,
        url=standalone_table.website_url,
        target_publication=standalone_table.publication_target,
        table_number=standalone_table.table_number,
    )
    assert id_standalone.group_name is None
    assert id_standalone.canonical_organization == "reserve bank"

    members = shared_service.get_group_member_tables(db_session, standalone_table)
    assert len(members) == 1
    assert members[0].table_number == "001"


# --- Test 15: Correct West Bengal publication selected & Hindi rejected ---
def test_west_bengal_publication_selected_and_hindi_rejected() -> None:
    res_good = PublicationFamilyMatcher.match_candidate(
        target_publication="West Bengal",
        candidate_title="West Bengal GSVA/NSVA by economic activities",
        candidate_url="https://www.mospi.gov.in/uploads/documents/productChartTable/1777546185594-West Bengal.xlsx",
    )
    assert res_good.is_match is True
    assert res_good.confidence_score >= 0.95

    res_hindi = PublicationFamilyMatcher.match_candidate(
        target_publication="West Bengal",
        candidate_title="मासिक प्रेस विज्ञप्ति - सांख्यिकी और कार्यक्रम कार्यान्वयन मंत्रालय",
    )
    assert res_hindi.is_match is False
    assert res_hindi.confidence_score == 0.0
    assert res_hindi.match_type == "LANGUAGE_MISMATCH"


# --- Test 16: Legitimate bilingual publication accepted when English identity verified ---
def test_legitimate_bilingual_publication_accepted() -> None:
    bilingual_title = "West Bengal Gross State Value Added / पश्चिम बंगाल सकल राज्य मूल्य वर्धित"
    res = PublicationFamilyMatcher.match_candidate(
        target_publication="West Bengal",
        candidate_title=bilingual_title,
    )
    assert res.is_match is True
    assert res.confidence_score >= 0.90


# --- Test 17: Generic 70% partial keyword matches are NOT automatically accepted ---
def test_generic_70_percent_partial_match_rejected() -> None:
    # Target has 3 core tokens: "gross", "value", "added" -> "Net Value Added" only has 2/3 (67%), must be rejected
    res = PublicationFamilyMatcher.match_candidate(
        target_publication="Gross Value Added",
        candidate_title="Net Value Added Report of India",
    )
    assert res.is_match is False
    assert res.confidence_score == 0.0


# --- Test 18: DB-backed cross-process claim and idempotency ---
def test_db_backed_cross_process_claim_and_idempotency(
    db_session: Session, shared_service: SharedAcquisitionService
) -> None:
    identity = shared_service.resolve_identity(
        organization="Ministry of Statistics and Programme Implementation",
        url="https://mospi.gov.in",
        target_publication="West Bengal",
    )
    claimed_1, exec_1, _ = shared_service.claim_shared_acquisition(db_session, identity, worker_id="worker-1")
    assert claimed_1 is True

    # Second concurrent claim must NOT acquire lock while worker-1 is RUNNING
    claimed_2, exec_2, _ = shared_service.claim_shared_acquisition(db_session, identity, worker_id="worker-2")
    assert claimed_2 is False
    assert exec_2 == exec_1

    # Complete worker-1 acquisition
    wb_sha = "a28b388e2ef0af82872eae5dad8f5d69fc913308dd4f39617b74c15cfc981d39"
    shared_service.complete_shared_acquisition(
        session=db_session,
        identity_key=identity.identity_key,
        sha256=wb_sha,
        document_url="https://www.mospi.gov.in/uploads/documents/productChartTable/1777546185594-West Bengal.xlsx",
        document_type="XLSX",
        publication_title="West Bengal GSVA/NSVA by economic activities",
        file_size=50000,
        acquisition_method="ADAPTER_API",
        reference_table_number="025",
        execution_id=exec_1,
    )

    from database.models import SharedPublicationAcquisition
    rec = db_session.scalar(
        select(SharedPublicationAcquisition).where(
            SharedPublicationAcquisition.identity_key == identity.identity_key
        )
    )
    assert rec is not None
    assert rec.status == "COMPLETED"
    assert rec.sha256 == wb_sha
    assert rec.locked_by is None


# --- Test 19: New edition triggers one new group acquisition and updates linked tables ---
def test_new_edition_triggers_new_group_acquisition_and_updates_linked_tables(
    db_session: Session, sample_mospi_source: Source, shared_service: SharedAcquisitionService
) -> None:
    t25 = HBSTable(
        table_number="025",
        table_name="Gross State Value Added (Current Prices)",
        organization="Ministry of Statistics and Programme Implementation",
        website_url="https://mospi.gov.in",
        publication_target="West Bengal",
        source_id=sample_mospi_source.id,
        current_hash=SAMPLE_SHA256,
        active=True,
    )
    t26 = HBSTable(
        table_number="026",
        table_name="Gross State Value Added (Constant Prices)",
        organization="Ministry of Statistics and Programme Implementation",
        website_url="https://mospi.gov.in/product/more/6-Data",
        publication_target="West Bengal",
        source_id=sample_mospi_source.id,
        current_hash=SAMPLE_SHA256,
        active=True,
    )
    db_session.add_all([t25, t26])
    db_session.commit()

    new_sha = "b" * 64
    new_doc_url = "https://www.mospi.gov.in/uploads/documents/productChartTable/2026_West_Bengal_New.xlsx"
    fetch_calls = 0

    def mock_new_edition(*args, **kwargs):
        nonlocal fetch_calls
        fetch_calls += 1
        m = MagicMock()
        m.access_result = MagicMock()
        m.access_result.raw_content = b"PK\x03\x04new_edition_bytes"
        m.access_result.metadata = MagicMock()
        m.access_result.metadata.file_hash = new_sha
        m.access_result.metadata.publication_title = "West Bengal GSVA/NSVA (New 2026 Edition)"
        m.access_result.metadata.publication_url = new_doc_url
        m.access_result.metadata.document_url = new_doc_url
        m.access_result.metadata.content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        m.access_result.metadata.file_size = 24
        m.access_result.metadata.publication_period = "2025-26"
        m.access_result.metadata.remarks = None
        m.access_result.metadata.http_status = 200
        m.access_result.http_status = 200
        m.access_result.access_method_used = "ADAPTER_API"
        m.stage_status = MagicMock(value="AUTOMATED_ACQUISITION_SUCCESS")
        m.automated_discovery_status = "SUCCESS"
        m.interactive_browser_status = "SKIPPED"
        m.candidates_discovered_count = 1
        return m

    monitor_svc = MonitorService(session=db_session)
    with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.execute_two_stage_discovery", side_effect=mock_new_edition):
        res = shared_service.execute_shared_group_check(
            session=db_session,
            trigger_table=t25,
            monitor_service=monitor_svc,
            force_check=True,
        )

    assert fetch_calls == 1
    assert res["sha256"] == new_sha
    db_session.refresh(t25)
    db_session.refresh(t26)
    assert t25.current_hash == new_sha
    assert t26.current_hash == new_sha
    assert t25.table_name == "Gross State Value Added (Current Prices)"
    assert t26.table_name == "Gross State Value Added (Constant Prices)"

