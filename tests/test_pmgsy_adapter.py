"""Tests for PMGSYDashboardAdapter (Table 150) and orchestrator integration."""

from __future__ import annotations

import io
import os
import sys
from unittest.mock import patch

import openpyxl
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from database.models import HBSTable, Source
from scrapers.adapters import get_discovery_adapter
from scrapers.adapters.pmgsy_adapter import (
    PMGSY_DASHBOARD_URL,
    PMGSY_TABLE_SPECS,
    PMGSYDashboardAdapter,
    resolve_pmgsy_table_spec,
    validate_pmgsy_excel_bytes,
)
from utils.helpers import calculate_sha256


def _build_sample_pmgsy_xlsx(rows=None) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Progress Report"
    ws.append(["Sr. No.", "Location\n(States)", "Net Sanctioned", None, "Completed"])
    ws.append([None, None, "No. Of Roads", "Road Length (Km.)", "No. Of Roads"])
    for r in (
        rows
        or [
            ["1", "Andhra Pradesh", "5662", "21,040", "5234"],
            ["2", "Assam", "10024", "34,413", "9180"],
            ["3", "Bihar", "18762", "65,581", "18631"],
        ]
    ):
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_can_handle_pmgsy_urls_and_models():
    assert PMGSYDashboardAdapter.can_handle("https://pmgsy.dord.gov.in/dbweb")
    assert PMGSYDashboardAdapter.can_handle("https://pmgsy.dord.gov.in/dbweb/")
    assert not PMGSYDashboardAdapter.can_handle("https://upag.gov.in/area-productivity")
    assert not PMGSYDashboardAdapter.can_handle("https://dbie.rbi.org.in")

    src = Source(source_name="PMGSY", source_url=PMGSY_DASHBOARD_URL)
    tbl = HBSTable(
        table_number="150",
        table_name="State-wise Road Constructed under PMGSY",
        monitoring_endpoint_url=PMGSY_DASHBOARD_URL,
    )
    assert PMGSYDashboardAdapter.can_handle(src)
    assert PMGSYDashboardAdapter.can_handle(tbl)
    assert isinstance(get_discovery_adapter(src, hbs_table=tbl, target_url=PMGSY_DASHBOARD_URL), PMGSYDashboardAdapter)


def test_resolve_pmgsy_table_spec_title_sufficient_without_keywords():
    spec = resolve_pmgsy_table_spec(
        publication_title="State-wise Road Constructed under PMGSY",
        table_name="State-wise Road Constructed under PMGSY",
        publication_keywords="",
    )
    assert spec is not None
    assert spec.key == "physical_progress"
    assert spec.table_selector == "#TablePhyView"

    # Distinguishes other dashboard modules
    qms = resolve_pmgsy_table_spec("Quality Grading Abstract", publication_keywords="")
    assert qms is not None and qms.key == "quality_grading"

    janman = resolve_pmgsy_table_spec("PM-JANMAN & VVP Physical Progress", publication_keywords="")
    assert janman is not None and janman.key == "pm_janman_vvp"

    # Rejects unrelated titles
    assert resolve_pmgsy_table_spec("Scheduled Commercial Banks Credit", publication_keywords="") is None
    assert resolve_pmgsy_table_spec("Consumer Price Index", publication_keywords="") is None
    assert resolve_pmgsy_table_spec("", publication_keywords="") is None


def test_validate_pmgsy_excel_bytes_valid_and_invalid():
    spec = PMGSY_TABLE_SPECS[0]
    valid_bytes = _build_sample_pmgsy_xlsx()
    meta = validate_pmgsy_excel_bytes(valid_bytes, spec=spec)
    assert meta["format"] == "XLSX"
    assert meta["record_count"] == 3
    assert meta["unique_states_count"] == 3
    assert len(meta["content_hash"]) == 64

    with pytest.raises(ValueError, match="EMPTY_EXCEL"):
        validate_pmgsy_excel_bytes(b"", spec=spec)

    with pytest.raises(ValueError, match="INVALID_EXCEL_RESPONSE"):
        validate_pmgsy_excel_bytes(b"<!DOCTYPE html><html><body>Login</body></html>", spec=spec)

    with pytest.raises(ValueError, match="INVALID_EXCEL_FORMAT"):
        validate_pmgsy_excel_bytes(b"not-an-excel-file", spec=spec)

    # Mismatched workbook headers
    wb_bad = openpyxl.Workbook()
    ws_bad = wb_bad.active
    ws_bad.append(["Date", "CPI", "Inflation"])
    ws_bad.append(["2026-01", "180.1", "4.5"])
    ws_bad.append(["2026-02", "181.0", "4.6"])
    buf_bad = io.BytesIO()
    wb_bad.save(buf_bad)
    with pytest.raises(ValueError, match="WORKBOOK_TABLE_MISMATCH"):
        validate_pmgsy_excel_bytes(buf_bad.getvalue(), spec=spec)


def test_adapter_rejects_unrelated_title_without_browser():
    src = Source(source_name="PMGSY", source_url=PMGSY_DASHBOARD_URL)
    tbl = HBSTable(
        table_number="999",
        table_name="Scheduled Commercial Banks Deposits",
        publication_target="Scheduled Commercial Banks Deposits",
        publication_keywords="",
        monitoring_endpoint_url=PMGSY_DASHBOARD_URL,
    )
    adapter = PMGSYDashboardAdapter(src, hbs_table=tbl, target_url=PMGSY_DASHBOARD_URL)
    with patch.object(PMGSYDashboardAdapter, "_acquire_via_playwright") as mock_pw:
        res = adapter.discover()
    mock_pw.assert_not_called()
    assert res.success is False
    assert res.status == "TARGET_NOT_FOUND"


def test_adapter_discover_mocked_excel_bytes_sha256():
    raw_xlsx = _build_sample_pmgsy_xlsx()
    expected_sha = calculate_sha256(raw_xlsx)
    src = Source(source_name="PMGSY", source_url=PMGSY_DASHBOARD_URL)
    tbl = HBSTable(
        table_number="150",
        table_name="State-wise Road Constructed under PMGSY",
        publication_target="State-wise Road Constructed under PMGSY",
        publication_keywords="",
        monitoring_endpoint_url=PMGSY_DASHBOARD_URL,
    )
    adapter = PMGSYDashboardAdapter(src, hbs_table=tbl, target_url=PMGSY_DASHBOARD_URL)
    with patch.object(
        PMGSYDashboardAdapter,
        "_acquire_via_playwright",
        return_value=(
            raw_xlsx,
            "Physical_Progress_Report_10_12_2026.xlsx",
            {"table_heading": "Detailed Physical Progress Report", "effective_filters": {"state_id": "0"}},
        ),
    ):
        res = adapter.discover()

    assert res.success is True
    assert res.status == "SUCCESS"
    assert res.raw_content == raw_xlsx
    assert res.selected_candidate["file_hash"] == expected_sha
    assert res.selected_candidate["artifact_type"] == "XLSX"
    assert res.selected_candidate["record_count"] == 3


@pytest.mark.live
def test_live_pmgsy_table150_end_to_end_empty_keywords():
    """Live E2E test against https://pmgsy.dord.gov.in/dbweb with empty keywords."""
    src = Source(source_name="PMGSY", source_url=PMGSY_DASHBOARD_URL)
    tbl = HBSTable(
        table_number="150",
        table_name="State-wise Road Constructed under PMGSY",
        publication_target="State-wise Road Constructed under PMGSY",
        publication_keywords="",
        monitoring_endpoint_url=PMGSY_DASHBOARD_URL,
    )
    adapter = PMGSYDashboardAdapter(src, hbs_table=tbl, target_url=PMGSY_DASHBOARD_URL)

    res1 = adapter.discover()
    assert res1.success is True, f"Live discovery failed: {res1.remarks}"
    assert res1.raw_content is not None and res1.raw_content.startswith(b"PK\x03\x04")
    sha1 = res1.selected_candidate["file_hash"]
    assert len(sha1) == 64
    assert res1.selected_candidate["record_count"] >= 30
    assert res1.selected_candidate["unique_states_count"] >= 25

    # Second acquisition should detect unchanged data (identical SHA-256 & content_hash)
    res2 = adapter.discover()
    assert res2.success is True
    assert res2.selected_candidate["file_hash"] == sha1
    assert res2.selected_candidate["content_hash"] == res1.selected_candidate["content_hash"]
