"""Automated tests for dynamic semantic parameters in interactive dashboard scrapers.

Covers all 14 required verification scenarios:
1. Latest year = 2025-26.
2. New year 2026-27 automatically becomes latest.
3. Older year remains ignored.
4. "2025-26 (Latest)" is parsed correctly.
5. Invalid year labels are ignored.
6. Fixed crop Wheat remains Wheat.
7. Different tables can use different crops.
8. Year is dynamically resolved independently of crop.
9. API/XHR request is generated with the resolved year.
10. Playwright fallback uses the resolved year.
11. A new year does not require code changes.
12. Two tables using the same source do not share mutable dashboard parameters.
13. Sentinel release detection does not automatically declare every crop changed.
14. Dry-run does not modify baseline/history.
"""

from __future__ import annotations

import copy
import http.server
import json
import socket
import threading
from typing import Any, Generator, Tuple
from unittest.mock import MagicMock, patch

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
    DiscoveredRequest,
    DiscoveredRequestStore,
    DiscoveredRequestTemplate,
    SemanticParameterResolver,
    SentinelReleaseDetector,
    SentinelReleaseResult,
    validate_artifact_bytes,
)
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService
from utils.helpers import calculate_sha256


# ─────────────────────────────────────────────────────────────────────────────
# Mock Server for Playwright & HTTP Reproduction Tests
# ─────────────────────────────────────────────────────────────────────────────

MOCK_UPAG_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>UPAg Interactive Portal</title>
</head>
<body>
    <h1>National Agricultural Dashboard</h1>
    <div id="filters">
        <label for="year-select">Year</label>
        <select id="year-select" name="year">
            <option value="">Select Year</option>
            <option value="2023-24">2023-24</option>
            <option value="2024-25">2024-25</option>
            <option value="2025-26">2025-26</option>
        </select>

        <label for="crop-select">Crop</label>
        <select id="crop-select" name="crop">
            <option value="Wheat">Wheat</option>
            <option value="Rice">Rice</option>
            <option value="Maize">Maize</option>
        </select>

        <label for="season-select">Season</label>
        <select id="season-select" name="season">
            <option value="Kharif">Kharif</option>
            <option value="Rabi">Rabi</option>
            <option value="Total" selected>Total</option>
        </select>

        <label for="metric-select">Metric</label>
        <select id="metric-select" name="metric">
            <option value="Production">Production</option>
            <option value="Yield" selected>Yield</option>
        </select>

        <label for="uom-select">UOM</label>
        <select id="uom-select" name="uom">
            <option value="Lakh (Ha/Tonnes)" selected>Lakh (Ha/Tonnes)</option>
        </select>
    </div>

    <div class="chart-container">
        <button id="download-btn" aria-label="Download CSV" class="highcharts-button">
            Download CSV
        </button>
    </div>

    <script>
        document.getElementById('download-btn').addEventListener('click', async () => {
            const year = document.getElementById('year-select').value;
            const crop = document.getElementById('crop-select').value;
            const resp = await fetch(`/api/export?crop=${crop}&year=${year}`);
            const blob = await resp.blob();
            const a = document.createElement('a');
            a.href = window.URL.createObjectURL(blob);
            a.download = `upag_${crop}_${year}.csv`;
            document.body.appendChild(a);
            a.click();
            a.remove();
        });
    </script>
</body>
</html>
"""


class MockUPAgServerHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        if self.path in ("/", "/dashboard"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(MOCK_UPAG_HTML.encode("utf-8"))
        elif "/api/export" in self.path:
            csv_content = (
                "Year,Crop,Season,Metric,Value\n"
                f"ResolvedData,{self.path},Total,Yield,12345\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv")
            self.send_header("Content-Disposition", 'attachment; filename="upag_data.csv"')
            self.end_headers()
            self.wfile.write(csv_content)
        else:
            self.send_response(404)
            self.end_headers()


@pytest.fixture(scope="module")
def mock_upag_server() -> Generator[str, None, None]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    server = http.server.HTTPServer(("127.0.0.1", port), MockUPAgServerHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    yield f"http://127.0.0.1:{port}"
    server.shutdown()


@pytest.fixture(autouse=True)
def clean_request_store():
    """Ensure DiscoveredRequestStore is isolated and clean between tests."""
    DiscoveredRequestStore.clear()
    yield
    DiscoveredRequestStore.clear()


# ─────────────────────────────────────────────────────────────────────────────
# 1. Latest year = 2025-26
# ─────────────────────────────────────────────────────────────────────────────

def test_01_latest_year_resolves_to_2025_26():
    """Test 1: Given historical years including 2025-26, resolver resolves to 2025-26."""
    options = ["2023-24", "2024-25", "2025-26"]
    latest = SemanticParameterResolver.resolve_latest_period(options)
    assert latest == "2025-26"

    # Also test via resolve_parameters
    raw = {"year": "LATEST", "crop": "Wheat"}
    resolved = SemanticParameterResolver.resolve_parameters(raw, {"year": options})
    assert resolved["year"] == "2025-26"
    assert resolved["crop"] == "Wheat"


# ─────────────────────────────────────────────────────────────────────────────
# 2. New year 2026-27 automatically becomes latest
# ─────────────────────────────────────────────────────────────────────────────

def test_02_new_year_2026_27_automatically_becomes_latest():
    """Test 2: When 2026-27 appears in options, it dynamically becomes the latest period."""
    options = ["2023-24", "2024-25", "2025-26", "2026-27"]
    latest = SemanticParameterResolver.resolve_latest_period(options)
    assert latest == "2026-27"

    raw = {"year": "LATEST", "crop": "Wheat"}
    resolved = SemanticParameterResolver.resolve_parameters(raw, {"year": options})
    assert resolved["year"] == "2026-27"


# ─────────────────────────────────────────────────────────────────────────────
# 3. Older year remains ignored
# ─────────────────────────────────────────────────────────────────────────────

def test_03_older_year_remains_ignored():
    """Test 3: Older year in first position or arbitrary order is ignored in favor of the true latest."""
    # Unsorted list where an older year is first:
    options = ["2021-22", "2022-23", "2020-21"]
    latest = SemanticParameterResolver.resolve_latest_period(options)
    assert latest == "2022-23"

    # Reverse chronological list:
    rev_options = ["2024-25", "2023-24", "2022-23"]
    assert SemanticParameterResolver.resolve_latest_period(rev_options) == "2024-25"


# ─────────────────────────────────────────────────────────────────────────────
# 4. "2025-26 (Latest)" is parsed correctly
# ─────────────────────────────────────────────────────────────────────────────

def test_04_labels_with_suffixes_and_prefixes_parsed_correctly():
    """Test 4: Period labels with annotations such as (Latest), FY, or asterisks are parsed cleanly."""
    p1 = SemanticParameterResolver.parse_period_year("2025-26 (Latest)")
    assert p1 == (2025, 2026)

    p2 = SemanticParameterResolver.parse_period_year("FY 2025-26")
    assert p2 == (2025, 2026)

    p3 = SemanticParameterResolver.parse_period_year("2025-26*")
    assert p3 == (2025, 2026)

    p4 = SemanticParameterResolver.parse_period_year("FY 2024-25 (P)")
    assert p4 == (2024, 2025)

    options = ["2023-24", "2024-25", "2025-26 (Latest)"]
    assert SemanticParameterResolver.resolve_latest_period(options) == "2025-26 (Latest)"


# ─────────────────────────────────────────────────────────────────────────────
# 5. Invalid year labels are ignored
# ─────────────────────────────────────────────────────────────────────────────

def test_05_invalid_year_labels_are_ignored():
    """Test 5: Dropdown placeholders such as 'Select Year', 'All', 'All Years' are rejected."""
    invalid_labels = [
        "Select Year",
        "Select",
        "--Select--",
        "--select year--",
        "All",
        "All Years",
        "Choose...",
        "",
        None,
    ]
    for lbl in invalid_labels:
        assert SemanticParameterResolver.parse_period_year(lbl) is None
        assert SemanticParameterResolver.is_placeholder_option(lbl) is True

    # When mixed with valid years, invalid labels are filtered out:
    mixed = ["Select Year", "All", "All Years", "2024-25", "Choose..."]
    assert SemanticParameterResolver.resolve_latest_period(mixed) == "2024-25"

    # If only invalid labels exist, returns None:
    only_invalid = ["Select Year", "All", "All Years"]
    assert SemanticParameterResolver.resolve_latest_period(only_invalid) is None


# ─────────────────────────────────────────────────────────────────────────────
# 6. Fixed crop Wheat remains Wheat
# ─────────────────────────────────────────────────────────────────────────────

def test_06_fixed_crop_wheat_remains_wheat():
    """Test 6: Fixed parameters like crop=Wheat remain unchanged during semantic resolution."""
    params = {
        "crop": "Wheat",
        "season": "Total",
        "metric": "Yield",
        "uom": "Lakh (Ha/Tonnes)",
    }
    resolved = SemanticParameterResolver.resolve_parameters(params)
    assert resolved["crop"] == "Wheat"
    assert resolved["season"] == "Total"
    assert resolved["metric"] == "Yield"
    assert resolved["uom"] == "Lakh (Ha/Tonnes)"
    assert SemanticParameterResolver.is_semantic_fixed("Wheat") is True


# ─────────────────────────────────────────────────────────────────────────────
# 7. Different tables can use different crops
# ─────────────────────────────────────────────────────────────────────────────

def test_07_different_tables_can_use_different_crops():
    """Test 7: Different HBS tables using the same dashboard can configure and resolve different crops."""
    years = ["2023-24", "2024-25", "2025-26"]

    table_a_params = {"year": "LATEST", "crop": "Wheat"}
    table_b_params = {"year": "LATEST", "crop": "Rice"}
    table_c_params = {"year": "LATEST", "crop": "Maize"}

    res_a = SemanticParameterResolver.resolve_parameters(table_a_params, {"year": years})
    res_b = SemanticParameterResolver.resolve_parameters(table_b_params, {"year": years})
    res_c = SemanticParameterResolver.resolve_parameters(table_c_params, {"year": years})

    assert res_a["crop"] == "Wheat"
    assert res_b["crop"] == "Rice"
    assert res_c["crop"] == "Maize"


# ─────────────────────────────────────────────────────────────────────────────
# 8. Year is dynamically resolved independently of crop
# ─────────────────────────────────────────────────────────────────────────────

def test_08_year_is_dynamically_resolved_independently_of_crop():
    """Test 8: Both Table A (Wheat) and Table B (Rice) resolve LATEST year independently to the same valid period."""
    years = ["2023-24", "2024-25", "2025-26"]

    table_a_params = {"year": "LATEST", "crop": "Wheat", "season": "Total"}
    table_b_params = {"year": "LATEST", "crop": "Rice", "season": "Total"}

    res_a = SemanticParameterResolver.resolve_parameters(table_a_params, {"year": years})
    res_b = SemanticParameterResolver.resolve_parameters(table_b_params, {"year": years})

    assert res_a["year"] == "2025-26"
    assert res_b["year"] == "2025-26"
    assert res_a["crop"] != res_b["crop"]


# ─────────────────────────────────────────────────────────────────────────────
# 9. API/XHR request is generated with the resolved year
# ─────────────────────────────────────────────────────────────────────────────

def test_09_api_xhr_request_generated_with_resolved_year():
    """Test 9: Discovered request template instantiates deterministic HTTP request with the resolved year."""
    template = DiscoveredRequestTemplate(
        url="https://upag.gov.in/api/v1/crop-data",
        method="GET",
        headers={"Accept": "text/csv"},
        query_params={"crop": "Wheat", "year": "2024-25", "season": "Total"},
        discovered_options={"year": ["2023-24", "2024-25", "2025-26"]},
        discovered_latest_year="2025-26",
    )

    # Table B requests Rice for LATEST year
    table_b_params = {"crop": "Rice", "year": "LATEST", "season": "Total"}
    req = template.instantiate(table_b_params)

    assert req.method == "GET"
    assert req.params is not None
    assert req.params["crop"] == "Rice"
    assert req.params["year"] == "2025-26"
    assert req.params["season"] == "Total"


# ─────────────────────────────────────────────────────────────────────────────
# 10. Playwright fallback uses the resolved year
# ─────────────────────────────────────────────────────────────────────────────

def test_10_playwright_fallback_uses_resolved_year(mock_upag_server: str):
    """Test 10: Headless Chromium fallback extracts dropdown options and selects dynamically resolved year."""
    src = Source(
        id=901,
        source_name="UPAg Agricultural Statistics",
        organization="Ministry of Agriculture",
        source_url=mock_upag_server,
        publication_type=PublicationType.DASHBOARD,
    )
    tbl = HBSTable(
        id=901,
        table_number="045",
        table_name="Wheat Yield Statistics",
        source_id=901,
        monitoring_endpoint_url=f"{mock_upag_server}/dashboard",
        dashboard_parameters=json.dumps({"year": "LATEST", "crop": "Wheat", "season": "Total", "metric": "Yield"}),
    )

    scraper = DashboardScraper(
        source=src,
        target_url=f"{mock_upag_server}/dashboard",
        hbs_table=tbl,
        browser_timeout_ms=10000,
        allow_browser=True,
    )

    content = scraper.fetch()
    meta = scraper.extract_metadata(content)

    assert meta.http_status == 200
    assert meta.effective_dashboard_state is not None
    # Verify that LATEST was dynamically resolved to 2025-26 from the live HTML options:
    assert meta.effective_dashboard_state.get("year") == "2025-26"
    assert meta.effective_dashboard_state.get("crop") == "Wheat"
    assert meta.file_hash is not None


# ─────────────────────────────────────────────────────────────────────────────
# 11. A new year does not require code changes
# ─────────────────────────────────────────────────────────────────────────────

def test_11_new_year_does_not_require_code_changes():
    """Test 11: Future reporting periods (e.g. 2027-28, 2030-31) resolve correctly without any code modification."""
    future_options_1 = ["2025-26", "2026-27", "2027-28"]
    assert SemanticParameterResolver.resolve_latest_period(future_options_1) == "2027-28"

    future_options_2 = ["2028-29", "2029-30", "2030-31"]
    assert SemanticParameterResolver.resolve_latest_period(future_options_2) == "2030-31"

    future_options_3 = ["2034-35", "FY 2035-36 (Latest)"]
    assert SemanticParameterResolver.resolve_latest_period(future_options_3) == "FY 2035-36 (Latest)"


# ─────────────────────────────────────────────────────────────────────────────
# 12. Two tables using the same source do not share mutable dashboard parameters
# ─────────────────────────────────────────────────────────────────────────────

def test_12_two_tables_using_same_source_do_not_share_mutable_parameters():
    """Test 12: Strict table isolation - mutating Table A's configuration or scraper state does not alter Table B or Source."""
    src = Source(
        id=902,
        source_name="Shared UPAg Source",
        organization="Ministry of Agriculture",
        source_url="https://upag.gov.in/dashboard",
        publication_type=PublicationType.DASHBOARD,
    )

    tbl_a = HBSTable(
        id=910,
        table_number="046",
        table_name="Wheat Area",
        source_id=902,
        monitoring_endpoint_url="https://upag.gov.in/dashboard",
        dashboard_parameters=json.dumps({"year": "LATEST", "crop": "Wheat"}),
    )

    tbl_b = HBSTable(
        id=911,
        table_number="047",
        table_name="Rice Area",
        source_id=902,
        monitoring_endpoint_url="https://upag.gov.in/dashboard",
        dashboard_parameters=json.dumps({"year": "LATEST", "crop": "Rice"}),
    )

    scraper_a = DashboardScraper(src, hbs_table=tbl_a, allow_browser=False)
    scraper_b = DashboardScraper(src, hbs_table=tbl_b, allow_browser=False)

    # Mutate scraper A's internal parameter dictionary:
    scraper_a.dashboard_parameters["crop"] = "Barley"
    scraper_a.dashboard_parameters["new_field"] = "value_a"
    scraper_a.resolved_parameters["year"] = "2025-26"

    # Verify scraper B's parameters remain completely untouched:
    assert scraper_b.dashboard_parameters["crop"] == "Rice"
    assert "new_field" not in scraper_b.dashboard_parameters
    assert "year" not in scraper_b.resolved_parameters

    # Verify parent Source has not been tainted with table-scoped parameters:
    assert not hasattr(src, "crop")
    assert not hasattr(src, "dashboard_parameters") or getattr(src, "dashboard_parameters") is None


# ─────────────────────────────────────────────────────────────────────────────
# 13. Sentinel release detection does not automatically declare every crop changed
# ─────────────────────────────────────────────────────────────────────────────

def test_13_sentinel_release_detection_does_not_automatically_declare_every_crop_changed():
    """Test 13: When sentinel (Wheat) detects a new release, sibling crops are checked individually; unchanged crops remain NO_NEW_DATA."""
    src = Source(id=903, source_name="Agricultural Portal", organization="Ministry of Agriculture", source_url="https://example.gov.in")

    sentinel_wheat = HBSTable(
        id=920,
        table_number="048",
        table_name="Wheat Production",
        source_id=903,
        dashboard_parameters=json.dumps({"year": "LATEST", "crop": "Wheat"}),
    )
    sentinel_wheat.last_hash = "wheat_v1_hash"

    sibling_rice = HBSTable(
        id=921,
        table_number="049",
        table_name="Rice Production",
        source_id=903,
        dashboard_parameters=json.dumps({"year": "LATEST", "crop": "Rice"}),
    )
    sibling_rice.last_hash = "rice_v1_hash"

    sibling_maize = HBSTable(
        id=922,
        table_number="050",
        table_name="Maize Production",
        source_id=903,
        dashboard_parameters=json.dumps({"year": "LATEST", "crop": "Maize"}),
    )
    sibling_maize.last_hash = "maize_v1_hash"

    # Mock runner simulating:
    # - Wheat has NEW data (hash changed to 'wheat_v2_hash')
    # - Rice has UNCHANGED data (hash remains 'rice_v1_hash')
    # - Maize has NEW data (hash changed to 'maize_v2_hash')
    def mock_scraper_runner(table: Any, source: Source) -> Tuple[bytes, PublicationMetadata]:
        crop = (table.get_dashboard_parameters() or {}).get("crop")
        if crop == "Wheat":
            meta = PublicationMetadata(
                source_name=source.source_name,
                file_hash="wheat_v2_hash",
                effective_dashboard_state={"year": "2025-26", "crop": "Wheat"},
            )
            return b"wheat_data_v2", meta
        elif crop == "Rice":
            meta = PublicationMetadata(
                source_name=source.source_name,
                file_hash="rice_v1_hash",  # Unchanged!
                effective_dashboard_state={"year": "2025-26", "crop": "Rice"},
            )
            return b"rice_data_v1", meta
        elif crop == "Maize":
            meta = PublicationMetadata(
                source_name=source.source_name,
                file_hash="maize_v2_hash",  # Changed!
                effective_dashboard_state={"year": "2025-26", "crop": "Maize"},
            )
            return b"maize_data_v2", meta
        raise ValueError(f"Unknown crop {crop}")

    result = SentinelReleaseDetector.check_sentinel_release(
        sentinel_table=sentinel_wheat,
        sibling_tables=[sentinel_wheat, sibling_rice, sibling_maize],
        source=src,
        scraper_runner=mock_scraper_runner,
    )

    # 1. New release was detected via Wheat sentinel:
    assert result.new_release_detected is True
    assert result.sentinel_changed is True
    assert result.resolved_year == "2025-26"

    # 2. Sentinel Wheat and Sibling Maize are updated:
    assert "048" in result.tables_updated
    assert "050" in result.tables_updated

    # 3. CRITICAL: Sibling Rice was verified individually and detected UNCHANGED:
    assert "049" in result.tables_unchanged
    assert "049" not in result.tables_updated


# ─────────────────────────────────────────────────────────────────────────────
# 14. Dry-run does not modify baseline/history
# ─────────────────────────────────────────────────────────────────────────────

def test_14_dry_run_does_not_modify_baseline_or_history(db_session: Session):
    """Test 14: Dry-run verification calculates hash & metadata without modifying database baseline or history."""
    from datetime import datetime, timezone

    src = Source(
        source_name="Dry Run Test Source",
        organization="Ministry of Agriculture",
        publication_name="Agricultural Statistics",
        source_url="https://mock.gov.in/dashboard",
        publication_type=PublicationType.DASHBOARD,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.AUTO,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="099",
        table_name="Dry Run Test Table",
        source_id=src.id,
        monitoring_endpoint_url="https://mock.gov.in/dashboard",
        dashboard_parameters=json.dumps({"year": "LATEST", "crop": "Wheat"}),
    )
    db_session.add(tbl)
    db_session.flush()

    initial_hash = "baseline_sha256_unmodified"
    hist = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="Baseline Pub",
        hash_value=initial_hash,
        detected_at=datetime.now(timezone.utc),
    )
    db_session.add(hist)
    db_session.commit()

    # Verify initial state
    history_before = db_session.scalars(
        select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tbl.id)
    ).all()
    assert len(history_before) == 1
    assert tbl.last_hash == initial_hash

    # Run scraper in dry_run mode:
    scraper = DashboardScraper(
        source=src,
        target_url="https://mock.gov.in/dashboard",
        hbs_table=tbl,
        allow_browser=False,
        dry_run=True,
    )

    # Simulate reproduction
    fake_csv = b"Year,Crop,Yield\n2025-26,Wheat,45.6\n"
    fake_hash = calculate_sha256(fake_csv)

    with patch.object(scraper, "try_reproduce_discovered_request") as mock_reproduce:
        mock_meta = PublicationMetadata(
            source_name=src.source_name,
            file_hash=fake_hash,
            is_dry_run=True,
            effective_dashboard_state={"year": "2025-26", "crop": "Wheat"},
            resolved_parameters={"year": "2025-26", "crop": "Wheat"},
        )
        mock_reproduce.return_value = (fake_csv, mock_meta)

        content = scraper.fetch()
        meta = scraper.extract_metadata(content)

        assert meta.is_dry_run is True
        assert meta.file_hash == fake_hash

    # Confirm database baseline was NOT modified
    db_session.refresh(tbl)
    assert tbl.last_hash == initial_hash  # Remains baseline!
    assert tbl.last_hash != fake_hash

    history_after = db_session.scalars(
        select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tbl.id)
    ).all()
    assert len(history_after) == 1  # No history record persisted during dry-run!

