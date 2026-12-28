"""Source-specific discovery adapters package and registry."""

from __future__ import annotations

import logging
from typing import Any, List, Optional, Type

from urllib.parse import urlparse

from database.models import Source
from scrapers.adapters.base_adapter import (
    BaseDiscoveryAdapter,
    DiscoveryDiagnostics,
    DiscoveryResult,
)
from scrapers.adapters.cea_adapter import CEADiscoveryAdapter
from scrapers.adapters.census_adapter import CensusDiscoveryAdapter
from scrapers.adapters.dfpd_adapter import DFPDReportsAdapter
from scrapers.adapters.morth_adapter import MoRTHDiscoveryAdapter
from scrapers.adapters.mospi_adapter import MOSPIDiscoveryAdapter
from scrapers.adapters.pmgsy_adapter import PMGSYDashboardAdapter
from scrapers.adapters.report_viewer_adapter import (
    InteractiveReportViewerAdapter,
    ReportViewerExportHelper,
)
from scrapers.adapters.sdg_adapter import SDGIndiaIndexAdapter
from scrapers.adapters.udise_adapter import UDISEDiscoveryAdapter
from scrapers.adapters.upag_adapter import UPAgDiscoveryAdapter
from scrapers.http_client import ProductionHTTPClient

logger = logging.getLogger(__name__)

# Default registered discovery adapters
_ADAPTER_REGISTRY: List[Type[BaseDiscoveryAdapter]] = [
    PMGSYDashboardAdapter,
    SDGIndiaIndexAdapter,
    DFPDReportsAdapter,
    CEADiscoveryAdapter,
    MoRTHDiscoveryAdapter,
    UPAgDiscoveryAdapter,
    MOSPIDiscoveryAdapter,
    CensusDiscoveryAdapter,
    UDISEDiscoveryAdapter,
    InteractiveReportViewerAdapter,
]


def register_adapter(adapter_cls: Type[BaseDiscoveryAdapter]) -> None:
    """Register a new discovery adapter class."""
    if adapter_cls not in _ADAPTER_REGISTRY:
        _ADAPTER_REGISTRY.append(adapter_cls)
        logger.debug("Registered discovery adapter: %s", adapter_cls.__name__)


def get_discovery_adapter(
    source: Source,
    hbs_table: Optional[Any] = None,
    target_url: Optional[str] = None,
    http_client: Optional[ProductionHTTPClient] = None,
    **kwargs: Any,
) -> Optional[BaseDiscoveryAdapter]:
    """Resolve and instantiate a discovery adapter if available for the given source or URL."""
    url = target_url or getattr(hbs_table, "monitoring_endpoint_url", None) or getattr(source, "source_url", "")
    # Prefer exact URL match first so misnamed parent Source records (e.g. UDISE+ pointing to upag.gov.in) do not shadow URL-matched adapters
    for adapter_cls in _ADAPTER_REGISTRY:
        if url and adapter_cls.can_handle(url):
            return adapter_cls(
                source=source,
                hbs_table=hbs_table,
                target_url=url,
                http_client=http_client,
                **kwargs,
            )
    target_host = urlparse(url).netloc.lower() if url else ""
    source_host = urlparse(getattr(source, "source_url", "") or "").netloc.lower()
    same_host_as_source = not target_host or not source_host or (target_host == source_host)

    for adapter_cls in _ADAPTER_REGISTRY:
        if (hbs_table and adapter_cls.can_handle(hbs_table)) or (
            same_host_as_source and adapter_cls.can_handle(source)
        ):
            return adapter_cls(
                source=source,
                hbs_table=hbs_table,
                target_url=url,
                http_client=http_client,
                **kwargs,
            )
    return None


__all__ = [
    "BaseDiscoveryAdapter",
    "DiscoveryDiagnostics",
    "DiscoveryResult",
    "CEADiscoveryAdapter",
    "MoRTHDiscoveryAdapter",
    "MOSPIDiscoveryAdapter",
    "PMGSYDashboardAdapter",
    "SDGIndiaIndexAdapter",
    "CensusDiscoveryAdapter",
    "UDISEDiscoveryAdapter",
    "UPAgDiscoveryAdapter",
    "InteractiveReportViewerAdapter",
    "ReportViewerExportHelper",
    "get_discovery_adapter",
    "register_adapter",
]
