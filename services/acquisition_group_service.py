"""Acquisition Group Service for same-request grouping and schedule reconciliation.

This service:
1. Groups HBS tables that share identical HTTP acquisition requests.
2. Differentiates tables that have different endpoints, query params, methods, or POST bodies.
3. Reconciles daily scheduled execution times so that tables in the same acquisition group
   share one acquisition execution inside 08:00–20:00 IST.
4. Manages run-scoped acquisition caching across tables.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from scrapers.acquisition_group import (
    AcquisitionRequestKey,
    AcquisitionResponse,
    AcquisitionResponseCache,
    canonicalize_body,
    canonicalize_headers,
    canonicalize_parameters,
    compute_request_key,
    normalize_url,
)
from utils.schedule_helper import (
    IST,
    get_current_ist,
    get_monitoring_window,
    get_scheduler_timezone,
)

logger = logging.getLogger(__name__)


@dataclass
class AcquisitionGroup:
    """A logical group of HBS tables sharing the exact same HTTP acquisition request."""

    group_key: str
    request_key: AcquisitionRequestKey
    tables: List[Any] = field(default_factory=list)
    sources: Dict[int, Any] = field(default_factory=dict)
    nominal_time: Optional[datetime] = None
    scheduled_time: Optional[datetime] = None
    status: str = "PENDING"

    @property
    def table_count(self) -> int:
        return len(self.tables)

    @property
    def table_numbers(self) -> List[str]:
        return [getattr(t, "table_number", str(getattr(t, "id", ""))) for t in self.tables]

    def add_table(self, table: Any, source: Optional[Any] = None) -> None:
        self.tables.append(table)
        if source and getattr(source, "id", None) is not None:
            self.sources[source.id] = source


def group_tables_by_request(
    tables: Sequence[Any],
    sources: Optional[Dict[int, Any]] = None,
) -> Dict[str, AcquisitionGroup]:
    """Group HBS tables by exact HTTP acquisition request identity.

    Guarantees:
    - Tables sharing identical HTTP request (method, normalized url, query params, body, headers)
      belong to the same AcquisitionGroup.
    - Tables on the same domain but with different paths, query parameters, or POST bodies
      are placed in distinct AcquisitionGroups.
    """
    sources_dict = sources or {}
    groups: Dict[str, AcquisitionGroup] = {}

    for tbl in tables:
        src_id = getattr(tbl, "source_id", None)
        src = sources_dict.get(src_id) if src_id is not None else getattr(tbl, "source", None)

        req_key = compute_request_key(table=tbl, source=src)
        canon_str = req_key.canonical_string()

        if canon_str not in groups:
            groups[canon_str] = AcquisitionGroup(
                group_key=canon_str,
                request_key=req_key,
                tables=[],
                sources={},
            )

        groups[canon_str].add_table(tbl, source=src)

    return groups


def reconcile_group_schedules(
    groups: Dict[str, AcquisitionGroup],
    target_date: Optional[date] = None,
    window_start: Optional[datetime] = None,
    window_end: Optional[datetime] = None,
) -> Dict[str, datetime]:
    """Reconcile scheduled check times for tables in each acquisition group.

    Guarantees:
    - All tables in the same AcquisitionGroup receive the exact same scheduled_time.
    - Reconciled scheduled times remain strictly within 08:00–20:00 IST.
    - Returns a mapping of {group_key: scheduled_time_ist}.
    """
    d = target_date or get_current_ist().date()
    w_start, w_end = (window_start, window_end) if (window_start and window_end) else get_monitoring_window(d)
    group_schedules: Dict[str, datetime] = {}

    for group_key, group in groups.items():
        if not group.tables:
            continue

        # Find the earliest scheduled time among the group tables if already present
        candidate_times: List[datetime] = []
        for tbl in group.tables:
            sched_time = getattr(tbl, "scheduled_time", None)
            if sched_time is not None:
                if sched_time.tzinfo is None:
                    sched_time = sched_time.replace(tzinfo=IST)
                candidate_times.append(sched_time)

        if candidate_times:
            reconciled = min(candidate_times)
        else:
            # If no prior schedule, place at window start
            reconciled = w_start

        # Clamp strictly within window bounds
        clamped = max(w_start, min(w_end, reconciled))
        group.scheduled_time = clamped
        group_schedules[group_key] = clamped

    return group_schedules


class AcquisitionGroupService:
    """Service to coordinate acquisition grouping, run-scoped caching, and candidate distribution."""

    def __init__(self, cache: Optional[AcquisitionResponseCache] = None) -> None:
        self.cache = cache or AcquisitionResponseCache()
        self.logger = logger

    def get_cache(self) -> AcquisitionResponseCache:
        return self.cache

    def reset_cache(self, run_id: Optional[str] = None, run_date: Optional[date] = None) -> None:
        self.cache.start_run(run_id=run_id, run_date=run_date)
        self.cache.clear()

    def get_request_key(
        self,
        table: Optional[Any] = None,
        source: Optional[Any] = None,
        endpoint_url: Optional[str] = None,
    ) -> AcquisitionRequestKey:
        return compute_request_key(table=table, source=source, endpoint_url=endpoint_url)

    def group_tables(
        self,
        tables: Sequence[Any],
        sources: Optional[Dict[int, Any]] = None,
    ) -> Dict[str, AcquisitionGroup]:
        return group_tables_by_request(tables, sources=sources)


__all__ = [
    "AcquisitionGroup",
    "AcquisitionGroupService",
    "AcquisitionRequestKey",
    "AcquisitionResponse",
    "AcquisitionResponseCache",
    "canonicalize_body",
    "canonicalize_headers",
    "canonicalize_parameters",
    "compute_request_key",
    "group_tables_by_request",
    "normalize_url",
    "reconcile_group_schedules",
]
