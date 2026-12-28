"""Tests verifying that Publication Keywords is optional across table configuration,
reconfiguration, persistence, and discovery.
"""

from __future__ import annotations

from typing import Generator
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app import app, get_db
from database.models import (
    AccessMethod,
    HBSTable,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.discovery import PublicationFamilyMatcher
from services.onboarding_service import OnboardingService


@pytest.fixture
def test_client(db_session: Session) -> Generator[TestClient, None, None]:
    """Provide FastAPI test client with overridden database session."""
    def _override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def test_create_table_without_keywords(test_client: TestClient, db_session: Session) -> None:
    """1. Verify a new table can be created and saved without keywords (omitted or empty string)."""
    # Test with publication_keywords omitted completely
    payload_omitted = {
        "table_number": "OPT_KW_001",
        "table_name": "Consumer Price Index Rural",
        "organization": "MOSPI",
        "source_url": "https://mospi.gov.in/cpi-rural",
        "publication_title": "CPI Monthly Release",
        "frequency": "MONTHLY",
        "access_method": "AUTO",
        "publication_type": "PDF",
    }
    resp = test_client.post("/api/tables", json=payload_omitted)
    assert resp.status_code == 201, resp.text
    assert resp.json()["success"] is True

    tbl1 = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "OPT_KW_001"))
    assert tbl1 is not None
    assert tbl1.publication_keywords is None

    # Test with publication_keywords explicitly empty string ""
    payload_empty = {
        "table_number": "OPT_KW_002",
        "table_name": "Consumer Price Index Urban",
        "organization": "MOSPI",
        "source_url": "https://mospi.gov.in/cpi-urban",
        "publication_title": "CPI Urban Release",
        "publication_keywords": "",
        "frequency": "MONTHLY",
        "access_method": "AUTO",
        "publication_type": "PDF",
    }
    resp2 = test_client.post("/api/tables", json=payload_empty)
    assert resp2.status_code == 201, resp2.text
    assert resp2.json()["success"] is True

    tbl2 = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "OPT_KW_002"))
    assert tbl2 is not None
    assert tbl2.publication_keywords is None


def test_reconfigure_existing_table_without_keywords(
    test_client: TestClient, db_session: Session, sample_source: Source
) -> None:
    """2. Verify an existing table can be reconfigured without keywords."""
    table = HBSTable(
        table_number="OPT_KW_003",
        table_name="Gross State Domestic Product",
        source_id=sample_source.id,
        monitoring_endpoint_url="https://source.gov.in/gsdp",
        publication_title="GSDP Report",
        publication_keywords="gsdp, state product",
        access_method=AccessMethod.HTML,
        frequency=UpdateFrequency.MONTHLY,
        publication_type=PublicationType.HTML,
        active=True,
    )
    db_session.add(table)
    db_session.commit()

    # Reconfigure via PUT /api/tables/{number} clearing keywords
    update_payload = {
        "table_name": "Gross State Domestic Product Updated",
        "organization": "Ministry of Statistics",
        "source_url": "https://source.gov.in/gsdp-v2",
        "monitoring_endpoint_url": "https://source.gov.in/gsdp-v2",
        "publication_title": "GSDP Annual Series",
        "publication_keywords": "",  # explicitly cleared
        "frequency": "MONTHLY",
        "access_method": "AUTO",
        "publication_type": "PDF",
    }
    resp = test_client.put(f"/api/tables/{table.table_number}", json=update_payload)
    assert resp.status_code == 200, resp.text
    assert resp.json()["success"] is True

    db_session.refresh(table)
    assert table.table_name == "Gross State Domestic Product Updated"
    assert table.publication_keywords is None

    # Also verify reconfiguration via OnboardingService.save_onboarded_table without keywords
    candidate = {
        "title": "GSDP Annual Series 2024",
        "sha256": "abcdef9999999999999999999999999999999999999999999999999999999999",
        "document_url": "https://source.gov.in/gsdp_2024.pdf",
        "format": "PDF",
    }
    onboard_payload = {
        "table_id": table.id,
        "is_reconfiguration": True,
        "table_number": table.table_number,
        "table_name": "Gross State Domestic Product Final",
        "organization": "Ministry of Statistics",
        "source_url": "https://source.gov.in/gsdp-v2",
        "monitoring_endpoint_url": "https://source.gov.in/gsdp-v2",
        "publication_target": "GSDP Annual Series",
        "publication_keywords": "",
        "frequency": "MONTHLY",
        "publication_type": "PDF",
    }
    ok, msg, res = OnboardingService.save_onboarded_table(
        session=db_session,
        config=onboard_payload,
        initial_snapshot=candidate,
    )
    assert ok is True, msg
    db_session.refresh(table)
    assert table.table_name == "Gross State Domestic Product Final"


def test_existing_keywords_preserved_when_not_explicitly_changed(
    test_client: TestClient, db_session: Session, sample_source: Source
) -> None:
    """3. Verify existing keywords remain saved when updating unrelated fields."""
    table = HBSTable(
        table_number="OPT_KW_004",
        table_name="Foreign Exchange Reserves",
        source_id=sample_source.id,
        monitoring_endpoint_url="https://rbi.org.in/forex",
        publication_title="Weekly Statistical Supplement",
        publication_keywords="forex, fca, gold reserves",
        access_method=AccessMethod.HTML,
        frequency=UpdateFrequency.WEEKLY,
        publication_type=PublicationType.HTML,
        active=True,
    )
    db_session.add(table)
    db_session.commit()

    # Update unrelated fields: change table_name and active status, omit publication_keywords
    update_payload = {
        "table_name": "Foreign Exchange Reserves (Weekly)",
        "organization": "Reserve Bank of India",
        "source_url": "https://rbi.org.in/forex",
        "monitoring_endpoint_url": "https://rbi.org.in/forex",
        "publication_title": "Weekly Statistical Supplement",
        "frequency": "WEEKLY",
        "access_method": "HTML",
        "publication_type": "HTML",
        "active": False,
        # publication_keywords omitted!
    }
    resp = test_client.put(f"/api/tables/{table.table_number}", json=update_payload)
    assert resp.status_code == 200, resp.text

    db_session.refresh(table)
    assert table.table_name == "Foreign Exchange Reserves (Weekly)"
    assert table.active is False
    # Preserved!
    assert table.publication_keywords == "forex, fca, gold reserves"


def test_empty_keywords_do_not_break_automated_discovery() -> None:
    """4. Verify automated discovery works without keywords using publication title, table name, etc."""
    from scrapers.discovery import validate_candidate_relevance

    candidate_pdf = {
        "title": "Handbook of Statistics on Indian Economy 2024-25",
        "document_url": "https://rbi.org.in/scripts/annual_2024_25.pdf",
        "format": "PDF",
    }

    # Match when publication_keywords is None
    is_match, reason = validate_candidate_relevance(
        candidate=candidate_pdf,
        table_name="Handbook of Statistics",
        publication_name="Handbook of Statistics on Indian Economy",
        publication_target="Handbook of Statistics",
        publication_section="Annual Publications",
        publication_keywords=None,
        publication_exclude_keywords=None,
    )
    assert is_match is True, f"Failed relevance with publication_keywords=None: {reason}"

    # Match when publication_keywords is empty string ""
    is_match_empty, reason_empty = validate_candidate_relevance(
        candidate=candidate_pdf,
        table_name="Handbook of Statistics",
        publication_name="Handbook of Statistics on Indian Economy",
        publication_target="Handbook of Statistics",
        publication_section="Annual Publications",
        publication_keywords="",
        publication_exclude_keywords=None,
    )
    assert is_match_empty is True, f"Failed relevance with publication_keywords='': {reason_empty}"

    # Verify PublicationFamilyMatcher works without keywords
    family_res = PublicationFamilyMatcher.match_candidate(
        target_publication="Handbook of Statistics",
        candidate_title="Handbook of Statistics on Indian Economy 2024-25",
        candidate_url="https://rbi.org.in/scripts/annual_2024_25.pdf",
    )
    assert family_res.is_match is True


def test_provided_keywords_preserved_and_cleaned(
    test_client: TestClient, db_session: Session
) -> None:
    """Verify provided keywords are properly saved and trimmed when provided."""
    payload = {
        "table_number": "OPT_KW_005",
        "table_name": "Policy Rates",
        "organization": "Reserve Bank of India",
        "source_url": "https://rbi.org.in/rates",
        "publication_title": "Monetary Policy Report",
        "publication_keywords": "  repo rate, reverse repo, sdf  ",
        "frequency": "MONTHLY",
        "access_method": "AUTO",
        "publication_type": "PDF",
    }
    resp = test_client.post("/api/tables", json=payload)
    assert resp.status_code == 201, resp.text

    tbl = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "OPT_KW_005"))
    assert tbl is not None
    assert tbl.publication_keywords == "repo rate, reverse repo, sdf"
