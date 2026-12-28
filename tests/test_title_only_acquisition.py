"""Regression tests proving publication acquisition works with Publication Title alone (empty keywords)."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.schemas import (
    InteractiveBrowserStartRequest,
    TableCreateRequest,
    UrlInspectRequest,
)
from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.discovery import PublicationFamilyMatcher, validate_candidate_relevance
from scrapers.html_scraper import HTMLScraper
from services.automated_strategy_runner import (
    AutomatedStrategyOutcome,
    AutomatedStrategyRunner,
    AutomatedStrategySpec,
)
from services.onboarding_service import OnboardingService
from services.shared_acquisition_service import SharedAcquisitionService


@pytest.fixture
def in_memory_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def test_01_exact_title_with_empty_keywords_matches_and_validates():
    """Exact publication title + empty keywords -> successful match & relevance."""
    for empty_kw in (None, ""):
        m = PublicationFamilyMatcher.match_candidate(
            "Annual Climate Summary",
            "Annual Climate Summary 2025",
            "https://example.gov.in/reports/annual_climate_summary_2025.pdf",
        )
        assert m.is_match is True
        assert m.confidence_score >= 0.90

        ok, reason = validate_candidate_relevance(
            candidate={"title": "Annual Climate Summary 2025", "url": "https://example.gov.in/acs_2025.pdf"},
            publication_target="Annual Climate Summary",
            publication_keywords=empty_kw,
        )
        assert ok is True, reason


def test_02_slightly_different_website_title_formatting_without_keywords():
    """Slightly different website title formatting (underscores, slashes, hyphens, case) + empty keywords -> match."""
    m1 = PublicationFamilyMatcher.match_candidate(
        "Deposits of Scheduled Commercial Banks According to State/Union Territory",
        "Deposits of Scheduled Commercial Banks According to State / Union Territory (2025-26)",
        "https://data.rbi.org.in/DBIE/",
    )
    assert m1.is_match is True

    m2 = PublicationFamilyMatcher.match_candidate(
        "Annual Climate Summary",
        "annual_climate_summary_2025",
        "https://example.gov.in/annual_climate_summary_2025.pdf",
    )
    assert m2.is_match is True

    m3 = PublicationFamilyMatcher.match_candidate(
        "Energy Statistics India",
        "Report: Energy-Statistics_India (Latest 2026)",
        "https://mospi.gov.in/energy_stats_2026.pdf",
    )
    assert m3.is_match is True


def test_03_table_number_in_title_selects_exact_table_without_keywords():
    """Table number in title (e.g. 2.3) + empty keywords -> selects 2.3 and rejects 2.1 / 2.13."""
    target = "Table No. 2.3 - Deposits of Scheduled Commercial Banks According to State/Union Territory"

    m_exact = PublicationFamilyMatcher.match_candidate(
        target,
        "Table No. 2.3 - Deposits of Scheduled Commercial Banks According to State/ Union Territory",
        "https://data.rbi.org.in/DBIE/",
    )
    assert m_exact.is_match is True

    m_21 = PublicationFamilyMatcher.match_candidate(
        target,
        "Table No. 2.1 - Deposits of Scheduled Commercial Banks According to Population Group",
        "https://data.rbi.org.in/DBIE/",
    )
    assert m_21.is_match is False

    m_213 = PublicationFamilyMatcher.match_candidate(
        target,
        "Table No. 2.13 - Deposits of Scheduled Commercial Banks According to State/ Union Territory",
        "https://data.rbi.org.in/DBIE/",
    )
    assert m_213.is_match is False


def test_04_multiple_similar_candidates_selects_correct_publication_without_keywords():
    """Multiple similar candidates + empty keywords -> ranks exact/latest publication highest."""
    target = "Basic Animal Husbandry Statistics"
    cands = [
        ("Glossary of Animal Husbandry Terms", "https://dahd.gov.in/glossary.pdf"),
        ("Basic Animal Husbandry Statistics 2023", "https://dahd.gov.in/bahs_2023.pdf"),
        ("Basic Animal Husbandry Statistics 2025", "https://dahd.gov.in/bahs_2025.pdf"),
        ("Press Release on Dairy Sector", "https://dahd.gov.in/press_release.pdf"),
    ]
    matched = []
    for title, url in cands:
        res = PublicationFamilyMatcher.match_candidate(target, title, url)
        if res.is_match:
            matched.append((res.extracted_year or 0, res.confidence_score, title))

    assert len(matched) == 2
    matched.sort(reverse=True)
    assert matched[0][2] == "Basic Animal Husbandry Statistics 2025"


def test_05_empty_title_and_empty_keywords_returns_clear_validation_error():
    """Empty title + empty keywords in monitor_specific mode -> clear validation error."""
    res = OnboardingService.inspect_url(
        url="https://example.com/",
        target_publication="",
        table_name="",
        publication_keywords="",
        mode="monitor_specific",
        resolve_dns=False,
    )
    assert res.status == "FAILED"
    assert res.final_classification == "VALIDATION_ERROR"
    assert "PUBLICATION_TITLE_REQUIRED" in (res.automated_discovery_reason or "")


def test_06_non_matching_title_empty_keywords_fails_without_false_baseline():
    """Non-matching title + empty keywords -> discovery failure, no false baseline hash."""
    src = SimpleNamespace(
        id=1,
        source_name="Example",
        organization="Example Org",
        source_url="https://example.com/",
        publication_name="Nonexistent Report 2099",
        preferred_language="English",
    )
    tbl = SimpleNamespace(
        id=1,
        table_number="999",
        table_name="Nonexistent Report 2099",
        publication_name="Nonexistent Report 2099",
        publication_target="Nonexistent Report 2099",
        publication_section=None,
        publication_variant=None,
        publication_keywords=None,
        publication_exclude_keywords=None,
        preferred_language="English",
    )
    scraper = HTMLScraper(source=src, hbs_table=tbl, target_url="https://example.com/")
    raw_html = b"<html><head><title>Example Domain</title></head><body><p>Example Domain</p></body></html>"
    meta = scraper.extract_metadata(raw_html)
    assert scraper.validate(meta) is False
    assert meta.file_hash is None


def test_07_first_automated_method_fails_next_succeeds_without_keywords():
    """First automated method fails -> next applicable method succeeds using title alone."""
    runner = AutomatedStrategyRunner(context_label="title-only-test")
    pdf_bytes = b"%PDF-1.4\n%Title-only fallback artifact\n%%EOF"
    expected_sha = hashlib.sha256(pdf_bytes).hexdigest()

    def failing_direct():
        raise ConnectionError("Direct HTTP failed")

    def succeeding_html():
        return AutomatedStrategyOutcome(
            succeeded=True,
            artifact={"bytes": pdf_bytes, "sha256": expected_sha, "title": "Annual Climate Summary 2025"},
            candidate_discovered=True,
            artifact_acquired=True,
            validation_passed=True,
            http_status=200,
            url="https://imdpune.gov.in/acs_2025.pdf",
        )

    res = runner.run([
        AutomatedStrategySpec(name="Direct HTTP", execute=failing_direct),
        AutomatedStrategySpec(name="Static HTML", execute=succeeding_html),
    ])
    assert res.success is True
    assert res.winning_strategy == "Static HTML"
    assert res.artifact["sha256"] == expected_sha


def test_08_automated_fails_interactive_browser_uses_title_without_keywords():
    """When automated methods fail, interactive browser receives and uses Publication Title without keywords."""
    captured = {}

    class FakeMgr:
        def auto_discover_and_acquire(self, **kwargs):
            captured.update(kwargs)
            return {
                "success": False,
                "status": "WAITING_FOR_USER",
                "session_id": "sess_title_only",
                "session_status": "ACTIVE",
                "candidates": [],
                "diagnostics": [],
            }

    with patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect") as mock_u, \
         patch("services.interactive_browser_service.get_interactive_browser_manager", return_value=FakeMgr()):
        mock_disc = MagicMock()
        mock_disc.status = "FAILED"
        mock_disc.website_accessible = True
        mock_disc.http_status = 200
        mock_disc.diagnostics = []
        mock_disc.candidates = []
        mock_disc.selected_candidate = None
        mock_disc.urls_403 = []
        mock_disc.organization = "Test Org"
        mock_disc.site_title = "Test Portal"
        mock_disc.final_classification = "DISCOVERY_FAILED"
        mock_disc.matching_explanation = "No match"
        mock_disc.state_history = []
        mock_u.return_value = mock_disc

        res = OnboardingService.inspect_url(
            url="https://example.org/reports",
            target_publication="Annual Statistical Report",
            publication_keywords=None,
            mode="monitor_specific",
            resolve_dns=False,
        )

    assert captured.get("target_publication") == "Annual Statistical Report"
    assert captured.get("publication_keywords") is None
    assert res.interactive_session_id == "sess_title_only"
    assert res.status == "WAITING_FOR_USER"


def test_09_existing_table_with_keywords_removed_still_matches():
    """Existing configured table with keywords removed -> title-based matching still works."""
    ok, reason = validate_candidate_relevance(
        candidate={
            "title": "Handbook of Statistics on Indian Economy 2025-26",
            "url": "https://www.rbi.org.in/handbook_2025_26.pdf",
        },
        table_name="State-wise Interest Payments",
        publication_name="Handbook of Statistics on Indian Economy",
        publication_target="Handbook of Statistics on Indian Economy",
        publication_keywords=None,
    )
    assert ok is True, reason


def test_10_shared_source_reuse_and_api_schema_empty_keywords(in_memory_db):
    """Shared source acquisition/reuse works without keywords, and API schemas accept null, '', and []."""
    # Schema accepts null, empty string, and empty list
    for kw in (None, "", []):
        req_t = TableCreateRequest(
            table_number="881",
            table_name="Title Only Table",
            organization="RBI",
            source_url="https://example.org/pub",
            publication_keywords=kw,
        )
        assert req_t.publication_keywords in (None, "")

        req_i = UrlInspectRequest(
            url="https://example.org/pub",
            target_publication="Handbook of Statistics",
            publication_keywords=kw,
            mode="monitor_specific",
        )
        assert req_i.publication_keywords is None

        req_b = InteractiveBrowserStartRequest(
            url="https://example.org/pub",
            target_publication="Handbook of Statistics",
            publication_keywords=kw,
        )
        assert req_b.publication_keywords is None

    # Shared source acquisition/reuse without keywords
    src = Source(
        source_name="RBI",
        organization="Reserve Bank of India",
        source_url="https://www.rbi.org.in/Scripts/AnnualPublications.aspx",
        publication_name="Handbook of Statistics on Indian Economy",
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.AUTO,
    )
    in_memory_db.add(src)
    in_memory_db.flush()

    valid_sha = "a" * 64
    t1 = HBSTable(
        table_number="881",
        table_name="Table A",
        organization="Reserve Bank of India",
        website_url="https://www.rbi.org.in/Scripts/AnnualPublications.aspx",
        monitoring_endpoint_url="https://www.rbi.org.in/Scripts/AnnualPublications.aspx",
        publication_title="Handbook of Statistics on Indian Economy",
        publication_target="Handbook of Statistics on Indian Economy",
        publication_keywords=None,
        current_hash=valid_sha,
        source_id=src.id,
        active=True,
    )
    t2 = HBSTable(
        table_number="882",
        table_name="Table B",
        organization="Reserve Bank of India",
        website_url="https://www.rbi.org.in/Scripts/AnnualPublications.aspx",
        monitoring_endpoint_url="https://www.rbi.org.in/Scripts/AnnualPublications.aspx",
        publication_title="Handbook of Statistics on Indian Economy",
        publication_target="Handbook of Statistics on Indian Economy",
        publication_keywords=None,
        source_id=src.id,
        active=True,
    )
    in_memory_db.add_all([t1, t2])
    in_memory_db.flush()

    snap = PublicationSnapshot(
        hbs_table_id=t1.id,
        publication_label="Handbook of Statistics on Indian Economy",
        publication_period="2025-26",
        document_url="https://www.rbi.org.in/handbook_2025.pdf",
        sha256=valid_sha,
        is_current=True,
        acquisition_method="STATIC_HTTP",
    )
    in_memory_db.add(snap)
    in_memory_db.commit()

    svc = SharedAcquisitionService.get_instance()
    assert svc.are_tables_in_same_group(t1, t2) is True
    found = svc.find_verified_shared_artifact(
        session=in_memory_db,
        organization="Reserve Bank of India",
        url="https://www.rbi.org.in/Scripts/AnnualPublications.aspx",
        target_publication="Handbook of Statistics on Indian Economy",
        exclude_table_id=t2.id,
        publication_keywords=None,
    )
    assert found is not None
    ref_tbl, ref_snap = found
    assert ref_tbl.table_number == "881"
    assert ref_snap.sha256 == valid_sha
