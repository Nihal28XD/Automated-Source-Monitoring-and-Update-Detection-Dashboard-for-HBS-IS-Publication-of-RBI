"""Regression tests for table-specific source URL isolation in dashboard, detail, and update APIs."""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import app, get_db
from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    PublicationType,
    Source,
    UpdateFrequency,
)
from services.dashboard_service import DashboardService

RBI_URL = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages"
PMGSY_URL = "https://pmgsy.dord.gov.in/dbweb"
T109_URL = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Table109"


def _setup_client_and_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    shared_src = Source(
        id=12,
        source_name="Government of India Data Source",
        source_url=PMGSY_URL,
        organization="GoI",
        publication_name="GoI Publications",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.DAILY,
    )
    db.add(shared_src)
    db.flush()

    t109 = HBSTable(
        id=109,
        table_number="109",
        table_name="Wholesale Price Index",
        organization="RBI",
        website_url=T109_URL,
        monitoring_endpoint_url=T109_URL,
        publication_target="Wholesale Price Index",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.AUTO,
        source_id=12,
    )
    t110 = HBSTable(
        id=110,
        table_number="110",
        table_name="Consumer Price Index",
        organization="RBI",
        website_url=RBI_URL,
        monitoring_endpoint_url=RBI_URL,
        publication_target="Consumer Price Index - Rural, Urban, Combined",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.AUTO,
        source_id=12,
    )
    t150 = HBSTable(
        id=150,
        table_number="150",
        table_name="State-wise Road Constructed under PMGSY",
        organization="MoRD",
        website_url=PMGSY_URL,
        monitoring_endpoint_url=PMGSY_URL,
        publication_target="PMGSY Progress",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.AUTO,
        source_id=12,
    )
    t200 = HBSTable(
        id=200,
        table_number="200",
        table_name="Duplicate Title Table",
        organization="RBI",
        website_url="https://example.gov.in/other-cpi",
        monitoring_endpoint_url="https://example.gov.in/other-cpi",
        publication_target="Consumer Price Index - Rural, Urban, Combined",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.AUTO,
        source_id=12,
    )
    db.add_all([t109, t110, t150, t200])
    db.commit()

    def override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)
    return client, db, Session


def test_01_02_09_table_110_dashboard_and_configure_source_api_match_and_read_only():
    client, db, Session = _setup_client_and_db()
    try:
        all_rows = DashboardService.get_all_tables(db)
        row_110 = next(r for r in all_rows if r["table_number"] == "110")
        assert row_110["website_url"] == RBI_URL
        assert row_110["monitoring_endpoint_url"] == RBI_URL
        assert row_110["source_url"] == RBI_URL
        assert row_110["base_source_url"] == PMGSY_URL

        resp_tbl = client.get("/api/tables/110")
        assert resp_tbl.status_code == 200
        d_tbl = resp_tbl.json()
        assert d_tbl["website_url"] == RBI_URL
        assert d_tbl["source_url"] == RBI_URL

        resp_hbs = client.get("/api/hbs-tables/110")
        assert resp_hbs.status_code == 200
        d_hbs = resp_hbs.json()
        assert d_hbs["website_url"] == RBI_URL
        assert d_hbs["source_url"] == RBI_URL

        # Verify GET did not mutate DB
        fresh = Session()
        t110_db = fresh.query(HBSTable).filter(HBSTable.table_number == "110").first()
        assert t110_db.website_url == RBI_URL
        assert t110_db.monitoring_endpoint_url == RBI_URL
        fresh.close()
    finally:
        app.dependency_overrides.clear()
        db.close()


def test_05_two_tables_with_same_publication_title_retain_separate_source_urls():
    client, db, _ = _setup_client_and_db()
    try:
        r110 = client.get("/api/tables/110").json()
        r200 = client.get("/api/tables/200").json()
        assert r110["publication_target"] == r200["publication_target"]
        assert r110["website_url"] == RBI_URL
        assert r200["website_url"] == "https://example.gov.in/other-cpi"
    finally:
        app.dependency_overrides.clear()
        db.close()


def test_07_08_saving_table_150_or_110_does_not_overwrite_sibling_tables():
    client, db, Session = _setup_client_and_db()
    try:
        new_rbi_url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/CPI-Updated"
        put_resp = client.put(
            "/api/tables/110",
            json={
                "table_number": "110",
                "table_name": "Consumer Price Index",
                "organization": "RBI",
                "website_url": new_rbi_url,
                "source_url": new_rbi_url,
                "monitoring_endpoint_url": new_rbi_url,
                "publication_target": "Consumer Price Index - Rural, Urban, Combined",
                "frequency": "MONTHLY",
                "access_method": "AUTO",
                "publication_type": "AUTO",
                "active": True,
            },
        )
        assert put_resp.status_code == 200

        fresh = Session()
        t110 = fresh.query(HBSTable).filter(HBSTable.table_number == "110").first()
        t150 = fresh.query(HBSTable).filter(HBSTable.table_number == "150").first()
        t109 = fresh.query(HBSTable).filter(HBSTable.table_number == "109").first()
        src12 = fresh.query(Source).filter(Source.id == 12).first()
        assert t110.website_url == new_rbi_url
        assert t150.website_url == PMGSY_URL
        assert t109.website_url == T109_URL
        assert src12.source_url == PMGSY_URL
        fresh.close()

        # Reloading via GET returns persisted URL
        reload_110 = client.get("/api/tables/110").json()
        assert reload_110["website_url"] == new_rbi_url
        assert reload_110["source_url"] == new_rbi_url
    finally:
        app.dependency_overrides.clear()
        db.close()
