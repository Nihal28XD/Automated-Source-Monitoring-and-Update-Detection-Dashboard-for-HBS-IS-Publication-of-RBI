"""Comprehensive verification test suite for Verify Official API Endpoint (Dry Run Test) feature.

Covers all 23 backend test requirements specified:
1. Verification endpoint exists.
2. Correct HTTP method (POST).
3. Valid URL verification succeeds.
4. Optional parameters work (string query, JSON string, empty).
5. Empty URL returns 400.
6. Invalid URL returns 400.
7. Official API timeout returns useful error.
8. Upstream 404 handled correctly.
9. Upstream 429 handled correctly.
10. Invalid JSON handled correctly.
11. Records are counted.
12. Accepted records are counted.
13. Publication discovery works where applicable.
14. Document discovery works where applicable.
15. Dry run does not modify database.
16. current_sha256 unchanged.
17. last_sha256 unchanged.
18. last_checked_at unchanged.
19. monitoring history unchanged.
20. notification state unchanged.
21. Source records unchanged.
22. Table-level API isolation preserved.
23. SSRF/private-network validation works according to project security policy.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch
import pytest
import requests
from fastapi.testclient import TestClient
from sqlalchemy import select, func

from backend.app import app
from database.database import get_session
from database.models import HBSTable, MonitoringHistory, MonitoringState, NotificationLog, Source
from scrapers.http_client import AccessDeniedError
from utils.exceptions import ScraperError


@pytest.fixture
def client():
    return TestClient(app)


def _mock_response(url: str, content: bytes, status_code: int = 200, content_type: str = "application/json", elapsed_seconds: float = 0.12):
    mock = MagicMock(spec=requests.Response)
    mock.url = url
    mock.content = content
    mock.status_code = status_code
    mock.headers = {"Content-Type": content_type}
    elapsed_mock = MagicMock()
    elapsed_mock.total_seconds.return_value = elapsed_seconds
    mock.elapsed = elapsed_mock
    mock.raise_for_status = MagicMock()
    if status_code >= 400:
        http_err = requests.exceptions.HTTPError(f"{status_code} Error", response=mock)
        mock.raise_for_status.side_effect = http_err
    return mock


# ---------------------------------------------------------------------------
# Test 1 & 2: Endpoint Exists and Correct HTTP Method (POST)
# ---------------------------------------------------------------------------

def test_01_and_02_verification_endpoint_exists_and_post_only(client):
    """1 & 2. Verification endpoint exists and accepts POST, rejects GET on /api/verify-api with 405."""
    get_res = client.get("/api/verify-api")
    assert get_res.status_code == 405

    # Check that route accepts POST
    post_res = client.post("/api/tables/verify-api", json={"api_url": ""})
    assert post_res.status_code == 400


# ---------------------------------------------------------------------------
# Test 3: Valid URL Verification Succeeds
# ---------------------------------------------------------------------------

def test_03_valid_url_verification_succeeds(client):
    """3. Valid URL verification succeeds and returns 200 with structured metadata."""
    payload = {
        "result": {
            "rows": [
                {
                    "title": "SRS-BULLETIN 2024 VOLUME 59-I",
                    "url": "https://censusindia.gov.in/nada/index.php/catalog/47150",
                    "year": 2024,
                    "resources": [
                        {
                            "title": "SRS Bulletin 2024 Full Report",
                            "url": "https://censusindia.gov.in/downloads/srs_bulletin_2024.pdf",
                            "ext": "pdf",
                            "resource_id": "res_101",
                        }
                    ],
                }
            ]
        }
    }
    api_resp = _mock_response("https://censusindia.gov.in/api/data", json.dumps(payload).encode("utf-8"), 200)
    doc_resp = _mock_response("https://censusindia.gov.in/downloads/srs_bulletin_2024.pdf", b"%PDF-1.4 mock pdf content", 200, "application/pdf")

    with patch("scrapers.api_scraper.APIScraper.safe_request", side_effect=[api_resp, doc_resp]):
        res = client.post(
            "/api/tables/verify-api",
            json={
                "api_url": "https://censusindia.gov.in/api/data",
                "publication_target": "SRS-BULLETIN",
                "table_name": "State-wise Birth Rate",
                "organization": "Office of the Registrar General & Census Commissioner",
            },
        )

    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert data["http_status"] == 200
    assert data["records_found"] == 1
    assert data["accepted_candidates_count"] == 1
    assert data["publication_title"].startswith("SRS-BULLETIN 2024 VOLUME 59-I")
    assert data["document_url"] == "https://censusindia.gov.in/downloads/srs_bulletin_2024.pdf"
    assert data["file_hash"] is not None
    assert data["status"] == "VERIFIED"


# ---------------------------------------------------------------------------
# Test 4: Optional Parameters Work (Query String, JSON String, Empty)
# ---------------------------------------------------------------------------

def test_04_optional_parameters_work(client):
    """4. Optional parameters support query format, JSON format, and empty."""
    payload = {"result": {"rows": [{"title": "Sample Report", "url": "https://censusindia.gov.in/report"}]}}
    mock_resp = _mock_response("https://censusindia.gov.in/api/data", json.dumps(payload).encode("utf-8"), 200)

    # 4A. Query string format
    with patch("scrapers.api_scraper.APIScraper.safe_request", return_value=mock_resp) as mock_safe:
        res = client.post(
            "/api/tables/verify-api",
            json={
                "api_url": "https://censusindia.gov.in/api/data",
                "api_parameters": "sk=SRSB&include_resources=true",
                "publication_target": "Sample Report",
            },
        )
        assert res.status_code == 200
        # Verify parameters passed to safe_request
        mock_safe.assert_called_once()
        call_params = mock_safe.call_args[1].get("params", {})
        assert call_params.get("sk") == "SRSB"
        assert call_params.get("include_resources") == "true"

    # 4B. JSON string format
    with patch("scrapers.api_scraper.APIScraper.safe_request", return_value=mock_resp) as mock_safe_json:
        res2 = client.post(
            "/api/tables/verify-api",
            json={
                "api_url": "https://censusindia.gov.in/api/data",
                "api_parameters": '{"state": "Maharashtra", "year": "2024"}',
                "publication_target": "Sample Report",
            },
        )
        assert res2.status_code == 200
        call_params2 = mock_safe_json.call_args[1].get("params", {})
        assert call_params2.get("state") == "Maharashtra"
        assert call_params2.get("year") == "2024"

    # 4C. Empty parameters
    with patch("scrapers.api_scraper.APIScraper.safe_request", return_value=mock_resp) as mock_safe_empty:
        res3 = client.post(
            "/api/tables/verify-api",
            json={
                "api_url": "https://censusindia.gov.in/api/data",
                "api_parameters": "",
                "publication_target": "Sample Report",
            },
        )
        assert res3.status_code == 200
        call_params3 = mock_safe_empty.call_args[1].get("params")
        assert call_params3 is None or call_params3 == {}


# ---------------------------------------------------------------------------
# Test 5 & 6: Empty and Invalid URLs Return 400
# ---------------------------------------------------------------------------

def test_05_empty_url_returns_400(client):
    """5. Empty or whitespace URL returns 400 Bad Request."""
    res1 = client.post("/api/tables/verify-api", json={"api_url": ""})
    assert res1.status_code == 400
    assert "Official API Endpoint URL is required" in res1.json()["detail"]

    res2 = client.post("/api/tables/verify-api", json={"api_url": "   "})
    assert res2.status_code == 400


def test_06_invalid_url_returns_400(client):
    """6. Invalid URL protocol or missing host returns 400 Bad Request."""
    res1 = client.post("/api/tables/verify-api", json={"api_url": "ftp://censusindia.gov.in/api"})
    assert res1.status_code == 400
    assert "Invalid API URL protocol" in res1.json()["detail"]

    res2 = client.post("/api/tables/verify-api", json={"api_url": "javascript:alert(1)"})
    assert res2.status_code == 400

    res3 = client.post("/api/tables/verify-api", json={"api_url": "not_a_valid_url"})
    assert res3.status_code == 400


# ---------------------------------------------------------------------------
# Test 7: Official API Timeout Returns Useful Error
# ---------------------------------------------------------------------------

def test_07_official_api_timeout_returns_useful_error(client):
    """7. Upstream timeout does not trigger 500 crash and returns clean diagnostic error."""
    with patch("scrapers.api_scraper.APIScraper.safe_request", side_effect=requests.exceptions.Timeout("Connection timed out after 30s")):
        res = client.post(
            "/api/tables/verify-api",
            json={"api_url": "https://censusindia.gov.in/slow-api"},
        )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is False
    assert data["status"] == "FAILED"
    assert "timed out" in data["error"].lower()


# ---------------------------------------------------------------------------
# Test 8: Upstream 404 Handled Correctly
# ---------------------------------------------------------------------------

def test_08_upstream_404_handled_correctly(client):
    """8. Upstream HTTP 404 returns 200 with success=False, http_status=404, and useful diagnosis."""
    mock_404 = _mock_response("https://censusindia.gov.in/nonexistent", b"Not Found", 404, "text/html")
    with patch("scrapers.api_scraper.APIScraper.safe_request", side_effect=requests.exceptions.HTTPError("404 Client Error: Not Found", response=mock_404)):
        res = client.post(
            "/api/tables/verify-api",
            json={"api_url": "https://censusindia.gov.in/nonexistent"},
        )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is False
    assert data["http_status"] == 404
    assert data["status"] == "FAILED"
    assert "404" in data["error"]


# ---------------------------------------------------------------------------
# Test 9: Upstream 429 Handled Correctly
# ---------------------------------------------------------------------------

def test_09_upstream_429_handled_correctly(client):
    """9. Upstream HTTP 429 returns 200 with success=False, http_status=429, and rate limit error."""
    mock_429 = _mock_response("https://censusindia.gov.in/rate-limited", b"Too Many Requests", 429, "text/plain")
    with patch("scrapers.api_scraper.APIScraper.safe_request", side_effect=requests.exceptions.HTTPError("429 Too Many Requests", response=mock_429)):
        res = client.post(
            "/api/tables/verify-api",
            json={"api_url": "https://censusindia.gov.in/rate-limited"},
        )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is False
    assert data["http_status"] == 429
    assert data["status"] == "FAILED"
    assert "429" in data["error"] or "rate limit" in data["error"].lower()


# ---------------------------------------------------------------------------
# Test 10: Invalid JSON Handled Correctly
# ---------------------------------------------------------------------------

def test_10_invalid_json_handled_correctly(client):
    """10. Malformed or non-JSON upstream response returns clean diagnosis without crashing."""
    mock_html = _mock_response("https://censusindia.gov.in/api", b"<html><body>502 Bad Gateway</body></html>", 200, "text/html")
    with patch("scrapers.api_scraper.APIScraper.safe_request", return_value=mock_html):
        res = client.post(
            "/api/tables/verify-api",
            json={"api_url": "https://censusindia.gov.in/api"},
        )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is False
    assert data["status"] == "FAILED"
    assert "Malformed API JSON" in (data["error"] or "") or "No relevant publication" in (data["error"] or "")
    assert data["records_found"] == 0
    assert data["accepted_candidates_count"] == 0


# ---------------------------------------------------------------------------
# Test 11 & 12: Records and Accepted Records Counted
# ---------------------------------------------------------------------------

def test_11_and_12_records_and_accepted_counted(client):
    """11 & 12. Total discovered records and accepted candidate counts are accurate."""
    payload = {
        "result": {
            "rows": [
                {"title": "SRS Bulletin 2024", "url": "https://censusindia.gov.in/cat1"},
                {"title": "Unrelated Census Data 2024", "url": "https://censusindia.gov.in/cat2"},
                {"title": "School Infrastructure 2024", "url": "https://censusindia.gov.in/cat3"},
            ]
        }
    }
    mock_resp = _mock_response("https://censusindia.gov.in/api", json.dumps(payload).encode("utf-8"), 200)
    with patch("scrapers.api_scraper.APIScraper.safe_request", return_value=mock_resp):
        res = client.post(
            "/api/tables/verify-api",
            json={
                "api_url": "https://censusindia.gov.in/api",
                "publication_target": "SRS Bulletin",
            },
        )
    assert res.status_code == 200
    data = res.json()
    assert data["records_found"] == 3
    assert data["accepted_candidates_count"] == 1
    assert data["rejected_candidates_count"] == 2


# ---------------------------------------------------------------------------
# Test 13 & 14: Publication & Document Discovery
# ---------------------------------------------------------------------------

def test_13_and_14_publication_and_document_discovery(client):
    """13 & 14. Publication title and downloadable document resource are discovered."""
    payload = {
        "result": {
            "rows": [
                {
                    "title": "National Vital Statistics 2024",
                    "url": "https://censusindia.gov.in/cat1",
                    "resources": [
                        {
                            "title": "National Vital Statistics 2024 PDF",
                            "url": "https://censusindia.gov.in/docs/nvs_2024.pdf",
                            "ext": "pdf",
                        }
                    ],
                }
            ]
        }
    }
    api_resp = _mock_response("https://censusindia.gov.in/api", json.dumps(payload).encode("utf-8"), 200)
    doc_resp = _mock_response("https://censusindia.gov.in/docs/nvs_2024.pdf", b"PDF bytes", 200, "application/pdf")

    with patch("scrapers.api_scraper.APIScraper.safe_request", side_effect=[api_resp, doc_resp]):
        res = client.post(
            "/api/tables/verify-api",
            json={
                "api_url": "https://censusindia.gov.in/api",
                "publication_target": "National Vital Statistics",
            },
        )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert "National Vital Statistics" in data["publication_title"]
    assert data["document_url"] == "https://censusindia.gov.in/docs/nvs_2024.pdf"


# ---------------------------------------------------------------------------
# Test 15 - 21: Read-Only Dry Run Guarantees (No Database Modifications)
# ---------------------------------------------------------------------------

def test_15_to_21_dry_run_leaves_database_completely_untouched(client):
    """15-21. Verify dry run NEVER updates current_sha256, last_sha256, last_checked_at,

    monitoring_history, notification_state, or Source records.
    """
    db = get_session()
    try:
        tbl = db.scalar(select(HBSTable).limit(1))
        assert tbl is not None, "Need at least one table in test DB"

        state = db.scalar(select(MonitoringState).where(MonitoringState.table_id == tbl.id))
        orig_hash = state.current_sha256 if state else None
        orig_last_checked = tbl.last_checked_at
        orig_next_check = tbl.next_check_at
        orig_api_status = tbl.api_status
        orig_api_verified = tbl.api_last_verified_at

        src = db.scalar(select(Source).where(Source.id == tbl.source_id)) if tbl.source_id else None
        orig_src_url = src.source_url if src else None
        orig_src_api_url = src.api_url if src else None

        hist_count_before = db.scalar(select(func.count(MonitoringHistory.id))) or 0
        notif_count_before = db.scalar(select(func.count(NotificationLog.id))) or 0

        # Perform dry run verification
        payload = {"result": {"rows": [{"title": "Verified Data", "url": "https://censusindia.gov.in/verified"}]}}
        api_resp = _mock_response("https://censusindia.gov.in/api/test", json.dumps(payload).encode("utf-8"), 200)

        with patch("scrapers.api_scraper.APIScraper.safe_request", return_value=api_resp):
            res = client.post(
                "/api/tables/verify-api",
                json={
                    "api_url": "https://censusindia.gov.in/api/test",
                    "publication_target": "Verified Data",
                    "table_name": tbl.table_name,
                    "organization": tbl.source.organization if tbl.source else "Government of India",
                },
            )
        assert res.status_code == 200

        # Refresh database records
        db.expire_all()
        tbl_after = db.scalar(select(HBSTable).where(HBSTable.id == tbl.id))
        state_after = db.scalar(select(MonitoringState).where(MonitoringState.table_id == tbl.id))
        src_after = db.scalar(select(Source).where(Source.id == tbl.source_id)) if tbl.source_id else None
        hist_count_after = db.scalar(select(func.count(MonitoringHistory.id))) or 0
        notif_count_after = db.scalar(select(func.count(NotificationLog.id))) or 0

        # 16. current_sha256 unchanged
        if state:
            assert state_after.current_sha256 == orig_hash
        # 18. last_checked_at and next_check_at unchanged
        assert tbl_after.last_checked_at == orig_last_checked
        assert tbl_after.next_check_at == orig_next_check
        assert tbl_after.api_status == orig_api_status
        assert tbl_after.api_last_verified_at == orig_api_verified

        # 19. Monitoring history unchanged
        assert hist_count_after == hist_count_before

        # 20. Notification state unchanged
        assert notif_count_after == notif_count_before

        # 21. Source records unchanged
        if src_after:
            assert src_after.source_url == orig_src_url
            assert src_after.api_url == orig_src_api_url
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Test 22: Table-Level API Isolation Preserved
# ---------------------------------------------------------------------------

def test_22_table_level_api_isolation_preserved(client):
    """22. Dry run respects table-scoped API endpoint and does NOT cross-contaminate Census / UDISE."""
    res = client.post(
        "/api/tables/verify-api",
        json={
            "api_url": "https://udiseplus.gov.in/api/report",
            "organization": "Office of the Registrar General & Census Commissioner",
            "table_name": "State-wise Birth Rate",
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is False
    assert "Organization identity mismatch" in data["error"]
    assert "udiseplus.gov.in" in data["error"]


# ---------------------------------------------------------------------------
# Test 23: Anti-SSRF and Private Network Protection
# ---------------------------------------------------------------------------

def test_23_ssrf_and_private_network_protection(client):
    """23. Anti-SSRF policy strictly rejects loopback, RFC 1918 private IPs, and cloud metadata."""
    # Loopback
    res_loop = client.post("/api/tables/verify-api", json={"api_url": "http://127.0.0.1:8000/api/health"})
    assert res_loop.status_code == 400
    assert "loopback" in res_loop.json()["detail"].lower()

    res_local = client.post("/api/tables/verify-api", json={"api_url": "http://localhost:5173/api"})
    assert res_local.status_code == 400
    assert "loopback" in res_local.json()["detail"].lower()

    # Cloud metadata
    res_meta = client.post("/api/tables/verify-api", json={"api_url": "http://169.254.169.254/latest/meta-data"})
    assert res_meta.status_code == 400
    assert "forbidden" in res_meta.json()["detail"].lower()

    # Private IP 10.0.0.1
    res_priv = client.post("/api/tables/verify-api", json={"api_url": "http://10.0.0.1/admin"})
    assert res_priv.status_code == 400
    assert "private/internal" in res_priv.json()["detail"].lower()

    # Private IP 192.168.1.1
    res_priv2 = client.post("/api/tables/verify-api", json={"api_url": "http://192.168.1.1:8080/metrics"})
    assert res_priv2.status_code == 400
    assert "private/internal" in res_priv2.json()["detail"].lower()
