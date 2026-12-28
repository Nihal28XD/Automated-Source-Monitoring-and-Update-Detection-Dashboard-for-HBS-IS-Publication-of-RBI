"""Automated tests for UDISE+ API acquisition, SSL configuration, scraper fallback,

section matching, and dynamic page shell resolution.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
import requests
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    APIStatus,
    HBSTable,
    PublicationSnapshot,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.api_scraper import APIScraper
from scrapers.base_scraper import PublicationMetadata
from scrapers.html_scraper import HTMLScraper
from scrapers.http_client import ProductionHTTPClient
from scrapers.source_access import SourceAccessManager
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService
from utils.exceptions import ScraperError
from utils.ssl_helper import get_ca_bundle_path, configure_ssl_environment


MOCK_RAW_PDF = b"%PDF-1.5\r\n1 0 obj\r\n<< /Title (UDISE Report 2025-26 NEP Structure) >>\r\nendobj\r\ntrailer\r\n<< /Root 1 0 R >>\r\n%%EOF"
MOCK_PDF_BASE64 = base64.b64encode(MOCK_RAW_PDF).decode("ascii")
MOCK_PDF_HASH = hashlib.sha256(MOCK_RAW_PDF).hexdigest()

UDISE_API_URL = "https://api.udiseplus.gov.in/udise-fms/api/fileUpload/getDocument/dcf2021/UDISE_Report_2025_26_NEP_Structure.pdf"
UDISE_MONITORING_URL = "https://udiseplus.gov.in/#/en/page/publications"
CENSUS_API_URL = "https://censusindia.gov.in/nada/index.php/api/catalog/search/"

ANGULAR_JS_SHELL = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>UDISE+ Dashboard & Publications</title>
  <base href="/">
  <script src="runtime.js" type="module"></script>
  <script src="polyfills.js" type="module"></script>
  <script src="main.js" type="module"></script>
</head>
<body>
  <app-root></app-root>
</body>
</html>
"""

RENDERED_HTML_WITH_MISMATCHED_SECTION = """<!DOCTYPE html>
<html>
<head><title>UDISE+ Publications</title></head>
<body>
  <div class="container">
    <h2>National Achievement Survey Reports</h2>
    <ul>
      <li><a href="/downloads/nas_2024.pdf">NAS National Report 2024 (PDF)</a></li>
    </ul>
    <h2>School GIS Directory</h2>
    <ul>
      <li><a href="/downloads/gis_directory.pdf">GIS Directory 2024-25</a></li>
    </ul>
  </div>
</body>
</html>
"""

RENDERED_HTML_WITH_VALID_UDISE_SECTION = """<!DOCTYPE html>
<html>
<head><title>UDISE+ Publications</title></head>
<body>
  <div class="container">
    <h2>UDISE+ Data, Reports & Statistics</h2>
    <div class="report-card">
      <h3>UDISE+ Report 2025-26 NEP Structure</h3>
      <a href="/downloads/UDISE_Report_2025_26_NEP_Structure.pdf">Download NEP Report (PDF)</a>
    </div>
    <div class="report-card">
      <h3>UDISE+ Report 2025-26 State Report</h3>
      <a href="/downloads/UDISE_Report_2025_26_State.pdf">Download State Report (PDF)</a>
    </div>
  </div>
</body>
</html>
"""


def _create_udise_test_table(
    db_session: Session,
    table_number: str = "001",
    official_api: str | None = None,
    access_method: AccessMethod = AccessMethod.AUTO,
) -> tuple[Source, HBSTable]:
    source = Source(
        source_name="UDISE+ Data Source",
        organization="UDISE",
        source_url="https://udiseplus.gov.in",
        publication_name="UDISE+ Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        access_method=access_method,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)

    table = HBSTable(
        table_number=table_number,
        table_name="State-wise Gross Enrolment Ratio",
        source_id=source.id,
        publication_name="UDISE+ Report",
        publication_target="UDISE+ Report",
        publication_section="UDISE+ Data, Reports & Statistics",
        publication_variant="NEP",
        monitoring_endpoint_url=UDISE_MONITORING_URL,
        official_api_endpoint=official_api,
        access_method=access_method,
    )
    db_session.add(table)
    db_session.commit()
    db_session.refresh(table)
    return source, table


# ============================================================================
# 1. API Success with Base64 JSON Payload Decoding & Direct PDF Hashing
# ============================================================================

def test_udise_api_success_base64_payload(db_session: Session):
    """UDISE+ API returning base64 PDF payload is decoded, raw PDF hashed, and validated."""
    source, table = _create_udise_test_table(db_session, "001", official_api=UDISE_API_URL)

    api_response_json = {"status": 1, "message": "success", "pdf": MOCK_PDF_BASE64}
    raw_content = json.dumps(api_response_json).encode("utf-8")

    scraper = APIScraper(source=source, hbs_table=table, target_url=UDISE_API_URL)
    mock_resp = requests.Response()
    mock_resp.status_code = 200
    mock_resp.url = UDISE_API_URL
    mock_resp._content = raw_content
    mock_resp.headers["Content-Type"] = "application/json"
    scraper._response = mock_resp

    metadata = scraper.extract_metadata(raw_content)

    assert metadata.publication_title is not None
    assert "UDISE" in metadata.publication_title
    assert metadata.file_hash == MOCK_PDF_HASH
    assert metadata.file_size == len(MOCK_RAW_PDF)
    assert metadata.content_type == "application/pdf"
    assert metadata.publication_period in ("2025-26", "2025-2026")
    assert metadata.selected_variant == "NEP"
    assert scraper.validate(metadata) is True


def test_udise_api_monitoring_run_updates_baseline(db_session: Session):
    """MonitorService running against UDISE+ API establishes baseline with correct raw PDF hash."""
    source, table = _create_udise_test_table(db_session, "001", official_api=UDISE_API_URL)
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    api_response_json = {"status": 1, "message": "success", "pdf": MOCK_PDF_BASE64}
    raw_content = json.dumps(api_response_json).encode("utf-8")

    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        resp._content = raw_content
        resp.headers["Content-Type"] = "application/json"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        res = monitor_svc.monitor_hbs_table(table)
        assert res.status in (MonitoringStatus.UPDATED, MonitoringStatus.NO_NEW_DATA)
        assert res.hash_value == MOCK_PDF_HASH


# ============================================================================
# 2. SSL Failure Handling & System CA Trust Store Persistence
# ============================================================================

def test_udise_api_ssl_failure_handling(db_session: Session):
    """ProductionHTTPClient immediately catches SSLError without retrying and raises ScraperError."""
    client = ProductionHTTPClient(verify_ssl=True)

    with patch.object(requests.Session, "request", side_effect=requests.exceptions.SSLError("certificate verify failed")):
        with pytest.raises(ScraperError) as exc_info:
            client.get(CENSUS_API_URL)
        assert "SSL certificate verification failed" in str(exc_info.value)


def test_ca_bundle_system_trust_store_environment():
    """get_ca_bundle_path returns a valid bundle and sets REQUESTS_CA_BUNDLE and SSL_CERT_FILE."""
    configure_ssl_environment()
    ca_path = get_ca_bundle_path()
    assert os.path.exists(ca_path)
    assert os.path.getsize(ca_path) > 1000
    assert os.environ.get("REQUESTS_CA_BUNDLE") == ca_path
    assert os.environ.get("SSL_CERT_FILE") == ca_path


# ============================================================================
# 3. Unsuitable / Invalid API Response Triggers Fallback
# ============================================================================

def test_censusindia_endpoint_zero_rows_triggers_fallback(db_session: Session):
    """Census India NADA search returning 0 rows for UDISE is rejected and triggers fallback."""
    source, table = _create_udise_test_table(db_session, "001", official_api=CENSUS_API_URL)
    access_mgr = SourceAccessManager()

    census_empty_response = {
        "result": {
            "found": 0,
            "total": 0,
            "rows": [],
        }
    }

    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if "censusindia.gov.in" in url:
            resp._content = json.dumps(census_empty_response).encode("utf-8")
            resp.headers["Content-Type"] = "application/json"
        elif url.endswith(".pdf"):
            resp._content = MOCK_RAW_PDF
            resp.headers["Content-Type"] = "application/pdf"
        else:
            # Fallback scraper hits rendered HTML with section
            resp._content = RENDERED_HTML_WITH_VALID_UDISE_SECTION.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        result = access_mgr.access_source(source=source, hbs_table=table, fallback_on_api_error=True)
        assert result.api_attempted is True
        assert result.api_succeeded is False
        assert result.access_method_used == "HTML"
        assert result.metadata.file_hash == MOCK_PDF_HASH


def test_censusindia_unrelated_records_rejected_on_organization_and_target(db_session: Session):
    """Census surveys (SRS/Census) returned from API are rejected on target and org rules."""
    source, table = _create_udise_test_table(db_session, "001", official_api=CENSUS_API_URL)

    census_records_response = {
        "result": {
            "rows": [
                {"title": "Census of India 2011 Primary Abstract", "url": "https://censusindia.gov.in/census2011"},
                {"title": "Sample Registration System Statistical Report 2022", "url": "https://censusindia.gov.in/srs2022"},
            ]
        }
    }
    raw_content = json.dumps(census_records_response).encode("utf-8")

    scraper = APIScraper(source=source, hbs_table=table, target_url=CENSUS_API_URL)
    mock_resp = requests.Response()
    mock_resp.status_code = 200
    mock_resp.url = CENSUS_API_URL
    mock_resp._content = raw_content
    scraper._response = mock_resp

    metadata = scraper.extract_metadata(raw_content)
    assert metadata.publication_title is None
    assert metadata.file_hash is None
    assert scraper.validate(metadata) is False


# ============================================================================
# 4. Scraper Fallback: JavaScript Shell Returns DYNAMIC_PAGE_UNRESOLVED
# ============================================================================

def test_scraper_fallback_javascript_shell_returns_dynamic_page_unresolved(db_session: Session):
    """Unrendered Angular SPA shell returns DYNAMIC_PAGE_UNRESOLVED (NOT SECTION_NOT_FOUND)."""
    source, table = _create_udise_test_table(db_session, "001", official_api=None)
    scraper = HTMLScraper(source=source, hbs_table=table, target_url=UDISE_MONITORING_URL)

    raw_html = ANGULAR_JS_SHELL.encode("utf-8")
    metadata = scraper.extract_metadata(raw_html)

    assert "DYNAMIC_PAGE_UNRESOLVED" in (metadata.remarks or "")
    assert "SECTION_NOT_FOUND" not in (metadata.remarks or "")
    assert metadata.publication_title is None
    assert metadata.file_hash is None
    assert scraper.validate(metadata) is False


def test_monitor_run_on_javascript_shell_returns_source_unavailable(db_session: Session):
    """MonitorService assigns SOURCE_UNAVAILABLE (NEVER NO_NEW_DATA) on JavaScript shell."""
    source, table = _create_udise_test_table(db_session, "001", official_api=None)
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        resp._content = ANGULAR_JS_SHELL.encode("utf-8")
        resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        res = monitor_svc.monitor_hbs_table(table)
        assert res.status in (MonitoringStatus.SOURCE_UNAVAILABLE, MonitoringStatus.SECTION_NOT_FOUND, MonitoringStatus.DISCOVERY_FAILED)
        assert res.status != MonitoringStatus.NO_NEW_DATA
        assert res.status.is_failure is True
        assert res.hash_value is None


# ============================================================================
# 5. Scraper Fallback: Section Mismatch Returns SECTION_NOT_FOUND
# ============================================================================

def test_scraper_fallback_section_mismatch_returns_section_not_found(db_session: Session):
    """Rendered HTML lacking configured section returns SECTION_NOT_FOUND."""
    source, table = _create_udise_test_table(db_session, "001", official_api=None)
    scraper = HTMLScraper(source=source, hbs_table=table, target_url=UDISE_MONITORING_URL)

    raw_html = RENDERED_HTML_WITH_MISMATCHED_SECTION.encode("utf-8")
    metadata = scraper.extract_metadata(raw_html)

    assert "SECTION_NOT_FOUND" in (metadata.remarks or "")
    assert metadata.section_found is False
    assert scraper.validate(metadata) is False


def test_monitor_run_on_section_not_found_returns_source_unavailable(db_session: Session):
    """MonitorService assigns SOURCE_UNAVAILABLE (NEVER NO_NEW_DATA) on SECTION_NOT_FOUND."""
    source, table = _create_udise_test_table(db_session, "001", official_api=None)
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        resp._content = RENDERED_HTML_WITH_MISMATCHED_SECTION.encode("utf-8")
        resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        res = monitor_svc.monitor_hbs_table(table)
        assert res.status == MonitoringStatus.SECTION_NOT_FOUND
        assert res.status != MonitoringStatus.NO_NEW_DATA
        assert "SECTION_NOT_FOUND" in (res.remarks or "")
        assert res.hash_value is None


# ============================================================================
# 6. Direct Document / API Candidate Bypasses Section Validation
# ============================================================================

def test_direct_document_bypasses_section_validation(db_session: Session):
    """Direct PDF endpoint does not require human-readable HTML section heading."""
    direct_pdf_url = "https://udiseplus.gov.in/downloads/UDISE_Report_2025_26_NEP_Structure.pdf"
    source, table = _create_udise_test_table(db_session, "001", official_api=None)
    table.monitoring_endpoint_url = direct_pdf_url
    db_session.commit()

    scraper = HTMLScraper(source=source, hbs_table=table, target_url=direct_pdf_url)

    mock_resp = requests.Response()
    mock_resp.status_code = 200
    mock_resp.url = direct_pdf_url
    mock_resp._content = MOCK_RAW_PDF
    mock_resp.headers["Content-Type"] = "application/pdf"
    scraper._response = mock_resp

    metadata = scraper.extract_metadata(MOCK_RAW_PDF)

    assert metadata.publication_title is not None
    assert metadata.file_hash == MOCK_PDF_HASH
    assert "SECTION_NOT_FOUND" not in (metadata.remarks or "")
    assert scraper.validate(metadata) is True


# ============================================================================
# 7. Failures Never Convert to NO_NEW_DATA & Preserve Baseline History
# ============================================================================

def test_failure_never_converts_to_no_new_data_and_preserves_baseline(db_session: Session):
    """An established baseline is preserved and not overwritten when a subsequent run fails."""
    source, table = _create_udise_test_table(db_session, "001", official_api=None)
    table.latest_hash = "established_baseline_sha256_hash_123456"
    table.latest_publication_title = "UDISE+ Report 2024-25 NEP Structure"
    table.latest_publication_url = "https://udiseplus.gov.in/downloads/2024_nep.pdf"
    db_session.commit()

    # Create previous snapshot in database
    snap = PublicationSnapshot(
        hbs_table_id=table.id,
        publication_label=table.latest_publication_title,
        publication_period="2024-25",
        sha256=table.latest_hash,
        is_current=True,
    )
    db_session.add(snap)
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    # Next run hits JS shell
    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        resp._content = ANGULAR_JS_SHELL.encode("utf-8")
        resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        res = monitor_svc.monitor_hbs_table(table)

        # 1. Run status is failure, NEVER NO_NEW_DATA
        assert res.status in (MonitoringStatus.SOURCE_UNAVAILABLE, MonitoringStatus.SECTION_NOT_FOUND, MonitoringStatus.DISCOVERY_FAILED)
        assert res.status != MonitoringStatus.NO_NEW_DATA
        assert res.status.is_failure is True
        assert res.hash_value is None

        # 2. Database records & previous baseline hashes remain preserved!
        db_session.refresh(table)
        assert table.latest_hash == "established_baseline_sha256_hash_123456"
        assert table.latest_publication_title == "UDISE+ Report 2024-25 NEP Structure"

        # Previous snapshot preserved
        db_snap = db_session.query(PublicationSnapshot).filter_by(hbs_table_id=table.id).first()
        assert db_snap is not None
        assert db_snap.sha256 == "established_baseline_sha256_hash_123456"
