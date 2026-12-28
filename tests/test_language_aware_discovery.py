"""Deterministic tests for Language-Aware Website Discovery.

Covers all 10 required scenarios using mocked pages and controlled fixtures:
1. Hindi page with a working English selector.
2. Hindi page with an English selector that fails.
3. Hindi page with no language selector.
4. English page with Hindi publication titles.
5. Bilingual page.
6. Pagination preserved after language switching.
7. Hindi publication candidate matching an English configured title.
8. Original artifact bytes and SHA-256 preserved.
9. Language-switch failure does not stop other acquisition methods.
10. Failed discovery never becomes NO_NEW_DATA.
"""

from __future__ import annotations

import hashlib
from unittest.mock import MagicMock, patch

import pytest

from database.models import (
    AccessMethod,
    DiscoveryStageStatus,
    HBSTable,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.discovery import PublicationFamilyMatcher
from scrapers.http_client import ProductionHTTPClient
from scrapers.language_resolver import (
    LanguageResolver,
    expand_multilingual_terms,
    normalize_origin_path_key,
    preserve_url_query_params,
    score_multilingual_match,
)
from scrapers.publication_listing_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.two_stage_discovery_orchestrator import TwoStageDiscoveryOrchestrator
from utils.security import classify_failure_category


class _FakeLocator:
    def __init__(self, *, visible: bool = True, on_click=None, on_select=None, count_val: int = 1):
        self._visible = visible
        self._on_click = on_click
        self._on_select = on_select
        self._count = count_val

    @property
    def first(self):
        return self

    def count(self):
        return self._count

    def is_visible(self):
        return self._visible

    def click(self, timeout=None):
        if self._on_click:
            self._on_click()

    def select_option(self, value=None, timeout=None):
        if self._on_select:
            self._on_select(value)


class _FakePlaywrightPage:
    """Minimal controllable Playwright Page stub for deterministic language tests."""

    def __init__(self, url: str, html: str, *, storage=None, cookies=None, on_goto=None, locators=None):
        self.url = url
        self._html = html
        self._storage = storage or {}
        self._cookies = cookies or []
        self._on_goto = on_goto
        self._locators = locators or {}
        self.goto_calls = []
        self.context = MagicMock()
        self.context.cookies.return_value = self._cookies

    def content(self):
        return self._html

    def set_state(self, url=None, html=None, storage=None):
        if url is not None:
            self.url = url
        if html is not None:
            self._html = html
        if storage is not None:
            self._storage = storage

    def evaluate(self, script):
        return dict(self._storage)

    def goto(self, target_url, timeout=None, wait_until=None):
        self.goto_calls.append(target_url)
        if self._on_goto:
            self._on_goto(self, target_url)

    def wait_for_load_state(self, state, timeout=None):
        return None

    def locator(self, selector):
        if selector in self._locators:
            return self._locators[selector]
        return _FakeLocator(visible=False, count_val=0)


# ---------------------------------------------------------------------------
# 1. Hindi page with a working English selector (ARIA combobox + HTTP link)
# ---------------------------------------------------------------------------

def test_01_hindi_page_with_working_english_selector():
    resolver = LanguageResolver()
    resolver.clear_preference_cache()

    hindi_html = """
    <html lang="hi">
      <head><title>कृषि सांख्यिकी पोर्टल</title></head>
      <body>
        <header>
          <nav>मुखपृष्ठ मंत्रालय सेवाएं दस्तावेज़ मीडिया</nav>
          <button role="combobox" aria-label="भाषा अनुवादक" aria-controls="bhashiniLanguageDropdown">भाषा</button>
          <ul id="bhashiniLanguageDropdown">
            <li role="option" data-value="en">English</li>
            <li role="option" data-value="hi">Hindi (हिन्दी)</li>
          </ul>
        </header>
        <table><tbody>
          <tr><td>एक नज़र में कृषि सांख्यिकी 2023</td></tr>
        </tbody></table>
      </body>
    </html>
    """
    english_html = """
    <html lang="en">
      <head><title>Agricultural Statistics Portal</title></head>
      <body>
        <header>
          <nav>Home Ministry Services Documents Media</nav>
        </header>
        <table><tbody>
          <tr><td>Agricultural Statistics at a Glance 2023</td></tr>
        </tbody></table>
      </body>
    </html>
    """

    url = "https://portal.gov.in/documents/statistics?page=2"
    page = _FakePlaywrightPage(url, hindi_html, storage={"preferredLanguage": "hi"})
    page._locators["[aria-controls='bhashiniLanguageDropdown']"] = _FakeLocator(visible=True)
    page._locators["#bhashiniLanguageDropdown [data-value='en']"] = _FakeLocator(
        visible=False,
        on_click=lambda: page.set_state(html=english_html, storage={"preferredLanguage": "en"}),
    )

    res = resolver.resolve_page_to_english(page, url=url)

    assert res.success is True
    assert res.detected_language == "hi"
    assert res.english_option_found is True
    assert res.switch_attempted is True
    assert res.english_verified is True
    assert res.pagination_preserved is True
    assert res.resolved_url == url
    assert res.diagnostics["english_option_found"] is True
    assert res.diagnostics["switch_attempted"] is True
    assert res.diagnostics["english_verified"] is True
    assert res.diagnostics["multilingual_fallback_used"] is False
    assert resolver.get_cached_preference(url) is not None
    # Origin+path scoped cache must not assume other paths share preference
    assert resolver.get_cached_preference("https://portal.gov.in/other/section") is None


# ---------------------------------------------------------------------------
# 2. Hindi page with an English selector that fails
# ---------------------------------------------------------------------------

def test_02_hindi_page_with_failing_english_selector():
    resolver = LanguageResolver()
    hindi_html = """
    <html lang="hi">
      <body>
        <nav>मुखपृष्ठ मंत्रालय सेवाएं दस्तावेज़</nav>
        <a href="https://portal.gov.in/broken-en">English</a>
        <table><tbody><tr><td>एक नज़र में कृषि सांख्यिकी 2023</td></tr></tbody></table>
      </body>
    </html>
    """
    client = MagicMock(spec=ProductionHTTPClient)
    resp = MagicMock()
    resp.status_code = 200
    resp.url = "https://portal.gov.in/broken-en"
    resp.content = hindi_html.encode("utf-8")
    client.get.return_value = resp

    res = resolver.resolve_to_english(
        "https://portal.gov.in/reports",
        initial_content=hindi_html.encode("utf-8"),
        http_client=client,
    )

    assert res.success is False
    assert res.status == "LANGUAGE_SWITCH_FAILED"
    assert res.english_option_found is True
    assert res.switch_attempted is True
    assert res.english_verified is False
    assert res.diagnostics["failure_type"] == "LANGUAGE_SWITCH_FAILED"
    assert classify_failure_category(res.status, res.error_message) == "LANGUAGE_SWITCH_FAILED"


# ---------------------------------------------------------------------------
# 3. Hindi page with no language selector (and NO blind URL guessing)
# ---------------------------------------------------------------------------

def test_03_hindi_page_with_no_selector_does_not_guess_urls():
    resolver = LanguageResolver()
    hindi_html = """
    <html lang="hi">
      <body>
        <nav>मुखपृष्ठ मंत्रालय सेवाएं दस्तावेज़</nav>
        <table><tbody><tr><td>एक नज़र में कृषि सांख्यिकी 2023</td></tr></tbody></table>
      </body>
    </html>
    """
    # Even though URL contains /hi/, resolver MUST NOT guess /en/ when no selector exists
    url = "https://portal.gov.in/hi/statistics?lang=hi&page=2"
    action = resolver.find_english_selector(hindi_html, current_url=url)
    assert action is None

    res = resolver.resolve_to_english(url, initial_content=hindi_html.encode("utf-8"))
    assert res.success is False
    assert res.status == "LANGUAGE_SWITCH_FAILED"
    assert res.english_option_found is False
    assert res.switch_attempted is False
    assert res.english_verified is False


# ---------------------------------------------------------------------------
# 4. English page with Hindi publication titles (multi-signal detection)
# ---------------------------------------------------------------------------

def test_04_english_nav_with_hindi_publication_titles():
    resolver = LanguageResolver()
    html = """
    <html lang="en">
      <body>
        <header><nav>Home Ministry Services Documents Publications Reports</nav></header>
        <table><tbody>
          <tr><td>एक नज़र में कृषि सांख्यिकी 2023</td></tr>
          <tr><td>वार्षिक आर्थिक रिपोर्ट एवं सर्वेक्षण 2022</td></tr>
        </tbody></table>
      </body>
    </html>
    """
    det = resolver.detect_language(html, url="https://portal.gov.in/documents")
    assert det.page_category == "EN_NAV_HI_TITLES"
    assert det.language == "hi"
    assert det.is_english is False
    assert det.signals["nav_script"]["dominant"] == "en"
    assert det.signals["listing_script"]["dominant"] == "hi"


def test_04b_hindi_nav_with_english_publication_titles():
    resolver = LanguageResolver()
    html = """
    <html lang="hi">
      <body>
        <header><nav>मुखपृष्ठ मंत्रालय सेवाएं दस्तावेज़ प्रकाशन रिपोर्टें</nav></header>
        <table><tbody>
          <tr><td>Agricultural Statistics at a Glance 2023</td></tr>
          <tr><td>Annual Economic Survey and Report 2022</td></tr>
        </tbody></table>
      </body>
    </html>
    """
    det = resolver.detect_language(html, url="https://portal.gov.in/documents")
    assert det.page_category == "HI_NAV_EN_TITLES"
    assert det.language == "hi"
    assert det.is_english is False
    assert det.signals["nav_script"]["dominant"] == "hi"
    assert det.signals["listing_script"]["dominant"] == "en"


# ---------------------------------------------------------------------------
# 5. Bilingual page detection
# ---------------------------------------------------------------------------

def test_05_bilingual_page_detected():
    resolver = LanguageResolver()
    html = """
    <html>
      <body>
        <header><nav>Home मुखपृष्ठ Documents दस्तावेज़ Reports रिपोर्टें</nav></header>
        <table><tbody>
          <tr><td>Agricultural Statistics at a Glance एक नज़र में कृषि सांख्यिकी 2023</td></tr>
        </tbody></table>
      </body>
    </html>
    """
    det = resolver.detect_language(html, url="https://portal.gov.in/reports")
    assert det.page_category == "BILINGUAL"
    assert det.language == "bilingual"
    assert det.is_english is False


# ---------------------------------------------------------------------------
# 6. Pagination preserved after language switching
# ---------------------------------------------------------------------------

def test_06_pagination_preserved_after_language_switch():
    resolver = LanguageResolver()
    orig_url = "https://agri.gov.in/documents/statistics/agriculture?page=2&category=annual"
    dropped_url = "https://agri.gov.in/documents/statistics/agriculture"
    merged, preserved = preserve_url_query_params(orig_url, dropped_url)
    assert preserved is True
    assert "page=2" in merged
    assert "category=annual" in merged

    # Through Playwright switch flow where clicking English redirects to same path without ?page=2
    hindi_html = """
    <html lang="hi">
      <body>
        <a href="https://agri.gov.in/documents/statistics/agriculture">English</a>
        <nav>मुखपृष्ठ मंत्रालय सेवाएं</nav>
        <table><tbody><tr><td>एक नज़र में कृषि सांख्यिकी 2023</td></tr></tbody></table>
      </body>
    </html>
    """
    english_html = """
    <html lang="en">
      <body>
        <nav>Home Ministry Services</nav>
        <table><tbody><tr><td>Agricultural Statistics at a Glance 2023</td></tr></tbody></table>
      </body>
    </html>
    """
    page = _FakePlaywrightPage(
        orig_url,
        hindi_html,
        on_goto=lambda p, u: p.set_state(url=u, html=english_html),
    )
    res = resolver.resolve_page_to_english(page, url=orig_url)
    assert res.success is True
    assert res.pagination_preserved is True
    assert "page=2" in res.resolved_url
    assert "category=annual" in res.resolved_url
    assert page.goto_calls and "page=2" in page.goto_calls[0]


# ---------------------------------------------------------------------------
# 7. Hindi publication candidate matching an English configured title
# ---------------------------------------------------------------------------

def test_07_hindi_candidate_matches_english_target_only_in_multilingual_fallback():
    target = "Agricultural Statistics at a Glance"
    cand_title = "एक नज़र में कृषि सांख्यिकी 2023"
    cand_url = "https://agri.gov.in/public/Documents/CWWGDATA/AgriculturalStatistics_2023.pdf"

    # Strict mode (default) still rejects Hindi candidate
    strict_res = PublicationFamilyMatcher.match_candidate(
        target, cand_title, cand_url, allow_multilingual_fallback=False
    )
    assert strict_res.is_match is False
    assert strict_res.match_type == "LANGUAGE_MISMATCH"

    # Multilingual fallback matches via Hindi equivalents (with nukta normalization)
    ml_res = PublicationFamilyMatcher.match_candidate(
        target, cand_title, cand_url, allow_multilingual_fallback=True
    )
    assert ml_res.is_match is True
    assert ml_res.match_type == "MULTILINGUAL_MATCH"
    assert ml_res.confidence_score >= 0.74
    assert ml_res.extracted_year == 2023

    # Unrelated Hindi report MUST NOT match even in multilingual fallback mode
    unrelated = PublicationFamilyMatcher.match_candidate(
        target, "वार्षिक स्वास्थ्य रिपोर्ट 2023", "https://agri.gov.in/health_2023.pdf", allow_multilingual_fallback=True
    )
    assert unrelated.is_match is False

    # Helper expands terms cleanly
    eqs = expand_multilingual_terms(target)
    assert any("कृषि सांख्यिकी" in e for e in eqs)
    ok, score, _ = score_multilingual_match(target, "एक नजर में कृषि सांख्यिकी 2024", "")
    assert ok is True and score >= 0.74


# ---------------------------------------------------------------------------
# 8. Original artifact bytes and SHA-256 preserved
# ---------------------------------------------------------------------------

def test_08_original_artifact_bytes_and_sha256_preserved():
    original_pdf_bytes = b"%PDF-1.4\n%original binary artifact content for agricultural stats\n%%EOF"
    expected_sha = hashlib.sha256(original_pdf_bytes).hexdigest()

    src = Source(
        source_name="Agri Source",
        organization="DAFW",
        source_url="https://agri.gov.in/",
        publication_name="Agricultural Statistics at a Glance",
        publication_type=PublicationType.PUBLICATION_LISTING,
        frequency=UpdateFrequency.ANNUAL,
    )
    tbl = HBSTable(
        table_number="901",
        table_name="Custom Internal Label Never Used For Matching",
        source_id=1,
        monitoring_endpoint_url="https://agri.gov.in/documents/statistics/agriculture?page=2",
        publication_target="Agricultural Statistics at a Glance",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.PUBLICATION_LISTING,
    )

    orch = TwoStageDiscoveryOrchestrator()
    s1_fail = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name="Agri Source",
            publication_url=tbl.monitoring_endpoint_url,
            http_status=200,
            remarks="LANGUAGE_SWITCH_FAILED: No English selector found",
        ),
        raw_content=None,
        access_method_used="SCRAPER",
        api_attempted=False,
        api_succeeded=False,
        error_message="LANGUAGE_SWITCH_FAILED: No English selector found",
        language_status="LANGUAGE_SWITCH_FAILED",
        language_diagnostics={
            "detected_language": "hi",
            "english_option_found": False,
            "switch_attempted": False,
            "english_verified": False,
            "multilingual_fallback_used": False,
        },
    )
    s2_success = {
        "success": True,
        "status": DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value,
        "selected_candidate": {"title": "एक नज़र में कृषि सांख्यिकी 2023", "format": "PDF"},
        "candidates": [{"title": "एक नज़र में कृषि सांख्यिकी 2023"}],
        "raw_content": original_pdf_bytes,
        "sha256": expected_sha,
        "file_size": len(original_pdf_bytes),
        "document_type": "PDF",
        "document_url": "https://agri.gov.in/public/stats_2023.pdf",
        "reporting_period": "2023",
        "publication_year": 2023,
        "language_diagnostics": {
            "detected_language": "hi",
            "english_option_found": False,
            "switch_attempted": False,
            "english_verified": False,
            "multilingual_fallback_used": True,
        },
        "diagnostics": [],
    }

    mock_sam = MagicMock()
    mock_sam.access_source.return_value = s1_fail
    with patch("services.two_stage_discovery_orchestrator.InteractiveBrowserManager") as mock_ibm_cls:
        mock_ibm_cls.get_instance.return_value.auto_discover_and_acquire.return_value = s2_success

        res = orch.execute_two_stage_discovery(tbl, src, None, mock_sam)

    assert res.stage_status == DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS
    assert res.access_result.raw_content == original_pdf_bytes
    assert res.sha256 == expected_sha
    assert res.access_result.metadata.file_hash == expected_sha
    assert res.access_result.metadata.raw_metadata["language_diagnostics"]["multilingual_fallback_used"] is True


# ---------------------------------------------------------------------------
# 9. Language-switch failure in Stage 1 does NOT stop Stage 2 acquisition
# ---------------------------------------------------------------------------

def test_09_language_switch_failure_does_not_stop_remaining_methods():
    src = Source(
        source_name="Gov Portal",
        organization="Gov",
        source_url="https://gov.in/",
        publication_name="Annual Report",
        publication_type=PublicationType.PUBLICATION_LISTING,
        frequency=UpdateFrequency.ANNUAL,
    )
    tbl = HBSTable(
        table_number="902",
        table_name="Report Table",
        source_id=1,
        monitoring_endpoint_url="https://gov.in/hi/reports",
        publication_target="Annual Report",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.PUBLICATION_LISTING,
    )
    orch = TwoStageDiscoveryOrchestrator()
    s1_lang_fail = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name="Gov Portal",
            publication_url=tbl.monitoring_endpoint_url,
            http_status=200,
            remarks="LANGUAGE_SWITCH_FAILED: Interactive browser required for ARIA selector",
        ),
        raw_content=None,
        access_method_used="SCRAPER",
        api_attempted=False,
        api_succeeded=False,
        error_message="LANGUAGE_SWITCH_FAILED: Interactive browser required for ARIA selector",
        language_status="LANGUAGE_SWITCH_FAILED",
    )

    is_failed, reason = orch.evaluate_stage1_failure(s1_lang_fail, tbl)
    assert is_failed is True
    assert "LANGUAGE_SWITCH_FAILED" in reason

    pdf_bytes = b"%PDF-1.4\nannual report\n%%EOF"
    mock_sam = MagicMock()
    mock_sam.access_source.return_value = s1_lang_fail
    with patch("services.two_stage_discovery_orchestrator.InteractiveBrowserManager") as mock_ibm_cls:
        mock_ibm_cls.get_instance.return_value.auto_discover_and_acquire.return_value = {
            "success": True,
            "status": DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value,
            "selected_candidate": {"title": "Annual Report 2024", "format": "PDF"},
            "candidates": [{"title": "Annual Report 2024"}],
            "raw_content": pdf_bytes,
            "sha256": hashlib.sha256(pdf_bytes).hexdigest(),
            "file_size": len(pdf_bytes),
            "document_type": "PDF",
            "document_url": "https://gov.in/annual_2024.pdf",
            "diagnostics": [],
        }
        res = orch.execute_two_stage_discovery(tbl, src, None, mock_sam)

    assert res.stage_status == DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS
    assert res.interactive_browser_status == "SUCCESS"
    mock_ibm_cls.get_instance.return_value.auto_discover_and_acquire.assert_called_once()


# ---------------------------------------------------------------------------
# 10. Failed discovery / language switch NEVER becomes NO_NEW_DATA
# ---------------------------------------------------------------------------

def test_10_failed_language_discovery_never_becomes_no_new_data():
    assert classify_failure_category("LANGUAGE_SWITCH_FAILED", "No selector found") == "LANGUAGE_SWITCH_FAILED"
    assert classify_failure_category("PUBLICATION_NOT_FOUND", "No entries found") == "PUBLICATION_NOT_FOUND"
    assert classify_failure_category("SOURCE_UNAVAILABLE", "HTTP 503") == "SOURCE_UNAVAILABLE"

    # Also verify normalize_origin_path_key scopes cache keys strictly by origin+path
    k1 = normalize_origin_path_key("https://agriwelfare.gov.in/documents/statistics/agriculture?page=2")
    k2 = normalize_origin_path_key("https://agriwelfare.gov.in/documents/statistics/agriculture?page=3")
    k3 = normalize_origin_path_key("https://agriwelfare.gov.in/documents/reports")
    assert k1 == k2
    assert k1 != k3

    # Failed two-stage run retains failure classification (never NO_NEW_DATA)
    src = Source(
        source_name="Hindi Only",
        organization="Gov",
        source_url="https://hindi-only.gov.in/",
        publication_name="Annual Report",
        publication_type=PublicationType.PUBLICATION_LISTING,
        frequency=UpdateFrequency.ANNUAL,
    )
    tbl = HBSTable(
        table_number="903",
        table_name="Hindi Table",
        source_id=1,
        monitoring_endpoint_url="https://hindi-only.gov.in/reports",
        publication_target="Annual Report",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.PUBLICATION_LISTING,
    )
    orch = TwoStageDiscoveryOrchestrator()
    s1_fail = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name="Hindi Only",
            publication_url=tbl.monitoring_endpoint_url,
            http_status=200,
            remarks="LANGUAGE_SWITCH_FAILED: No English selector found",
        ),
        raw_content=None,
        access_method_used="SCRAPER",
        api_attempted=False,
        api_succeeded=False,
        error_message="LANGUAGE_SWITCH_FAILED: No English selector found",
        language_status="LANGUAGE_SWITCH_FAILED",
    )
    mock_sam = MagicMock()
    mock_sam.access_source.return_value = s1_fail
    with patch("services.two_stage_discovery_orchestrator.InteractiveBrowserManager") as mock_ibm_cls:
        mock_ibm_cls.get_instance.return_value.auto_discover_and_acquire.return_value = {
            "success": False,
            "status": DiscoveryStageStatus.NO_RELEVANT_PUBLICATION.value,
            "failure_reason": "PUBLICATION_MATCH_FAILED",
            "error": "PUBLICATION_MATCH_FAILED: No matching publication found",
            "http_status": 200,
            "candidates": [],
            "rejected_candidates": [],
            "language_diagnostics": {
                "detected_language": "hi",
                "english_option_found": False,
                "switch_attempted": False,
                "english_verified": False,
                "multilingual_fallback_used": True,
            },
            "diagnostics": [],
        }
        res = orch.execute_two_stage_discovery(tbl, src, None, mock_sam)

    assert res.final_classification != MonitoringStatus.NO_NEW_DATA.value
    assert res.final_classification == "PUBLICATION_MATCH_FAILED"
    assert res.access_result.metadata.raw_metadata["language_diagnostics"]["detected_language"] == "hi"
    assert res.access_result.metadata.raw_metadata["language_diagnostics"]["multilingual_fallback_used"] is True
