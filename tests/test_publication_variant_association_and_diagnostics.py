"""Tests for publication candidate variant association, diagnostics logging, and VARIANT_NOT_FOUND handling.

Verifies:
1. Candidate structure inspection logging: title, edition, variant, anchor/link text, href, parent section, resource URL.
2. Generic Edition -> Variant -> Resource association for HTML tables, columns, and attributes.
3. Multi-resource API candidate extraction associating Edition -> Variant -> Resource.
4. When configured variant genuinely does not exist:
   - Returns None from rank_and_select_latest_candidate
   - Does NOT remove variant automatically
   - Does NOT select an older edition
   - Does NOT silently select another variant
   - Returns VARIANT_NOT_FOUND remarks in PublicationMetadata
5. Warning deduplication: warning is emitted only once per monitoring attempt.
"""

from __future__ import annotations

import json
import logging
import re
from unittest.mock import MagicMock, patch
import pytest
from bs4 import BeautifulSoup
from requests.models import Response

from database.models import HBSTable, PublicationType, Source, UpdateFrequency
from scrapers.api_scraper import APIScraper
from scrapers.discovery import (
    _RECENT_VARIANT_WARNINGS,
    filter_and_validate_candidates,
    rank_and_select_latest_candidate,
)
from scrapers.html_scraper import HTMLScraper
from scrapers.html_strategies import GenericHTMLStrategy


def _mock_response(url: str, content: bytes, status_code: int = 200, content_type: str = "application/json") -> Response:
    resp = Response()
    resp.status_code = status_code
    resp.url = url
    resp._content = content
    resp.headers["Content-Type"] = content_type
    return resp


# ---------------------------------------------------------------------------
# Test 1: Candidate Structure Inspection and Diagnostic Logging
# ---------------------------------------------------------------------------

def test_01_candidate_structure_inspection_logging(caplog):
    """1. Verify candidate details (title, edition, variant, link_text, href, parent_section, resource_url) are logged."""
    _RECENT_VARIANT_WARNINGS.clear()

    candidates = [
        {
            "title": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2009 VOLUME 45-I",
            "edition": "2009",
            "year": 2009,
            "period": "2009",
            "variant": None,
            "display_text": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2009 VOLUME 45-I",
            "candidate_href": "https://censusindia.gov.in/nada/index.php/catalog/42692",
            "url": "https://censusindia.gov.in/nada/index.php/catalog/42692",
            "document_url": "https://censusindia.gov.in/nada/index.php/catalog/42692/download/SRS_2009.pdf",
            "parent_section": "Vital Statistics",
            "section": "Vital Statistics",
        }
    ]

    with caplog.at_level(logging.WARNING):
        selected = rank_and_select_latest_candidate(
            candidates,
            publication_target="SRS-BULLETIN",
            publication_variant="National",
        )

    assert selected is None
    # Verify diagnostic message contains inspected fields
    warning_msgs = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warning_msgs) >= 1
    msg = warning_msgs[0]
    assert "Configured publication_variant 'National' not found for latest edition '2009'" in msg
    assert "title='SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2009 VOLUME 45-I'" in msg
    assert "edition='2009'" in msg
    assert "resource_url='https://censusindia.gov.in/nada/index.php/catalog/42692/download/SRS_2009.pdf'" in msg


# ---------------------------------------------------------------------------
# Test 2: Warning Emitted Only Once Per Monitoring Attempt (Throttled)
# ---------------------------------------------------------------------------

def test_02_warning_emitted_only_once_per_monitoring_attempt(caplog):
    """2. Verify duplicate calls for same variant & edition within monitoring attempt produce 1 warning log."""
    _RECENT_VARIANT_WARNINGS.clear()

    candidates = [
        {
            "title": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2009 VOLUME 45-I",
            "year": 2009,
            "period": "2009",
            "url": "https://censusindia.gov.in/nada/index.php/catalog/42692",
        }
    ]

    with caplog.at_level(logging.WARNING):
        # Call 1 (e.g. from APIScraper)
        res1 = rank_and_select_latest_candidate(candidates, publication_variant="National")
        # Call 2 (e.g. from fallback HTMLScraper in same check attempt)
        res2 = rank_and_select_latest_candidate(candidates, publication_variant="National")

    assert res1 is None
    assert res2 is None
    warning_records = [r for r in caplog.records if "Configured publication_variant 'National' not found" in r.message]
    assert len(warning_records) == 1, f"Expected 1 warning record, found {len(warning_records)}"


# ---------------------------------------------------------------------------
# Test 3: Do NOT Select Older Edition When Variant is Missing for Latest
# ---------------------------------------------------------------------------

def test_03_do_not_select_older_edition_when_variant_missing():
    """3. If latest edition 2009 lacks variant, do NOT select older edition (e.g. 2008) having the variant."""
    candidates = [
        {
            "title": "SRS Bulletin 2009 General",
            "year": 2009,
            "period": "2009",
            "url": "https://source.gov.in/2009_gen.pdf",
            "document_url": "https://source.gov.in/2009_gen.pdf",
        },
        {
            "title": "SRS Bulletin 2008 National Edition",
            "year": 2008,
            "period": "2008",
            "url": "https://source.gov.in/2008_nat.pdf",
            "document_url": "https://source.gov.in/2008_nat.pdf",
        },
    ]

    selected = rank_and_select_latest_candidate(
        candidates,
        publication_target="SRS Bulletin",
        publication_variant="National",
    )

    # Must return None (do not fallback to 2008)
    assert selected is None


# ---------------------------------------------------------------------------
# Test 4: Generic HTML Table Column Variant Association
# ---------------------------------------------------------------------------

def test_04_generic_html_table_column_variant_association():
    """4. Generic HTML table with column headers associates Edition -> Variant -> Resource."""
    html_content = """
    <html>
      <body>
        <div id="content">
          <h1>Vital Statistics Reports</h1>
          <table>
            <thead>
              <tr>
                <th>Edition</th>
                <th>National Report</th>
                <th>State-wise Report</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td>SRS Bulletin 2009</td>
                <td><a href="/docs/srs_2009_national.pdf">PDF</a></td>
                <td><a href="/docs/srs_2009_state.pdf">PDF</a></td>
              </tr>
              <tr>
                <td>SRS Bulletin 2008</td>
                <td><a href="/docs/srs_2008_national.pdf">PDF</a></td>
                <td><a href="/docs/srs_2008_state.pdf">PDF</a></td>
              </tr>
            </tbody>
          </table>
        </div>
      </body>
    </html>
    """
    soup = BeautifulSoup(html_content, "html.parser")
    strategy = GenericHTMLStrategy()
    cands = strategy.extract_candidates(soup, "https://censusindia.gov.in/reports")

    assert len(cands) == 4
    # Check that National Report for 2009 is associated
    c_2009_nat = next((c for c in cands if "2009" in c["title"] and "national" in c["title"].lower()), None)
    assert c_2009_nat is not None
    assert c_2009_nat["variant"] == "National Report"
    assert "srs_2009_national.pdf" in c_2009_nat["url"]

    # Test rank_and_select_latest_candidate selects 2009 National
    selected = rank_and_select_latest_candidate(cands, publication_variant="National")
    assert selected is not None
    assert "2009" in selected["title"]
    assert "srs_2009_national.pdf" in selected["document_url"]


# ---------------------------------------------------------------------------
# Test 5: Generic Multi-Resource API Variant Association
# ---------------------------------------------------------------------------

def test_05_generic_multi_resource_api_variant_association():
    """5. API response with multiple resources associates Edition -> Variant -> Resource."""
    api_json = {
        "result": {
            "rows": [
                {
                    "id": "42692",
                    "title": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2009 VOLUME 45-I",
                    "url": "https://censusindia.gov.in/nada/index.php/catalog/42692",
                    "resources": [
                        {
                            "resource_id": "101",
                            "title": "National Summary Bulletin",
                            "link": "https://censusindia.gov.in/download/101/SRS_2009_National.pdf",
                            "ext": "pdf",
                        },
                        {
                            "resource_id": "102",
                            "title": "State Tables Bulletin",
                            "link": "https://censusindia.gov.in/download/102/SRS_2009_State.pdf",
                            "ext": "pdf",
                        },
                    ],
                }
            ]
        }
    }

    src = Source(
        source_name="Census Data Source",
        source_url="https://censusindia.gov.in/nada/api/search",
        publication_type=PublicationType.API,
    )
    tbl = HBSTable(
        table_number="002",
        table_name="State-wise Birth Rate",
        publication_target="SRS-BULLETIN",
        publication_variant="National",
        source=src,
    )

    scraper = APIScraper(src, hbs_table=tbl)
    raw_bytes = json.dumps(api_json).encode("utf-8")

    pdf_bytes = b"%PDF-1.4 Mock National 2009 PDF"
    with patch.object(scraper, "safe_request", return_value=_mock_response("https://censusindia.gov.in/download/101/SRS_2009_National.pdf", pdf_bytes, 200, "application/pdf")):
        meta = scraper.extract_metadata(raw_bytes)

    assert meta.publication_title is not None
    assert "National" in meta.publication_title
    assert "SRS_2009_National.pdf" in meta.document_url
    assert meta.file_hash is not None


# ---------------------------------------------------------------------------
# Test 6: VARIANT_NOT_FOUND Diagnostic Remarks in Scrapers
# ---------------------------------------------------------------------------

def test_06_variant_not_found_diagnostic_remarks_in_scrapers():
    """6. When variant genuinely does not exist, scrapers set VARIANT_NOT_FOUND in metadata.remarks."""
    api_json = {
        "result": {
            "rows": [
                {
                    "id": "42692",
                    "title": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2009 VOLUME 45-I",
                    "url": "https://censusindia.gov.in/nada/index.php/catalog/42692",
                    "resources": [
                        {
                            "resource_id": "102",
                            "title": "State Tables Bulletin",
                            "link": "https://censusindia.gov.in/download/102/SRS_2009_State.pdf",
                            "ext": "pdf",
                        }
                    ],
                }
            ]
        }
    }

    src = Source(
        source_name="Census Data Source",
        source_url="https://censusindia.gov.in/nada/api/search",
        publication_type=PublicationType.API,
    )
    tbl = HBSTable(
        table_number="002",
        table_name="State-wise Birth Rate",
        publication_target="SRS-BULLETIN",
        publication_variant="National",
        source=src,
    )

    scraper = APIScraper(src, hbs_table=tbl)
    raw_bytes = json.dumps(api_json).encode("utf-8")
    meta = scraper.extract_metadata(raw_bytes)

    assert meta.publication_title is None
    assert meta.file_hash is None
    assert "VARIANT_NOT_FOUND" in (meta.remarks or "")
    assert "National" in (meta.remarks or "")


# ---------------------------------------------------------------------------
# PHASE 12 Required Scenarios (TEST A through TEST H)
# ---------------------------------------------------------------------------

def test_scenario_a_edition_has_national_and_state():
    """TEST A: Edition has National + State -> National selected."""
    candidates = [
        {
            "title": "Vital Statistics 2009 - National",
            "year": 2009,
            "period": "2009",
            "variant": "National",
            "url": "https://source.gov.in/2009_nat.pdf",
            "document_url": "https://source.gov.in/2009_nat.pdf",
        },
        {
            "title": "Vital Statistics 2009 - State",
            "year": 2009,
            "period": "2009",
            "variant": "State",
            "url": "https://source.gov.in/2009_state.pdf",
            "document_url": "https://source.gov.in/2009_state.pdf",
        },
    ]
    selected = rank_and_select_latest_candidate(candidates, publication_variant="National")
    assert selected is not None
    assert "National" in selected["title"]
    assert selected["document_url"] == "https://source.gov.in/2009_nat.pdf"


def test_scenario_b_edition_has_no_national():
    """TEST B: Edition has no National -> VARIANT_NOT_FOUND (returns None, does not claim success)."""
    candidates = [
        {
            "title": "Vital Statistics 2009 Report",
            "year": 2009,
            "period": "2009",
            "url": "https://source.gov.in/2009.pdf",
            "document_url": "https://source.gov.in/2009.pdf",
        }
    ]
    selected = rank_and_select_latest_candidate(candidates, publication_variant="National")
    assert selected is None


def test_scenario_c_national_exists_elsewhere_in_another_edition():
    """TEST C: National exists elsewhere but belongs to another edition -> must NOT select it."""
    candidates = [
        {
            "title": "Vital Statistics 2009 General",
            "year": 2009,
            "period": "2009",
            "variant": None,
            "url": "https://source.gov.in/2009.pdf",
            "document_url": "https://source.gov.in/2009.pdf",
        },
        {
            "title": "Vital Statistics 2005 - National",
            "year": 2005,
            "period": "2005",
            "variant": "National",
            "url": "https://source.gov.in/2005_nat.pdf",
            "document_url": "https://source.gov.in/2005_nat.pdf",
        },
    ]
    selected = rank_and_select_latest_candidate(candidates, publication_variant="National")
    assert selected is None


def test_scenario_d_national_in_nested_download_link():
    """TEST D: National appears in a nested card / download link -> correctly associated."""
    html_doc = """
    <html>
      <body>
        <div class="card">
          <h3>Health Indicators 2009</h3>
          <div class="downloads">
            <a href="/data/nat_2009.pdf" title="National Summary">Download PDF</a>
            <a href="/data/state_2009.pdf" title="State Summary">Download PDF</a>
          </div>
        </div>
      </body>
    </html>
    """
    soup = BeautifulSoup(html_doc, "html.parser")
    strategy = GenericHTMLStrategy()
    cands = strategy.extract_candidates(soup, "https://mohfw.gov.in/reports")

    selected = rank_and_select_latest_candidate(cands, publication_variant="National")
    assert selected is not None
    assert "2009" in selected["title"]
    assert "nat_2009.pdf" in selected["document_url"]


def test_scenario_e_variant_embedded_in_href_file_name():
    """TEST E: Variant embedded in href/file name -> correctly associated when configured generically."""
    candidates = [
        {
            "title": "Annual Survey 2009",
            "year": 2009,
            "period": "2009",
            "url": "https://data.gov.in/files/annual_survey_2009_national.pdf",
            "document_url": "https://data.gov.in/files/annual_survey_2009_national.pdf",
            "file_name": "annual_survey_2009_national.pdf",
        },
        {
            "title": "Annual Survey 2009",
            "year": 2009,
            "period": "2009",
            "url": "https://data.gov.in/files/annual_survey_2009_state.pdf",
            "document_url": "https://data.gov.in/files/annual_survey_2009_state.pdf",
            "file_name": "annual_survey_2009_state.pdf",
        },
    ]
    selected = rank_and_select_latest_candidate(candidates, publication_variant="National")
    assert selected is not None
    assert "annual_survey_2009_national.pdf" in selected["document_url"]


def test_scenario_f_no_variant_configured():
    """TEST F: No variant configured -> select latest edition without variant filtering."""
    candidates = [
        {
            "title": "Annual Survey 2009",
            "year": 2009,
            "period": "2009",
            "url": "https://data.gov.in/files/2009.pdf",
            "document_url": "https://data.gov.in/files/2009.pdf",
        },
        {
            "title": "Annual Survey 2008",
            "year": 2008,
            "period": "2008",
            "url": "https://data.gov.in/files/2008.pdf",
            "document_url": "https://data.gov.in/files/2008.pdf",
        },
    ]
    selected = rank_and_select_latest_candidate(candidates, publication_variant=None)
    assert selected is not None
    assert selected["year"] == 2009


def test_scenario_g_latest_edition_lacks_variant_older_has_it():
    """TEST G: Latest edition lacks variant but older edition has it -> VARIANT_NOT_FOUND, do not fall back."""
    candidates = [
        {
            "title": "SRS Bulletin 2009",
            "year": 2009,
            "period": "2009",
            "url": "https://census.gov.in/2009.pdf",
            "document_url": "https://census.gov.in/2009.pdf",
        },
        {
            "title": "SRS Bulletin 2008 National",
            "year": 2008,
            "period": "2008",
            "url": "https://census.gov.in/2008_nat.pdf",
            "document_url": "https://census.gov.in/2008_nat.pdf",
            "variant": "National",
        },
    ]
    selected = rank_and_select_latest_candidate(candidates, publication_variant="National")
    assert selected is None


def test_scenario_h_multiple_tables_using_same_site_table_specific():
    """TEST H: Multiple tables using same site -> variant selection remains table-specific."""
    candidates = [
        {
            "title": "Education Statistics 2009 - National Summary",
            "year": 2009,
            "period": "2009",
            "variant": "National",
            "url": "https://education.gov.in/2009_nat.pdf",
            "document_url": "https://education.gov.in/2009_nat.pdf",
        },
        {
            "title": "Education Statistics 2009 - State-wise Tables",
            "year": 2009,
            "period": "2009",
            "variant": "State-wise",
            "url": "https://education.gov.in/2009_state.pdf",
            "document_url": "https://education.gov.in/2009_state.pdf",
        },
    ]
    sel_tbl1 = rank_and_select_latest_candidate(candidates, publication_variant="National")
    sel_tbl2 = rank_and_select_latest_candidate(candidates, publication_variant="State-wise")

    assert sel_tbl1 is not None
    assert "2009_nat.pdf" in sel_tbl1["document_url"]
    assert sel_tbl2 is not None
    assert "2009_state.pdf" in sel_tbl2["document_url"]
    assert sel_tbl1["document_url"] != sel_tbl2["document_url"]

