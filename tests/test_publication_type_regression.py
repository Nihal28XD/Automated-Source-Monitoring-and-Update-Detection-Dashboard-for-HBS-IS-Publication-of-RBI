"""Regression test suite for Publication Type selection and persistence (Tests 1 - 10).

Covers:
- Test 1: PUBLICATION_LISTING -> INTERACTIVE_DASHBOARD transition
- Test 2: INTERACTIVE_DASHBOARD remains selected after re-render / target_type set
- Test 3: Save request contains INTERACTIVE_DASHBOARD
- Test 4: Backend accepts INTERACTIVE_DASHBOARD
- Test 5: Database stores INTERACTIVE_DASHBOARD
- Test 6: API returns INTERACTIVE_DASHBOARD
- Test 7: Reopening Edit Table / get_all_tables returns INTERACTIVE_DASHBOARD
- Test 8: Refreshing the page still shows INTERACTIVE_DASHBOARD (persistence across sessions)
- Test 9: PUBLICATION_LISTING still works
- Test 10: Existing DASHBOARD records remain backward compatible
"""

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from fastapi.testclient import TestClient

from backend.app import app, get_db
from backend.schemas import TableCreateRequest, TableUpdateRequest
from database.models import (
    AccessMethod,
    HBSTable,
    PublicationType,
    Source,
    TargetType,
    UpdateFrequency,
    normalize_publication_type,
)
from scrapers.dashboard_scraper import DashboardScraper
from scrapers.publication_listing_scraper import PublicationListingScraper
from scrapers.scraper_factory import ScraperFactory
from services.dashboard_service import DashboardService


@pytest.fixture
def regression_client(db_session: Session):
    """Provide a FastAPI TestClient bound to the isolated in-memory test database."""
    def override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
def table_with_listing(db_session: Session, sample_source: Source) -> HBSTable:
    """Create a test table configured as PUBLICATION_LISTING."""
    tbl = HBSTable(
        table_number="888",
        table_name="Test Listing Table",
        source_id=sample_source.id,
        publication_name="Listing Pub",
        publication_type=PublicationType.PUBLICATION_LISTING,
        access_method=AccessMethod.PUBLICATION_LISTING,
        publication_parameters='{"section": "banking", "year": "2026"}',
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()
    db_session.refresh(tbl)
    return tbl


def test_1_publication_listing_to_interactive_dashboard_transition(
    db_session: Session, table_with_listing: HBSTable
):
    """Test 1: PUBLICATION_LISTING -> INTERACTIVE_DASHBOARD transition."""
    assert table_with_listing.publication_type == PublicationType.PUBLICATION_LISTING
    assert table_with_listing.target_type == "PUBLICATION_LISTING"

    ok = DashboardService.update_table_configuration(
        session=db_session,
        table_id=table_with_listing.id,
        table_name="Updated to Dashboard",
        frequency="DAILY",
        access_method="BROWSER",
        api_url=None,
        expected_release_month=0,
        expected_release_day=0,
        active=True,
        publication_type="INTERACTIVE_DASHBOARD",
        target_type="DASHBOARD",
    )
    db_session.commit()
    db_session.refresh(table_with_listing)

    assert ok is True
    assert table_with_listing.publication_type == PublicationType.INTERACTIVE_DASHBOARD
    assert table_with_listing.target_type == "DASHBOARD"


def test_2_interactive_dashboard_remains_selected_after_rerender(
    db_session: Session, table_with_listing: HBSTable
):
    """Test 2: INTERACTIVE_DASHBOARD remains selected even if target_type setter is invoked with PUBLICATION_LISTING."""
    table_with_listing.publication_type = PublicationType.INTERACTIVE_DASHBOARD
    db_session.commit()

    # Emulate a stale or re-render payload attempting to assign target_type = "PUBLICATION_LISTING"
    table_with_listing.target_type = "PUBLICATION_LISTING"
    # publication_type must NOT be silently clobbered to PUBLICATION_LISTING!
    assert table_with_listing.publication_type == PublicationType.INTERACTIVE_DASHBOARD
    assert table_with_listing.target_type == "DASHBOARD"


def test_3_save_request_contains_interactive_dashboard():
    """Test 3: Save request contains INTERACTIVE_DASHBOARD."""
    req = TableUpdateRequest(
        table_name="Test Table",
        publication_type="INTERACTIVE_DASHBOARD",
        access_method="BROWSER",
        frequency="DAILY",
    )
    assert req.publication_type == "INTERACTIVE_DASHBOARD"

    # Also test case-insensitive / legacy input normalization
    req2 = TableUpdateRequest(
        table_name="Test Table 2",
        publication_type="Interactive Dashboard",
        access_method="BROWSER",
        frequency="DAILY",
    )
    assert req2.publication_type == "INTERACTIVE_DASHBOARD"

    req3 = TableUpdateRequest(
        table_name="Test Table 3",
        publication_type="DASHBOARD",
        access_method="BROWSER",
        frequency="DAILY",
    )
    assert req3.publication_type == "INTERACTIVE_DASHBOARD"


def test_4_backend_accepts_interactive_dashboard(
    regression_client: TestClient, table_with_listing: HBSTable
):
    """Test 4: Backend accepts INTERACTIVE_DASHBOARD via FastAPI endpoint."""
    payload = {
        "table_name": table_with_listing.table_name,
        "publication_type": "INTERACTIVE_DASHBOARD",
        "target_type": "DASHBOARD",
        "access_method": "BROWSER",
        "frequency": "DAILY",
        "active": True,
    }
    response = regression_client.put(f"/api/tables/{table_with_listing.table_number}", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True


def test_5_database_stores_interactive_dashboard(
    regression_client: TestClient, db_session: Session, table_with_listing: HBSTable
):
    """Test 5: Database stores INTERACTIVE_DASHBOARD in table and retrieves it via SQL query."""
    payload = {
        "table_name": table_with_listing.table_name,
        "publication_type": "INTERACTIVE_DASHBOARD",
        "target_type": "DASHBOARD",
        "access_method": "BROWSER",
        "frequency": "DAILY",
        "active": True,
    }
    res = regression_client.put(f"/api/tables/{table_with_listing.table_number}", json=payload)
    assert res.status_code == 200

    # Query directly with raw SQL to verify exact string stored in DB
    raw_val = db_session.execute(
        text("SELECT publication_type FROM hbs_tables WHERE table_number = :t"),
        {"t": table_with_listing.table_number},
    ).scalar()
    assert raw_val == "INTERACTIVE_DASHBOARD"


def test_6_api_returns_interactive_dashboard(
    regression_client: TestClient, table_with_listing: HBSTable
):
    """Test 6: API returns INTERACTIVE_DASHBOARD in update, list, brief, and copy endpoints."""
    payload = {
        "table_name": table_with_listing.table_name,
        "publication_type": "INTERACTIVE_DASHBOARD",
        "target_type": "DASHBOARD",
        "access_method": "BROWSER",
        "frequency": "DAILY",
        "active": True,
    }
    # 1. Update response
    put_res = regression_client.put(f"/api/tables/{table_with_listing.table_number}", json=payload)
    assert put_res.status_code == 200
    assert put_res.json()["publication_type"] == "INTERACTIVE_DASHBOARD"

    # 2. Brief list endpoint
    brief_res = regression_client.get("/api/tables/all-brief")
    assert brief_res.status_code == 200
    brief_items = [i for i in brief_res.json() if i["table_number"] == table_with_listing.table_number]
    assert len(brief_items) == 1
    assert brief_items[0]["publication_type"] == "INTERACTIVE_DASHBOARD"

    # 3. Overview table list endpoint
    overview_res = regression_client.get("/api/tables")
    assert overview_res.status_code == 200
    ov_json = overview_res.json()
    ov_items = ov_json["items"] if isinstance(ov_json, dict) and "items" in ov_json else ov_json
    overview_items = [i for i in ov_items if i["table_number"] == table_with_listing.table_number]
    assert len(overview_items) == 1
    assert overview_items[0]["publication_type"] == "INTERACTIVE_DASHBOARD"

    # 4. Single table detail endpoint
    detail_res = regression_client.get(f"/api/tables/{table_with_listing.table_number}")
    assert detail_res.status_code == 200
    assert detail_res.json()["publication_type"] == "INTERACTIVE_DASHBOARD"

    # 5. Copy configuration endpoint
    copy_res = regression_client.get(f"/api/tables/{table_with_listing.table_number}/copy-configuration")
    assert copy_res.status_code == 200
    assert copy_res.json()["publication_type"] == "INTERACTIVE_DASHBOARD"


def test_7_reopening_edit_table_shows_interactive_dashboard(
    db_session: Session, table_with_listing: HBSTable
):
    """Test 7: Reopening Edit Table / get_all_tables returns INTERACTIVE_DASHBOARD."""
    table_with_listing.publication_type = PublicationType.INTERACTIVE_DASHBOARD
    db_session.commit()

    all_tables = DashboardService.get_all_tables(db_session)
    matching = [t for t in all_tables if t["table_number"] == table_with_listing.table_number]
    assert len(matching) == 1
    assert matching[0]["publication_type"] == "INTERACTIVE_DASHBOARD"
    assert normalize_publication_type(matching[0]["publication_type"]) == "INTERACTIVE_DASHBOARD"


def test_8_refreshing_page_still_shows_interactive_dashboard(
    db_session: Session, table_with_listing: HBSTable
):
    """Test 8: Refreshing the page still shows INTERACTIVE_DASHBOARD (persistence across session disconnect/reconnect)."""
    table_with_listing.publication_type = PublicationType.INTERACTIVE_DASHBOARD
    db_session.commit()

    # Expire and refresh session cache to emulate a brand new HTTP session / page refresh
    db_session.expire_all()

    reloaded = db_session.scalar(select(HBSTable).where(HBSTable.table_number == table_with_listing.table_number))
    assert reloaded is not None
    assert reloaded.publication_type == PublicationType.INTERACTIVE_DASHBOARD
    assert reloaded.publication_type.value == "INTERACTIVE_DASHBOARD"
    assert reloaded.target_type == "DASHBOARD"


def test_9_publication_listing_still_works(
    regression_client: TestClient, db_session: Session, table_with_listing: HBSTable
):
    """Test 9: PUBLICATION_LISTING still works and can be transitioned back and forth."""
    # 1. Transition to INTERACTIVE_DASHBOARD
    p1 = {
        "table_name": table_with_listing.table_name,
        "publication_type": "INTERACTIVE_DASHBOARD",
        "access_method": "BROWSER",
        "frequency": "DAILY",
        "active": True,
    }
    r1 = regression_client.put(f"/api/tables/{table_with_listing.table_number}", json=p1)
    assert r1.status_code == 200
    assert r1.json()["publication_type"] == "INTERACTIVE_DASHBOARD"

    # 2. Transition back to PUBLICATION_LISTING
    p2 = {
        "table_name": table_with_listing.table_name,
        "publication_type": "PUBLICATION_LISTING",
        "target_type": "PUBLICATION_LISTING",
        "access_method": "PUBLICATION_LISTING",
        "publication_parameters": "param=1",
        "frequency": "DAILY",
        "active": True,
    }
    r2 = regression_client.put(f"/api/tables/{table_with_listing.table_number}", json=p2)
    assert r2.status_code == 200
    assert r2.json()["publication_type"] == "PUBLICATION_LISTING"

    # 3. Verify in DB
    db_session.expire_all()
    tbl = db_session.scalar(select(HBSTable).where(HBSTable.table_number == table_with_listing.table_number))
    assert tbl.publication_type == PublicationType.PUBLICATION_LISTING
    assert tbl.target_type == "PUBLICATION_LISTING"


def test_10_existing_dashboard_records_remain_backward_compatible(sample_source: Source):
    """Test 10: Existing DASHBOARD records remain backward compatible across enums, normalizers, and factory."""
    # Normalizer
    assert normalize_publication_type("DASHBOARD") == "INTERACTIVE_DASHBOARD"
    assert normalize_publication_type("dashboard") == "INTERACTIVE_DASHBOARD"
    assert normalize_publication_type("INTERACTIVE_DASHBOARD") == "INTERACTIVE_DASHBOARD"
    assert normalize_publication_type("Interactive Dashboard") == "INTERACTIVE_DASHBOARD"
    assert normalize_publication_type("PUBLICATION_LISTING") == "PUBLICATION_LISTING"
    assert normalize_publication_type("Publication Listing") == "PUBLICATION_LISTING"
    assert normalize_publication_type(None) is None

    # Enum instantiation
    assert PublicationType("DASHBOARD") == PublicationType.INTERACTIVE_DASHBOARD
    assert PublicationType("Interactive Dashboard") == PublicationType.INTERACTIVE_DASHBOARD
    assert TargetType("DASHBOARD") == TargetType.DASHBOARD
    assert TargetType("INTERACTIVE_DASHBOARD") == TargetType.DASHBOARD
    assert AccessMethod("DASHBOARD") == AccessMethod.DASHBOARD
    assert AccessMethod("INTERACTIVE_DASHBOARD") == AccessMethod.DASHBOARD

    # Scraper Factory maps both INTERACTIVE_DASHBOARD and legacy DASHBOARD to DashboardScraper
    factory = ScraperFactory()
    source1 = Source(
        source_name="Src 1",
        source_url="https://example.com/1",
        publication_name="Pub 1",
        publication_type=PublicationType.INTERACTIVE_DASHBOARD,
    )
    scraper1 = factory.get_scraper(source1)
    assert isinstance(scraper1, DashboardScraper)

    source2 = Source(
        source_name="Src 2",
        source_url="https://example.com/2",
        publication_name="Pub 2",
        publication_type="DASHBOARD",
    )
    scraper2 = factory.get_scraper(source2)
    assert isinstance(scraper2, DashboardScraper)

    source3 = Source(
        source_name="Src 3",
        source_url="https://example.com/3",
        publication_name="Pub 3",
        publication_type=PublicationType.PUBLICATION_LISTING,
    )
    scraper3 = factory.get_scraper(source3)
    assert isinstance(scraper3, PublicationListingScraper)
