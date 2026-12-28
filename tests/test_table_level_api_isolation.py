"""Tests for Task 1: Table-Level API Isolation and Source API Leakage Prevention.

Verifies:
1. Table with API configured uses table API.
2. Table with API empty uses scraper.
3. Table with API empty does NOT use Source.api_url.
4. Table with API empty does NOT use a global/default API.
5. Table 001 does not call Census SRS.
6. Editing Table 001 does not modify Source.api_url.
7. Table A cannot inherit API from Table B.
8. Shared Source cannot leak API configuration.
9. Missing monitoring endpoint produces CONFIGURATION_ERROR rather than silently using source.source_url.
10. Table 183 remains present because it is an intentional test table.
"""

from __future__ import annotations

import logging
from typing import Optional
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import AccessMethod, HBSTable, PublicationType, Source, UpdateFrequency
from scrapers.api_scraper import APIScraper
from scrapers.base_scraper import BaseScraper, PublicationMetadata
from scrapers.source_access import (
    AcquisitionPlan,
    SourceAccessManager,
    SourceAccessResult,
    resolve_acquisition_endpoint,
    resolve_acquisition_plan,
)
from services.comparison_service import ComparisonService
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorService
from utils.exceptions import ConfigurationError


class DummyScraper(BaseScraper):
    """Dummy scraper returning predetermined metadata without network requests."""

    def __init__(self, source: Source, **kwargs: object) -> None:
        super().__init__(source, **kwargs)

    def fetch(self) -> bytes:
        return b"<html><body><a href='/doc.pdf'>Doc</a></body></html>"

    def extract_metadata(self, raw_content: bytes) -> PublicationMetadata:
        return PublicationMetadata(
            source_name=self.source.source_name,
            publication_title="Test Publication",
            publication_url="https://source.gov.in/doc.pdf",
            document_url="https://source.gov.in/doc.pdf",
            file_hash="dummy_hash_12345",
            http_status=200,
        )

    def validate(self, metadata: PublicationMetadata) -> bool:
        return True


def test_01_table_with_api_configured_uses_table_api() -> None:
    """TEST 1: Table with API configured uses table API."""
    source = Source(
        source_name="UDISE+ Source",
        organization="UDISE+",
        source_url="https://udiseplus.gov.in/",
        api_url=None,
    )
    table = HBSTable(
        table_number="001",
        table_name="Gross Enrolment Ratio",
        monitoring_endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        api_url="https://udiseplus.gov.in/api/v1/ger",
    )

    plan = resolve_acquisition_plan(table=table, source=source)

    assert plan.acquisition_method == "API"
    assert plan.endpoint == "https://udiseplus.gov.in/api/v1/ger"
    assert plan.official_api_endpoint == "https://udiseplus.gov.in/api/v1/ger"
    assert plan.has_api_configured is True
    assert plan.should_attempt_api is True


def test_02_table_with_api_empty_uses_scraper() -> None:
    """TEST 2: Table with API empty uses scraper."""
    source = Source(
        source_name="UDISE+ Source",
        organization="UDISE+",
        source_url="https://udiseplus.gov.in/",
        api_url=None,
    )
    table = HBSTable(
        table_number="001",
        table_name="Gross Enrolment Ratio",
        monitoring_endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        api_url=None,
    )

    plan = resolve_acquisition_plan(table=table, source=source)

    assert plan.acquisition_method == "SCRAPER"
    assert plan.endpoint == "https://udiseplus.gov.in/#/en/page/publications"
    assert plan.scraper_target_url == "https://udiseplus.gov.in/#/en/page/publications"
    assert plan.official_api_endpoint is None
    assert plan.has_api_configured is False
    assert plan.should_attempt_api is False


def test_03_table_with_api_empty_does_not_use_source_api_url() -> None:
    """TEST 3: Table with API empty does NOT use Source.api_url."""
    source = Source(
        source_name="Contaminated Source",
        organization="UDISE+",
        source_url="https://udiseplus.gov.in/",
        api_url="https://censusindia.gov.in/nada/index.php/api/tables/srs",
    )
    table = HBSTable(
        table_number="001",
        table_name="Gross Enrolment Ratio",
        monitoring_endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        api_url=None,
    )

    plan = resolve_acquisition_plan(table=table, source=source)

    assert plan.acquisition_method == "SCRAPER"
    assert plan.official_api_endpoint is None
    assert plan.has_api_configured is False
    assert plan.should_attempt_api is False
    assert plan.endpoint != source.api_url
    assert plan.endpoint == "https://udiseplus.gov.in/#/en/page/publications"


def test_04_table_with_api_empty_does_not_use_global_or_default_api() -> None:
    """TEST 4: Table with API empty does NOT use a global/default API."""
    source = Source(
        source_name="Ministry of Education",
        organization="MoE",
        source_url="https://dsel.education.gov.in/",
        api_url=None,
    )
    table = HBSTable(
        table_number="002",
        table_name="Net Enrolment Ratio",
        monitoring_endpoint_url="https://dsel.education.gov.in/publications",
        api_url=None,
    )

    plan = resolve_acquisition_plan(table=table, source=source)

    assert plan.acquisition_method == "SCRAPER"
    assert plan.official_api_endpoint is None
    assert "census" not in (plan.endpoint or "").lower()
    assert "nada" not in (plan.endpoint or "").lower()
    assert "api" not in (plan.endpoint or "").lower()


def test_05_table_001_does_not_call_census_srs(caplog: pytest.LogCaptureFixture) -> None:
    """TEST 5: Table 001 does not call Census SRS."""
    source = Source(
        id=24,
        source_name="UDISE+ Data Source",
        organization="UDISE+",
        source_url="https://udiseplus.gov.in/",
        api_url="https://censusindia.gov.in/nada/index.php/api/tables/srs",
    )
    table_001 = HBSTable(
        id=1,
        table_number="001",
        table_name="State-wise Gross Enrolment Ratio",
        source_id=24,
        monitoring_endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        api_url=None,
    )

    plan = resolve_acquisition_plan(table=table_001, source=source)

    assert plan.acquisition_method == "SCRAPER"
    assert plan.official_api_endpoint is None
    assert plan.has_api_configured is False
    assert plan.should_attempt_api is False
    assert "census" not in (plan.endpoint or "").lower()

    manager = SourceAccessManager()
    dummy_scraper = DummyScraper(source=source, target_url=plan.scraper_target_url)

    with patch.object(manager.scraper_factory, "get_scraper", return_value=dummy_scraper), \
         patch("scrapers.api_scraper.APIScraper.fetch") as mock_api_fetch:
        res = manager.access_source(source, hbs_table=table_001)
        assert mock_api_fetch.call_count == 0

    assert res.access_method_used in ("HTML", "SCRAPER")
    assert res.api_attempted is False


def test_06_editing_table_001_does_not_modify_source_api_url(db_session: Session) -> None:
    """TEST 6: Editing Table 001 does not modify Source.api_url."""
    source = Source(
        source_name="UDISE+ Data Source",
        organization="UDISE+",
        source_url="https://udiseplus.gov.in/",
        api_url=None,
        publication_name="UDISE+ Publications",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)

    table_001 = HBSTable(
        table_number="001",
        table_name="State-wise Gross Enrolment Ratio",
        source_id=source.id,
        monitoring_endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        api_url=None,
        active=True,
    )
    db_session.add(table_001)
    db_session.commit()
    db_session.refresh(table_001)

    DashboardService.update_table_configuration(
        session=db_session,
        table_id=table_001.id,
        table_name="State-wise Gross Enrolment Ratio Updated",
        frequency="ANNUAL",
        access_method="AUTO",
        api_url="https://udiseplus.gov.in/api/v1/ger-endpoint",
        expected_release_month=0,
        expected_release_day=0,
        active=True,
    )

    DashboardService.update_source_url(
        session=db_session,
        source_id=source.id,
        source_url="https://udiseplus.gov.in/new-home",
        organization="UDISE+ National",
    )

    db_session.refresh(source)
    db_session.refresh(table_001)

    assert table_001.api_url == "https://udiseplus.gov.in/api/v1/ger-endpoint"
    assert source.api_url is None


def test_07_table_a_cannot_inherit_api_from_table_b() -> None:
    """TEST 7: Table A cannot inherit API from Table B."""
    source = Source(
        source_name="Shared Ministry",
        organization="MoSPI",
        source_url="https://mospi.gov.in/",
        api_url=None,
    )
    table_a = HBSTable(
        table_number="045",
        table_name="Table A With API",
        monitoring_endpoint_url="https://mospi.gov.in/tblA",
        api_url="https://mospi.gov.in/api/v1/tableA",
    )
    table_b = HBSTable(
        table_number="046",
        table_name="Table B Without API",
        monitoring_endpoint_url="https://mospi.gov.in/tblB",
        api_url=None,
    )

    plan_a = resolve_acquisition_plan(table=table_a, source=source)
    plan_b = resolve_acquisition_plan(table=table_b, source=source)

    assert plan_a.acquisition_method == "API"
    assert plan_a.endpoint == "https://mospi.gov.in/api/v1/tableA"

    assert plan_b.acquisition_method == "SCRAPER"
    assert plan_b.endpoint == "https://mospi.gov.in/tblB"
    assert plan_b.official_api_endpoint is None
    assert plan_b.endpoint != plan_a.endpoint


def test_08_shared_source_cannot_leak_api_configuration() -> None:
    """TEST 8: Shared Source cannot leak API configuration."""
    source = Source(
        source_name="MoSPI Central Source",
        organization="MoSPI",
        source_url="https://mospi.gov.in/",
        api_url="https://api.mospi.gov.in/central-api",
    )

    table_specific_api = HBSTable(
        table_number="050",
        table_name="Table 50 Specific API",
        monitoring_endpoint_url="https://mospi.gov.in/tbl50",
        api_url="https://mospi.gov.in/api/tbl50-specific",
    )
    table_no_api_1 = HBSTable(
        table_number="051",
        table_name="Table 51 No API",
        monitoring_endpoint_url="https://mospi.gov.in/tbl51",
        api_url=None,
    )
    table_no_api_2 = HBSTable(
        table_number="052",
        table_name="Table 52 No API",
        monitoring_endpoint_url="https://mospi.gov.in/tbl52",
        api_url=None,
    )

    plan_1 = resolve_acquisition_plan(table=table_specific_api, source=source)
    plan_2 = resolve_acquisition_plan(table=table_no_api_1, source=source)
    plan_3 = resolve_acquisition_plan(table=table_no_api_2, source=source)

    assert plan_1.acquisition_method == "API"
    assert plan_1.endpoint == "https://mospi.gov.in/api/tbl50-specific"

    assert plan_2.acquisition_method == "SCRAPER"
    assert plan_2.official_api_endpoint is None
    assert plan_2.endpoint == "https://mospi.gov.in/tbl51"

    assert plan_3.acquisition_method == "SCRAPER"
    assert plan_3.official_api_endpoint is None
    assert plan_3.endpoint == "https://mospi.gov.in/tbl52"


def test_09_missing_monitoring_endpoint_produces_configuration_error() -> None:
    """TEST 9: Missing monitoring endpoint produces CONFIGURATION_ERROR rather than silently using source.source_url."""
    source = Source(
        source_name="Fallback Organization",
        organization="Fallback Org",
        source_url="https://fallback.gov.in/portal-home",
        api_url=None,
    )
    table_without_endpoint = HBSTable(
        table_number="099",
        table_name="Table Missing Monitoring Endpoint",
        monitoring_endpoint_url=None,
        api_url=None,
    )

    plan = resolve_acquisition_plan(table=table_without_endpoint, source=source)

    assert plan.acquisition_method == "CONFIGURATION_ERROR"
    assert plan.endpoint is None
    assert plan.scraper_target_url == ""
    assert plan.endpoint != source.source_url
    assert "CONFIGURATION_ERROR" in (plan.error_message or "")

    manager = SourceAccessManager()
    with pytest.raises(ConfigurationError) as exc_info:
        manager.access_source(source=source, hbs_table=table_without_endpoint)

    assert "Missing monitoring endpoint URL" in str(exc_info.value)


def test_10_table_183_remains_present_as_test_table() -> None:
    """TEST 10: Table 183 remains present because it is an intentional test table."""
    from database.database import session_scope

    with session_scope() as session:
        table_183 = session.scalar(select(HBSTable).where(HBSTable.table_number == "183"))
        assert table_183 is not None, "Table 183 must remain present in database as intentional test table"
        assert table_183.table_number == "183"
        assert table_183.active is True
