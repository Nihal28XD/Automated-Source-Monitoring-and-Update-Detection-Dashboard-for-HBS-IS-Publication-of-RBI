"""Tests for English-First Language Selection Mechanism.

Validates all 14 architectural requirements:
1. Deterministic language detection (HTML lang, meta, URL, selectors, script heuristics).
2. English selector discovery (links, buttons, dropdowns, forms, URL patterns).
3. Post-switch verification (confirming English actually active).
4. Safe failure handling (LANGUAGE_SWITCH_FAILED, diagnostics, baseline preservation).
5. API-only targets bypass website language switching entirely.
6. Table-level isolation & session isolation (no cookie leakage across domains).
7. Dynamic target detection pipeline runs AFTER successful language switch.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch
import pytest
from bs4 import BeautifulSoup
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringStatus,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.http_client import ProductionHTTPClient
from scrapers.language_resolver import (
    EnglishSwitchAction,
    LanguageDetectionResult,
    LanguageResolutionResult,
    LanguageResolver,
    resolve_to_english,
)
from scrapers.publication_listing_scraper import PublicationListingScraper
from scrapers.source_access import SourceAccessManager, resolve_acquisition_plan
from services.monitor_service import MonitorService


# ---------------------------------------------------------------------------
# FIXTURES
# ---------------------------------------------------------------------------

@pytest.fixture
def in_memory_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def mock_http_client():
    client = MagicMock(spec=ProductionHTTPClient)
    client.session = MagicMock()
    return client


# ---------------------------------------------------------------------------
# UNIT TESTS: DETECTION & SELECTOR DISCOVERY
# ---------------------------------------------------------------------------

def test_detect_language_html_lang_attribute():
    resolver = LanguageResolver()
    
    html_en = "<html lang='en'><body><h1>Hello</h1></body></html>"
    soup_en = BeautifulSoup(html_en, "html.parser")
    res_en = resolver.detect_language(content=html_en, url="https://example.gov.in/", soup=soup_en)
    assert res_en.language == "en"
    assert res_en.is_english is True

    html_hi = "<html lang='hi'><body><h1>नमस्ते</h1></body></html>"
    soup_hi = BeautifulSoup(html_hi, "html.parser")
    res_hi = resolver.detect_language(content=html_hi, url="https://example.gov.in/", soup=soup_hi)
    assert res_hi.language == "hi"
    assert res_hi.is_english is False


def test_detect_language_meta_content_language():
    resolver = LanguageResolver()
    html = "<html><head><meta http-equiv='content-language' content='hi'></head><body>Test</body></html>"
    soup = BeautifulSoup(html, "html.parser")
    res = resolver.detect_language(content=html, url="https://example.gov.in/", soup=soup)
    assert res.language == "hi"
    assert res.method == "meta_tag"


def test_detect_language_url_indicator():
    resolver = LanguageResolver()
    html = "<html><body>Generic content</body></html>"
    soup = BeautifulSoup(html, "html.parser")
    
    res_hi = resolver.detect_language(content=html, url="https://example.gov.in/hi/bulletin", soup=soup)
    assert res_hi.language == "hi"
    assert res_hi.method == "url_path"

    res_q = resolver.detect_language(content=html, url="https://example.gov.in/reports?lang=hi", soup=soup)
    assert res_q.language == "hi"
    assert res_q.method == "url_query"

    res_en = resolver.detect_language(content=html, url="https://example.gov.in/english/bulletin", soup=soup)
    assert res_en.language == "en"


def test_detect_language_devanagari_heuristics():
    resolver = LanguageResolver()
    hindi_text = "<html><body><h1>खाद्य एवं सार्वजनिक वितरण विभाग</h1><p>मासिक बुलेटिन और रिपोर्ट</p></body></html>"
    soup = BeautifulSoup(hindi_text, "html.parser")
    res = resolver.detect_language(content=hindi_text, url="https://example.gov.in/bulletin", soup=soup)
    assert res.language == "hi"
    assert res.method in ("devanagari_heuristics", "script_detection")


def test_find_english_selector_link():
    resolver = LanguageResolver()
    html = """
    <html lang="hi">
      <body>
        <div class="lang-bar">
          <a href="/en/reports" class="lang-btn" title="English Version">English</a>
        </div>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    action = resolver.find_english_selector(content=html, current_url="https://example.gov.in/hi/reports", soup=soup)
    assert action is not None
    assert action.action_type == "GET"
    assert action.target_url == "https://example.gov.in/en/reports"


def test_find_english_selector_dropdown():
    resolver = LanguageResolver()
    html = """
    <html lang="hi">
      <body>
        <form action="/set-lang" method="POST">
          <select name="locale">
            <option value="hi" selected>हिंदी</option>
            <option value="en">English</option>
          </select>
        </form>
      </body>
    </html>
    """
    soup = BeautifulSoup(html, "html.parser")
    action = resolver.find_english_selector(content=html, current_url="https://example.gov.in/reports", soup=soup)
    assert action is not None
    assert action.action_type == "POST"
    assert action.target_url == "https://example.gov.in/set-lang"
    assert action.data == {"locale": "en"}


# ---------------------------------------------------------------------------
# SCENARIO 1: Website already in English
# ---------------------------------------------------------------------------

def test_01_website_already_in_english_no_switch():
    resolver = LanguageResolver()
    client = MagicMock(spec=ProductionHTTPClient)
    
    url = "https://dfpd.gov.in/en/bulletin"
    content = b"<html lang='en'><body><h1>Food Grain Bulletin</h1></body></html>"
    
    result = resolver.resolve_to_english(url, initial_content=content, http_client=client)
    
    assert result.success is True
    assert result.status == "ENGLISH"
    assert result.language_status == "ENGLISH"
    assert result.switch_attempted is False
    assert result.detected_language == "en"
    assert result.resolved_url == url
    assert result.content == content
    client.get.assert_not_called()
    client.post.assert_not_called()


# ---------------------------------------------------------------------------
# SCENARIO 2: Website in Hindi with English link -> switches & verifies
# ---------------------------------------------------------------------------

def test_02_website_in_hindi_switches_via_link_and_verifies():
    resolver = LanguageResolver()
    client = MagicMock(spec=ProductionHTTPClient)
    
    hindi_url = "https://dfpd.gov.in/hi/bulletin"
    hindi_content = """
    <html lang="hi">
      <body>
        <div class="header">
          <a href="https://dfpd.gov.in/en/bulletin">English</a>
        </div>
        <h1>खाद्य बुलेटिन</h1>
      </body>
    </html>
    """.encode("utf-8")
    
    english_url = "https://dfpd.gov.in/en/bulletin"
    english_content = b"""
    <html lang="en">
      <body>
        <div class="header">
          <a href="https://dfpd.gov.in/hi/bulletin">Hindi</a>
        </div>
        <h1>Food Grain Bulletin</h1>
      </body>
    </html>
    """
    
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.content = english_content
    mock_resp.text = english_content.decode("utf-8")
    mock_resp.url = english_url
    client.get.return_value = mock_resp
    
    result = resolver.resolve_to_english(hindi_url, initial_content=hindi_content, http_client=client)
    
    assert result.success is True
    assert result.language_status == "ENGLISH"
    assert result.switch_attempted is True
    assert result.detected_language == "hi"
    assert result.resolved_url == english_url
    assert b"Food Grain Bulletin" in result.content
    client.get.assert_called_once_with(english_url, params=None, timeout=None)


# ---------------------------------------------------------------------------
# SCENARIO 3: Website in Hindi with dropdown -> switches & verifies
# ---------------------------------------------------------------------------

def test_03_website_in_hindi_switches_via_dropdown_and_verifies():
    resolver = LanguageResolver()
    client = MagicMock(spec=ProductionHTTPClient)
    
    hindi_url = "https://example.gov.in/portal"
    hindi_content = """
    <html lang="hi">
      <body>
        <form action="/select-language" method="POST">
          <select name="lang">
            <option value="hi" selected>Hindi</option>
            <option value="en">English</option>
          </select>
        </form>
        <h1>सरकारी पोर्टल</h1>
      </body>
    </html>
    """.encode("utf-8")
    
    english_content = b"""
    <html lang="en">
      <body>
        <h1>Government Portal - English</h1>
      </body>
    </html>
    """
    
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.content = english_content
    mock_resp.text = english_content.decode("utf-8")
    mock_resp.url = "https://example.gov.in/select-language"
    client.post.return_value = mock_resp
    
    result = resolver.resolve_to_english(hindi_url, initial_content=hindi_content, http_client=client)
    
    assert result.success is True
    assert result.language_status == "ENGLISH"
    assert result.switch_attempted is True
    assert result.detected_language == "hi"
    assert b"Government Portal - English" in result.content
    client.post.assert_called_once_with(
        "https://example.gov.in/select-language",
        data={"lang": "en"},
        timeout=None,
    )


# ---------------------------------------------------------------------------
# SCENARIO 4: English switch fails -> LANGUAGE_SWITCH_FAILED, baseline intact
# ---------------------------------------------------------------------------

def test_04_english_switch_fails_returns_structured_failure():
    resolver = LanguageResolver()
    client = MagicMock(spec=ProductionHTTPClient)
    
    hindi_url = "https://hindi-only.gov.in/bulletin"
    hindi_content = """
    <html lang="hi">
      <body>
        <h1>केवल हिंदी पोर्टल</h1>
        <p>No English version exists here</p>
      </body>
    </html>
    """.encode("utf-8")
    
    result = resolver.resolve_to_english(hindi_url, initial_content=hindi_content, http_client=client)
    
    assert result.success is False
    assert result.language_status == "LANGUAGE_SWITCH_FAILED"
    assert result.detected_language == "hi"
    assert result.diagnostics["failure_type"] == "LANGUAGE_SWITCH_FAILED"
    assert "No English language selector" in result.diagnostics["reason"]


def test_04b_switch_failed_preserves_baseline_in_monitor_service(in_memory_db):
    """When a table encounters LANGUAGE_SWITCH_FAILED, MonitorService stops extraction and preserves baseline hash."""
    session = in_memory_db
    
    source = Source(
        source_name="Gov Source",
        organization="Gov Org",
        source_url="https://gov.in/",
        publication_name="Test Grain Pub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    session.add(source)
    session.flush()
    
    table = HBSTable(
        table_number="099",
        table_name="Test Grain Report",
        source_id=source.id,
        monitoring_endpoint_url="https://gov.in/bulletin",
        access_method=AccessMethod.SCRAPER,
        publication_type=PublicationType.HTML,
        current_hash="baseline_sha256_unmodified",
        last_sha256="baseline_sha256_unmodified",
        active=True,
    )
    session.add(table)
    session.commit()
    
    monitor_svc = MonitorService(db_session=session)
    
    # Mock SourceAccessManager to return LANGUAGE_SWITCH_FAILED
    with patch("services.monitor_service.SourceAccessManager") as mock_sam_cls:
        mock_sam = MagicMock()
        mock_sam_cls.return_value = mock_sam
        
        mock_access_result = MagicMock()
        mock_access_result.success = False
        mock_access_result.is_language_switch_failed = True
        mock_access_result.error_message = "Language switch failed: No English selector"
        mock_access_result.language_status = "LANGUAGE_SWITCH_FAILED"
        mock_access_result.language_diagnostics = {
            "failure_type": "LANGUAGE_SWITCH_FAILED",
            "detected_language": "hi",
        }
        mock_sam.access_source.return_value = mock_access_result
        
        result = monitor_svc.monitor_hbs_table(table)
    
    # Verify structured failure
    assert result.status == MonitoringStatus.ERROR
    assert result.error_type == "LANGUAGE_SWITCH_FAILED"
    assert "LANGUAGE_SWITCH_FAILED" in result.error_message
    
    # Verify baseline SHA-256 hash was NOT altered or wiped out
    session.refresh(table)
    assert table.current_hash == "baseline_sha256_unmodified"
    assert table.last_sha256 == "baseline_sha256_unmodified"
    
    # Verify no bogus snapshot was created
    snapshots = session.query(PublicationSnapshot).filter_by(hbs_table_id=table.id).all()
    assert len(snapshots) == 0


# ---------------------------------------------------------------------------
# SCENARIO 5: API-only table: language resolver is NOT called
# ---------------------------------------------------------------------------

def test_05_api_only_table_does_not_call_language_resolver(in_memory_db):
    """Tables with configured API use the API path and do NOT invoke language resolution."""
    session = in_memory_db
    
    source = Source(
        source_name="UDISE Source",
        organization="UDISE+",
        source_url="https://udiseplus.gov.in/",
        publication_name="UDISE Pub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    session.add(source)
    session.flush()
    
    table = HBSTable(
        table_number="001",
        table_name="UDISE Report",
        source_id=source.id,
        monitoring_endpoint_url="https://udiseplus.gov.in/#/hi/page/publications",
        api_url="https://udiseplus.gov.in/api/v1/publications",
        access_method=AccessMethod.API,
        active=True,
    )
    session.add(table)
    session.commit()
    
    plan = resolve_acquisition_plan(table=table, source=source)
    assert plan.access_method == AccessMethod.API
    assert plan.primary_method == "API"
    
    sam = SourceAccessManager(db_session=session)
    
    with patch("scrapers.source_access.APIScraper") as mock_api_scraper_cls, \
         patch("scrapers.source_access.resolve_to_english") as mock_resolve_lang:
        
        mock_scraper = MagicMock()
        mock_api_scraper_cls.return_value = mock_scraper
        
        mock_metadata = MagicMock()
        mock_metadata.file_hash = "api_hash_123"
        mock_metadata.http_status = 200
        mock_metadata.publication_title = "UDISE GER"
        mock_metadata.document_url = "https://udiseplus.gov.in/doc.pdf"
        mock_metadata.raw_content = b'{"data": "api_result"}'
        
        mock_scraper.fetch.return_value = b'{"data": "api_result"}'
        mock_scraper.extract_metadata.return_value = mock_metadata
        mock_scraper.validate.return_value = True
        
        access_result = sam.access_source(table=table, source=source)
        
        assert access_result.success is True
        assert access_result.acquisition_method == "API"
        # Language resolver MUST NOT be called for API acquisitions
        mock_resolve_lang.assert_not_called()


# ---------------------------------------------------------------------------
# SCENARIO 6: Two different government sources: session isolation
# ---------------------------------------------------------------------------

def test_06_table_level_session_isolation(in_memory_db):
    """HTTP client instances and cookies are strictly isolated per table/source."""
    session = in_memory_db
    
    source_a = Source(
        source_name="Gov Dept A",
        organization="Dept A",
        source_url="https://dept-a.gov.in/",
        publication_name="Dept A Pub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    source_b = Source(
        source_name="Gov Dept B",
        organization="Dept B",
        source_url="https://dept-b.gov.in/",
        publication_name="Dept B Pub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    session.add_all([source_a, source_b])
    session.flush()
    
    table_a = HBSTable(
        table_number="001",
        table_name="Table A",
        source_id=source_a.id,
        monitoring_endpoint_url="https://dept-a.gov.in/bulletin",
        access_method=AccessMethod.SCRAPER,
        publication_type=PublicationType.HTML,
    )
    table_b = HBSTable(
        table_number="002",
        table_name="Table B",
        source_id=source_b.id,
        monitoring_endpoint_url="https://dept-b.gov.in/reports",
        access_method=AccessMethod.SCRAPER,
        publication_type=PublicationType.HTML,
    )
    session.add_all([table_a, table_b])
    session.commit()
    
    sam = SourceAccessManager(db_session=session)
    
    client_a = sam.get_http_client(table_a, source_a)
    client_b = sam.get_http_client(table_b, source_b)
    
    # Clients are distinct instances with isolated sessions
    assert client_a is not client_b
    assert client_a.session is not client_b.session
    
    # Cookies set on client_a do not bleed into client_b
    client_a.session.cookies.set("lang", "en", domain="dept-a.gov.in")
    assert "lang" not in client_b.session.cookies.get_dict(domain="dept-b.gov.in")


# ---------------------------------------------------------------------------
# SCENARIO 7: Dynamic publication detection after language switch
# ---------------------------------------------------------------------------

def test_07_dynamic_publication_detection_after_language_switch():
    """Validates that a Hindi page switches to English BEFORE publication detection."""
    hindi_listing_url = "https://dfpd.gov.in/hi/bulletin"
    hindi_html = """
    <html lang="hi">
      <head><title>खाद्य बुलेटिन</title></head>
      <body>
        <div class="lang-nav">
          <a href="https://dfpd.gov.in/en/bulletin" id="lang-en">English</a>
        </div>
        <table>
          <tr>
            <td>अगस्त 2026</td>
            <td><a href="/hi/bulletin_aug.pdf">डाउनलोड</a></td>
          </tr>
        </table>
      </body>
    </html>
    """.encode("utf-8")
    
    english_listing_url = "https://dfpd.gov.in/en/bulletin"
    english_html = b"""
    <html lang="en">
      <head><title>Food Grain Bulletin</title></head>
      <body>
        <div class="lang-nav">
          <a href="https://dfpd.gov.in/hi/bulletin">Hindi</a>
        </div>
        <table>
          <thead>
            <tr><th>Publication Date</th><th>Action</th></tr>
          </thead>
          <tbody>
            <tr>
              <td>August 2026</td>
              <td><a href="https://dfpd.gov.in/en/bulletin_aug_2026.pdf">Download PDF</a></td>
            </tr>
            <tr>
              <td>July 2026</td>
              <td><a href="https://dfpd.gov.in/en/bulletin_jul_2026.pdf">Download PDF</a></td>
            </tr>
          </tbody>
        </table>
      </body>
    </html>
    """
    
    source = Source(
        source_name="DFPD",
        organization="DFPD",
        source_url="https://dfpd.gov.in/",
        publication_name="Food Grain Bulletin",
        publication_type=PublicationType.PUBLICATION_LISTING,
        frequency=UpdateFrequency.MONTHLY,
    )
    
    pub_params = {
        "selectors": {
            "publication_date": "table tbody tr td:first-child",
            "document_link": "table tbody tr td:last-child a",
        },
        "identity_strategy": "publication_date",
        "retention": "KEEP_LATEST_ONLY",
    }
    
    table = HBSTable(
        table_number="010",
        table_name="Food Grain Table",
        source_id=1,
        monitoring_endpoint_url=hindi_listing_url,
        access_method=AccessMethod.PUBLICATION_LISTING,
        publication_type=PublicationType.PUBLICATION_LISTING,
        publication_parameters=json.dumps(pub_params),
        preferred_language="English",
        language_handling="AUTO",
    )
    
    client = MagicMock(spec=ProductionHTTPClient)
    
    # 1. Fetching English URL returns English HTML
    resp_en = MagicMock()
    resp_en.status_code = 200
    resp_en.content = english_html
    resp_en.text = english_html.decode("utf-8")
    resp_en.url = english_listing_url
    
    # 2. Fetching PDF document returns PDF bytes
    resp_pdf = MagicMock()
    resp_pdf.status_code = 200
    resp_pdf.content = b"%PDF-1.4 simulated pdf bulletin content"
    resp_pdf.text = ""
    resp_pdf.url = "https://dfpd.gov.in/en/bulletin_aug_2026.pdf"
    
    def side_effect_get(url, *args, **kwargs):
        if "bulletin_aug_2026.pdf" in url:
            return resp_pdf
        return resp_en
        
    client.get.side_effect = side_effect_get
    
    scraper = PublicationListingScraper(
        source=source,
        target_url=hindi_listing_url,
        hbs_table=table,
        http_client=client,
        preferred_language="English",
        language_handling="AUTO",
    )
    
    # Mock LanguageResolver to simulate switching hindi_html -> english_html
    mock_lang_res = LanguageResolutionResult(
        status="ENGLISH",
        detected_language="hi",
        requested_language="en",
        switched=True,
        resolved_url=english_listing_url,
        content=english_html,
    )
    
    with patch("scrapers.language_resolver.get_language_resolver") as mock_resolver_getter:
        mock_resolver = MagicMock()
        mock_resolver.resolve_to_english.return_value = mock_lang_res
        mock_resolver_getter.return_value = mock_resolver
        
        raw_pdf_bytes = scraper.fetch()
        
    assert raw_pdf_bytes == b"%PDF-1.4 simulated pdf bulletin content"
    assert scraper.selected_entry is not None
    assert scraper.selected_entry.document_url == "https://dfpd.gov.in/en/bulletin_aug_2026.pdf"
    assert scraper.selected_entry.period.raw_label == "August 2026"
    assert scraper.selected_entry.period.normalized == "2026-08"
    assert scraper.execution_status == "SUCCESS"
