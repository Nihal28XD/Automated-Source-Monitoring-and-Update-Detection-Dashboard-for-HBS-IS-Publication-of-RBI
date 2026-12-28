"""Automated integration tests for JavaScript interactive dashboards and dynamic download buttons.

Covers all 12 mandatory verification scenarios:
1. HTTP-only discovery fails gracefully or cannot find direct file when no anchor tags exist.
2. Browser fallback launches when configured for an interactive dashboard.
3. Download button is detected semantically via text/aria-label/role without screen coordinates.
4. Download event is awaited, saved temporarily, and read safely.
5. Actual downloaded bytes are hashed (PDF/XLSX/CSV/JSON), not the landing HTML.
6. Temporary file is removed immediately after hashing.
7. Second identical download produces NO_NEW_DATA.
8. Modified download produces NEW_DATA.
9. Failed download attempt does not overwrite previous baseline.
10. Discovered underlying API request is captured and can be reproduced directly with HTTP without launching Playwright.
11. Normal HTML/PDF sources remain unaffected and do not launch Playwright.
12. Table-level isolation is preserved (Table A's parameters/results do not leak to Table B).
"""

from __future__ import annotations

import glob
import http.server
import json
import os
import socket
import tempfile
import threading
from typing import Any, Generator, Tuple
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    HBSTable,
    MonitoringHistory,
    MonitoringState,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.base_scraper import PublicationMetadata
from scrapers.dashboard_scraper import (
    DashboardScraper,
    DiscoveredRequestStore,
    validate_artifact_bytes,
)
from scrapers.html_scraper import HTMLScraper
from scrapers.source_access import SourceAccessManager, resolve_acquisition_plan
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService
from utils.helpers import calculate_sha256


# ─────────────────────────────────────────────────────────────────────────────
# Mock Interactive Dashboard HTTP Server
# ─────────────────────────────────────────────────────────────────────────────

class MockDashboardState:
    """Mutable state for the mock server."""
    updated: bool = False
    fail_download: bool = False
    crop_filter: str = "Rice"
    year_filter: str = "2023-24"
    requests_received: list = []

    @classmethod
    def reset(cls) -> None:
        cls.updated = False
        cls.fail_download = False
        cls.crop_filter = "Rice"
        cls.year_filter = "2023-24"
        cls.requests_received = []


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>National Agricultural Statistics Portal - Interactive Dashboard</title>
    <style>
        body { font-family: sans-serif; padding: 20px; }
        .controls { display: flex; gap: 15px; margin-bottom: 20px; }
        .highcharts-container { border: 1px solid #ddd; padding: 20px; height: 300px; position: relative; }
        .chart-export-toolbar { position: absolute; top: 10px; right: 10px; }
        button.chart-export-btn { padding: 8px 16px; background: #007bff; color: white; border: none; cursor: pointer; }
    </style>
</head>
<body>
    <h1>Crop Production &amp; Yield Statistics Dashboard</h1>

    <div class="controls" id="dashboard-filters">
        <div>
            <label for="year-select">Year</label>
            <select id="year-select" name="year">
                <option value="2022-23">2022-23</option>
                <option value="2023-24" selected>2023-24</option>
                <option value="2024-25">2024-25</option>
            </select>
        </div>
        <div>
            <label for="crop-select">Crop</label>
            <select id="crop-select" name="crop">
                <option value="Rice" selected>Rice</option>
                <option value="Wheat">Wheat</option>
                <option value="Pulses">Pulses</option>
            </select>
        </div>
        <div>
            <label for="season-select">Season</label>
            <select id="season-select" name="season">
                <option value="Kharif" selected>Kharif</option>
                <option value="Rabi">Rabi</option>
                <option value="Total">Total</option>
            </select>
        </div>
        <div>
            <label for="metric-select">Metric</label>
            <select id="metric-select" name="metric">
                <option value="Production" selected>Production</option>
                <option value="Yield">Yield</option>
                <option value="Area">Area</option>
            </select>
        </div>
        <div>
            <label for="uom-select">UOM</label>
            <select id="uom-select" name="uom">
                <option value="Million Tonnes" selected>Million Tonnes</option>
                <option value="Kg/Hectare">Kg/Hectare</option>
            </select>
        </div>
    </div>

    <!-- Notice: NO static anchor links to CSV or PDF files anywhere on this page! -->
    <div id="chart-container" class="highcharts-container">
        <div class="chart-export-toolbar">
            <button
                id="export-csv-btn"
                role="button"
                aria-label="Download CSV"
                title="Export Data as CSV"
                class="chart-export-btn highcharts-a11y-element"
            >
                Download CSV
            </button>
        </div>
        <p>Interactive chart visualization rendered by JavaScript.</p>
    </div>

    <script>
        document.getElementById('export-csv-btn').addEventListener('click', async () => {
            const year = document.getElementById('year-select').value;
            const crop = document.getElementById('crop-select').value;
            const season = document.getElementById('season-select').value;
            const metric = document.getElementById('metric-select').value;
            const uom = document.getElementById('uom-select').value;

            try {
                const response = await fetch('/api/export', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ year, crop, season, metric, uom })
                });

                if (!response.ok) {
                    alert('Export failed with status: ' + response.status);
                    return;
                }

                const blob = await response.blob();
                const downloadUrl = window.URL.createObjectURL(blob);
                const a = document.createElement('a');
                a.href = downloadUrl;
                a.download = `crop_stats_${crop}_${year}.csv`;
                document.body.appendChild(a);
                a.click();
                a.remove();
            } catch (err) {
                console.error('Download error:', err);
            }
        });
    </script>
</body>
</html>
"""

NORMAL_PAGE_HTML = """<!DOCTYPE html>
<html>
<head><title>RBI Annual Reports</title></head>
<body>
    <h1>Official RBI Publications</h1>
    <ul>
        <li><a href="/reports/rbi_annual_report_2024.pdf">RBI Annual Report 2023-24 (PDF)</a></li>
    </ul>
</body>
</html>
"""

VALID_PDF_BYTES = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF"


class MockDashboardHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass  # Quiet logging during test runs

    def do_GET(self) -> None:
        MockDashboardState.requests_received.append(("GET", self.path))

        if self.path in ("/", "/dashboard"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(DASHBOARD_HTML.encode("utf-8"))
        elif self.path == "/normal-page":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(NORMAL_PAGE_HTML.encode("utf-8"))
        elif self.path == "/reports/rbi_annual_report_2024.pdf":
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", 'attachment; filename="rbi_annual_report_2024.pdf"')
            self.end_headers()
            self.wfile.write(VALID_PDF_BYTES)
        elif self.path.startswith("/api/export"):
            self._handle_export()
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode("utf-8") if length > 0 else ""
        MockDashboardState.requests_received.append(("POST", self.path, body))

        if self.path == "/api/export":
            self._handle_export(body)
        else:
            self.send_response(404)
            self.end_headers()

    def _handle_export(self, post_body: str = "") -> None:
        if MockDashboardState.fail_download:
            self.send_response(500)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Internal Server Error during data generation")
            return

        # Parse crop from request if present
        crop_val = "Rice"
        year_val = "2023-24"
        if post_body:
            try:
                data = json.loads(post_body)
                crop_val = data.get("crop", "Rice")
                year_val = data.get("year", "2023-24")
            except Exception:
                pass

        if MockDashboardState.updated:
            val = "135.2"
            year_val = "2024-25"
        else:
            val = "125.5" if crop_val == "Rice" else "112.0"

        csv_content = f"Year,Crop,Season,Metric,UOM,Value\n{year_val},{crop_val},Kharif,Production,Million Tonnes,{val}\n"
        csv_bytes = csv_content.encode("utf-8")

        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="crop_stats_{crop_val}_{year_val}.csv"')
        self.send_header("Content-Length", str(len(csv_bytes)))
        self.end_headers()
        self.wfile.write(csv_bytes)


@pytest.fixture(scope="module")
def mock_server() -> Generator[str, None, None]:
    """Start local threaded HTTP server for testing."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockDashboardHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    yield base_url
    server.shutdown()


@pytest.fixture(autouse=True)
def clean_test_state() -> None:
    """Reset store and server state before each test."""
    DiscoveredRequestStore.clear()
    MockDashboardState.reset()


# ─────────────────────────────────────────────────────────────────────────────
# Test Scenarios
# ─────────────────────────────────────────────────────────────────────────────

def test_01_http_only_discovery_fails_when_no_anchor_tags(mock_server: str) -> None:
    """TEST 1: HTTP-only discovery fails gracefully or cannot find the direct file when no anchor tags exist."""
    src = Source(
        source_name="UPAg Agriculture Dashboard",
        organization="Ministry of Agriculture",
        source_url=f"{mock_server}/dashboard",
        publication_name="Crop Production Statistics",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    tbl = HBSTable(
        table_number="058",
        table_name="Agricultural Production - Rice",
        monitoring_endpoint_url=f"{mock_server}/dashboard",
        publication_target="Rice",
        publication_type=PublicationType.HTML,
        access_method=AccessMethod.HTML,
    )

    scraper = HTMLScraper(src, target_url=f"{mock_server}/dashboard", hbs_table=tbl, allow_browser=False)
    raw = scraper.fetch()
    assert raw is not None
    assert b"Crop Production" in raw

    meta = scraper.extract_metadata(raw)
    # The static scraper should not find direct downloadable candidate files on the interactive dashboard
    assert meta.file_hash is None
    assert len(meta.accepted_candidates or []) == 0
    assert "DOWNLOAD_CONTROL_NOT_FOUND" in (meta.remarks or "")


def test_02_browser_fallback_launches_and_acquires(mock_server: str) -> None:
    """TEST 2: Browser fallback launches when configured for an interactive dashboard."""
    src = Source(
        source_name="UPAg Agriculture Dashboard",
        organization="Ministry of Agriculture",
        source_url=f"{mock_server}/dashboard",
        publication_name="Crop Production Statistics",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        frequency=UpdateFrequency.DAILY,
    )
    tbl = HBSTable(
        table_number="058",
        table_name="Agricultural Production - Rice",
        monitoring_endpoint_url=f"{mock_server}/dashboard",
        publication_target="Rice",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        dashboard_parameters=json.dumps({"Year": "2023-24", "Crop": "Rice"}),
    )

    scraper = DashboardScraper(src, target_url=f"{mock_server}/dashboard", hbs_table=tbl)
    content = scraper.fetch()
    meta = scraper.extract_metadata(content)

    assert content is not None
    assert len(content) > 0
    assert meta.acquisition_mode == "BROWSER"
    assert meta.dashboard_detected is True
    assert meta.file_hash is not None


def test_03_download_button_detected_semantically(mock_server: str) -> None:
    """TEST 3: Download button is detected semantically via text/aria-label/role, without screen coordinates."""
    src = Source(
        source_name="UPAg Agriculture Dashboard",
        organization="Ministry of Agriculture",
        source_url=f"{mock_server}/dashboard",
        publication_name="Crop Production Statistics",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        frequency=UpdateFrequency.DAILY,
    )
    tbl = HBSTable(
        table_number="058",
        table_name="Agricultural Production - Rice",
        monitoring_endpoint_url=f"{mock_server}/dashboard",
        publication_target="Rice",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
    )

    scraper = DashboardScraper(src, target_url=f"{mock_server}/dashboard", hbs_table=tbl)
    content = scraper.fetch()
    meta = scraper.extract_metadata(content)

    assert meta.download_control_found is True
    assert meta.download_method in ("BUTTON CLICK", "NETWORK RESPONSE")


def test_04_download_event_captured_and_saved(mock_server: str) -> None:
    """TEST 4: Download event is awaited, saved temporarily, and read safely."""
    src = Source(
        source_name="UPAg Agriculture Dashboard",
        organization="Ministry of Agriculture",
        source_url=f"{mock_server}/dashboard",
        publication_name="Crop Production Statistics",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        frequency=UpdateFrequency.DAILY,
    )
    tbl = HBSTable(
        table_number="058",
        table_name="Agricultural Production - Rice",
        monitoring_endpoint_url=f"{mock_server}/dashboard",
        publication_target="Rice",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
    )

    scraper = DashboardScraper(src, target_url=f"{mock_server}/dashboard", hbs_table=tbl)
    content = scraper.fetch()
    meta = scraper.extract_metadata(content)

    assert b"Year,Crop,Season,Metric,UOM,Value" in content
    assert b"Rice" in content
    assert meta.file_size == len(content)


def test_05_actual_bytes_hashed_not_landing_html(mock_server: str) -> None:
    """TEST 5: Actual downloaded bytes are hashed (PDF/XLSX/CSV/JSON), not the landing HTML."""
    src = Source(
        source_name="UPAg Agriculture Dashboard",
        organization="Ministry of Agriculture",
        source_url=f"{mock_server}/dashboard",
        publication_name="Crop Production Statistics",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        frequency=UpdateFrequency.DAILY,
    )
    tbl = HBSTable(
        table_number="058",
        table_name="Agricultural Production - Rice",
        monitoring_endpoint_url=f"{mock_server}/dashboard",
        publication_target="Rice",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
    )

    scraper = DashboardScraper(src, target_url=f"{mock_server}/dashboard", hbs_table=tbl)
    content = scraper.fetch()
    meta = scraper.extract_metadata(content)

    # Validate actual content is CSV and not HTML
    is_valid, art_type, _ = validate_artifact_bytes(content)
    assert is_valid is True
    assert art_type == "CSV"

    # Validate that landing HTML is rejected by validate_artifact_bytes
    html_landing = DASHBOARD_HTML.encode("utf-8")
    is_html_valid, html_art_type, reason = validate_artifact_bytes(html_landing)
    assert is_html_valid is False
    assert html_art_type == "HTML"
    assert "HTML page" in reason

    # Validate hash matches downloaded CSV, not the HTML landing page
    assert meta.file_hash == calculate_sha256(content)
    assert meta.file_hash != calculate_sha256(html_landing)


def test_06_temporary_file_removed_immediately(mock_server: str) -> None:
    """TEST 6: Temporary file is removed immediately after hashing."""
    temp_dir = tempfile.gettempdir()
    initial_temp_files = set(glob.glob(os.path.join(temp_dir, "rbi_download_*")))

    src = Source(
        source_name="UPAg Agriculture Dashboard",
        organization="Ministry of Agriculture",
        source_url=f"{mock_server}/dashboard",
        publication_name="Crop Production Statistics",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        frequency=UpdateFrequency.DAILY,
    )
    tbl = HBSTable(
        table_number="058",
        table_name="Agricultural Production - Rice",
        monitoring_endpoint_url=f"{mock_server}/dashboard",
        publication_target="Rice",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
    )

    scraper = DashboardScraper(src, target_url=f"{mock_server}/dashboard", hbs_table=tbl)
    content = scraper.fetch()
    scraper.extract_metadata(content)

    final_temp_files = set(glob.glob(os.path.join(temp_dir, "rbi_download_*")))
    new_leaked_files = final_temp_files - initial_temp_files
    assert len(new_leaked_files) == 0, f"Temporary download files were not cleaned up: {new_leaked_files}"


def test_07_identical_download_produces_no_new_data(mock_server: str, db_session: Session) -> None:
    """TEST 7: Second identical download produces NO_NEW_DATA."""
    src = Source(
        source_name="UPAg Agriculture Dashboard",
        organization="Ministry of Agriculture",
        source_url=f"{mock_server}/dashboard",
        publication_name="Crop Production Statistics",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="058",
        table_name="Agricultural Production - Rice",
        source_id=src.id,
        monitoring_endpoint_url=f"{mock_server}/dashboard",
        publication_target="Rice",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    # 1. First run: establish baseline
    res1 = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)
    assert res1.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    baseline_hash = res1.hash_value
    assert baseline_hash is not None

    # 2. Second run with identical server data
    res2 = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)
    assert res2.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert res2.hash_value == baseline_hash


def test_08_modified_download_produces_new_data(mock_server: str, db_session: Session) -> None:
    """TEST 8: Modified download produces NEW_DATA (UPDATED)."""
    src = Source(
        source_name="UPAg Agriculture Dashboard",
        organization="Ministry of Agriculture",
        source_url=f"{mock_server}/dashboard",
        publication_name="Crop Production Statistics",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="058",
        table_name="Agricultural Production - Rice",
        source_id=src.id,
        monitoring_endpoint_url=f"{mock_server}/dashboard",
        publication_target="Rice",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    # 1. First run: establish baseline
    res1 = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)
    first_hash = res1.hash_value
    assert first_hash is not None

    # 2. Mutate server to return revised data
    MockDashboardState.updated = True

    # Invalidate cache so it fetches fresh content
    res2 = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)
    assert res2.comparison_result.status == MonitoringStatus.UPDATED
    second_hash = res2.hash_value
    assert second_hash is not None
    assert second_hash != first_hash


def test_09_failed_download_does_not_overwrite_baseline(mock_server: str, db_session: Session) -> None:
    """TEST 9: Failed download attempt does not overwrite previous baseline."""
    src = Source(
        source_name="UPAg Agriculture Dashboard",
        organization="Ministry of Agriculture",
        source_url=f"{mock_server}/dashboard",
        publication_name="Crop Production Statistics",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="058",
        table_name="Agricultural Production - Rice",
        source_id=src.id,
        monitoring_endpoint_url=f"{mock_server}/dashboard",
        publication_target="Rice",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    # 1. Establish baseline
    res1 = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)
    assert res1.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    good_hash = res1.hash_value
    assert good_hash is not None

    # Verify baseline in monitoring state
    m_state = db_session.scalar(select(MonitoringState).where(MonitoringState.table_id == tbl.id))
    assert m_state is not None
    assert m_state.current_sha256 == good_hash

    # 2. Trigger server error
    MockDashboardState.fail_download = True

    res2 = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)
    assert res2.comparison_result.status in (MonitoringStatus.SOURCE_UNAVAILABLE, MonitoringStatus.ERROR)

    # Baseline hash MUST remain intact in monitoring state!
    db_session.refresh(m_state)
    assert m_state.current_sha256 == good_hash


def test_10_discovered_underlying_api_request_captured_and_reproduced_directly_with_http(mock_server: str) -> None:
    """TEST 10: Discovered underlying API request is captured and can be reproduced directly with HTTP without launching Playwright."""
    src = Source(
        source_name="UPAg Agriculture Dashboard",
        organization="Ministry of Agriculture",
        source_url=f"{mock_server}/dashboard",
        publication_name="Crop Production Statistics",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        frequency=UpdateFrequency.DAILY,
    )
    tbl = HBSTable(
        table_number="058",
        table_name="Agricultural Production - Rice",
        monitoring_endpoint_url=f"{mock_server}/dashboard",
        publication_target="Rice",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        dashboard_parameters=json.dumps({"Year": "2023-24", "Crop": "Rice"}),
    )

    # Phase 1: Browser run discovers and stores the request
    scraper1 = DashboardScraper(src, target_url=f"{mock_server}/dashboard", hbs_table=tbl)
    content1 = scraper1.fetch()
    meta1 = scraper1.extract_metadata(content1)
    assert meta1.acquisition_mode == "BROWSER"

    # Verify DiscoveredRequestStore now contains the discovered POST request
    params = tbl.get_dashboard_parameters()
    cached_req = DiscoveredRequestStore.get(f"{mock_server}/dashboard", params)
    assert cached_req is not None
    assert cached_req.method == "POST"
    assert "/api/export" in cached_req.url

    # Phase 2: Direct HTTP reproduction without browser!
    # Even if allow_browser=False, it should succeed by reproducing the discovered request
    scraper2 = DashboardScraper(
        src,
        target_url=f"{mock_server}/dashboard",
        hbs_table=tbl,
        allow_browser=False,  # Prohibit browser launch
    )
    reproduced = scraper2.try_reproduce_discovered_request()
    assert reproduced is not None
    content2, meta2 = reproduced

    assert content2 == content1
    assert meta2.acquisition_mode == "HTTP"
    assert meta2.file_hash == meta1.file_hash
    assert meta2.discovered_request_reproducible is True


def test_11_normal_sources_unaffected_and_do_not_launch_playwright(mock_server: str) -> None:
    """TEST 11: Normal HTML/PDF sources remain unaffected and do not launch Playwright."""
    src = Source(
        source_name="RBI Annual Publications",
        organization="Reserve Bank of India",
        source_url=f"{mock_server}/normal-page",
        publication_name="RBI Annual Report",
        publication_type=PublicationType.HTML,
        access_method=AccessMethod.AUTO,
        frequency=UpdateFrequency.DAILY,
    )
    tbl = HBSTable(
        table_number="001",
        table_name="RBI Annual Report 2024",
        monitoring_endpoint_url=f"{mock_server}/normal-page",
        publication_target="Annual Report",
        publication_type=PublicationType.HTML,
        access_method=AccessMethod.AUTO,
    )

    manager = SourceAccessManager()

    # Track if playwright is imported or called
    with patch("playwright.sync_api.sync_playwright") as mock_playwright:
        result = manager.access_source(src, hbs_table=tbl)

        # Standard HTML/PDF acquisition should NOT launch Playwright
        assert not mock_playwright.called
        assert result.metadata.file_hash is not None
        assert result.metadata.document_url.endswith(".pdf")
        assert result.metadata.file_hash == calculate_sha256(VALID_PDF_BYTES)


def test_12_table_level_isolation_preserved(mock_server: str, db_session: Session) -> None:
    """TEST 12: Table-level isolation is preserved (Table A's parameters/results do not leak to Table B)."""
    src = Source(
        source_name="UPAg Agriculture Dashboard",
        organization="Ministry of Agriculture",
        source_url=f"{mock_server}/dashboard",
        publication_name="Crop Statistics",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    # Table A: Rice
    tbl_a = HBSTable(
        table_number="058",
        table_name="Rice Production",
        source_id=src.id,
        monitoring_endpoint_url=f"{mock_server}/dashboard",
        publication_target="Rice",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        dashboard_parameters=json.dumps({"Crop": "Rice"}),
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    # Table B: Wheat
    tbl_b = HBSTable(
        table_number="059",
        table_name="Wheat Production",
        source_id=src.id,
        monitoring_endpoint_url=f"{mock_server}/dashboard",
        publication_target="Wheat",
        publication_type=PublicationType.DASHBOARD,
        access_method=AccessMethod.BROWSER,
        dashboard_parameters=json.dumps({"Crop": "Wheat"}),
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(tbl_a)
    db_session.add(tbl_b)
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    # Run Table A
    res_a = monitor_svc.monitor_hbs_table(tbl_a, src, force_check=True)
    hash_a = res_a.hash_value
    assert hash_a is not None

    # Run Table B
    res_b = monitor_svc.monitor_hbs_table(tbl_b, src, force_check=True)
    hash_b = res_b.hash_value
    assert hash_b is not None

    # Strict isolation: Hashes and parameters MUST be distinct!
    assert hash_a != hash_b
    assert tbl_a.get_dashboard_parameters() == {"Crop": "Rice"}
    assert tbl_b.get_dashboard_parameters() == {"Crop": "Wheat"}
