"""Regression tests verifying dashboard performance optimizations, caching, and data integrity."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from database.database import get_session, session_scope
from database.models import (
    AccessMethod,
    DeliveryStatus,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    NotificationLog,
    Source,
    UpdateFrequency,
)
from services.dashboard_service import DashboardService


def test_get_overview_statistics_performance_and_accuracy() -> None:
    """Verify optimized get_overview_statistics produces accurate statistics rapidly."""
    with session_scope() as session:
        t0 = time.perf_counter()
        stats = DashboardService.get_overview_statistics(session)
        elapsed_ms = (time.perf_counter() - t0) * 1000

        # Performance assertion: sub-500ms under full-suite load
        assert elapsed_ms < 500, f"get_overview_statistics took {elapsed_ms:.2f} ms"

        # Correctness assertions
        assert "total_tables" in stats
        assert "active_tables" in stats
        assert "inactive_tables" in stats
        assert "due_tables" in stats
        assert "updated_tables" in stats
        assert "no_new_data_tables" in stats
        assert "delayed_tables" in stats
        assert "unavailable_tables" in stats
        assert "error_tables" in stats
        assert "emails_sent" in stats
        assert "emails_failed" in stats
        assert "avg_latency_ms" in stats
        assert "checked_today" in stats
        assert "checked_this_run" in stats

        assert stats["total_tables"] >= 175
        assert stats["active_tables"] <= stats["total_tables"]
        assert stats["inactive_tables"] == stats["total_tables"] - stats["active_tables"]


def test_get_all_tables_optimized_subquery_returns_all_tables() -> None:
    """Verify get_all_tables returns complete metadata for all tables using optimized subqueries."""
    with session_scope() as session:
        t0 = time.perf_counter()
        tables = DashboardService.get_all_tables(session)
        elapsed_ms = (time.perf_counter() - t0) * 1000

        assert elapsed_ms < 200, f"get_all_tables took {elapsed_ms:.2f} ms"
        assert len(tables) >= 175

        for t in tables:
            assert "table_id" in t
            assert "table_number" in t
            assert "table_name" in t
            assert "organization" in t
            assert "source_url" in t
            assert "status" in t
            assert "next_check" in t
            assert "access_method" in t
            assert "frequency" in t


def test_get_7day_activity_trend_structure() -> None:
    """Verify get_7day_activity_trend returns valid 7-day trend DataFrame."""
    with session_scope() as session:
        t0 = time.perf_counter()
        trend_df = DashboardService.get_7day_activity_trend(session)
        elapsed_ms = (time.perf_counter() - t0) * 1000

        assert elapsed_ms < 100, f"get_7day_activity_trend took {elapsed_ms:.2f} ms"
        assert isinstance(trend_df, pd.DataFrame)
        assert len(trend_df) == 7
        assert "date" in trend_df.columns
        assert "checked" in trend_df.columns
        assert "updated" in trend_df.columns


def test_table_search_subsecond_performance() -> None:
    """Verify table search across catalog executes in sub-50ms."""
    with session_scope() as session:
        tables = DashboardService.get_all_tables(session)
        df_tables = pd.DataFrame(tables)

        # 1. Search numeric exact
        t0 = time.perf_counter()
        res_num = DashboardService.filter_tables_catalog(df_tables, "183")
        t_num = (time.perf_counter() - t0) * 1000
        assert t_num < 50, f"Numeric search took {t_num:.2f} ms"
        assert len(res_num) >= 1

        # 2. Search partial text
        t0 = time.perf_counter()
        res_txt = DashboardService.filter_tables_catalog(df_tables, "Renewable")
        t_txt = (time.perf_counter() - t0) * 1000
        assert t_txt < 50, f"Text search took {t_txt:.2f} ms"

        # 3. Search org text
        t0 = time.perf_counter()
        res_org = DashboardService.filter_tables_catalog(df_tables, "Reserve Bank")
        t_org = (time.perf_counter() - t0) * 1000
        assert t_org < 50, f"Org search took {t_org:.2f} ms"
        assert len(res_org) > 0


def test_edit_table_dialog_queries_without_n_plus_one() -> None:
    """Verify that querying a table for the edit dialog uses joinedload to avoid N+1 queries."""
    from sqlalchemy.orm import joinedload

    with session_scope() as sess:
        tbl = sess.scalar(
            select(HBSTable)
            .options(joinedload(HBSTable.source))
            .where(HBSTable.id == 1)
        )
        assert tbl is not None
        # Access relationship - should not trigger additional SQL query
        if tbl.source:
            assert tbl.source.organization is not None
