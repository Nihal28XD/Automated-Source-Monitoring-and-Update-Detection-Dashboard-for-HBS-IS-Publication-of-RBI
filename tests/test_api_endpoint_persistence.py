"""Regression tests for API Endpoint Saving and Persistence in RBI Source Monitor.

Verifies:
1. Creating a table with api_url persists on HBSTable.api_url and parent Source.
2. Creating a table with field aliases (api_endpoint, official_api_endpoint, api_base_url) resolves and persists.
3. Editing and saving an existing endpoint persists directly to the database.
4. Reloading the table via API endpoints confirms the endpoint is present in all aliases.
5. Updating unrelated table fields (name, frequency, etc.) NEVER erases or nullifies the existing endpoint.
6. Explicitly clearing the endpoint (clear_api_url=True or "__CLEAR__") safely resets it to None.
7. Saving a table with AUTO override and a configured API endpoint preserves AUTO strategy and stores endpoint.
8. Backend rejects invalid API URL schemes (e.g. ftp:// or plain text) with descriptive validation error.
9. AutoScraper layered acquisition attempts configured API endpoint and safely falls back on failure.
10. ORM model properties (api_endpoint, api_base_url, official_api_endpoint) act as seamless aliases for api_url.
"""

from __future__ import annotations

from typing import Generator
from unittest.mock import MagicMock, patch
import pytest
from fastapi import status
from fastapi.testclient import TestClient
from requests.models import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app import app, get_db
from database.models import (
    AccessMethod,
    HBSTable,
    PublicationType,
    Source,
    TargetType,
    UpdateFrequency,
)
from scrapers.auto_scraper import AutoScraper
from scrapers.base_scraper import PublicationMetadata
from services.dashboard_service import DashboardService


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


def test_orm_property_aliases(db_session: Session) -> None:
    """Verify ORM property aliases (api_endpoint, api_base_url, official_api_endpoint) on HBSTable."""
    src = Source(
        source_name="Test Source ORM",
        organization="Test Org",
        source_url="https://example.com/source",
        publication_name="Test Publication",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="ORM_001",
        table_name="Test Table ORM",
        source_id=src.id,
        api_url="https://api.example.com/data/v1",
    )
    db_session.add(tbl)
    db_session.commit()

    # Getters
    assert tbl.api_url == "https://api.example.com/data/v1"
    assert tbl.official_api_endpoint == "https://api.example.com/data/v1"
    assert tbl.api_endpoint == "https://api.example.com/data/v1"
    assert tbl.api_base_url == "https://api.example.com/data/v1"

    # Setters
    tbl.api_endpoint = "https://api.example.com/data/v2"
    assert tbl.api_url == "https://api.example.com/data/v2"

    tbl.api_base_url = "https://api.example.com/data/v3"
    assert tbl.api_url == "https://api.example.com/data/v3"

    tbl.official_api_endpoint = "https://api.example.com/data/v4"
    assert tbl.api_url == "https://api.example.com/data/v4"


def test_create_table_with_api_url(test_client: TestClient, db_session: Session) -> None:
    """Creating a table with api_url persists to database and returns in response."""
    payload = {
        "table_number": "API_101",
        "table_name": "API Source Test 101",
        "organization": "Ministry of Statistics",
        "source_url": "https://mospi.gov.in/portal",
        "monitoring_endpoint_url": "https://mospi.gov.in/portal/api_table",
        "api_url": "https://api.mospi.gov.in/v1/indicators",
        "api_parameters": "format=json&category=macro",
        "access_method": "AUTO",
        "publication_type": "AUTO",
        "frequency": "DAILY",
    }
    resp = test_client.post("/api/tables", json=payload)
    assert resp.status_code == status.HTTP_201_CREATED, resp.text
    data = resp.json()
    assert data["success"] is True
    assert data["api_url"] == "https://api.mospi.gov.in/v1/indicators"
    assert data["api_endpoint"] == "https://api.mospi.gov.in/v1/indicators"
    assert data["official_api_endpoint"] == "https://api.mospi.gov.in/v1/indicators"

    # Verify directly in database
    db_tbl = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "API_101"))
    assert db_tbl is not None
    assert db_tbl.api_url == "https://api.mospi.gov.in/v1/indicators"
    assert db_tbl.api_parameters == "format=json&category=macro"


def test_create_table_with_api_endpoint_alias(test_client: TestClient, db_session: Session) -> None:
    """Creating a table with 'api_endpoint' alias field maps correctly to api_url."""
    payload = {
        "table_number": "API_102",
        "table_name": "API Alias Test 102",
        "organization": "Office of Census",
        "source_url": "https://censusindia.gov.in",
        "api_endpoint": "https://censusindia.gov.in/api/v2/catalog",
        "access_method": "AUTO",
        "publication_type": "AUTO",
        "frequency": "DAILY",
    }
    resp = test_client.post("/api/tables", json=payload)
    assert resp.status_code == status.HTTP_201_CREATED, resp.text
    data = resp.json()
    assert data["api_url"] == "https://censusindia.gov.in/api/v2/catalog"
    assert data["api_endpoint"] == "https://censusindia.gov.in/api/v2/catalog"

    db_tbl = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "API_102"))
    assert db_tbl is not None
    assert db_tbl.api_url == "https://censusindia.gov.in/api/v2/catalog"


def test_create_table_with_official_api_endpoint_alias(test_client: TestClient, db_session: Session) -> None:
    """Creating a table with 'official_api_endpoint' alias field maps correctly to api_url."""
    payload = {
        "table_number": "API_103",
        "table_name": "Official API Alias Test 103",
        "organization": "RBI Department of Statistics",
        "source_url": "https://rbi.org.in",
        "official_api_endpoint": "https://data.rbi.org.in/api/bulletin",
        "access_method": "AUTO",
        "publication_type": "AUTO",
        "frequency": "DAILY",
    }
    resp = test_client.post("/api/tables", json=payload)
    assert resp.status_code == status.HTTP_201_CREATED, resp.text
    data = resp.json()
    assert data["api_url"] == "https://data.rbi.org.in/api/bulletin"

    db_tbl = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "API_103"))
    assert db_tbl is not None
    assert db_tbl.api_url == "https://data.rbi.org.in/api/bulletin"


def test_edit_table_update_api_endpoint(test_client: TestClient, db_session: Session) -> None:
    """Updating table with new API endpoint persists in database."""
    # First create table
    create_payload = {
        "table_number": "API_104",
        "table_name": "API Edit Test 104",
        "organization": "CEA",
        "source_url": "https://cea.nic.in",
        "api_url": "https://api.cea.nic.in/v1/power",
        "access_method": "AUTO",
        "publication_type": "AUTO",
        "frequency": "DAILY",
    }
    resp = test_client.post("/api/tables", json=create_payload)
    assert resp.status_code == status.HTTP_201_CREATED

    # Now edit endpoint
    update_payload = {
        "table_name": "API Edit Test 104 Updated",
        "source_url": "https://cea.nic.in",
        "api_url": "https://api.cea.nic.in/v2/power-capacity",
        "access_method": "AUTO",
        "publication_type": "AUTO",
        "frequency": "DAILY",
    }
    resp = test_client.put("/api/tables/API_104", json=update_payload)
    assert resp.status_code == status.HTTP_200_OK, resp.text
    data = resp.json()
    assert data["api_url"] == "https://api.cea.nic.in/v2/power-capacity"
    assert data["api_endpoint"] == "https://api.cea.nic.in/v2/power-capacity"

    db_tbl = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "API_104"))
    assert db_tbl is not None
    assert db_tbl.api_url == "https://api.cea.nic.in/v2/power-capacity"


def test_reload_table_confirms_endpoint_persists(test_client: TestClient, db_session: Session) -> None:
    """Reloading table via GET /api/tables/{table_number} confirms endpoint in all alias fields."""
    src = Source(
        source_name="UDISE Source",
        organization="Ministry of Education",
        source_url="https://udiseplus.gov.in",
        publication_name="UDISE Report",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="API_105",
        table_name="UDISE School Statistics",
        source_id=src.id,
        api_url="https://api.udiseplus.gov.in/v2/reports",
        api_parameters="state=all&year=2024",
    )
    db_session.add(tbl)
    db_session.commit()

    # GET /api/tables/{table_number}
    resp = test_client.get("/api/tables/API_105")
    assert resp.status_code == status.HTTP_200_OK
    detail = resp.json()
    assert detail["api_url"] == "https://api.udiseplus.gov.in/v2/reports"
    assert detail["api_endpoint"] == "https://api.udiseplus.gov.in/v2/reports"
    assert detail["official_api_endpoint"] == "https://api.udiseplus.gov.in/v2/reports"
    assert detail["api_base_url"] == "https://api.udiseplus.gov.in/v2/reports"
    assert detail["api_parameters"] == "state=all&year=2024"

    # GET /api/hbs-tables/{table_id}
    resp_hbs = test_client.get(f"/api/hbs-tables/{tbl.id}")
    assert resp_hbs.status_code == status.HTTP_200_OK
    detail_hbs = resp_hbs.json()
    assert detail_hbs["api_url"] == "https://api.udiseplus.gov.in/v2/reports"
    assert detail_hbs["api_endpoint"] == "https://api.udiseplus.gov.in/v2/reports"


def test_update_unrelated_fields_preserves_api_endpoint(test_client: TestClient, db_session: Session) -> None:
    """Updating table_name or frequency WITHOUT sending api_url preserves existing endpoint."""
    src = Source(
        source_name="Preserve Source",
        organization="Ministry of Finance",
        source_url="https://finmin.gov.in",
        publication_name="Budget Report",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="API_106",
        table_name="Budget Receipts",
        source_id=src.id,
        api_url="https://api.finmin.gov.in/v1/receipts",
        api_parameters="fy=2025",
    )
    db_session.add(tbl)
    db_session.commit()

    # Update only table_name and frequency, omitting api_url (or sending None)
    partial_update = {
        "table_name": "Budget Receipts Revised",
        "frequency": "MONTHLY",
        "access_method": "AUTO",
        "publication_type": "AUTO",
    }
    resp = test_client.put("/api/tables/API_106", json=partial_update)
    assert resp.status_code == status.HTTP_200_OK, resp.text
    data = resp.json()
    assert data["api_url"] == "https://api.finmin.gov.in/v1/receipts"

    db_session.refresh(tbl)
    assert tbl.table_name == "Budget Receipts Revised"
    assert tbl.api_url == "https://api.finmin.gov.in/v1/receipts"
    assert tbl.api_parameters == "fy=2025"


def test_explicit_clearing_of_api_endpoint(test_client: TestClient, db_session: Session) -> None:
    """Explicitly setting clear_api_url=True resets the endpoint to None."""
    src = Source(
        source_name="Clear Source",
        organization="Ministry of Coal",
        source_url="https://coal.nic.in",
        publication_name="Coal Production",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="API_107",
        table_name="Coal Production Stats",
        source_id=src.id,
        api_url="https://api.coal.nic.in/v1/production",
    )
    db_session.add(tbl)
    db_session.commit()

    # Clear via clear_api_url: True
    clear_payload = {
        "table_name": "Coal Production Stats",
        "frequency": "DAILY",
        "access_method": "AUTO",
        "publication_type": "AUTO",
        "clear_api_url": True,
    }
    resp = test_client.put("/api/tables/API_107", json=clear_payload)
    assert resp.status_code == status.HTTP_200_OK, resp.text
    data = resp.json()
    assert data["api_url"] == ""

    db_session.refresh(tbl)
    assert tbl.api_url is None


def test_save_table_with_auto_override_and_configured_api(test_client: TestClient, db_session: Session) -> None:
    """Configure AUTO override while saving an API endpoint: target_type stays AUTO."""
    payload = {
        "table_number": "API_108",
        "table_name": "Automatic Mode with API Endpoint",
        "organization": "SEBI",
        "source_url": "https://sebi.gov.in/reports",
        "api_url": "https://api.sebi.gov.in/v1/market-data",
        "access_method": "AUTO",
        "publication_type": "AUTO",
        "target_type": "AUTO",
        "frequency": "DAILY",
    }
    resp = test_client.post("/api/tables", json=payload)
    assert resp.status_code == status.HTTP_201_CREATED, resp.text
    data = resp.json()
    assert data["target_type"] == "AUTO"
    assert data["api_url"] == "https://api.sebi.gov.in/v1/market-data"

    db_tbl = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "API_108"))
    assert db_tbl is not None
    assert db_tbl.target_type == "AUTO"
    assert db_tbl.api_url == "https://api.sebi.gov.in/v1/market-data"


def test_validation_rejects_invalid_api_url(test_client: TestClient) -> None:
    """Invalid URL formats (e.g. ftp:// or plain string) fail schema validation."""
    invalid_create = {
        "table_number": "API_109",
        "table_name": "Invalid API Test",
        "organization": "Test Org",
        "source_url": "https://example.com",
        "api_url": "ftp://files.example.com/api",
        "access_method": "AUTO",
        "publication_type": "AUTO",
        "frequency": "DAILY",
    }
    resp = test_client.post("/api/tables", json=invalid_create)
    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert "must start with http:// or https://" in resp.text

    not_a_url_create = {
        "table_number": "API_110",
        "table_name": "Not A URL Test",
        "organization": "Test Org",
        "source_url": "https://example.com",
        "api_url": "not-a-valid-url-format",
        "access_method": "AUTO",
        "publication_type": "AUTO",
        "frequency": "DAILY",
    }
    resp2 = test_client.post("/api/tables", json=not_a_url_create)
    assert resp2.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert "must start with http:// or https://" in resp2.text


def test_auto_scraper_dynamic_acquisition_uses_configured_api(db_session: Session) -> None:
    """When a table with AUTO strategy has an api_url configured, AutoScraper attempts API first."""
    src = Source(
        source_name="API Pipeline Source",
        organization="Test Org",
        source_url="https://example.com/source",
        publication_name="Test Pub",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="API_111",
        table_name="Test API Auto Scraper",
        source_id=src.id,
        api_url="https://api.example.com/v1/publications",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.AUTO,
    )
    db_session.add(tbl)
    db_session.commit()

    scraper = AutoScraper(source=src, hbs_table=tbl)

    # Mock APIScraper to return valid metadata
    fake_api_content = b'{"status": "success", "publications": [{"title": "Test Pub 2026", "url": "https://example.com/doc.pdf"}]}'
    mock_meta = PublicationMetadata(
        source_name="Test Org",
        publication_title="Test Pub 2026",
        publication_url="https://api.example.com/v1/publications",
        file_hash="abc1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef",
        file_size=1024,
    )

    with patch("scrapers.auto_scraper.APIScraper") as mock_api_cls:
        mock_api_instance = MagicMock()
        mock_api_instance.fetch.return_value = fake_api_content
        mock_api_instance.extract_metadata.return_value = mock_meta
        mock_api_instance.validate.return_value = True
        mock_api_cls.return_value = mock_api_instance

        content = scraper.fetch()
        assert content == fake_api_content
        assert scraper.successful_acquisition_method == "API"
        assert "API" in scraper.diagnostic_reason


def test_auto_scraper_falls_back_when_api_fails(db_session: Session) -> None:
    """When configured API fails, AutoScraper falls back to HTML/scraper cleanly."""
    src = Source(
        source_name="Fallback Source",
        organization="Test Org",
        source_url="https://example.com/source",
        publication_name="Test Pub",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="API_112",
        table_name="Test Pub 2026",
        publication_name="Test Pub",
        publication_target="Test Pub",
        source_id=src.id,
        monitoring_endpoint_url="https://example.com/landing",
        api_url="https://api.example.com/failing-endpoint",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.AUTO,
    )
    db_session.add(tbl)
    db_session.commit()

    scraper = AutoScraper(source=src, hbs_table=tbl, target_url="https://example.com/landing")

    # Mock HTML response
    html_page = """
    <html>
      <body>
        <h1>Test Pub</h1>
        <a href="https://example.com/download/test_pub_2026.pdf">Download Test Pub 2026</a>
      </body>
    </html>
    """.encode("utf-8")

    pdf_bytes = b"%PDF-1.4 test publication binary content with enough bytes for hash computation..."

    # When APIScraper fails, AutoScraper should fall back to HTML
    with patch("scrapers.auto_scraper.APIScraper") as mock_api_cls, \
         patch("scrapers.http_client.ProductionHTTPClient.send_request") as mock_http_send, \
         patch("scrapers.auto_scraper.validate_document_artifact", return_value=(True, "PDF", None)):

        mock_api_instance = MagicMock()
        mock_api_instance.fetch.side_effect = Exception("API 500 Internal Error")
        mock_api_cls.return_value = mock_api_instance

        # Mock HTML landing page fetch and PDF download
        landing_resp = MagicMock(spec=Response)
        landing_resp.status_code = 200
        landing_resp.content = html_page
        landing_resp.text = html_page.decode("utf-8")
        landing_resp.url = "https://example.com/landing"
        landing_resp.headers = {"Content-Type": "text/html"}

        doc_resp = MagicMock(spec=Response)
        doc_resp.status_code = 200
        doc_resp.content = pdf_bytes
        doc_resp.text = ""
        doc_resp.url = "https://example.com/download/test_pub_2026.pdf"
        doc_resp.headers = {"Content-Type": "application/pdf", "Content-Disposition": "filename=test_pub_2026.pdf"}

        def _fake_send(method, url, **kwargs):
            return doc_resp if url.endswith(".pdf") else landing_resp

        mock_http_send.side_effect = _fake_send

        scraper.fetch()
        # Verify fallback succeeded and recorded the failed API attempt
        assert scraper.successful_acquisition_method in ("HTML", "BROWSER")
        assert any("API" in str(att.get("method", "")).upper() and att.get("status") in ("FAILED", "ERROR") for att in scraper.attempted_methods)
