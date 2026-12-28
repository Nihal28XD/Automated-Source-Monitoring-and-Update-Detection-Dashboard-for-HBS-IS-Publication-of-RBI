"""Mandatory regression tests for publication matching, deduplication, auto-selection, and Done save safety."""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from database.models import Base, HBSTable, PublicationSnapshot, Source, UpdateFrequency
from scrapers.discovery import (
    PublicationFamilyMatcher,
    deduplicate_candidates,
    select_best_candidate_with_ambiguity,
)
from services.onboarding_service import OnboardingService

TARGET_2_1 = (
    "TABLE NO. 2.1 - SIZE OF CREDIT LIMIT AND INTEREST RATE RANGE-WISE "
    "CLASSIFICATION OF OUTSTANDING LOANS AND ADVANCES OF SCHEDULED COMMERCIAL BANKS MARCH 2026"
)
CAND_2_1_SCBS = (
    "Table No 2.1 Size of Credit Limit and Interest Rate Range-wise "
    "Classification of Outstanding Loans and Advances of SCBs.xlsx"
)


def test_01_scbs_filename_matches_scheduled_commercial_banks_target():
    res = PublicationFamilyMatcher.match_candidate(
        TARGET_2_1,
        CAND_2_1_SCBS,
        "https://data.rbi.org.in/BOE/OpenDocument/Table_2_1_SCBs.xlsx",
    )
    assert res.is_match is True, f"Expected match, got: {res.match_reason}"
    assert res.confidence_score >= 0.85


def test_02_table_2_1_does_not_match_table_2_10_or_unrelated():
    cand_2_10 = (
        "Table No 2.10 Size of Credit Limit and Interest Rate Range-wise "
        "Classification of Outstanding Loans and Advances of SCBs.xlsx"
    )
    res_2_10 = PublicationFamilyMatcher.match_candidate(TARGET_2_1, cand_2_10)
    assert res_2_10.is_match is False

    res_unrelated = PublicationFamilyMatcher.match_candidate(
        TARGET_2_1, "Consumer Price Index Rural Urban Combined March 2026.pdf"
    )
    assert res_unrelated.is_match is False


def test_03_deduplicate_same_publication_across_multiple_urls():
    sha = "a" * 64
    c1 = SimpleNamespace(
        id="c1",
        title=CAND_2_1_SCBS,
        document_url="blob:https://data.rbi.org.in/1111-2222",
        validation_status="VALID",
        sha256=sha,
        confidence_score=0.92,
        reporting_period="March 2026",
        publication_year=2026,
    )
    c2 = SimpleNamespace(
        id="c2",
        title=CAND_2_1_SCBS,
        document_url="https://data.rbi.org.in/DBIE/files/Table_2_1_SCBs.xlsx",
        validation_status="VALID",
        sha256=sha,
        confidence_score=0.92,
        reporting_period="March 2026",
        publication_year=2026,
    )
    c3 = SimpleNamespace(
        id="c3",
        title="Table No 2.1 Size of Credit Limit and Interest Rate Range-wise Classification of Outstanding Loans and Advances of Scheduled Commercial Banks",
        document_url="https://data.rbi.org.in/DBIE/files/Table_2_1_SCBs.xlsx?dl=1",
        validation_status="UNVALIDATED",
        sha256=None,
        confidence_score=0.90,
        reporting_period="March 2026",
        publication_year=2026,
    )
    deduped = deduplicate_candidates([c1, c2, c3])
    assert len(deduped) == 1
    # Prefers non-blob VALID representative
    assert deduped[0].document_url.startswith("https://")


def test_04_different_reporting_periods_remain_separate():
    c_2025 = {
        "id": "c2025",
        "title": "Table No 2.1 Outstanding Loans and Advances of SCBs March 2025.xlsx",
        "document_url": "https://data.rbi.org.in/files/2025/table2_1.xlsx",
        "reporting_period": "March 2025",
        "publication_year": 2025,
        "confidence_score": 0.65,
    }
    c_2026 = {
        "id": "c2026",
        "title": "Table No 2.1 Outstanding Loans and Advances of SCBs March 2026.xlsx",
        "document_url": "https://data.rbi.org.in/files/2026/table2_1.xlsx",
        "reporting_period": "March 2026",
        "publication_year": 2026,
        "confidence_score": 0.95,
    }
    deduped = deduplicate_candidates([c_2025, c_2026])
    assert len(deduped) == 2


def test_05_and_06_exact_and_abbreviation_matches_auto_selected():
    c_exact = {
        "id": "exact",
        "title": TARGET_2_1,
        "document_url": "https://data.rbi.org.in/t2_1.xlsx",
        "confidence_score": 1.0,
        "publication_year": 2026,
    }
    sel1, req1, _ = select_best_candidate_with_ambiguity([c_exact], TARGET_2_1)
    assert sel1 is not None and sel1["id"] == "exact"
    assert req1 is False

    c_abbr = {
        "id": "abbr",
        "title": CAND_2_1_SCBS,
        "document_url": "https://data.rbi.org.in/scbs.xlsx",
        "confidence_score": 0.92,
        "publication_year": 2026,
    }
    sel2, req2, _ = select_best_candidate_with_ambiguity([c_abbr], TARGET_2_1)
    assert sel2 is not None and sel2["id"] == "abbr"
    assert req2 is False


def test_07_empty_keywords_do_not_affect_matching():
    res = PublicationFamilyMatcher.match_candidate(TARGET_2_1, CAND_2_1_SCBS)
    assert res.is_match is True
    sel, req, _ = select_best_candidate_with_ambiguity(
        [{"id": "c1", "title": CAND_2_1_SCBS, "confidence_score": res.confidence_score}],
        TARGET_2_1,
    )
    assert sel is not None and req is False


def test_08_two_distinct_high_scoring_candidates_trigger_ambiguity():
    c_a = {
        "id": "a",
        "title": "All-India Credit Deposit Ratio of Scheduled Commercial Banks",
        "document_url": "https://example.org/a.xlsx",
        "confidence_score": 0.91,
        "publication_year": 2026,
    }
    c_b = {
        "id": "b",
        "title": "State-wise Credit Deposit Ratio of Regional Rural Banks",
        "document_url": "https://example.org/b.xlsx",
        "confidence_score": 0.89,
        "publication_year": 2026,
    }
    sel, req, reason = select_best_candidate_with_ambiguity([c_a, c_b])
    assert sel is None
    assert req is True
    assert "Ambiguous" in reason


def test_09_10_11_12_save_persistence_and_baseline_safety():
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

        existing_sha = "b" * 64
        tbl = HBSTable(
            table_number="156",
            table_name="State-wise Credit by Scheduled Commercial Banks in India",
            source_id=src.id,
            organization="RBI",
            monitoring_endpoint_url="https://data.rbi.org.in/DBIE/",
            publication_target=TARGET_2_1,
            publication_keywords=None,
            current_hash=existing_sha,
            active=True,
        )
        db.add(tbl)
        db.commit()

        # 12. Failed validation / invalid checksum must preserve existing baseline
        bad_snap = {
            "id": "bad",
            "title": CAND_2_1_SCBS,
            "document_url": "https://data.rbi.org.in/DBIE/table2_1.xlsx",
            "format": "XLSX",
            "validation_status": "INVALID",
            "sha256": "invalid_hash",
        }
        ok_bad, msg_bad, _ = OnboardingService.save_onboarded_table(
            db,
            {
                "table_id": tbl.id,
                "table_number": "156",
                "table_name": tbl.table_name,
                "organization": "RBI",
                "source_url": src.source_url,
                "monitoring_endpoint_url": bad_snap["document_url"],
                "publication_target": TARGET_2_1,
                "publication_keywords": "",
                "is_reconfiguration": True,
            },
            initial_snapshot=bad_snap,
        )
        assert ok_bad is False
        db.expire_all()
        tbl_after_fail = db.scalar(select(HBSTable).where(HBSTable.id == tbl.id))
        assert tbl_after_fail.current_hash == existing_sha

        # 9, 10, 11. Valid SCBs candidate saves cleanly and persists in DB
        new_sha = "c" * 64
        good_snap = {
            "id": "good-scb-2-1",
            "title": CAND_2_1_SCBS,
            "document_url": "https://data.rbi.org.in/DBIE/table2_1_scbs.xlsx",
            "format": "XLSX",
            "validation_status": "VALID",
            "sha256": new_sha,
            "reporting_period": "March 2026",
            "publication_year": 2026,
            "discovery_method": "INTERACTIVE_BROWSER",
            "acquisition_method": "INTERACTIVE_BROWSER",
        }
        ok_good, msg_good, saved = OnboardingService.save_onboarded_table(
            db,
            {
                "table_id": tbl.id,
                "table_number": "156",
                "table_name": tbl.table_name,
                "organization": "RBI",
                "source_url": src.source_url,
                "monitoring_endpoint_url": good_snap["document_url"],
                "publication_target": TARGET_2_1,
                "publication_keywords": "",
                "reporting_period": "March 2026",
                "is_reconfiguration": True,
            },
            initial_snapshot=good_snap,
        )
        assert ok_good is True, f"Save failed: {msg_good}"
        assert saved is not None

        db.expire_all()
        tbl_persisted = db.scalar(select(HBSTable).where(HBSTable.id == tbl.id))
        assert tbl_persisted.current_hash == new_sha
        assert tbl_persisted.reporting_period == "March 2026"
        snap_persisted = db.scalar(
            select(PublicationSnapshot).where(
                PublicationSnapshot.hbs_table_id == tbl.id,
                PublicationSnapshot.is_current == True,  # noqa: E712
            )
        )
        assert snap_persisted is not None
        assert snap_persisted.sha256 == new_sha
    finally:
        db.close()
