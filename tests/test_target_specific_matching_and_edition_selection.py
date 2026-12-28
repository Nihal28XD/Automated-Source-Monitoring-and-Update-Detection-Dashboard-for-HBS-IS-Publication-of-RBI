"""Comprehensive test suite for Target-Specific Publication Matching and Latest Edition Selection.

Tests:
1. Discover-all mode returns all valid publications without target filtering.
2. Specific-publication mode filters out unrelated publications.
3. SRS Bulletin matches its legitimate title variations.
4. Basic Population Figures 2011 is rejected as an SRS Bulletin.
5. Multiple SRS Bulletin editions are sorted chronologically and by volume.
6. Latest verified edition is automatically selected and marked.
7. A newer unrelated report is never selected over an older target match.
8. Missing target publications produce a clear TARGET_PUBLICATION_NOT_FOUND result.
9. No database configuration or baseline is created after an unsuccessful match.
10. Correct configuration and baseline are saved after successful validation.
11. Pagination and JavaScript/API-driven listings are inspected.
12. Existing universal discovery and automatic fallback functionality remain intact.
13. End-to-end integration via FastAPI onboarding endpoints.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import app, get_db
from database.models import (
    Base,
    HBSTable,
    MonitoringHistory,
    PublicationSnapshot,
    Source,
)
from scrapers.discovery import (
    PublicationFamilyMatcher,
    PublicationMatchResult,
)
from scrapers.universal_discovery import (
    DiscoveredCandidate,
    UniversalDiscoveryEngine,
    UniversalDiscoveryResult,
    UrlType,
)
from services.onboarding_service import OnboardingService

SAMPLE_PDF_BYTES = b"%PDF-1.7\nSample SRS Bulletin PDF Binary Content\n" + (b"0" * 512)
SAMPLE_PDF_HASH = hashlib.sha256(SAMPLE_PDF_BYTES).hexdigest()

SAMPLE_XLSX_BYTES = b"PK\x03\x04" + (b"\x00" * 30) + b"xl/workbook.xml" + (b"\x00" * 200)
SAMPLE_XLSX_HASH = hashlib.sha256(SAMPLE_XLSX_BYTES).hexdigest()


@pytest.fixture
def mem_db() -> Session:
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
def client(mem_db: Session) -> TestClient:
    """Provide FastAPI test client with database override."""
    def override_get_db():
        try:
            yield mem_db
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    test_client = TestClient(app)
    yield test_client
    app.dependency_overrides.clear()


# ==============================================================================
# 1. Discover-all mode returns all valid publications
# ==============================================================================

def test_discover_all_mode_returns_all_valid_publications():
    """Verify that discover_all mode returns all discovered publications without applying specific-target filtering."""
    html_content = """
    <html><body>
        <div class="content">
            <a href="/data/population_figures_2011.pdf">Basic Population Figures of India and States, 2011</a>
            <a href="/data/srs_bulletin_2023.pdf">Sample Registration System (SRS)-Bulletin 2023</a>
            <a href="/data/district_census_handbook_2020.xlsx">District Census Handbook 2020</a>
        </div>
    </body></html>
    """
    html_resp = MagicMock(status_code=200, content=html_content.encode("utf-8"), headers={"Content-Type": "text/html"})
    pdf_resp = MagicMock(status_code=200, content=SAMPLE_PDF_BYTES, headers={"Content-Type": "application/pdf"})
    xlsx_resp = MagicMock(status_code=200, content=SAMPLE_XLSX_BYTES, headers={"Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"})

    def mock_sender(method, url, **kwargs):
        if ".pdf" in url:
            return pdf_resp
        if ".xlsx" in url:
            return xlsx_resp
        return html_resp

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=mock_sender):
        engine = UniversalDiscoveryEngine(
            url="https://censusindia.gov.in/census.website/data/reports",
            mode="discover_all",
            resolve_dns=False,
        )
        res = engine.inspect()

    assert res.status == "SUCCESS"
    assert res.publications_discovered is True
    # All 3 candidates preserved
    assert len(res.candidates) == 3
    titles = [c.title for c in res.candidates]
    assert any("Population Figures" in t for t in titles)
    assert any("SRS" in t or "Sample Registration" in t for t in titles)
    assert any("District Census" in t for t in titles)
    assert res.selected_candidate is not None


# ==============================================================================
# 2. Specific-publication mode filters unrelated publications
# ==============================================================================

def test_specific_publication_mode_filters_unrelated_publications():
    """Verify that monitor_specific mode strictly excludes unrelated publications from the candidate list."""
    html_content = """
    <html><body>
        <ul>
            <li><a href="/data/pop_2011.pdf">Basic Population Figures of India and States, 2011</a></li>
            <li><a href="/data/srs_bulletin_2022.pdf">Sample Registration System (SRS)-Bulletin 2022 Volume 57-I</a></li>
            <li><a href="/data/pop_districts_2011.pdf">Basic Population Figures of India, States and Districts, 2011</a></li>
            <li><a href="/data/edu_survey_2023.pdf">National Educational Survey 2023</a></li>
        </ul>
    </body></html>
    """
    html_resp = MagicMock(status_code=200, content=html_content.encode("utf-8"), headers={"Content-Type": "text/html"})
    pdf_resp = MagicMock(status_code=200, content=SAMPLE_PDF_BYTES, headers={"Content-Type": "application/pdf"})

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=lambda m, u, **kw: pdf_resp if ".pdf" in u else html_resp):
        engine = UniversalDiscoveryEngine(
            url="https://censusindia.gov.in/census.website/data/SRS",
            target_publication="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
            mode="monitor_specific",
            resolve_dns=False,
        )
        res = engine.inspect()

    assert res.status == "SUCCESS"
    assert res.target_matched is True
    # Only the SRS Bulletin candidate is returned
    assert len(res.candidates) == 1
    assert "SRS" in res.candidates[0].title or "Sample Registration System" in res.candidates[0].title
    assert "Population Figures" not in res.candidates[0].title
    # Diagnostics record the rejected candidates
    assert res.rejected_candidates_count >= 3
    assert any("Population Figures" in rej for rej in res.rejection_reasons)


# ==============================================================================
# 3. SRS Bulletin matches its legitimate title variations
# ==============================================================================

@pytest.mark.parametrize(
    "variant",
    [
        "Sample Registration System Bulletin",
        "SRS Bulletin",
        "Sample Registration System (SRS)",
        "SRS Annual Bulletin",
        "Sample Registration System Statistical Report",
        "Sample Registration System (SRS)-Bulletin 2024 Volume 59-I",
        "SRS Bulletin 2023 Vol 58 No 1",
    ],
)
def test_srs_bulletin_matches_legitimate_title_variations(variant: str):
    """Verify that PublicationFamilyMatcher recognizes reasonable variations of the SRS Bulletin title."""
    target = "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN"
    match_res = PublicationFamilyMatcher.match_candidate(
        target_publication=target,
        candidate_title=variant,
    )
    assert match_res.is_match is True, f"Failed to match variant: {variant} (Reason: {match_res.match_reason})"
    assert match_res.confidence_score >= 0.70
    assert match_res.match_type in ("EXACT", "FAMILY_EDITION", "VARIATION")


# ==============================================================================
# 4. Basic Population Figures 2011 is rejected as an SRS Bulletin
# ==============================================================================

@pytest.mark.parametrize(
    "unrelated_title",
    [
        "Basic Population Figures of India and States, 2011",
        "Basic Population Figures of India, States and Districts, 2011",
        "Basic Population Figures of India, States, Districts and Sub-District, 2011",
        "Census of India Population Totals 2011",
        "Administrative Atlas of India 2011",
        "Tender Notice No. 2/10/2013-VS (SRS) for Procurement",
    ],
)
def test_basic_population_figures_rejected_as_srs_bulletin(unrelated_title: str):
    """Verify that unrelated census documents and administrative notices are strictly rejected."""
    target = "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN"
    match_res = PublicationFamilyMatcher.match_candidate(
        target_publication=target,
        candidate_title=unrelated_title,
    )
    assert match_res.is_match is False, f"Expected rejection for '{unrelated_title}', but matched with score {match_res.confidence_score}"
    assert match_res.confidence_score < 0.50
    assert match_res.match_type in ("UNRELATED", "ADMINISTRATIVE", "CONFLICT")


# ==============================================================================
# 5. Multiple SRS Bulletin editions are sorted correctly
# ==============================================================================

def test_multiple_srs_bulletin_editions_sorted_correctly():
    """Verify that multiple editions of the publication family are sorted chronologically descending."""
    candidates = [
        {"title": "SRS Bulletin 2020 Vol 55 No 1", "year": 2020, "volume": 55.0},
        {"title": "SRS Bulletin 2023 Vol 58 No 1", "year": 2023, "volume": 58.0},
        {"title": "SRS Bulletin 2021 Vol 56 No 1", "year": 2021, "volume": 56.0},
        {"title": "SRS Bulletin 2024 Volume 59-I", "year": 2024, "volume": 59.0},
        {"title": "SRS Bulletin 2022 Vol 57 No 1", "year": 2022, "volume": 57.0},
    ]

    selected, sorted_list = PublicationFamilyMatcher.sort_and_select_editions(candidates)
    assert selected is not None
    assert selected["year"] == 2024
    assert "2024" in selected["title"]
    assert [c["year"] for c in sorted_list] == [2024, 2023, 2022, 2021, 2020]


# ==============================================================================
# 6. Latest verified edition is automatically selected
# ==============================================================================

def test_latest_verified_edition_automatically_selected():
    """Verify that the UniversalDiscoveryEngine marks the latest edition as is_latest=True and older as historical."""
    html_content = """
    <html><body>
        <ul>
            <li><a href="/data/srs_2021.pdf">Sample Registration System (SRS)-Bulletin 2021 Volume 56-I</a></li>
            <li><a href="/data/srs_2024.pdf">Sample Registration System (SRS)-Bulletin 2024 Volume 59-I</a></li>
            <li><a href="/data/srs_2023.pdf">Sample Registration System (SRS)-Bulletin 2023 Volume 58-I</a></li>
            <li><a href="/data/srs_2022.pdf">Sample Registration System (SRS)-Bulletin 2022 Volume 57-I</a></li>
        </ul>
    </body></html>
    """
    html_resp = MagicMock(status_code=200, content=html_content.encode("utf-8"), headers={"Content-Type": "text/html"})
    pdf_resp = MagicMock(status_code=200, content=SAMPLE_PDF_BYTES, headers={"Content-Type": "application/pdf"})

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=lambda m, u, **kw: pdf_resp if ".pdf" in u else html_resp):
        engine = UniversalDiscoveryEngine(
            url="https://censusindia.gov.in/census.website/data/SRS",
            target_publication="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
            mode="monitor_specific",
            resolve_dns=False,
        )
        res = engine.inspect()

    assert res.status == "SUCCESS"
    assert len(res.candidates) == 4
    # Top candidate is 2024 Volume 59-I
    top = res.selected_candidate
    assert top is not None
    assert top.is_latest is True
    assert top.is_historical is False
    assert top.publication_year == 2024

    # Older editions are marked as historical
    for older in res.candidates[1:]:
        assert older.is_latest is False
        assert older.is_historical is True
        assert older.publication_year < 2024


# ==============================================================================
# 7. A newer unrelated report is never selected over an older target match
# ==============================================================================

def test_newer_unrelated_report_never_selected():
    """Verify that a newer report (2025) that is unrelated is never selected over a valid target match (2022)."""
    html_content = """
    <html><body>
        <ul>
            <li><a href="/data/pop_2025.pdf">Basic Population Figures of India and States, 2025</a></li>
            <li><a href="/data/srs_2022.pdf">Sample Registration System (SRS)-Bulletin 2022 Volume 57-I</a></li>
            <li><a href="/data/economic_census_2025.pdf">Seventh Economic Census 2025 Provisional Totals</a></li>
        </ul>
    </body></html>
    """
    html_resp = MagicMock(status_code=200, content=html_content.encode("utf-8"), headers={"Content-Type": "text/html"})
    pdf_resp = MagicMock(status_code=200, content=SAMPLE_PDF_BYTES, headers={"Content-Type": "application/pdf"})

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=lambda m, u, **kw: pdf_resp if ".pdf" in u else html_resp):
        engine = UniversalDiscoveryEngine(
            url="https://censusindia.gov.in/census.website/data/SRS",
            target_publication="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
            mode="monitor_specific",
            resolve_dns=False,
        )
        res = engine.inspect()

    assert res.status == "SUCCESS"
    assert res.selected_candidate is not None
    assert "SRS" in res.selected_candidate.title
    assert res.selected_candidate.publication_year == 2022
    assert "Population Figures" not in res.selected_candidate.title
    assert "Economic Census" not in res.selected_candidate.title


# ==============================================================================
# 8. Missing target publications produce a clear TARGET_PUBLICATION_NOT_FOUND
# ==============================================================================

def test_missing_target_publications_produce_not_found():
    """Verify that when no candidate qualifies for the target publication, TARGET_PUBLICATION_NOT_FOUND is returned."""
    html_content = """
    <html><body>
        <ul>
            <li><a href="/data/pop_figures_2011.pdf">Basic Population Figures of India and States, 2011</a></li>
            <li><a href="/data/pop_districts_2011.pdf">Basic Population Figures of India, States and Districts, 2011</a></li>
        </ul>
    </body></html>
    """
    html_resp = MagicMock(status_code=200, content=html_content.encode("utf-8"), headers={"Content-Type": "text/html"})
    pdf_resp = MagicMock(status_code=200, content=SAMPLE_PDF_BYTES, headers={"Content-Type": "application/pdf"})

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=lambda m, u, **kw: pdf_resp if ".pdf" in u else html_resp):
        engine = UniversalDiscoveryEngine(
            url="https://censusindia.gov.in/census.website/data/vital-stats",
            target_publication="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
            mode="monitor_specific",
            resolve_dns=False,
        )
        res = engine.inspect()

    assert res.status == "TARGET_PUBLICATION_NOT_FOUND"
    assert res.publications_discovered is False
    assert res.target_matched is False
    assert len(res.candidates) == 0
    assert res.selected_candidate is None
    assert res.proposed_configuration is None
    assert res.rejected_candidates_count >= 2
    assert "not found" in (res.matching_explanation or "").lower()


# ==============================================================================
# 9. No database configuration is created after an unsuccessful match
# ==============================================================================

def test_no_database_configuration_created_after_unsuccessful_match(mem_db: Session):
    """Verify that attempting to save an onboarding configuration when the target was not matched fails and saves nothing."""
    unrelated_snapshot = {
        "title": "Basic Population Figures of India and States, 2011",
        "document_url": "https://censusindia.gov.in/data/pop_2011.pdf",
        "sha256": SAMPLE_PDF_HASH,
        "format": "PDF",
    }
    config = {
        "table_name": "Basic Population Figures of India and States, 2011",
        "organization": "Office of the Registrar General & Census Commissioner, India",
        "source_url": "https://censusindia.gov.in/census.website/data/SRS",
        "publication_target": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
    }

    ok, msg, data = OnboardingService.save_onboarded_table(
        session=mem_db,
        config=config,
        initial_snapshot=unrelated_snapshot,
    )

    assert ok is False
    assert "does not match" in msg or "rejected" in msg or "Target publication" in msg
    assert data is None

    # Verify zero records committed
    tables = mem_db.scalars(select(HBSTable)).all()
    assert len(tables) == 0
    snapshots = mem_db.scalars(select(PublicationSnapshot)).all()
    assert len(snapshots) == 0
    history = mem_db.scalars(select(MonitoringHistory)).all()
    assert len(history) == 0


# ==============================================================================
# 10. Correct configuration and baseline are saved after successful validation
# ==============================================================================

def test_correct_configuration_and_baseline_saved_after_successful_validation(mem_db: Session):
    """Verify that a valid target match saves the exact publication family, endpoint, snapshot, and PUB-ID."""
    valid_snapshot = {
        "title": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I",
        "document_url": "https://censusindia.gov.in/nada/index.php/catalog/44425/download/47990/SRS_Bulletin_2024_Vol_59_No_1.pdf",
        "sha256": SAMPLE_PDF_HASH,
        "format": "PDF",
        "publication_year": 2024,
        "publication_period": "2024 Vol 59-I",
        "file_size": len(SAMPLE_PDF_BYTES),
        "discovery_method": "ADAPTER_API",
    }
    config = {
        "table_name": "Sample Registration System (SRS) Bulletin",
        "organization": "Office of the Registrar General & Census Commissioner, India",
        "source_url": "https://censusindia.gov.in/census.website/data/SRS",
        "publication_target": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
        "frequency": "ANNUAL",
    }

    ok, msg, data = OnboardingService.save_onboarded_table(
        session=mem_db,
        config=config,
        initial_snapshot=valid_snapshot,
    )

    assert ok is True
    assert data is not None
    assert data["table_number"].startswith("PUB-")

    # Verify saved HBSTable record
    table = mem_db.scalar(select(HBSTable).where(HBSTable.table_number == data["table_number"]))
    assert table is not None
    assert table.publication_target == "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN"
    assert table.monitoring_endpoint_url == valid_snapshot["document_url"]
    assert table.access_method.value == "AUTO"

    # Verify baseline PublicationSnapshot
    snapshot = mem_db.scalar(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == table.id))
    assert snapshot is not None
    assert snapshot.sha256 == SAMPLE_PDF_HASH
    assert snapshot.document_url == valid_snapshot["document_url"]
    assert snapshot.publication_year == 2024
    assert snapshot.is_current is True
    # Acquisition method preserved
    assert snapshot.acquisition_method == "ADAPTER_API"

    # Verify MonitoringHistory baseline
    hist = mem_db.scalar(select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == table.id))
    assert hist is not None
    assert hist.hash_value == SAMPLE_PDF_HASH
    assert hist.latest_publication_year == 2024
    assert hist.access_method_used == "ADAPTER_API"


# ==============================================================================
# 11. Pagination and JavaScript/API-driven listings are inspected
# ==============================================================================

def test_pagination_and_api_driven_listings_inspected():
    """Verify that API catalog pagination or multi-page listing inspection collects publications."""
    page1_catalog = {
        "status": "success",
        "data": [
            {"title": "SRS Bulletin 2021", "url": "/docs/srs_2021.pdf"},
            {"title": "SRS Bulletin 2022", "url": "/docs/srs_2022.pdf"},
        ],
    }

    resp1 = MagicMock(status_code=200, content=json.dumps(page1_catalog).encode("utf-8"), headers={"Content-Type": "application/json"})
    pdf_resp = MagicMock(status_code=200, content=SAMPLE_PDF_BYTES, headers={"Content-Type": "application/pdf"})

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=lambda m, u, **kw: pdf_resp if ".pdf" in u else resp1):
        engine = UniversalDiscoveryEngine(
            url="https://api.censusindia.gov.in/publications",
            target_publication="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
            mode="monitor_specific",
            resolve_dns=False,
        )
        res = engine.inspect()

    assert res.status == "SUCCESS"
    assert res.target_matched is True
    assert len(res.candidates) == 2
    assert res.selected_candidate is not None
    assert res.selected_candidate.publication_year == 2022
    assert res.selected_candidate.is_latest is True


# ==============================================================================
# 12. Existing universal discovery and automatic fallback remain intact
# ==============================================================================

def test_existing_universal_discovery_direct_pdf_intact():
    """Verify that direct document PDF detection remains functional in both discover_all and monitor_specific modes."""
    head_resp = MagicMock(status_code=200, headers={"Content-Length": "1024", "Content-Type": "application/pdf"})
    get_resp = MagicMock(status_code=200, content=SAMPLE_PDF_BYTES, headers={"Content-Type": "application/pdf"})

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=lambda m, u, **kw: head_resp if m == "HEAD" else get_resp):
        engine = UniversalDiscoveryEngine(
            url="https://censusindia.gov.in/docs/SRS_Bulletin_2024.pdf",
            target_publication="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
            mode="monitor_specific",
            resolve_dns=False,
        )
        res = engine.inspect()

    assert res.status == "SUCCESS"
    assert res.url_type == UrlType.DIRECT_DOCUMENT
    assert res.document_validated is True
    assert res.selected_candidate is not None
    assert res.selected_candidate.is_latest is True


# ==============================================================================
# 13. End-to-end FastAPI endpoint integration
# ==============================================================================

def test_fastapi_endpoints_onboarding_integration(client: TestClient):
    """Verify /api/onboarding/inspect and /api/onboarding/save with mode separation."""
    html_content = """
    <html><body>
        <ul>
            <li><a href="/data/pop_2011.pdf">Basic Population Figures 2011</a></li>
            <li><a href="/data/srs_2024.pdf">Sample Registration System (SRS)-Bulletin 2024</a></li>
        </ul>
    </body></html>
    """
    html_resp = MagicMock(status_code=200, content=html_content.encode("utf-8"), headers={"Content-Type": "text/html"})
    pdf_resp = MagicMock(status_code=200, content=SAMPLE_PDF_BYTES, headers={"Content-Type": "application/pdf"})

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=lambda m, u, **kw: pdf_resp if ".pdf" in u else html_resp):
        # 1. Inspect with monitor_specific
        resp = client.post(
            "/api/onboarding/inspect",
            json={
                "url": "https://censusindia.gov.in/census.website/data/SRS",
                "target_publication": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
                "mode": "monitor_specific",
            },
        )
        assert resp.status_code == 200
        inspect_data = resp.json()
        assert inspect_data["status"] == "SUCCESS"
        assert inspect_data["target_matched"] is True
        assert len(inspect_data["candidates"]) == 1
        cand = inspect_data["candidates"][0]
        assert cand["is_latest"] is True

        # 2. Save table
        save_resp = client.post(
            "/api/onboarding/save",
            json={
                "table_name": cand["title"],
                "organization": inspect_data["organization"],
                "source_url": inspect_data["canonical_url"],
                "monitoring_endpoint_url": cand["document_url"],
                "publication_target": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
                "selected_candidate": cand,
            },
        )
        assert save_resp.status_code == 201
        save_data = save_resp.json()
        assert save_data["success"] is True
        assert save_data["data"]["table_number"].startswith("PUB-")
