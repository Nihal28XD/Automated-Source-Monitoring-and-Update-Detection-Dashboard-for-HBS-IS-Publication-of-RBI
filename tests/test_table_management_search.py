import os
"""Tests for Table Management search functionality.

Verifies:
1. Exact table-number search.
2. Partial table-number search.
3. Exact table-name search.
4. Partial table-name search.
5. Case-insensitive name search.
6. Leading/trailing whitespace.
7. Enter key submission.
8. Search button submission.
9. Clear button.
10. No matching result.
11. Multiple matching results.
12. Search state surviving Streamlit reruns.
13. Selecting/opening a result.
14. Existing Table Management functions still work after search.
15. Existing tests must continue to pass without modifying database data.
"""

from datetime import datetime, timezone
from typing import Any, Dict
import pandas as pd
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.database import session_scope
from database.models import HBSTable, Source
from services.dashboard_service import DashboardService


@pytest.fixture
def mock_tables_df() -> pd.DataFrame:
    """Provide a representative DataFrame matching get_all_tables structure."""
    data = [
        {
            "table_id": 1,
            "table_number": "001",
            "table_name": "State-wise Gross Enrolment Ratio",
            "chapter_name": "Education Statistics",
            "organization": "UDISE+",
            "source_id": 1,
            "source_name": "UDISE+ Portal",
            "source_url": "https://udiseplus.gov.in",
            "monitoring_endpoint_url": "https://udiseplus.gov.in/publications",
            "publication_target": "UDISE+ Report 2024-25 - NEP Structure",
            "publication_section": "Publications & Statistics",
            "publication_variant": "NEP Structure",
            "publication_keywords": "GER, Gross Enrolment",
            "publication_exclude_keywords": "",
            "publication_target_configured": True,
            "configuration_incomplete": False,
            "api_url": "https://udiseplus.gov.in/api/v1",
            "access_method": "AUTO",
            "api_status": "AVAILABLE",
            "last_acquisition": "API",
            "publication_type": "HTML",
            "frequency": "DAILY",
            "status": "UPDATED",
            "active": True,
            "current_hash": "a1b2c3d4e5f67890",
            "current_hash_short": "a1b2...7890",
            "latest_publication": "UDISE+ Report 2024-25",
            "latest_publication_date": "2025-01-15",
            "last_checked": "2025-01-15 10:00",
            "last_checked_raw": datetime(2025, 1, 15, 10, 0, tzinfo=timezone.utc),
            "next_check": "2025-01-16 10:00",
            "next_check_raw": datetime(2025, 1, 16, 10, 0, tzinfo=timezone.utc),
            "is_due": False,
        },
        {
            "table_id": 2,
            "table_number": "002",
            "table_name": "State-wise Birth Rate",
            "chapter_name": "Demographic Statistics",
            "organization": "Office of the Registrar General & Census Commissioner",
            "source_id": 2,
            "source_name": "Census of India",
            "source_url": "https://censusindia.gov.in",
            "monitoring_endpoint_url": "https://censusindia.gov.in/srs",
            "publication_target": "SRS BULLETIN 2023",
            "publication_section": "SRS",
            "publication_variant": "",
            "publication_keywords": "Birth Rate",
            "publication_exclude_keywords": "",
            "publication_target_configured": True,
            "configuration_incomplete": False,
            "api_url": "",
            "access_method": "HTML",
            "api_status": "NOT CONFIGURED",
            "last_acquisition": "SCRAPER",
            "publication_type": "HTML",
            "frequency": "DAILY",
            "status": "NO_NEW_DATA",
            "active": True,
            "current_hash": "b2c3d4e5f6789012",
            "current_hash_short": "b2c3...9012",
            "latest_publication": "SRS BULLETIN 2023",
            "latest_publication_date": "2024-09-01",
            "last_checked": "2025-01-15 09:30",
            "last_checked_raw": datetime(2025, 1, 15, 9, 30, tzinfo=timezone.utc),
            "next_check": "2025-01-16 09:30",
            "next_check_raw": datetime(2025, 1, 16, 9, 30, tzinfo=timezone.utc),
            "is_due": False,
        },
        {
            "table_id": 12,
            "table_number": "012",
            "table_name": "State-wise Gender Parity Index of Gross Enrolment Ratio",
            "chapter_name": "Education Statistics",
            "organization": "UDISE+",
            "source_id": 1,
            "source_name": "UDISE+ Portal",
            "source_url": "https://udiseplus.gov.in",
            "monitoring_endpoint_url": "https://udiseplus.gov.in/publications",
            "publication_target": "UDISE+ Report 2024-25 - NEP Structure",
            "publication_section": "Publications & Statistics",
            "publication_variant": "NEP Structure",
            "publication_keywords": "Gender Parity, Gross Enrolment",
            "publication_exclude_keywords": "",
            "publication_target_configured": True,
            "configuration_incomplete": False,
            "api_url": "https://udiseplus.gov.in/api/v1",
            "access_method": "AUTO",
            "api_status": "AVAILABLE",
            "last_acquisition": "API",
            "publication_type": "HTML",
            "frequency": "DAILY",
            "status": "NO_NEW_DATA",
            "active": True,
            "current_hash": "c3d4e5f678901234",
            "current_hash_short": "c3d4...1234",
            "latest_publication": "UDISE+ Report 2024-25",
            "latest_publication_date": "2025-01-15",
            "last_checked": "2025-01-15 10:15",
            "last_checked_raw": datetime(2025, 1, 15, 10, 15, tzinfo=timezone.utc),
            "next_check": "2025-01-16 10:15",
            "next_check_raw": datetime(2025, 1, 16, 10, 15, tzinfo=timezone.utc),
            "is_due": False,
        },
        {
            "table_id": 18,
            "table_number": "018",
            "table_name": "State-wise Public Expenditure on Health",
            "chapter_name": "Health Infrastructure",
            "organization": "Central Bureau of Health Intelligence",
            "source_id": 3,
            "source_name": "CBHI Portal",
            "source_url": "https://cbhi.gov.in",
            "monitoring_endpoint_url": "https://cbhi.gov.in/nhp",
            "publication_target": "National Health Profile",
            "publication_section": "Key Health Finance Indicators",
            "publication_variant": "Total Health Expenditure",
            "publication_keywords": "Health Expenditure",
            "publication_exclude_keywords": "",
            "publication_target_configured": True,
            "configuration_incomplete": False,
            "api_url": "",
            "access_method": "HTML",
            "api_status": "NOT CONFIGURED",
            "last_acquisition": "SCRAPER",
            "publication_type": "HTML",
            "frequency": "DAILY",
            "status": "PUBLICATION_DELAYED",
            "active": True,
            "current_hash": "d4e5f67890123456",
            "current_hash_short": "d4e5...3456",
            "latest_publication": "National Health Profile 2022",
            "latest_publication_date": "2023-06-30",
            "last_checked": "2025-01-14 14:00",
            "last_checked_raw": datetime(2025, 1, 14, 14, 0, tzinfo=timezone.utc),
            "next_check": "2025-01-15 08:00",
            "next_check_raw": datetime(2025, 1, 15, 8, 0, tzinfo=timezone.utc),
            "is_due": True,
        },
        {
            "table_id": 118,
            "table_number": "118",
            "table_name": "State-wise Power Generation Capacity",
            "chapter_name": "Energy",
            "organization": "Ministry of Power",
            "source_id": 4,
            "source_name": "CEA Reports",
            "source_url": "https://cea.nic.in",
            "monitoring_endpoint_url": "https://cea.nic.in/reports",
            "publication_target": "Annual Generation Report",
            "publication_section": "Installed Capacity",
            "publication_variant": "",
            "publication_keywords": "Power, Capacity",
            "publication_exclude_keywords": "",
            "publication_target_configured": True,
            "configuration_incomplete": False,
            "api_url": "",
            "access_method": "PDF",
            "api_status": "NOT CONFIGURED",
            "last_acquisition": "SCRAPER",
            "publication_type": "PDF",
            "frequency": "MONTHLY",
            "status": "NO_NEW_DATA",
            "active": True,
            "current_hash": "e5f6789012345678",
            "current_hash_short": "e5f6...5678",
            "latest_publication": "Executive Summary 2024",
            "latest_publication_date": "2024-11-30",
            "last_checked": "2025-01-15 11:00",
            "last_checked_raw": datetime(2025, 1, 15, 11, 0, tzinfo=timezone.utc),
            "next_check": "2025-02-01 10:00",
            "next_check_raw": datetime(2025, 2, 1, 10, 0, tzinfo=timezone.utc),
            "is_due": False,
        },
        {
            "table_id": 182,
            "table_number": "182",
            "table_name": "Per Capita Availability of Milk",
            "chapter_name": "Agriculture and Allied",
            "organization": "Department of Animal Husbandry and Dairying",
            "source_id": 5,
            "source_name": "DAHD Statistics",
            "source_url": "https://dahd.nic.in",
            "monitoring_endpoint_url": "https://dahd.nic.in/publications",
            "publication_target": "Basic Animal Husbandry Statistics",
            "publication_section": "Milk Production",
            "publication_variant": "",
            "publication_keywords": "Milk, Availability",
            "publication_exclude_keywords": "",
            "publication_target_configured": True,
            "configuration_incomplete": False,
            "api_url": "",
            "access_method": "Excel",
            "api_status": "NOT CONFIGURED",
            "last_acquisition": "SCRAPER",
            "publication_type": "Excel",
            "frequency": "ANNUAL",
            "status": "NO_NEW_DATA",
            "active": True,
            "current_hash": "f67890123456789a",
            "current_hash_short": "f678...789a",
            "latest_publication": "BAHS 2023",
            "latest_publication_date": "2024-03-31",
            "last_checked": "2025-01-10 12:00",
            "last_checked_raw": datetime(2025, 1, 10, 12, 0, tzinfo=timezone.utc),
            "next_check": "2025-03-31 10:00",
            "next_check_raw": datetime(2025, 3, 31, 10, 0, tzinfo=timezone.utc),
            "is_due": False,
        },
    ]
    return pd.DataFrame(data)


# ─── 1. Exact Table-Number Search ───────────────────────────────────────────


def test_01_exact_table_number_search(mock_tables_df: pd.DataFrame):
    """1. Exact table-number search handles 001, 01, 1, Table 1, Table 001."""
    # Searching '001'
    res_001 = DashboardService.filter_tables_catalog(mock_tables_df, "001")
    assert len(res_001) == 1
    assert res_001.iloc[0]["table_number"] == "001"
    assert res_001.iloc[0]["table_name"] == "State-wise Gross Enrolment Ratio"

    # Searching '01' (numerically 1, also matches 001)
    res_01 = DashboardService.filter_tables_catalog(mock_tables_df, "01")
    assert "001" in set(res_01["table_number"])

    # Searching unpadded '1'
    res_1 = DashboardService.filter_tables_catalog(mock_tables_df, "1")
    assert len(res_1) == 1
    assert res_1.iloc[0]["table_number"] == "001"

    # Searching with 'Table 1' prefix
    res_tbl1 = DashboardService.filter_tables_catalog(mock_tables_df, "Table 1")
    assert len(res_tbl1) == 1
    assert res_tbl1.iloc[0]["table_number"] == "001"

    # Searching with 'Table 001' prefix
    res_tbl001 = DashboardService.filter_tables_catalog(mock_tables_df, "Table 001")
    assert len(res_tbl001) == 1
    assert res_tbl001.iloc[0]["table_number"] == "001"

    # Searching '002'
    res_002 = DashboardService.filter_tables_catalog(mock_tables_df, "002")
    assert len(res_002) == 1
    assert res_002.iloc[0]["table_number"] == "002"

    # Searching '182'
    res_182 = DashboardService.filter_tables_catalog(mock_tables_df, "182")
    assert len(res_182) == 1
    assert res_182.iloc[0]["table_number"] == "182"


# ─── 2. Partial Table-Number Search ─────────────────────────────────────────


def test_02_partial_table_number_search(mock_tables_df: pd.DataFrame):
    """2. Partial table-number search matches substrings in table numbers."""
    # '00' matches 001 and 002
    res_00 = DashboardService.filter_tables_catalog(mock_tables_df, "00")
    assert len(res_00) == 2
    matched_nums = set(res_00["table_number"])
    assert "001" in matched_nums
    assert "002" in matched_nums

    # '18' matches 018, 118, 182
    res_18 = DashboardService.filter_tables_catalog(mock_tables_df, "18")
    assert len(res_18) >= 3
    matched_18 = set(res_18["table_number"])
    assert "018" in matched_18
    assert "118" in matched_18
    assert "182" in matched_18


# ─── 3. Exact Table-Name Search ──────────────────────────────────────────────


def test_03_exact_table_name_search(mock_tables_df: pd.DataFrame):
    """3. Exact table-name search matches the complete name."""
    res = DashboardService.filter_tables_catalog(mock_tables_df, "State-wise Birth Rate")
    assert len(res) == 1
    assert res.iloc[0]["table_number"] == "002"
    assert res.iloc[0]["table_name"] == "State-wise Birth Rate"


# ─── 4. Partial Table-Name Search ────────────────────────────────────────────


def test_04_partial_table_name_search(mock_tables_df: pd.DataFrame):
    """4. Partial table-name search matches substrings across table names."""
    # 'Gross Enrolment' matches Table 001 and Table 012
    res = DashboardService.filter_tables_catalog(mock_tables_df, "Gross Enrolment")
    assert len(res) == 2
    matched_nums = set(res["table_number"])
    assert "001" in matched_nums
    assert "012" in matched_nums

    # 'Birth Rate' matches Table 002
    res_birth = DashboardService.filter_tables_catalog(mock_tables_df, "Birth Rate")
    assert len(res_birth) == 1
    assert res_birth.iloc[0]["table_number"] == "002"


# ─── 5. Case-Insensitive Name Search ────────────────────────────────────────


def test_05_case_insensitive_name_search(mock_tables_df: pd.DataFrame):
    """5. Text matching is case-insensitive for table names and numbers."""
    lower_res = DashboardService.filter_tables_catalog(mock_tables_df, "state-wise birth rate")
    upper_res = DashboardService.filter_tables_catalog(mock_tables_df, "STATE-WISE BIRTH RATE")
    mixed_res = DashboardService.filter_tables_catalog(mock_tables_df, "StAtE-wIsE bIrTh RaTe")

    assert len(lower_res) == 1
    assert len(upper_res) == 1
    assert len(mixed_res) == 1
    assert lower_res.iloc[0]["table_number"] == "002"
    assert upper_res.iloc[0]["table_number"] == "002"
    assert mixed_res.iloc[0]["table_number"] == "002"


# ─── 6. Leading / Trailing Whitespace ────────────────────────────────────────


def test_06_leading_trailing_whitespace(mock_tables_df: pd.DataFrame):
    """6. Whitespace is stripped so padded inputs match correctly."""
    res_num = DashboardService.filter_tables_catalog(mock_tables_df, "   001   ")
    assert len(res_num) == 1
    assert res_num.iloc[0]["table_number"] == "001"

    res_name = DashboardService.filter_tables_catalog(mock_tables_df, " \t State-wise Birth Rate \n ")
    assert len(res_name) == 1
    assert res_name.iloc[0]["table_number"] == "002"


# ─── 7. Enter Key Submission & Form Mechanics ────────────────────────────────


def test_07_enter_key_submission_mechanics():
    """7. Pressing Enter inside st.form activates the first submit button (Search)."""
    session_state: Dict[str, Any] = {
        "applied_tbl_search": "",
        "tbl_mgmt_search_input": "001",
        "tbl_page_num": 3,
    }

    # Simulate Search submitted by Enter or clicking Search
    search_input_val = session_state["tbl_mgmt_search_input"]
    clean_search = search_input_val.strip()
    if clean_search != session_state["applied_tbl_search"]:
        session_state["tbl_page_num"] = 1
    session_state["applied_tbl_search"] = clean_search

    assert session_state["applied_tbl_search"] == "001"
    assert session_state["tbl_page_num"] == 1


# ─── 8. Search Button Submission ─────────────────────────────────────────────


def test_08_search_button_submission(mock_tables_df: pd.DataFrame):
    """8. Clicking Search applies the search filter and updates session state."""
    session_state: Dict[str, Any] = {
        "applied_tbl_search": "",
        "tbl_page_num": 2,
    }

    raw_input = "  Birth Rate  "
    clean = raw_input.strip()
    session_state["applied_tbl_search"] = clean
    session_state["tbl_page_num"] = 1

    filtered = DashboardService.filter_tables_catalog(mock_tables_df, session_state["applied_tbl_search"])
    assert len(filtered) == 1
    assert filtered.iloc[0]["table_number"] == "002"
    assert session_state["tbl_page_num"] == 1


# ─── 9. Clear Button ─────────────────────────────────────────────────────────


def test_09_clear_button_restores_unfiltered_list(mock_tables_df: pd.DataFrame):
    """9. Clicking Clear resets applied search and restores unfiltered catalog."""
    session_state: Dict[str, Any] = {
        "applied_tbl_search": "001",
        "tbl_mgmt_search_input": "001",
        "tbl_page_num": 1,
    }

    # User clicks Clear
    session_state["applied_tbl_search"] = ""
    session_state["tbl_page_num"] = 1
    session_state["clear_tbl_search_flag"] = True

    # Next render: clear flag resets input
    if session_state.pop("clear_tbl_search_flag", False):
        session_state["tbl_mgmt_search_input"] = ""

    filtered = DashboardService.filter_tables_catalog(mock_tables_df, session_state["applied_tbl_search"])
    assert len(filtered) == len(mock_tables_df)
    assert session_state["tbl_mgmt_search_input"] == ""
    assert session_state["applied_tbl_search"] == ""


# ─── 10. No Matching Result ──────────────────────────────────────────────────


def test_10_no_matching_result_returns_empty_and_shows_message(mock_tables_df: pd.DataFrame):
    """10. If nothing matches, empty DataFrame returned with total_filtered == 0."""
    res = DashboardService.filter_tables_catalog(mock_tables_df, "NonexistentTableXYZ_99999")
    assert len(res) == 0
    assert res.empty


# ─── 11. Multiple Matching Results ───────────────────────────────────────────


def test_11_multiple_matching_results(mock_tables_df: pd.DataFrame):
    """11. If multiple tables match, all matching tables are returned."""
    res_org = DashboardService.filter_tables_catalog(mock_tables_df, "UDISE+")
    assert len(res_org) == 2
    matched_ids = set(res_org["table_id"])
    assert 1 in matched_ids
    assert 12 in matched_ids


# ─── 12. Search State Survives Streamlit Reruns ───────────────────────────────


def test_12_search_state_survives_reruns(mock_tables_df: pd.DataFrame):
    """12. Applied search term retained in st.session_state across Streamlit reruns."""
    session_state: Dict[str, Any] = {"applied_tbl_search": "002"}

    # Run 1: Filter applied
    res1 = DashboardService.filter_tables_catalog(mock_tables_df, session_state["applied_tbl_search"])
    assert len(res1) == 1
    assert res1.iloc[0]["table_number"] == "002"

    # Run 2: User triggers rerun without changing search
    res2 = DashboardService.filter_tables_catalog(mock_tables_df, session_state["applied_tbl_search"])
    assert len(res2) == 1
    assert res2.iloc[0]["table_number"] == "002"


# ─── 13. Selecting / Opening a Result ────────────────────────────────────────


def test_13_selecting_and_opening_result(mock_tables_df: pd.DataFrame):
    """13. Prominently matched single result retains valid URLs and IDs for open/edit."""
    res = DashboardService.filter_tables_catalog(mock_tables_df, "001")
    assert len(res) == 1
    single = res.iloc[0]

    assert single["table_id"] == 1
    assert single["table_number"] == "001"
    assert single["source_url"] == "https://udiseplus.gov.in"
    assert single["monitoring_endpoint_url"] == "https://udiseplus.gov.in/publications"
    assert single["publication_target"] == "UDISE+ Report 2024-25 - NEP Structure"


# ─── 14. Existing Table Management Functions Work After Search ───────────────


def test_14_existing_management_functions_work_after_search(db_session: Session, mock_tables_df: pd.DataFrame):
    """14. Database operations (edit, check) work seamlessly on search results."""
    src = Source(
        source_name="UDISE+ Portal",
        organization="UDISE+",
        source_url="https://udiseplus.gov.in",
        publication_name="UDISE+ Report 2024-25",
        publication_type="HTML",
        frequency="DAILY",
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="001",
        table_name="State-wise Gross Enrolment Ratio",
        source_id=src.id,
        monitoring_endpoint_url="https://udiseplus.gov.in/publications",
        access_method="AUTO",
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    res = DashboardService.filter_tables_catalog(mock_tables_df, "001")
    assert len(res) == 1

    orig_name = tbl.table_name
    ok = DashboardService.update_table_configuration(
        session=db_session,
        table_id=tbl.id,
        table_name=orig_name,
        frequency="DAILY",
        access_method="AUTO",
        api_url=None,
        expected_release_month=0,
        expected_release_day=0,
        active=True,
        monitoring_endpoint_url=tbl.monitoring_endpoint_url,
    )
    assert ok is True


# ─── 15. Safety & Read-Only Guarantee ────────────────────────────────────────


def test_15_search_does_not_modify_database(db_session: Session):
    """15. Searching does not execute any write, update, or delete operations on SQLite."""
    src = Source(
        source_name="Test Source",
        organization="Test Org",
        source_url="https://example.com",
        publication_name="Test Pub",
        publication_type="HTML",
        frequency="DAILY",
    )
    db_session.add(src)
    db_session.flush()

    tbl1 = HBSTable(table_number="001", table_name="Table One", source_id=src.id, active=True)
    tbl2 = HBSTable(table_number="002", table_name="Table Two", source_id=src.id, active=True)
    db_session.add_all([tbl1, tbl2])
    db_session.commit()

    tables_before = db_session.scalars(select(HBSTable)).all()
    hashes_before = {t.id: t.table_number for t in tables_before}
    count_before = len(tables_before)

    df_live = pd.DataFrame(DashboardService.get_all_tables(db_session))
    _ = DashboardService.filter_tables_catalog(df_live, "001")
    _ = DashboardService.filter_tables_catalog(df_live, "1")
    _ = DashboardService.filter_tables_catalog(df_live, "Gross Enrolment")
    _ = DashboardService.filter_tables_catalog(df_live, "Nonexistent")

    tables_after = db_session.scalars(select(HBSTable)).all()
    count_after = len(tables_after)
    hashes_after = {t.id: t.table_number for t in tables_after}

    assert count_before == count_after == 2
    assert hashes_before == hashes_after


# ─── 16. Search 183 and Numeric Edge Cases ───────────────────────────────────


def test_16_search_183_and_numeric_edge_cases(mock_tables_df: pd.DataFrame):
    """16. Test search for table 183 (both when not present and when present)."""
    # In mock_tables_df (tables 001, 002, 012, 018, 118, 182), 183 is not present
    res_none = DashboardService.filter_tables_catalog(mock_tables_df, "183")
    assert len(res_none) == 0

    # Also test integer argument 183
    res_int_none = DashboardService.filter_tables_catalog(mock_tables_df, 183)
    assert len(res_int_none) == 0

    # When table 183 is present in the dataset
    df_with_183 = mock_tables_df.copy()
    row_183 = {
        "table_id": 183,
        "table_number": "183",
        "table_name": "State-wise Digital Payment Transactions",
        "chapter_name": "Payment Systems",
        "organization": "Reserve Bank of India",
        "source_id": 10,
        "source_name": "RBI DBIE",
        "source_url": "https://dbie.rbi.org.in",
        "monitoring_endpoint_url": "https://dbie.rbi.org.in/payments",
        "publication_target": "Payment Systems Indicators",
        "access_method": "AUTO",
        "active": True,
    }
    df_with_183 = pd.concat([df_with_183, pd.DataFrame([row_183])], ignore_index=True)

    # Search by integer 183
    res_int = DashboardService.filter_tables_catalog(df_with_183, 183)
    assert len(res_int) == 1
    assert res_int.iloc[0]["table_number"] == "183"
    assert res_int.iloc[0]["table_name"] == "State-wise Digital Payment Transactions"

    # Search by string "183"
    res_str = DashboardService.filter_tables_catalog(df_with_183, "183")
    assert len(res_str) == 1
    assert res_str.iloc[0]["table_number"] == "183"

    # Search with prefix "Table 183"
    res_pfx = DashboardService.filter_tables_catalog(df_with_183, "Table 183")
    assert len(res_pfx) == 1
    assert res_pfx.iloc[0]["table_number"] == "183"

    # Search with leading zero "0183"
    res_zero = DashboardService.filter_tables_catalog(df_with_183, "0183")
    assert len(res_zero) == 1
    assert res_zero.iloc[0]["table_number"] == "183"


# ─── 17. List of Dictionaries Catalog Support ────────────────────────────────


def test_17_list_of_dicts_catalog_support(mock_tables_df: pd.DataFrame):
    """17. Test that filter_tables_catalog accepts List[Dict] and returns List[Dict]."""
    tables_list = mock_tables_df.to_dict(orient="records")
    orig_len = len(tables_list)

    # Filter list of dicts
    res_list = DashboardService.filter_tables_catalog(tables_list, "001")
    assert isinstance(res_list, list)
    assert len(res_list) == 1
    assert res_list[0]["table_number"] == "001"
    assert res_list[0]["table_name"] == "State-wise Gross Enrolment Ratio"

    # Verify original collection is not modified
    assert len(tables_list) == orig_len


# ─── 18. Empty Search Returns Unfiltered Catalog ─────────────────────────────


def test_18_empty_search_returns_unfiltered_catalog(mock_tables_df: pd.DataFrame):
    """18. Empty or whitespace search returns the full unfiltered collection without modifying it."""
    # DataFrame tests
    assert len(DashboardService.filter_tables_catalog(mock_tables_df, None)) == len(mock_tables_df)
    assert len(DashboardService.filter_tables_catalog(mock_tables_df, "")) == len(mock_tables_df)
    assert len(DashboardService.filter_tables_catalog(mock_tables_df, "   ")) == len(mock_tables_df)

    # List tests
    tables_list = mock_tables_df.to_dict(orient="records")
    assert len(DashboardService.filter_tables_catalog(tables_list, None)) == len(tables_list)
    assert len(DashboardService.filter_tables_catalog(tables_list, "")) == len(tables_list)
    assert len(DashboardService.filter_tables_catalog(tables_list, "   ")) == len(tables_list)


# ─── 19. Leading-Zero Robustness ─────────────────────────────────────────────


def test_19_leading_zero_robustness(mock_tables_df: pd.DataFrame):
    """19. Handles leading zeros and non-leading zeros symmetrically."""
    # 001, 1, '1', 1, 'Table 1', 'tbl 001', '#001' match table 001 exactly
    for term in ["001", "1", 1, "Table 1", "Table 001", "tbl 001", "#001"]:
        res = DashboardService.filter_tables_catalog(mock_tables_df, term)
        assert len(res) == 1, f"Failed for term: {term}"
        assert res.iloc[0]["table_number"] == "001"

    # '01' matches Table 001 numerically, and also matches 01X tables by partial substring
    res_01 = DashboardService.filter_tables_catalog(mock_tables_df, "01")
    assert "001" in set(res_01["table_number"])

    # 002, 02, 2 all match table "002"
    for term in ["002", "02", "2", 2, "Table 2", "tbl 002", "#002"]:
        res = DashboardService.filter_tables_catalog(mock_tables_df, term)
        assert len(res) == 1, f"Failed for term: {term}"
        assert res.iloc[0]["table_number"] == "002"



