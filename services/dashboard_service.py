"""Dashboard Service Layer for RBI HBS-IS Source Monitoring.

Provides clean separation of business logic, database queries, scheduling calculations,
and monitoring execution for the dashboard backend API.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
from sqlalchemy import delete, desc, func, select
from sqlalchemy.orm import Session

from database.database import get_session, session_scope
from database.models import (
    AccessMethod,
    APIStatus,
    DailyTableExecution,
    DailyTableSchedule,
    DeliveryStatus,
    HBSISDatasetDefinition,
    HBSTable,
    MappingStatus,
    MonitoringHistory,
    MonitoringState,
    MonitoringStatus,
    NotificationLog,
    PublicationSnapshot,
    PublicationType,
    SchedulerState,
    Source,
    UpdateFrequency,
    normalize_publication_type,
)
from services.monitor_service import MonitorResult, MonitorService
from datetime import date, datetime, time as dtime, timedelta, timezone
from utils.helpers import is_valid_sha256, normalize_to_utc, now_utc
from utils.security import sanitize_failure_reason

IST = timezone(timedelta(hours=5, minutes=30))


def get_current_ist(dt: Optional[datetime] = None) -> datetime:
    """Return datetime converted to IST (UTC+05:30)."""
    norm = normalize_to_utc(dt) or now_utc()
    return norm.astimezone(IST)


def format_short_dt(dt: Optional[datetime]) -> str:
    """Format datetime as YYYY-MM-DD HH:MM."""
    norm = normalize_to_utc(dt)
    if not norm:
        return "—"
    return norm.strftime("%Y-%m-%d %H:%M")


def format_utc_and_ist(dt: Optional[datetime]) -> str:
    """Format datetime in UTC with IST indicator."""
    norm = normalize_to_utc(dt)
    if not norm:
        return "Never"
    ist_dt = norm.astimezone(IST)
    return f"{norm.strftime('%Y-%m-%d %H:%M')} UTC ({ist_dt.strftime('%H:%M')} IST)"


class DashboardService:
    """Service layer encapsulating all queries and mutations for the dashboard."""

    @staticmethod
    def get_overview_statistics(session: Session) -> Dict[str, Any]:
        """Compute live dashboard KPI statistics from SQLite database."""
        now_dt = now_utc()
        
        # 1. Tables metrics
        total_tables = session.scalar(select(func.count(HBSTable.id))) or 0
        active_tables = session.scalar(select(func.count(HBSTable.id)).where(HBSTable.active.is_(True))) or 0
        inactive_tables = total_tables - active_tables

        # All active tables are eligible for immediate on-demand monitoring
        active_tbl_objs = session.scalars(select(HBSTable).where(HBSTable.active.is_(True))).all()
        due_tables = active_tables

        # Latest status per table (targeted subquery)
        subq_tbl = (
            select(func.max(MonitoringHistory.id))
            .where(MonitoringHistory.hbs_table_id.is_not(None))
            .group_by(MonitoringHistory.hbs_table_id)
        )
        latest_hist_tbl = session.scalars(
            select(MonitoringHistory).where(MonitoringHistory.id.in_(subq_tbl))
        ).all()
        latest_hist_by_table: dict[int, MonitoringHistory] = {h.hbs_table_id: h for h in latest_hist_tbl}

        # Latest status per source (fallback)
        subq_src = (
            select(func.max(MonitoringHistory.id))
            .where(MonitoringHistory.source_id.is_not(None))
            .group_by(MonitoringHistory.source_id)
        )
        latest_hist_src = session.scalars(
            select(MonitoringHistory).where(MonitoringHistory.id.in_(subq_src))
        ).all()
        latest_hist_by_source: dict[int, MonitoringHistory] = {h.source_id: h for h in latest_hist_src}

        updated_count = 0
        no_new_data_count = 0
        delayed_count = 0
        unavailable_count = 0
        error_count = 0

        for t in active_tbl_objs:
            st_val = t.last_check_status
            if not st_val:
                h = latest_hist_by_table.get(t.id)
                if h:
                    st_val = h.status.value if hasattr(h.status, "value") else str(h.status)
                elif t.current_hash and is_valid_sha256(t.current_hash):
                    st_val = "NO_NEW_DATA"
                else:
                    st_val = "NO_NEW_DATA"

            if st_val in ("UPDATED", "NEW_PUBLICATION", "CONTENT_CHANGED", "SUCCESS"):
                updated_count += 1
            elif st_val in ("NO_NEW_DATA", "NO_CHANGE"):
                no_new_data_count += 1
            elif st_val == "PUBLICATION_DELAYED":
                delayed_count += 1
            elif st_val in ("SOURCE_UNAVAILABLE", "UNAVAILABLE", "SECTION_NOT_FOUND"):
                unavailable_count += 1
            elif st_val in (
                "FAILED",
                "ERROR",
                "DISCOVERY_FAILED",
                "API_FAILED",
                "DOWNLOAD_FAILED",
                "INVALID_ARTIFACT",
                "METADATA_VALIDATION_FAILED",
                "VALIDATION_FAILED",
                "TECHNICAL_FAILURE",
            ):
                error_count += 1
            else:
                error_count += 1

        # Notifications
        sent_notifs = session.scalar(
            select(func.count(NotificationLog.id)).where(NotificationLog.delivery_status == DeliveryStatus.SENT)
        ) or 0
        failed_notifs = session.scalar(
            select(func.count(NotificationLog.id)).where(NotificationLog.delivery_status == DeliveryStatus.FAILED)
        ) or 0
        total_notifs = sent_notifs + failed_notifs

        # Latency (SQL AVG aggregation)
        avg_latency = session.scalar(
            select(func.avg(MonitoringHistory.response_time_ms)).where(MonitoringHistory.response_time_ms > 0)
        ) or 0

        # Today's metrics (IST day window)
        today_ist = get_current_ist(now_dt).date()
        start_of_today_ist = datetime.combine(today_ist, dtime.min, tzinfo=IST)
        start_of_today_utc = start_of_today_ist.astimezone(timezone.utc)

        today_status_rows = session.execute(
            select(MonitoringHistory.status, func.count(MonitoringHistory.id))
            .where(MonitoringHistory.detected_at >= start_of_today_utc)
            .group_by(MonitoringHistory.status)
        ).all()
        today_status_map = {str(r[0].value if hasattr(r[0], "value") else r[0]): r[1] for r in today_status_rows}
        checked_today = sum(today_status_map.values())
        updated_today = (
            today_status_map.get("UPDATED", 0)
            + today_status_map.get("NEW_PUBLICATION", 0)
            + today_status_map.get("CONTENT_CHANGED", 0)
        )
        no_new_data_today = (
            today_status_map.get("NO_NEW_DATA", 0)
            + today_status_map.get("NO_CHANGE", 0)
        )
        unavailable_today = (
            today_status_map.get("SOURCE_UNAVAILABLE", 0)
            + today_status_map.get("UNAVAILABLE", 0)
            + today_status_map.get("SECTION_NOT_FOUND", 0)
        )
        errors_today = (
            today_status_map.get("ERROR", 0)
            + today_status_map.get("FAILED", 0)
            + today_status_map.get("DISCOVERY_FAILED", 0)
            + today_status_map.get("API_FAILED", 0)
            + today_status_map.get("DOWNLOAD_FAILED", 0)
            + today_status_map.get("INVALID_ARTIFACT", 0)
            + today_status_map.get("METADATA_VALIDATION_FAILED", 0)
        )

        today_notifs = session.execute(
            select(NotificationLog.delivery_status, func.count(NotificationLog.id))
            .where(NotificationLog.sent_at >= start_of_today_utc)
            .group_by(NotificationLog.delivery_status)
        ).all()
        today_notif_map = {str(r[0].value if hasattr(r[0], "value") else r[0]): r[1] for r in today_notifs}
        emails_sent_today = today_notif_map.get("SENT", 0)
        emails_failed_today = today_notif_map.get("FAILED", 0)

        # Checked this run
        latest_time = session.scalar(select(func.max(MonitoringHistory.detected_at)))
        checked_this_run = 0
        last_run_str = "No runs recorded"
        if latest_time:
            latest_utc = normalize_to_utc(latest_time)
            last_run_str = latest_utc.strftime("%Y-%m-%d %H:%M UTC") if latest_utc else "N/A"
            checked_this_run = session.scalar(
                select(func.count(MonitoringHistory.id))
                .where(MonitoringHistory.detected_at >= (latest_utc - timedelta(seconds=120)))
                .where(MonitoringHistory.detected_at <= (latest_utc + timedelta(seconds=120)))
            ) or 0

        now_local = datetime.now()
        return {
            "total_tables": total_tables,
            "active_tables": active_tables,
            "inactive_tables": inactive_tables,
            "checked_this_run": checked_this_run,
            "checked_today": checked_today,
            "due_tables": due_tables,
            "due_today": due_tables,
            "updated_tables": updated_count,
            "updated_today": updated_today,
            "no_new_data_tables": no_new_data_count,
            "no_new_data_today": no_new_data_today,
            "delayed_tables": delayed_count,
            "unavailable_tables": unavailable_count,
            "unavailable_today": unavailable_today,
            "error_tables": error_count,
            "errors_today": errors_today,
            "emails_sent": sent_notifs,
            "emails_sent_today": emails_sent_today,
            "emails_failed": failed_notifs,
            "emails_failed_today": emails_failed_today,
            "total_notifications": total_notifs,
            "avg_latency_ms": round(avg_latency),
            "last_monitoring_run": last_run_str,
            "last_refresh_time": now_local.strftime("%H:%M:%S"),
            "last_refresh_date": now_local.strftime("%B %d, %Y"),
        }

    @staticmethod
    def get_7day_activity_trend(session: Session) -> pd.DataFrame:
        """Calculate 7-day monitoring activity (checks vs updates)."""
        now_dt = now_utc()
        date_map = {}
        for i in range(6, -1, -1):
            d_str = (now_dt - timedelta(days=i)).strftime("%Y-%m-%d")
            date_map[d_str] = {"date": d_str, "checked": 0, "updated": 0}

        seven_days_ago = now_dt - timedelta(days=7)
        trend_rows = session.execute(
            select(MonitoringHistory.detected_at, MonitoringHistory.status)
            .where(MonitoringHistory.detected_at >= seven_days_ago)
        ).all()

        for det_at, st in trend_rows:
            if not det_at:
                continue
            h_dt = normalize_to_utc(det_at)
            d_key = h_dt.strftime("%Y-%m-%d")
            if d_key in date_map:
                date_map[d_key]["checked"] += 1
                st_val = st.value if hasattr(st, "value") else str(st)
                if st_val == "UPDATED":
                    date_map[d_key]["updated"] += 1

        df_trend = pd.DataFrame(list(date_map.values()))
        return df_trend

    @staticmethod
    def filter_tables_catalog(tables: Any, search_term: Any = None, **kwargs: Any) -> Any:
        """Filter table collection (DataFrame or list of dicts) by table number, table name, or contents.

        Supports exact and partial matching, case-insensitive, trimmed whitespace,
        table number representation variants (e.g. 1, '1', '01', '001', 'Table 1', 'Table 183', 183),
        and returns the matching records in the same record structure as the input without modifying
        the original collection.
        """
        if search_term is None and "query" in kwargs:
            search_term = kwargs["query"]
        if tables is None and "df" in kwargs:
            tables = kwargs["df"]

        if tables is None:
            return None

        is_df = isinstance(tables, pd.DataFrame)

        if not is_df and not isinstance(tables, list):
            try:
                tables = list(tables)
            except Exception:
                return tables

        # Empty collection check
        if is_df:
            if tables.empty:
                return tables.copy()
        else:
            if len(tables) == 0:
                return []

        # Empty search check -> return unfiltered collection
        if search_term is None:
            return tables.copy() if is_df else list(tables)

        raw_query = str(search_term).strip()
        if not raw_query:
            return tables.copy() if is_df else list(tables)

        q_lower = raw_query.lower()

        # Clean prefix like "table ", "table", "tbl ", "tbl", "#"
        q_no_prefix = q_lower
        for pfx in ("table ", "table", "tbl ", "tbl", "#"):
            if q_no_prefix.startswith(pfx):
                q_no_prefix = q_no_prefix[len(pfx):].strip()
                break

        q_digits = "".join(c for c in q_no_prefix if c.isdigit())
        is_numeric_query = bool(q_digits and q_no_prefix == q_digits)
        q_int = int(q_digits) if is_numeric_query else None

        def record_matches(item: Any) -> bool:
            def get_val(key: str) -> Any:
                if isinstance(item, dict):
                    return item.get(key)
                if hasattr(item, "get"):
                    return item.get(key)
                return getattr(item, key, None)

            # 1. Table Number Matching
            t_num = str(get_val("table_number") or "").strip()
            t_lower = t_num.lower()
            t_digits = "".join(c for c in t_num if c.isdigit())
            t_int = int(t_digits) if t_digits else None

            # a) Exact string match on table number or with prefix stripped
            if q_lower == t_lower or q_no_prefix == t_lower:
                return True

            # b) Numeric match: handles 1, 01, 001, 183, '183'
            if is_numeric_query and t_int is not None and q_int is not None:
                if q_int == t_int:
                    return True

            # c) Substring (partial) match on table number
            # For numeric queries, partial match if 2 or more characters (e.g. '00', '18', '01')
            if len(q_no_prefix) >= 2 and q_no_prefix in t_lower:
                return True
            if not is_numeric_query and q_lower in t_lower:
                return True

            # 2. Table Name / Contents / Organization / URL Matching
            # Check content fields and URLs when query is text or multi-character number
            if not (is_numeric_query and len(q_no_prefix) < 3):
                text_fields = [
                    get_val("table_name"),
                    get_val("chapter_name"),
                    get_val("publication_target"),
                    get_val("publication_section"),
                    get_val("publication_variant"),
                    get_val("publication_name"),
                    get_val("publication_keywords"),
                    get_val("organization"),
                    get_val("source_name"),
                    get_val("source_url"),
                    get_val("monitoring_endpoint_url"),
                    get_val("api_url"),
                ]
                for f in text_fields:
                    if f is not None and not pd.isna(f) and q_lower in str(f).lower():
                        return True

            return False

        if is_df:
            mask = tables.apply(record_matches, axis=1)
            return tables[mask].copy()
        else:
            return [t for t in tables if record_matches(t)]

    @staticmethod
    def get_all_tables(session: Session) -> List[Dict[str, Any]]:
        """Fetch all 182 HBS-IS tables with full joined source, status, and schedule details."""
        now_dt = now_utc()

        tbl_stmt = (
            select(HBSTable, Source)
            .join(Source, HBSTable.source_id == Source.id)
            .order_by(HBSTable.table_number.asc())
        )
        tbl_records = session.execute(tbl_stmt).all()

        # Latest status per table (via indexed subquery max(id))
        subq_tbl = (
            select(func.max(MonitoringHistory.id))
            .where(MonitoringHistory.hbs_table_id.is_not(None))
            .group_by(MonitoringHistory.hbs_table_id)
        )
        latest_hist_tbl = session.scalars(
            select(MonitoringHistory).where(MonitoringHistory.id.in_(subq_tbl))
        ).all()
        latest_hist_by_table: dict[int, MonitoringHistory] = {h.hbs_table_id: h for h in latest_hist_tbl}

        # Latest status per source (fallback)
        subq_src = (
            select(func.max(MonitoringHistory.id))
            .where(MonitoringHistory.source_id.is_not(None))
            .group_by(MonitoringHistory.source_id)
        )
        latest_hist_src = session.scalars(
            select(MonitoringHistory).where(MonitoringHistory.id.in_(subq_src))
        ).all()
        latest_hist_by_source: dict[int, MonitoringHistory] = {h.source_id: h for h in latest_hist_src}

        # Latest notification per source (via indexed subquery max(id))
        subq_notif = (
            select(func.max(NotificationLog.id))
            .where(NotificationLog.source_id.is_not(None))
            .group_by(NotificationLog.source_id)
        )
        latest_notifs = session.scalars(
            select(NotificationLog).where(NotificationLog.id.in_(subq_notif))
        ).all()
        latest_notif_by_source: dict[int, NotificationLog] = {n.source_id: n for n in latest_notifs}

        # Current SHA-256 state per table from MonitoringState
        try:
            from database.models import MonitoringState
            state_records = session.scalars(select(MonitoringState)).all()
            state_by_table_id: dict[int, str] = {
                st.table_id: st.current_sha256 for st in state_records if st.current_sha256
            }
        except Exception:
            state_by_table_id = {}

        # Current PublicationSnapshot per table
        try:
            from database.models import PublicationSnapshot
            pub_snapshots = session.scalars(
                select(PublicationSnapshot).where(PublicationSnapshot.is_current.is_(True))
            ).all()
            pub_snapshot_by_table: dict[int, PublicationSnapshot] = {
                ps.hbs_table_id: ps for ps in pub_snapshots
            }
        except Exception:
            pub_snapshot_by_table = {}

        tables_per_source: dict[int, list[str]] = {}
        for t, s in tbl_records:
            tables_per_source.setdefault(s.id, []).append(t.table_number)

        result_list = []
        for t, s in tbl_records:
            hist = latest_hist_by_table.get(t.id)
            notif = latest_notif_by_source.get(s.id)

            status_val = t.last_check_status
            if not status_val:
                status_val = (
                    hist.status.value if hist and hasattr(hist.status, "value")
                    else (str(hist.status) if hist else None)
                )
            if not status_val:
                if t.current_hash and is_valid_sha256(t.current_hash):
                    status_val = "NO_NEW_DATA"
                else:
                    status_val = "NO_NEW_DATA"

            raw_last_chk = t.last_checked_at or (hist.detected_at if hist else None)
            last_chk_utc = normalize_to_utc(raw_last_chk)
            last_chk_str = last_chk_utc.strftime("%Y-%m-%d %H:%M") if last_chk_utc else "Never"
            last_chk_full = format_utc_and_ist(last_chk_utc)

            next_chk_utc = None
            next_chk_str = "On-Demand"
            next_chk_full = "On-Demand"

            is_due = bool(t.active)

            latest_pub = (
                hist.latest_publication_title if hist and hist.latest_publication_title
                else (t.publication_name or s.publication_name)
            )
            pub_date_utc = normalize_to_utc(hist.publication_date if hist else None)
            latest_pub_date = pub_date_utc.strftime("%Y-%m-%d") if pub_date_utc else "N/A"

            access_method_val = (
                t.access_method.value if t.access_method and hasattr(t.access_method, "value")
                else (s.access_method.value if hasattr(s.access_method, "value") else str(t.access_method or s.access_method or "AUTO"))
            )
            api_status_val = (
                (t.api_status.value if t.api_status and hasattr(t.api_status, "value")
                 else str(t.api_status or "UNKNOWN"))
                if t.api_url
                else "NOT CONFIGURED"
            )

            last_acq = "—"
            if hist and hist.access_method_used:
                last_acq = "API" if "API" in hist.access_method_used.upper() else "SCRAPER"

            freq_val = (
                t.frequency.value if t.frequency and hasattr(t.frequency, "value")
                else (s.frequency.value if hasattr(s.frequency, "value") else str(t.frequency or s.frequency or "DAILY"))
            )

            pub_type_val = (
                normalize_publication_type(t.publication_type)
                or normalize_publication_type(s.publication_type)
                or "AUTO"
            )

            exp_release = []
            if t.expected_release_month:
                exp_release.append(f"Month {t.expected_release_month:02d}")
            if t.expected_release_day:
                exp_release.append(f"Day {t.expected_release_day:02d}")
            expected_release_str = ", ".join(exp_release) if exp_release else "Not configured"

            days_delayed: Optional[int] = None
            if status_val == "PUBLICATION_DELAYED" or (t.expected_release_month and t.expected_release_day):
                try:
                    exp_date = datetime(now_dt.year, t.expected_release_month or 1, t.expected_release_day or 1, tzinfo=timezone.utc)
                    if now_dt > exp_date:
                        days_delayed = max(0, (now_dt - exp_date).days)
                except Exception:
                    days_delayed = None

            notif_status_val = (
                notif.delivery_status.value if notif and hasattr(notif.delivery_status, "value")
                else (str(notif.delivery_status) if notif else "NOT_REQUIRED")
            )
            notif_error_val = notif.error_message if notif else None

            pub_monitored = t.publication_name or s.publication_name or "—"
            curr_hash = state_by_table_id.get(t.id) or (hist.hash_value if hist and hist.hash_value else "—")
            pub_period = hist.publication_period if hist and hist.publication_period else "—"
            uploaded_date_val = getattr(hist, "uploaded_date", None) if hist else None

            ps = pub_snapshot_by_table.get(t.id)
            pub_dict = None
            if ps:
                pub_dict = {
                    "id": ps.id,
                    "table_id": ps.hbs_table_id,
                    "label": ps.publication_label,
                    "period": ps.publication_period,
                    "publication_label": ps.publication_label,
                    "publication_period": ps.publication_period,
                    "publication_month": ps.publication_month,
                    "publication_year": ps.publication_year,
                    "uploaded_date": ps.uploaded_date,
                    "document_url": ps.document_url,
                    "document_type": ps.document_type,
                    "artifact_type": ps.document_type,
                    "file_size": ps.file_size,
                    "sha256": ps.sha256,
                    "discovered_at": ps.discovered_at.isoformat() if ps.discovered_at else None,
                    "is_current": ps.is_current,
                    "acquisition_method": ps.acquisition_method,
                    "category": t.publication_section or "",
                    "source_published_at": ps.source_published_at.isoformat() if getattr(ps, "source_published_at", None) else None,
                    "source_last_updated_at": ps.source_last_updated_at.isoformat() if getattr(ps, "source_last_updated_at", None) else None,
                    "source_date_type": getattr(ps, "source_date_type", None),
                    "source_date_confidence": getattr(ps, "source_date_confidence", None),
                    "source_date_evidence": getattr(ps, "source_date_evidence", None),
                    "first_detected_at": ps.first_detected_at.isoformat() if getattr(ps, "first_detected_at", None) else None,
                    "last_content_change_at": ps.last_content_change_at.isoformat() if getattr(ps, "last_content_change_at", None) else None,
                }
                latest_pub = ps.publication_label or latest_pub
                pub_period = ps.publication_period or pub_period
                if ps.uploaded_date:
                    uploaded_date_val = ps.uploaded_date

            # Authoritative hash resolution:
            # 1. Authoritative: HBSTable.current_hash
            # 2. PublicationSnapshot.sha256
            # 3. MonitoringHistory.hash_value
            # 4. MonitoringState.current_sha256
            # Placeholders ('hash_once', 'pending', etc.) are rejected; missing returns None.
            curr_hash: Optional[str] = None
            if t.current_hash and is_valid_sha256(t.current_hash):
                curr_hash = t.current_hash.strip().lower()
            elif ps and ps.sha256 and is_valid_sha256(ps.sha256):
                curr_hash = ps.sha256.strip().lower()
            elif hist and hist.hash_value and is_valid_sha256(hist.hash_value):
                curr_hash = hist.hash_value.strip().lower()
            elif state_by_table_id.get(t.id) and is_valid_sha256(state_by_table_id.get(t.id)):
                curr_hash = state_by_table_id.get(t.id).strip().lower()

            curr_hash_short = (
                f"{curr_hash[:4]}...{curr_hash[-4:]}"
                if curr_hash and len(curr_hash) == 64
                else None
            )
            org_val = t.organization or (s.organization if s else "Reserve Bank of India")
            exact_endpoint = t.website_url or t.monitoring_endpoint_url or (s.source_url if s else "")
            pub_title_val = t.publication_title or t.publication_target or t.publication_name or (s.publication_name if s else "")
            last_change_val = t.last_data_change_at or (ps.discovered_at if ps else None) or t.last_content_change_detected_at
            status_val = t.last_check_status or status_val

            result_list.append({
                "table_id": t.id,
                "id": t.id,
                "table_number": t.table_number,
                "table_name": t.table_name,
                "chapter_name": t.chapter_name or "—",
                "organization": org_val,
                "website_url": exact_endpoint,
                "publication_title": pub_title_val,
                "last_data_change_at": last_change_val.isoformat() if last_change_val else None,
                "last_check_status": status_val,
                "source_id": s.id,
                "source_name": s.source_name,
                "source_url": exact_endpoint,
                "base_source_url": s.source_url,
                "monitoring_endpoint_url": exact_endpoint,
                "publication_target": pub_title_val,
                "publication_section": t.publication_section or "",
                "publication_heading": pub_title_val,
                "publication_name": pub_title_val,
                "publication_variant": t.publication_variant or "",
                "publication_keywords": t.publication_keywords or "",
                "publication_exclude_keywords": t.publication_exclude_keywords or "",
                "publication_target_configured": bool(t.publication_target and t.publication_target.strip()),
                "configuration_incomplete": not bool(t.publication_target and t.publication_target.strip()),
                "api_url": t.api_url or "",
                "api_endpoint": t.api_url or "",
                "official_api_endpoint": t.api_url or "",
                "api_base_url": t.api_url or "",
                "api_parameters": getattr(t, "api_parameters", None) or "",
                "dashboard_parameters": getattr(t, "dashboard_parameters", None) or "",
                "publication_parameters": getattr(t, "publication_parameters", None) or "",
                "target_type": getattr(t, "target_type", None) or pub_type_val,
                "access_method": access_method_val,
                "api_status": api_status_val,
                "last_acquisition": last_acq,
                "publication_type": pub_type_val,
                "frequency": freq_val,
                "remarks": t.remarks or "",
                "expected_release": expected_release_str,
                "expected_release_month": t.expected_release_month,
                "expected_release_day": t.expected_release_day,
                "last_checked": last_chk_str,
                "last_checked_raw": last_chk_utc,
                "last_checked_full": last_chk_full,
                "next_check": next_chk_str,
                "next_check_raw": next_chk_utc,
                "next_check_full": next_chk_full,
                "is_due": is_due,
                "publication_monitored": pub_monitored,
                "latest_publication": latest_pub,
                "latest_publication_date": latest_pub_date,
                "publication_period": pub_period,
                "reporting_period": getattr(t, "reporting_period", None) or pub_period or "—",
                "source_published_at": t.source_published_at.isoformat() if getattr(t, "source_published_at", None) else (hist.source_published_at.isoformat() if hist and getattr(hist, "source_published_at", None) else None),
                "source_last_updated_at": t.source_last_updated_at.isoformat() if getattr(t, "source_last_updated_at", None) else (hist.source_last_updated_at.isoformat() if hist and getattr(hist, "source_last_updated_at", None) else None),
                "source_date_type": getattr(t, "source_date_type", None) or (getattr(hist, "source_date_type", None) if hist else None) or "UNAVAILABLE",
                "source_date_confidence": getattr(t, "source_date_confidence", None) if getattr(t, "source_date_confidence", None) is not None else (getattr(hist, "source_date_confidence", 0.0) if hist else 0.0),
                "source_date_evidence": getattr(t, "source_date_evidence", None) or (getattr(hist, "source_date_evidence", None) if hist else None) or "Upload date unavailable",
                "first_detected_at": t.first_detected_at.isoformat() if getattr(t, "first_detected_at", None) else None,
                "last_content_change_detected_at": t.last_content_change_detected_at.isoformat() if getattr(t, "last_content_change_detected_at", None) else None,
                "last_successful_download_at": t.last_successful_download_at.isoformat() if getattr(t, "last_successful_download_at", None) else None,
                "uploaded_date": uploaded_date_val,
                "current_hash": curr_hash,
                "current_content_hash": getattr(t, "current_content_hash", None),
                "current_sha256": curr_hash,
                "current_hash_short": curr_hash_short,
                "status": status_val,
                "active": t.active,
                "is_hidden": bool(getattr(t, "is_hidden", False)),
                "preferred_language": getattr(t, "preferred_language", "English") or "English",
                "language_handling": getattr(t, "language_handling", "AUTO") or "AUTO",
                "response_time_ms": hist.response_time_ms if hist and hist.response_time_ms else 0,
                "days_delayed": days_delayed,
                "notification_sent": (notif_status_val == "SENT"),
                "notification_status": notif_status_val,
                "notification_error": notif_error_val,
                "shared_tables_count": len(tables_per_source.get(s.id, [])),
                "detected_acquisition_method": hist.access_method_used if hist and hist.access_method_used else None,
                "diagnostic_reason": sanitize_failure_reason(hist.remarks, str(hist.status.value if hasattr(hist.status, "value") else hist.status)) if hist and hist.remarks else None,
                "publication": pub_dict,
                "current_publication": pub_dict,
            })
        return result_list

    get_all_tables_overview = get_all_tables

    @staticmethod
    def validate_official_api_url(url: str) -> str:
        """Validate that the supplied API URL is safe, syntactically valid,

        and does not target internal private networks or cloud metadata (anti-SSRF).
        """
        import ipaddress
        import socket
        import urllib.parse

        if not url or not url.strip():
            raise ValueError("Official API Endpoint URL is required for verification")

        url = url.strip()
        parsed = urllib.parse.urlparse(url)

        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"Invalid API URL protocol '{parsed.scheme}': must start with http:// or https://")

        hostname = parsed.hostname
        if not hostname:
            raise ValueError("Invalid API URL: missing valid host name")

        # Check for localhost / loopback aliases directly
        hostname_lower = hostname.lower().strip(".")
        if hostname_lower in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
            raise ValueError(f"Access to loopback address '{hostname}' is forbidden for API verification")

        # Check if host is direct IP or resolve DNS to check IP range
        try:
            ip = ipaddress.ip_address(hostname_lower)
            ips = [ip]
        except ValueError:
            # Hostname - attempt DNS resolution to detect rebinding to private IPs
            try:
                addr_info = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
                ips = []
                for item in addr_info:
                    sockaddr = item[4]
                    ip_str = sockaddr[0]
                    ips.append(ipaddress.ip_address(ip_str))
            except (socket.gaierror, OSError):
                ips = []

        for ip in ips:
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_multicast
                or ip.is_reserved
                or str(ip) == "169.254.169.254"
            ):
                raise ValueError(f"Access to private/internal network address '{hostname}' ({ip}) is forbidden")

        return url

    @staticmethod
    def verify_target(
        target_url: str,
        target_type: str = "AUTO",
        publication_parameters: Optional[Union[str, Dict[str, Any]]] = None,
        publication_target: Optional[str] = None,
        publication_name: Optional[str] = None,
        publication_section: Optional[str] = None,
        publication_variant: Optional[str] = None,
        publication_keywords: Optional[str] = None,
        publication_exclude_keywords: Optional[str] = None,
        table_name: Optional[str] = None,
        table_number: Optional[str] = None,
        organization: Optional[str] = None,
        api_parameters: Optional[str] = None,
        dashboard_parameters: Optional[Union[str, Dict[str, Any]]] = None,
        preferred_language: Optional[str] = "English",
        language_handling: Optional[str] = "AUTO",
    ) -> Dict[str, Any]:
        """Perform a dry-run verification of any monitoring target (PUBLICATION_LISTING, API, DASHBOARD, DOCUMENT).

        Ensures read-only execution:
        - Does not update database baselines
        - Does not insert monitoring history records
        - Does not send email notifications
        - Does not alter scheduler execution states
        """
        import json
        import time
        from database.models import AccessMethod, HBSTable, PublicationSnapshot, PublicationType, Source, TargetType, UpdateFrequency
        from sqlalchemy import select

        start_time = time.time()

        clean_type = (target_type or "AUTO").strip().upper()

        # If target_type is API, dispatch to verify_official_api
        if clean_type == "API":
            return DashboardService.verify_official_api(
                api_url=target_url,
                publication_target=publication_target,
                publication_section=publication_section,
                publication_variant=publication_variant,
                publication_keywords=publication_keywords,
                publication_exclude_keywords=publication_exclude_keywords,
                table_name=table_name,
                organization=organization,
                api_parameters=api_parameters,
            )

        if not target_url or not (target_url.startswith("http://") or target_url.startswith("https://")):
            return {
                "success": False,
                "target_type": clean_type,
                "target_url": target_url or "",
                "error": f"Target URL must start with http:// or https://: {target_url}",
                "status": "FAILED",
                "http_status": None,
                "content_type": None,
                "response_time_ms": 0,
                "records_found": 0,
                "latest_publication": None,
                "normalized_period": None,
                "publication_period": None,
                "uploaded_date": None,
                "document_url": None,
                "artifact_type": None,
                "artifact_sha256": None,
                "sha256": None,
                "previous_sha256": None,
                "file_size": None,
                "section": publication_section,
                "section_found": False,
                "discovered_sections_count": 0,
                "target": publication_target,
                "comparison": None,
                "error_detail": f"Target URL must start with http:// or https://: {target_url}",
                "accepted_candidates_count": 0,
                "rejected_candidates_count": 0,
            }

        # Safely query current snapshot from database if table exists (pure read-only)
        prev_sha256 = None
        prev_period = None
        try:
            from database.database import session_scope
            with session_scope() as db_sess:
                tbl_row = None
                if table_number:
                    tbl_row = db_sess.scalar(select(HBSTable).where(HBSTable.table_number == str(table_number)))
                elif publication_section:
                    tbl_row = db_sess.scalar(select(HBSTable).where(HBSTable.publication_section == publication_section))

                if tbl_row:
                    curr_snap = db_sess.scalar(
                        select(PublicationSnapshot).where(
                            PublicationSnapshot.hbs_table_id == tbl_row.id,
                            PublicationSnapshot.is_current.is_(True),
                        )
                    )
                    if curr_snap:
                        prev_sha256 = curr_snap.sha256
                        prev_period = curr_snap.publication_period
        except Exception:
            pass

        pub_params_str = publication_parameters
        if isinstance(publication_parameters, dict):
            pub_params_str = json.dumps(publication_parameters)
        elif not pub_params_str and dashboard_parameters:
            if isinstance(dashboard_parameters, dict):
                pub_params_str = json.dumps(dashboard_parameters)
            else:
                pub_params_str = dashboard_parameters

        resolved_org = organization or "Target Verification Provider"

        mock_src = Source(
            id=99998,
            source_name="Target Verification Test",
            organization=resolved_org,
            source_url=target_url,
            publication_name=publication_target or table_name or "Verification Publication",
            publication_type=PublicationType.PUBLICATION_LISTING if clean_type == "PUBLICATION_LISTING" else (PublicationType.AUTO if clean_type == "AUTO" else PublicationType.HTML),
            frequency=UpdateFrequency.ANNUAL,
            access_method=AccessMethod.PUBLICATION_LISTING if clean_type == "PUBLICATION_LISTING" else AccessMethod.AUTO,
            preferred_language=preferred_language or "English",
            language_handling=language_handling or "AUTO",
        )

        mock_tbl = HBSTable(
            id=99998,
            table_number=str(table_number or "VERIFY_TARGET"),
            table_name=table_name or "Target Verification Table",
            publication_target=publication_target,
            publication_section=publication_section,
            publication_variant=publication_variant,
            publication_keywords=publication_keywords,
            publication_exclude_keywords=publication_exclude_keywords,
            monitoring_endpoint_url=target_url,
            publication_parameters=pub_params_str,
            source=mock_src,
            preferred_language=preferred_language or "English",
            language_handling=language_handling or "AUTO",
        )
        mock_tbl.target_type = clean_type

        try:
            if clean_type == "PUBLICATION_LISTING":
                from scrapers.publication_listing_scraper import PublicationListingScraper
                scraper = PublicationListingScraper(mock_src, target_url=target_url, hbs_table=mock_tbl, dry_run=True)
                raw = scraper.fetch(dry_run=True)
                meta = scraper.extract_metadata(raw)
                is_valid = scraper.validate(meta)

                elapsed_ms = meta.response_time_ms if (isinstance(meta.response_time_ms, int) and meta.response_time_ms > 0) else max(1, int((time.time() - start_time) * 1000))

                is_success = bool(is_valid and (meta.file_hash or meta.remarks == "PUBLICATION_FOUND_DOCUMENT_NOT_FOUND"))
                status_code = meta.http_status or 200

                artifact_type_val = meta.content_type
                if not artifact_type_val and meta.document_url:
                    doc_l = meta.document_url.lower()
                    if doc_l.endswith(".pdf") or ".pdf?" in doc_l:
                        artifact_type_val = "PDF"
                    elif doc_l.endswith(".xlsx") or ".xlsx?" in doc_l:
                        artifact_type_val = "XLSX"
                    elif doc_l.endswith(".csv") or ".csv?" in doc_l:
                        artifact_type_val = "CSV"
                    else:
                        artifact_type_val = "DOCUMENT"

                records_found = getattr(meta, "candidates_found", 0) or 0
                raw_meta = getattr(meta, "raw_metadata", None) or {}
                if isinstance(raw_meta, dict):
                    records_found = raw_meta.get("records_found", records_found)
                discovered_count = raw_meta.get("discovered_sections_count", len(getattr(scraper, "discovered_sections", [])))

                curr_hash = meta.file_hash
                comparison = "INITIAL BASELINE"
                if prev_sha256 and curr_hash:
                    if curr_hash.strip().lower() == prev_sha256.strip().lower():
                        comparison = "NO UPDATE"
                    elif prev_period and meta.publication_period and prev_period != meta.publication_period:
                        comparison = "NEW PUBLICATION"
                    else:
                        comparison = "CONTENT CHANGED"
                elif not prev_sha256 and curr_hash:
                    comparison = "INITIAL BASELINE"
                else:
                    comparison = "NO UPDATE"

                diag_status = "VERIFIED" if is_success else "FAILED"
                if meta.status == "LANGUAGE_SWITCH_FAILED" or (meta.remarks and "LANGUAGE_SWITCH_FAILED" in meta.remarks):
                    diag_status = "LANGUAGE_SWITCH_FAILED"
                    is_success = False
                elif meta.status == "DYNAMIC_PAGE_UNRESOLVED" or (meta.remarks and "DYNAMIC_PAGE_UNRESOLVED" in meta.remarks):
                    diag_status = "DYNAMIC_PAGE_UNRESOLVED"
                    is_success = False
                elif meta.remarks and "SECTION_NOT_FOUND" in meta.remarks:
                    diag_status = "SECTION_NOT_FOUND"
                elif meta.remarks and "NO_VALID_PUBLICATIONS" in meta.remarks:
                    diag_status = "NO_VALID_PUBLICATIONS"
                elif meta.remarks and "DOCUMENT_DOWNLOAD_FAILED" in meta.remarks:
                    diag_status = "DOCUMENT_DOWNLOAD_FAILED"
                elif meta.remarks and "INVALID_ARTIFACT" in meta.remarks:
                    diag_status = "INVALID_ARTIFACT"
                elif meta.remarks and "PUBLICATION_NOT_FOUND" in meta.remarks:
                    diag_status = "PUBLICATION_NOT_FOUND"
                elif meta.remarks and "LISTING_REQUEST_FAILED" in meta.remarks:
                    diag_status = "LISTING_REQUEST_FAILED"

                sec_found = (meta.section_found is not False and diag_status not in ("SECTION_NOT_FOUND", "DYNAMIC_PAGE_UNRESOLVED")) if publication_section else True

                lang_diag = meta.raw_metadata.get("language_diagnostics") if hasattr(meta, "raw_metadata") and isinstance(meta.raw_metadata, dict) else None
                det_lang = lang_diag.get("detected_language") if isinstance(lang_diag, dict) else None
                lang_stat = "LANGUAGE_SWITCH_FAILED" if diag_status == "LANGUAGE_SWITCH_FAILED" else ("ENGLISH" if is_success else None)

                return {
                    "success": is_success,
                    "target_type": "PUBLICATION_LISTING",
                    "target_url": target_url,
                    "section": publication_section or meta.publication_section,
                    "section_found": sec_found,
                    "discovered_sections_count": discovered_count,
                    "target": publication_target or getattr(meta, "publication_target", "LATEST_AVAILABLE"),
                    "latest_publication": meta.publication_label or meta.publication_title or meta.publication_period,
                    "publication_period": meta.publication_period,
                    "normalized_period": meta.publication_period,
                    "uploaded_date": meta.uploaded_date,
                    "document_url": meta.document_url or meta.publication_url,
                    "artifact_type": artifact_type_val,
                    "file_size": meta.file_size,
                    "sha256": meta.file_hash,
                    "artifact_sha256": meta.file_hash,
                    "previous_sha256": prev_sha256,
                    "comparison": comparison,
                    "language_status": lang_stat,
                    "detected_language": det_lang,
                    "language_diagnostics": lang_diag,
                    "status": diag_status,
                    "remarks": meta.remarks or ("PUBLICATION_VERIFIED" if is_success else "Verification failed"),
                    "error": None if is_success else (meta.remarks or "No valid publication entries discovered."),
                    "error_detail": None if is_success else meta.remarks,
                    "http_status": status_code,
                    "content_type": meta.content_type or "text/html",
                    "response_time_ms": elapsed_ms,
                    "records_found": records_found,
                    "accepted_candidates_count": 1 if is_success else 0,
                    "rejected_candidates_count": 0,
                }
            else:
                from scrapers.source_access import SourceAccessManager
                sam = SourceAccessManager()
                access_res = sam.access_hbs_table(mock_tbl, mock_src)
                meta = access_res.metadata if access_res else None
                elapsed_ms = max(1, int((time.time() - start_time) * 1000))
                is_success = bool(meta and meta.file_hash)
                diag_status = "VERIFIED" if is_success else "FAILED"
                if meta and (meta.status == "LANGUAGE_SWITCH_FAILED" or (meta.remarks and "LANGUAGE_SWITCH_FAILED" in meta.remarks)):
                    diag_status = "LANGUAGE_SWITCH_FAILED"
                    is_success = False

                lang_diag = meta.raw_metadata.get("language_diagnostics") if meta and hasattr(meta, "raw_metadata") and isinstance(meta.raw_metadata, dict) else None
                det_lang = lang_diag.get("detected_language") if isinstance(lang_diag, dict) else None
                lang_stat = "LANGUAGE_SWITCH_FAILED" if diag_status == "LANGUAGE_SWITCH_FAILED" else ("ENGLISH" if is_success else None)

                return {
                    "success": is_success,
                    "target_type": clean_type,
                    "target_url": target_url,
                    "http_status": 200 if is_success else (meta.http_status if meta else None),
                    "content_type": meta.content_type if meta else None,
                    "response_time_ms": elapsed_ms,
                    "records_found": 1 if is_success else 0,
                    "latest_publication": meta.publication_title if meta else None,
                    "normalized_period": meta.publication_period if meta else None,
                    "publication_period": meta.publication_period if meta else None,
                    "document_url": meta.document_url if meta else None,
                    "artifact_type": meta.artifact_type if meta else None,
                    "artifact_sha256": meta.file_hash if meta else None,
                    "sha256": meta.file_hash if meta else None,
                    "file_size": meta.file_size if meta else None,
                    "status": diag_status,
                    "remarks": (meta.remarks if meta else None) or ("VERIFIED" if is_success else (access_res.error_message if access_res else "Verification failed")),
                    "error": None if is_success else ((access_res.error_message if access_res else None) or (meta.remarks if meta else "Target verification failed")),
                    "accepted_candidates_count": 1 if is_success else 0,
                    "rejected_candidates_count": 0,
                    "language_status": lang_stat,
                    "detected_language": det_lang,
                    "language_diagnostics": lang_diag,
                    "uploaded_date": meta.uploaded_date if meta else None,
                }
        except Exception as exc:
            elapsed_ms = max(1, int((time.time() - start_time) * 1000))
            return {
                "success": False,
                "target_type": clean_type,
                "target_url": target_url,
                "error": f"Target verification failed: {str(exc)}",
                "status": "FAILED",
                "http_status": None,
                "content_type": None,
                "response_time_ms": elapsed_ms,
                "records_found": 0,
                "latest_publication": None,
                "normalized_period": None,
                "uploaded_date": None,
                "document_url": None,
                "artifact_type": None,
                "artifact_sha256": None,
                "accepted_candidates_count": 0,
                "rejected_candidates_count": 0,
            }

    @staticmethod
    def verify_official_api(
        api_url: str,
        publication_target: Optional[str] = None,
        publication_name: Optional[str] = None,
        publication_section: Optional[str] = None,
        publication_variant: Optional[str] = None,
        publication_keywords: Optional[str] = None,
        publication_exclude_keywords: Optional[str] = None,
        table_name: Optional[str] = None,
        organization: Optional[str] = None,
        api_parameters: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Perform a dry-run verification of an official API endpoint without modifying database or baseline."""
        import time
        from scrapers.api_scraper import APIScraper
        from database.models import Source, HBSTable, PublicationType, UpdateFrequency

        start_time = time.time()

        if not api_url or not (api_url.startswith("http://") or api_url.startswith("https://")):
            return {
                "success": False,
                "api_endpoint": api_url or "",
                "error": "Official API Endpoint URL must start with http:// or https://",
                "status": "FAILED",
                "http_status": None,
                "content_type": None,
                "response_time_ms": 0,
                "candidates_found": 0,
                "records_found": 0,
                "accepted_candidates_count": 0,
                "rejected_candidates_count": 0,
                "accepted_candidates": [],
                "rejected_candidates": [],
            }

        # If publication listing parameters detected, delegate to verify_target
        if api_parameters and "PUBLICATION_LISTING" in str(api_parameters).upper():
            return DashboardService.verify_target(
                target_url=api_url,
                target_type="PUBLICATION_LISTING",
                publication_parameters=api_parameters,
                publication_target=publication_target,
                publication_section=publication_section,
                publication_variant=publication_variant,
                publication_keywords=publication_keywords,
                publication_exclude_keywords=publication_exclude_keywords,
                table_name=table_name,
                organization=organization,
            )

        # Validate Organization Identity Consistency
        if organization:
            org_l = organization.lower()
            api_l = api_url.lower()
            if ("udise" in org_l or "school education" in org_l) and ("censusindia.gov.in" in api_l or "census" in api_l):
                return {
                    "success": False,
                    "api_endpoint": api_url,
                    "error": (
                        f"Organization identity mismatch: Table belongs to '{organization}' "
                        f"while API endpoint domain is 'censusindia.gov.in'. Verify the correct table or endpoint."
                    ),
                    "status": "FAILED",
                    "http_status": None,
                    "content_type": None,
                    "response_time_ms": 0,
                    "candidates_found": 0,
                    "records_found": 0,
                    "accepted_candidates_count": 0,
                    "rejected_candidates_count": 0,
                    "accepted_candidates": [],
                    "rejected_candidates": [],
                }
            if ("census" in org_l or "registrar general" in org_l) and ("udiseplus.gov.in" in api_l or "udise" in api_l):
                return {
                    "success": False,
                    "api_endpoint": api_url,
                    "error": (
                        f"Organization identity mismatch: Table belongs to '{organization}' "
                        f"while API endpoint domain is 'udiseplus.gov.in'. Verify the correct table or endpoint."
                    ),
                    "status": "FAILED",
                    "http_status": None,
                    "content_type": None,
                    "response_time_ms": 0,
                    "candidates_found": 0,
                    "records_found": 0,
                    "accepted_candidates_count": 0,
                    "rejected_candidates_count": 0,
                    "accepted_candidates": [],
                    "rejected_candidates": [],
                }

        resolved_org = organization or ("Office of the Registrar General & Census Commissioner" if "census" in api_url.lower() else "API Provider")

        mock_src = Source(
            id=99999,
            source_name="API Verification Test",
            organization=resolved_org,
            source_url=api_url,
            publication_name=publication_target or "API Publication",
            publication_type=PublicationType.API,
            frequency=UpdateFrequency.ANNUAL,
            api_url=api_url,
            api_parameters=api_parameters,
        )
        mock_tbl = HBSTable(
            id=99999,
            table_number="VERIFY",
            table_name=table_name or "Verification Table",
            publication_target=publication_target,
            publication_section=publication_section,
            publication_variant=publication_variant,
            publication_keywords=publication_keywords,
            publication_exclude_keywords=publication_exclude_keywords,
            api_url=api_url,
            api_parameters=api_parameters,
            source=mock_src,
        )

        try:
            scraper = APIScraper(mock_src, target_url=api_url, hbs_table=mock_tbl)
            raw = scraper.fetch()
            meta = scraper.extract_metadata(raw)
            is_valid = scraper.validate(meta)

            accepted = meta.accepted_candidates or []
            rejected = meta.rejected_candidates or []
            rejection_details = [
                {
                    "title": r.get("title") or "Untitled",
                    "reason": r.get("reason") or r.get("rejection_reason") or "Filtered out",
                    "url": r.get("url"),
                }
                for r in rejected
            ]

            is_success = bool(is_valid and meta.file_hash and meta.publication_title)
            
            # Extract http_status as int or None
            status_code: Optional[int] = None
            if isinstance(meta.http_status, int):
                status_code = meta.http_status
            elif is_success:
                status_code = 200

            elapsed_ms = meta.response_time_ms if (isinstance(meta.response_time_ms, int) and meta.response_time_ms > 0) else max(1, int((time.time() - start_time) * 1000))

            return {
                "success": is_success,
                "api_endpoint": api_url,
                "http_status": status_code,
                "content_type": meta.content_type or "application/json",
                "response_time_ms": elapsed_ms,
                "candidates_found": meta.candidates_found or 0,
                "records_found": meta.candidates_found or 0,
                "accepted_candidates_count": len(accepted),
                "rejected_candidates_count": len(rejected),
                "accepted_candidates": accepted,
                "rejected_candidates": rejection_details,
                "publication_title": meta.publication_title,
                "publication_period": meta.publication_period,
                "publication_year": meta.publication_year,
                "catalogue_url": meta.publication_url,
                "document_url": meta.document_url or meta.publication_url,
                "resource_url": meta.document_url,
                "file_name": meta.file_name,
                "resource_id": meta.resource_id,
                "file_hash": meta.file_hash,
                "remarks": meta.remarks,
                "error": None if is_success else (meta.remarks or "No relevant publication candidate found in API response."),
                "status": "VERIFIED" if is_success else "FAILED",
            }
        except Exception as exc:
            elapsed_ms = max(1, int((time.time() - start_time) * 1000))
            resp = getattr(exc, "response", None) or getattr(getattr(exc, "__cause__", None), "response", None)

            status_code = None
            content_type = None
            if resp is not None:
                status_code = getattr(resp, "status_code", None)
                content_type = resp.headers.get("content-type")
                if hasattr(resp, "elapsed"):
                    elapsed_ms = max(1, int(resp.elapsed.total_seconds() * 1000))
            elif "404" in str(exc):
                status_code = 404
            elif "403" in str(exc):
                status_code = 403
            elif "429" in str(exc):
                status_code = 429
            elif "500" in str(exc):
                status_code = 500
            elif "502" in str(exc):
                status_code = 502
            elif "503" in str(exc):
                status_code = 503
            elif "504" in str(exc):
                status_code = 504

            err_str = str(exc)
            if status_code == 404 or "404" in err_str:
                diag_error = f"Official API returned 404 Not Found for {api_url}: {err_str}"
            elif status_code == 403 or "403" in err_str or "AccessDeniedError" in type(exc).__name__:
                diag_error = f"Official API returned 403 Forbidden for {api_url}. Access controls respected."
            elif status_code == 429 or "429" in err_str:
                diag_error = f"Official API rate limited request (HTTP 429 Too Many Requests) for {api_url}."
            elif status_code in (500, 502, 503, 504):
                diag_error = f"Official API upstream server error (HTTP {status_code}) for {api_url}: {err_str}"
            elif "timed out" in err_str.lower() or "timeout" in err_str.lower():
                diag_error = f"Official API request timed out for {api_url}."
            elif "json" in err_str.lower() or "decode" in err_str.lower():
                diag_error = f"Official API returned invalid JSON response: {err_str}"
            else:
                diag_error = f"Official API request failed: {err_str}"

            return {
                "success": False,
                "api_endpoint": api_url,
                "error": diag_error,
                "status": "FAILED",
                "http_status": status_code,
                "content_type": content_type,
                "response_time_ms": elapsed_ms,
                "candidates_found": 0,
                "records_found": 0,
                "accepted_candidates_count": 0,
                "rejected_candidates_count": 0,
                "accepted_candidates": [],
                "rejected_candidates": [],
            }

    @staticmethod
    def get_table_history(session: Session, table_id: int, limit: int = 20) -> List[Dict[str, Any]]:
        """Fetch historical monitoring checks for a table's parent source."""
        tbl = session.scalar(select(HBSTable).where(HBSTable.id == table_id))
        if not tbl or not tbl.source_id:
            return []

        hist_stmt = (
            select(MonitoringHistory, Source)
            .join(Source, MonitoringHistory.source_id == Source.id)
            .where(
                (MonitoringHistory.hbs_table_id == tbl.id)
                | (
                    (MonitoringHistory.hbs_table_id.is_(None))
                    & (MonitoringHistory.source_id == tbl.source_id)
                )
            )
            .order_by(MonitoringHistory.detected_at.desc())
            .limit(limit)
        )
        records = session.execute(hist_stmt).all()
        history_list = []
        for h, s in records:
            det_utc = normalize_to_utc(h.detected_at)
            pub_utc = normalize_to_utc(h.publication_date)
            history_list.append({
                "history_id": h.id,
                "status": h.status.value if hasattr(h.status, "value") else str(h.status),
                "access_method_used": h.access_method_used or "AUTO",
                "detected_at": format_utc_and_ist(det_utc),
                "publication_title": h.latest_publication_title or "—",
                "publication_date": pub_utc.strftime("%Y-%m-%d") if pub_utc else "—",
                "publication_period": getattr(h, "publication_period", None) or "—",
                "uploaded_date": getattr(h, "uploaded_date", None) or "—",
                "target_type": getattr(h, "target_type", None) or (tbl.publication_type.value if tbl and hasattr(tbl.publication_type, "value") else str(tbl.publication_type if tbl else "—")),
                "file_hash": getattr(h, "file_hash", None) or getattr(h, "content_hash", None) or "—",
                "document_url": getattr(h, "document_url", None) or getattr(h, "publication_url", None) or "—",
                "response_time_ms": h.response_time_ms or 0,
                "remarks": h.remarks or "—",
            })
        return history_list

    @staticmethod
    def get_table_notifications(session: Session, table_id: int, limit: int = 10) -> List[Dict[str, Any]]:
        """Fetch notification history for a table's parent source."""
        tbl = session.scalar(select(HBSTable).where(HBSTable.id == table_id))
        if not tbl or not tbl.source_id:
            return []

        notif_stmt = (
            select(NotificationLog)
            .where(NotificationLog.source_id == tbl.source_id)
            .order_by(NotificationLog.sent_at.desc())
            .limit(limit)
        )
        records = session.scalars(notif_stmt).all()
        notif_list = []
        for n in records:
            sent_utc = normalize_to_utc(n.sent_at)
            notif_list.append({
                "log_id": n.id,
                "recipient": n.recipient,
                "subject": n.subject,
                "sent_at": format_utc_and_ist(sent_utc),
                "delivery_status": n.delivery_status.value if hasattr(n.delivery_status, "value") else str(n.delivery_status),
                "error_message": n.error_message or "None",
            })
        return notif_list

    @staticmethod
    def get_all_notifications(session: Session, limit: int = 100) -> List[Dict[str, Any]]:
        """Fetch recent system-wide notifications."""
        notif_stmt = (
            select(NotificationLog, Source)
            .join(Source, NotificationLog.source_id == Source.id)
            .order_by(NotificationLog.sent_at.desc())
            .limit(limit)
        )
        records = session.execute(notif_stmt).all()
        data = []
        for n, s in records:
            sent_utc = normalize_to_utc(n.sent_at)
            data.append({
                "log_id": n.id,
                "source_name": s.source_name,
                "organization": s.organization,
                "notification_type": n.notification_type.value if hasattr(n.notification_type, "value") else str(n.notification_type),
                "recipient": n.recipient,
                "subject": n.subject,
                "sent_at": format_utc_and_ist(sent_utc),
                "delivery_status": n.delivery_status.value if hasattr(n.delivery_status, "value") else str(n.delivery_status),
                "error_message": n.error_message or "None",
            })
        return data

    @staticmethod
    def _deduplicate_repeated_title(text: Optional[str]) -> Optional[str]:
        """Collapse accidentally concatenated duplicate titles (e.g. '<title> <title>') without truncating."""
        if text is None:
            return None
        s = text.strip()
        if len(s) < 20:
            return s
        n = len(s)
        # Exact direct concatenation: X + X
        if n % 2 == 0:
            half = n // 2
            if s[:half].strip() == s[half:].strip():
                return s[:half].strip()
        # Concatenation with a single separator (space, newline, pipe, hyphen, semicolon)
        for sep in (" ", "\n", "\r\n", "|", " - ", ";"):
            parts = s.split(sep)
            if len(parts) >= 2 and len(parts) % 2 == 0:
                mid = len(parts) // 2
                left = sep.join(parts[:mid]).strip()
                right = sep.join(parts[mid:]).strip()
                if left and left == right:
                    return left
        return s

    @staticmethod
    def update_table_configuration(
        session: Session,
        table_id: int,
        table_name: str,
        frequency: str,
        access_method: str,
        organization: Optional[str] = None,
        website_url: Optional[str] = None,
        publication_title: Optional[str] = None,
        api_url: Optional[str] = None,
        expected_release_month: int = 0,
        expected_release_day: int = 0,
        active: bool = True,
        publication_type: Optional[str] = None,
        monitoring_endpoint_url: Optional[str] = None,
        monitoring_url: Optional[str] = None,
        publication_target: Optional[str] = None,
        publication_section: Optional[str] = None,
        publication_variant: Optional[str] = None,
        publication_keywords: Optional[str] = None,
        publication_exclude_keywords: Optional[str] = None,
        api_parameters: Optional[str] = None,
        dashboard_parameters: Optional[str] = None,
        publication_name: Optional[str] = None,
        publication_heading: Optional[str] = None,
        publication_parameters: Optional[str] = None,
        target_type: Optional[str] = None,
        preferred_language: Optional[str] = None,
        language_handling: Optional[str] = None,
        clear_api_url: bool = False,
        api_endpoint: Optional[str] = None,
        official_api_endpoint: Optional[str] = None,
        api_base_url: Optional[str] = None,
    ) -> bool:
        """Update table configuration safely and calculate automated next check if frequency changed."""
        tbl = session.scalar(select(HBSTable).where(HBSTable.id == table_id))
        if not tbl:
            return False

        if preferred_language is not None:
            tbl.preferred_language = preferred_language.strip() if preferred_language.strip() else "English"
        if language_handling is not None:
            tbl.language_handling = language_handling.strip() if language_handling.strip() else "AUTO"

        tbl.table_name = table_name.strip()
        new_freq = UpdateFrequency(frequency)
        freq_changed = (tbl.frequency != new_freq)
        tbl.frequency = new_freq
        tbl.access_method = AccessMethod(access_method)
        if target_type:
            tbl.target_type = target_type
        if publication_type:
            pub_norm = normalize_publication_type(publication_type) or "AUTO"
            tbl.publication_type = PublicationType(pub_norm)
        else:
            tbl.publication_type = PublicationType.AUTO
        if normalize_publication_type(publication_type) == "INTERACTIVE_DASHBOARD":
            tbl.target_type = "DASHBOARD"
            if not publication_parameters or not publication_parameters.strip():
                tbl.publication_parameters = None

        # Resolve API endpoint from aliases
        effective_api = None
        for candidate in (api_url, api_endpoint, official_api_endpoint, api_base_url):
            if candidate is not None and str(candidate).strip():
                effective_api = str(candidate).strip()
                break

        if clear_api_url or effective_api == "__CLEAR__":
            tbl.api_url = None
        elif effective_api is not None:
            if not (effective_api.startswith("http://") or effective_api.startswith("https://")):
                raise ValueError(f"API endpoint URL must start with http:// or https:// (received: '{effective_api}')")
            tbl.api_url = effective_api
        # Note: If no new API endpoint provided and clear_api_url is False, tbl.api_url is strictly preserved!

        if api_parameters is not None:
            tbl.api_parameters = api_parameters.strip() if api_parameters.strip() else None
        if dashboard_parameters is not None:
            tbl.dashboard_parameters = dashboard_parameters.strip() if dashboard_parameters.strip() else None
        if publication_parameters is not None:
            tbl.publication_parameters = publication_parameters.strip() if publication_parameters.strip() else None

        heading_val = DashboardService._deduplicate_repeated_title(
            publication_name if publication_name is not None else publication_heading
        )
        if heading_val is not None:
            tbl.publication_name = heading_val.strip() if heading_val.strip() else None

        if publication_target is not None:
            clean_target_val = DashboardService._deduplicate_repeated_title(publication_target) or ""
            tbl.publication_target = clean_target_val.strip() if clean_target_val.strip() else None
        if publication_section is not None:
            tbl.publication_section = publication_section.strip() if publication_section.strip() else None
        if publication_variant is not None:
            tbl.publication_variant = publication_variant.strip() if publication_variant.strip() else None
        if publication_keywords is not None:
            tbl.publication_keywords = publication_keywords.strip() if publication_keywords.strip() else None
        if publication_exclude_keywords is not None:
            tbl.publication_exclude_keywords = publication_exclude_keywords.strip() if publication_exclude_keywords.strip() else None

        endpoint_to_use = monitoring_url if monitoring_url is not None else monitoring_endpoint_url
        if endpoint_to_use is not None:
            clean_endpoint = endpoint_to_use.strip()
            if clean_endpoint:
                if not clean_endpoint.startswith("http://") and not clean_endpoint.startswith("https://"):
                    raise ValueError("Monitoring Endpoint URL must start with http:// or https://")
                tbl.monitoring_endpoint_url = clean_endpoint
            else:
                tbl.monitoring_endpoint_url = None

        # Synchronize simplified logical storage fields without mutating shared sibling sources
        new_org = organization.strip() if (organization is not None and organization.strip()) else None
        new_web = website_url.strip() if (website_url is not None and website_url.strip()) else None
        if new_org:
            tbl.organization = new_org
        if new_web:
            tbl.website_url = new_web

        if tbl.source_id and (new_org or new_web):
            shared_siblings = session.scalar(
                select(func.count(HBSTable.id)).where(
                    HBSTable.source_id == tbl.source_id,
                    HBSTable.id != tbl.id,
                )
            ) or 0
            if shared_siblings == 0 and tbl.source:
                if new_org:
                    tbl.source.organization = new_org
                if new_web:
                    tbl.source.source_url = new_web
            elif tbl.source and (
                (new_org and new_org.lower() != (tbl.source.organization or "").strip().lower())
                or (new_web and new_web.rstrip("/").lower() != (tbl.source.source_url or "").strip().rstrip("/").lower())
            ):
                eff_org = new_org or tbl.organization or tbl.source.organization
                eff_url = new_web or tbl.website_url or tbl.source.source_url
                matched_src = session.scalar(
                    select(Source).where(
                        Source.source_url == eff_url,
                        Source.organization == eff_org,
                    )
                )
                if matched_src is None:
                    unique_name = f"{eff_org} ({tbl.table_number})"
                    if session.scalar(select(Source).where(Source.source_name == unique_name)):
                        unique_name = f"{eff_org} ({tbl.table_number}-{tbl.id})"
                    matched_src = Source(
                        source_name=unique_name,
                        organization=eff_org,
                        source_url=eff_url,
                        publication_name=tbl.publication_title or tbl.table_name,
                        publication_type=tbl.publication_type or PublicationType.AUTO,
                        frequency=new_freq,
                        access_method=tbl.access_method or AccessMethod.AUTO,
                        active=active,
                    )
                    session.add(matched_src)
                    session.flush()
                tbl.source_id = matched_src.id
                tbl.source = matched_src

        clean_pub = (
            DashboardService._deduplicate_repeated_title(publication_title or publication_target or heading_val or "")
            or ""
        ).strip()
        if clean_pub:
            tbl.publication_title = clean_pub
            if tbl.source and not (tbl.source.publication_name or "").strip():
                tbl.source.publication_name = clean_pub

        tbl.updated_at = now_utc()

        # Backend validation for frequency-specific date fields
        if new_freq == UpdateFrequency.DAILY:
            tbl.expected_release_month = None
            tbl.expected_release_day = None
        elif new_freq == UpdateFrequency.IRREGULAR:
            if not expected_release_month or expected_release_month < 1 or expected_release_month > 12:
                raise ValueError("Expected Month (1-12) is required for IRREGULAR frequency.")
            if not expected_release_day or expected_release_day < 1 or expected_release_day > 31:
                raise ValueError("Expected Day (1-31) is required for IRREGULAR frequency.")
            tbl.expected_release_month = expected_release_month
            tbl.expected_release_day = expected_release_day
        elif new_freq in (UpdateFrequency.MONTHLY, UpdateFrequency.WEEKLY):
            tbl.expected_release_month = None
            tbl.expected_release_day = expected_release_day if (expected_release_day and expected_release_day > 0) else None
        else:  # ANNUAL, QUARTERLY
            tbl.expected_release_month = expected_release_month if (expected_release_month and expected_release_month > 0) else None
            tbl.expected_release_day = expected_release_day if (expected_release_day and expected_release_day > 0) else None

        tbl.active = active
        tbl.next_check_at = None

        session.flush()
        return True

    @staticmethod
    def update_source_url(
        session: Session,
        source_id: int,
        source_url: str,
        organization: Optional[str] = None,
        api_url: Optional[str] = None,
    ) -> bool:
        """Update official Source URL and endpoint configuration."""
        src = session.scalar(select(Source).where(Source.id == source_id))
        if not src:
            return False

        src.source_url = source_url.strip()
        if organization:
            src.organization = organization.strip()
        if api_url is not None:
            src.api_url = api_url.strip() if api_url.strip() else None

        session.flush()
        return True

    @staticmethod
    def toggle_table_active(session: Session, table_id: int, active: bool) -> bool:
        """Safely activate or deactivate table without deleting history."""
        tbl = session.scalar(select(HBSTable).where(HBSTable.id == table_id))
        if not tbl:
            return False
        tbl.active = active
        session.flush()
        return True

    @staticmethod
    def toggle_table_hidden(session: Session, table_id: int, is_hidden: bool) -> bool:
        """Safely hide or unhide a table from the default UI view without deleting or modifying monitoring."""
        tbl = session.scalar(select(HBSTable).where(HBSTable.id == table_id))
        if not tbl:
            return False
        tbl.is_hidden = is_hidden
        session.flush()
        return True

    @staticmethod
    def delete_table_permanently(session: Session, table_id: int) -> bool:
        """Permanently delete an HBSTable and all dependent table-level records in a safe transaction.

        Guarantees:
        1. Deletes all table-owned dependent records:
           - MonitoringState
           - PublicationSnapshot
           - DailyTableExecution
           - DailyTableSchedule
           - HBSISDatasetDefinition
           - MonitoringHistory (records for this table)
           - NotificationLog (records for this table)
        2. Deletes the HBSTable itself.
        3. Never deletes or mutates shared Source records.
        4. Updates SchedulerState active tables count if present.
        5. Atomic: commits on success, rolls back on any error.
        """
        tbl = session.scalar(select(HBSTable).where(HBSTable.id == table_id))
        if not tbl:
            return False

        table_num = tbl.table_number

        try:
            # 1. MonitoringState (table-level minimal SHA-256 state)
            session.execute(
                delete(MonitoringState).where(
                    (MonitoringState.table_id == table_id) | (MonitoringState.table_number == table_num)
                )
            )

            # 2. PublicationSnapshot (table-level publication artifacts/snapshots)
            session.execute(
                delete(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == table_id)
            )

            # 3. DailyTableExecution (table-level locks & daily execution state)
            session.execute(
                delete(DailyTableExecution).where(DailyTableExecution.table_id == table_id)
            )

            # 4. DailyTableSchedule (table-level scheduled check times)
            session.execute(
                delete(DailyTableSchedule).where(
                    (DailyTableSchedule.table_id == table_id) | (DailyTableSchedule.table_number == table_num)
                )
            )

            # 5. HBSISDatasetDefinition (table-level mapping definition)
            session.execute(
                delete(HBSISDatasetDefinition).where(HBSISDatasetDefinition.hbs_is_table_id == table_id)
            )

            # 6. MonitoringHistory (table-level check history)
            session.execute(
                delete(MonitoringHistory).where(MonitoringHistory.hbs_table_id == table_id)
            )

            # 7. NotificationLog (table-level notification records)
            session.execute(
                delete(NotificationLog).where(NotificationLog.hbs_table_id == table_id)
            )

            # 8. Delete the table itself
            session.execute(
                delete(HBSTable).where(HBSTable.id == table_id)
            )

            # 9. Update SchedulerState if present
            sched_state = session.get(SchedulerState, 1)
            if sched_state is not None:
                active_count = session.scalar(
                    select(func.count(HBSTable.id)).where(HBSTable.active.is_(True))
                ) or 0
                sched_state.tables_total = active_count

            session.commit()
            logger.info("Table %s (ID %s) and its table-level data permanently deleted.", table_num, table_id)
            return True
        except Exception as exc:
            session.rollback()
            logger.exception("Failed to permanently delete Table %s (ID %s): %s", table_num, table_id, exc)
            raise

    @staticmethod
    def add_new_table(
        session: Session,
        table_number: str,
        table_name: str,
        organization: str,
        source_url: str,
        monitoring_endpoint_url: Optional[str] = None,
        monitoring_url: Optional[str] = None,
        publication_target: Optional[str] = None,
        publication_name: Optional[str] = None,
        publication_section: Optional[str] = None,
        publication_variant: Optional[str] = None,
        publication_keywords: Optional[str] = None,
        publication_exclude_keywords: Optional[str] = None,
        api_url: Optional[str] = None,
        access_method: str = "AUTO",
        frequency: str = "DAILY",
        expected_release_month: int = 0,
        expected_release_day: int = 0,
        api_parameters: Optional[str] = None,
        dashboard_parameters: Optional[str] = None,
        publication_parameters: Optional[str] = None,
        target_type: Optional[str] = None,
        init_check_date: Optional[date] = None,
        init_check_time: Optional[dtime] = None,
        preferred_language: Optional[str] = "English",
        language_handling: Optional[str] = "AUTO",
        publication_type: Optional[str] = "AUTO",
        api_endpoint: Optional[str] = None,
        official_api_endpoint: Optional[str] = None,
        api_base_url: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Validate and add a new HBS-IS table."""
        clean_num = table_number.strip()
        clean_name = table_name.strip()
        clean_org = organization.strip()
        clean_url = source_url.strip()

        if not clean_num or not clean_name or not clean_org or not clean_url:
            return False, "Table Number, Name, Organization, and Source URL are required."

        # Check duplicate table_number
        existing = session.scalar(select(HBSTable).where(HBSTable.table_number == clean_num))
        if existing:
            return False, f"Table Number '{clean_num}' already exists in database."

        # Resolve API endpoint from aliases
        clean_api = None
        for candidate in (api_url, api_endpoint, official_api_endpoint, api_base_url):
            if candidate is not None and str(candidate).strip():
                candidate_str = str(candidate).strip()
                if not (candidate_str.startswith("http://") or candidate_str.startswith("https://")):
                    return False, f"API endpoint URL must start with http:// or https:// (received: '{candidate_str}')"
                clean_api = candidate_str
                break

        freq_enum = UpdateFrequency(frequency)
        pub_norm = normalize_publication_type(publication_type) or "AUTO"
        pub_type_enum = PublicationType(pub_norm)

        # Validate frequency-specific date fields
        if freq_enum == UpdateFrequency.DAILY:
            final_month = None
            final_day = None
        elif freq_enum == UpdateFrequency.IRREGULAR:
            if not expected_release_month or expected_release_month < 1 or expected_release_month > 12:
                return False, "Expected Month (1-12) is required for IRREGULAR frequency."
            if not expected_release_day or expected_release_day < 1 or expected_release_day > 31:
                return False, "Expected Day (1-31) is required for IRREGULAR frequency."
            final_month = expected_release_month
            final_day = expected_release_day
        elif freq_enum in (UpdateFrequency.MONTHLY, UpdateFrequency.WEEKLY):
            final_month = None
            final_day = expected_release_day if (expected_release_day and expected_release_day > 0) else None
        else:
            final_month = expected_release_month if (expected_release_month and expected_release_month > 0) else None
            final_day = expected_release_day if (expected_release_day and expected_release_day > 0) else None

        # Find or create source
        src = session.scalar(select(Source).where(Source.organization == clean_org, Source.source_url == clean_url))
        if not src:
            src = session.scalar(select(Source).where(Source.source_url == clean_url))
        if not src:
            src = Source(
                source_name=f"{clean_org} Data Source",
                organization=clean_org,
                source_url=clean_url,
                publication_name=clean_name,
                publication_type=pub_type_enum,
                frequency=freq_enum,
                expected_release_month=final_month,
                expected_release_day=final_day,
                access_method=AccessMethod(access_method),
                api_url=clean_api,
                preferred_language=preferred_language.strip() if preferred_language and preferred_language.strip() else "English",
                language_handling=language_handling.strip() if language_handling and language_handling.strip() else "AUTO",
            )
            session.add(src)
            session.flush()

        next_chk = None

        raw_end = monitoring_url or monitoring_endpoint_url
        endpoint_to_save = raw_end.strip() if raw_end and raw_end.strip() else clean_url
        pub_title_to_save = (publication_target or publication_name or clean_name).strip()

        tbl = HBSTable(
            table_number=clean_num,
            table_name=clean_name,
            organization=clean_org,
            website_url=endpoint_to_save,
            publication_title=pub_title_to_save,
            publication_name=clean_name,
            publication_type=pub_type_enum,
            frequency=freq_enum,
            expected_release_month=final_month,
            expected_release_day=final_day,
            access_method=AccessMethod(access_method),
            monitoring_endpoint_url=endpoint_to_save,
            publication_target=publication_target.strip() if publication_target and publication_target.strip() else None,
            publication_section=publication_section.strip() if publication_section and publication_section.strip() else None,
            publication_variant=publication_variant.strip() if publication_variant and publication_variant.strip() else None,
            publication_keywords=publication_keywords.strip() if publication_keywords and publication_keywords.strip() else None,
            publication_exclude_keywords=publication_exclude_keywords.strip() if publication_exclude_keywords and publication_exclude_keywords.strip() else None,
            api_url=clean_api,
            api_parameters=api_parameters.strip() if api_parameters and api_parameters.strip() else None,
            dashboard_parameters=dashboard_parameters.strip() if dashboard_parameters and dashboard_parameters.strip() else None,
            publication_parameters=publication_parameters.strip() if publication_parameters and publication_parameters.strip() else None,
            preferred_language=preferred_language.strip() if preferred_language and preferred_language.strip() else "English",
            language_handling=language_handling.strip() if language_handling and language_handling.strip() else "AUTO",
            active=True,
            next_check_at=next_chk,
            source_id=src.id,
        )
        if target_type:
            tbl.target_type = target_type
        if publication_type:
            tbl.publication_type = pub_type_enum
        if normalize_publication_type(publication_type) == "INTERACTIVE_DASHBOARD":
            tbl.target_type = "DASHBOARD"
        session.add(tbl)
        session.flush()
        session.add(HBSISDatasetDefinition(hbs_is_table_id=tbl.id, mapping_status=MappingStatus.UNMAPPED, active=True))
        session.flush()
        return True, f"Table {clean_num} added successfully."

    @staticmethod
    def get_publication_configuration_stats(session: Session) -> Dict[str, Any]:
        """Calculate publication targeting configuration quality metrics across all tables."""
        tables = session.scalars(select(HBSTable)).all()
        total = len(tables)
        configured = 0
        missing_target = 0
        missing_endpoint = 0
        missing_both = 0
        incomplete_tables: List[Dict[str, Any]] = []

        for t in tables:
            has_target = bool(t.publication_target and t.publication_target.strip())
            has_endpoint = bool(t.monitoring_endpoint_url and t.monitoring_endpoint_url.strip())

            if has_target and has_endpoint:
                configured += 1
            elif not has_target and not has_endpoint:
                missing_both += 1
                incomplete_tables.append({
                    "id": t.id,
                    "table_number": t.table_number,
                    "table_name": t.table_name,
                    "organization": t.source.organization if t.source else "Reserve Bank of India",
                    "issue": "Missing Publication Target & Monitoring Endpoint",
                })
            elif not has_target:
                missing_target += 1
                incomplete_tables.append({
                    "id": t.id,
                    "table_number": t.table_number,
                    "table_name": t.table_name,
                    "organization": t.source.organization if t.source else "Reserve Bank of India",
                    "issue": "Missing Publication Target",
                })
            elif not has_endpoint:
                missing_endpoint += 1
                incomplete_tables.append({
                    "id": t.id,
                    "table_number": t.table_number,
                    "table_name": t.table_name,
                    "organization": t.source.organization if t.source else "Reserve Bank of India",
                    "issue": "Missing Monitoring Endpoint",
                })

        return {
            "total_tables": total,
            "configured_count": configured,
            "missing_target_count": missing_target,
            "missing_endpoint_count": missing_endpoint,
            "missing_both_count": missing_both,
            "incomplete_tables": incomplete_tables,
        }

    get_publication_targeting_qc_stats = get_publication_configuration_stats

    @staticmethod
    def get_table_publication_history(
        session: Session,
        table_id: int,
        date_filter: str = "all",
        custom_start: Optional[datetime] = None,
        custom_end: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Fetch publication records and distinct publication count for an HBS table with date filtering."""
        from scrapers.discovery import rank_and_select_latest_candidate

        tbl = session.scalar(select(HBSTable).where(HBSTable.id == table_id))
        if not tbl:
            return {
                "table": None,
                "total_publications_count": 0,
                "total_checks_count": 0,
                "latest_publication": "—",
                "latest_publication_date": "—",
                "publications": [],
            }

        # Query isolated to this specific HBS table ID
        hist_stmt = (
            select(MonitoringHistory)
            .where(
                (MonitoringHistory.hbs_table_id == tbl.id)
                | (
                    (MonitoringHistory.hbs_table_id.is_(None))
                    & (MonitoringHistory.source_id == tbl.source_id)
                )
            )
            .order_by(MonitoringHistory.detected_at.desc())
        )

        records = session.scalars(hist_stmt).all()
        now_dt = now_utc()

        filtered_records = []
        for r in records:
            # Primary filter on publication_date; fallback to detected_at if publication_date is not available
            pub_dt = normalize_to_utc(r.publication_date)
            dt = pub_dt or normalize_to_utc(r.detected_at)

            if not dt:
                filtered_records.append(r)
                continue

            if date_filter == "1y":
                if (now_dt - dt).days <= 365:
                    filtered_records.append(r)
            elif date_filter == "3y":
                if (now_dt - dt).days <= 3 * 365:
                    filtered_records.append(r)
            elif date_filter == "5y":
                if (now_dt - dt).days <= 5 * 365:
                    filtered_records.append(r)
            elif date_filter == "custom":
                if custom_start and dt < custom_start:
                    continue
                if custom_end and dt > custom_end:
                    continue
                filtered_records.append(r)
            else:  # "all"
                filtered_records.append(r)

        # Calculate distinct publication count (distinct editions by title, period, or hash)
        distinct_pubs: set[tuple[str, str, str]] = set()
        pub_list = []
        candidates_for_ranking = []
        accepted_pubs = []
        rejected_candidates = []

        for idx, r in enumerate(filtered_records):
            t = (r.latest_publication_title or tbl.publication_name or "—").strip()
            p = (r.publication_period or "—").strip()
            h = (r.hash_value or "—").strip()
            remarks_str = r.remarks or ""

            pub_date_utc = normalize_to_utc(r.publication_date)
            detected_utc = normalize_to_utc(r.detected_at)
            doc_url = r.latest_publication_url or tbl.monitoring_endpoint_url or "—"
            file_name_val = r.latest_file_name or (doc_url.split("/")[-1].split("?")[0] if "/" in doc_url and not doc_url.endswith("/") else "—")

            is_rejected = (
                "No relevant publication" in remarks_str
                or "does not match" in remarks_str
                or "REJECTED" in remarks_str
                or (not r.hash_value and not r.latest_publication_title)
            )

            if is_rejected:
                rej_reason = remarks_str if remarks_str else "Candidate organization/domain/publication identity does not match configured HBS-IS table."
                rej_title = r.latest_publication_title or "Unmatched Candidate"
                rejected_candidates.append({
                    "history_id": r.id,
                    "title": rej_title,
                    "url": doc_url,
                    "reason": rej_reason,
                    "rejection_reason": rej_reason,
                    "detected_at": format_utc_and_ist(detected_utc) if detected_utc else "—",
                    "status": "REJECTED",
                })
            else:
                if t != "—" or h != "—":
                    distinct_pubs.add((t, p, h))

                pub_item = {
                    "history_id": r.id,
                    "title": r.latest_publication_title or tbl.publication_name or "—",
                    "period": r.publication_period or "—",
                    "reporting_period": r.publication_period or "—",
                    "uploaded_date": getattr(r, "uploaded_date", None) or "—",
                    "source_published_at": r.source_published_at.isoformat() if getattr(r, "source_published_at", None) else None,
                    "source_last_updated_at": r.source_last_updated_at.isoformat() if getattr(r, "source_last_updated_at", None) else None,
                    "source_date_type": getattr(r, "source_date_type", None),
                    "source_date_confidence": getattr(r, "source_date_confidence", None),
                    "source_date_evidence": getattr(r, "source_date_evidence", None),
                    "target_type": getattr(r, "target_type", None) or (tbl.publication_type.value if tbl and hasattr(tbl.publication_type, "value") else str(tbl.publication_type if tbl else "—")),
                    "publication_date": pub_date_utc.strftime("%Y-%m-%d") if pub_date_utc else "—",
                    "url": doc_url,
                    "file_name": file_name_val,
                    "file_hash": r.hash_value or "—",
                    "file_hash_short": f"{r.hash_value[:4]}...{r.hash_value[-4:]}" if r.hash_value and len(r.hash_value) >= 8 else (r.hash_value or "—"),
                    "detected_at": format_utc_and_ist(detected_utc) if detected_utc else "—",
                    "status": r.status.value if hasattr(r.status, "value") else str(r.status),
                    "access_method_used": r.access_method_used or "—",
                    "remarks": r.remarks or "—",
                }
                pub_list.append(pub_item)
                accepted_pubs.append(pub_item)

                candidates_for_ranking.append({
                    "title": pub_item["title"],
                    "url": pub_item["url"],
                    "date": pub_date_utc,
                    "period": pub_item["period"],
                    "file_hash": pub_item["file_hash"],
                    "order_index": idx,
                })

        # Determine latest publication using discovery ranking hierarchy
        selected_latest = rank_and_select_latest_candidate(
            candidates_for_ranking,
            table_name=tbl.table_name,
            publication_name=tbl.publication_name,
        ) if candidates_for_ranking else None

        latest_title = selected_latest["title"] if selected_latest else (tbl.publication_name or "—")
        latest_date_dt = selected_latest.get("date") if selected_latest else None
        latest_date_str = latest_date_dt.strftime("%Y-%m-%d") if latest_date_dt else "—"

        return {
            "table": {
                "id": tbl.id,
                "table_number": tbl.table_number,
                "table_name": tbl.table_name,
                "organization": tbl.source.organization if tbl.source else "Reserve Bank of India",
                "monitoring_endpoint_url": tbl.monitoring_endpoint_url or (tbl.source.source_url if tbl.source else "—"),
                "publication_target": tbl.publication_target or "Not configured",
                "publication_section": tbl.publication_section or "Not configured",
                "publication_variant": tbl.publication_variant or "None",
                "publication_keywords": tbl.publication_keywords or "None",
                "publication_exclude_keywords": tbl.publication_exclude_keywords or "None",
            },
            "total_publications_count": len(distinct_pubs),
            "total_checks_count": len(filtered_records),
            "latest_publication": latest_title,
            "latest_publication_date": latest_date_str,
            "publications": pub_list,
            "accepted_publications": accepted_pubs,
            "rejected_candidates": rejected_candidates,
        }

    @staticmethod
    def get_scheduler_info(session: Session) -> Dict[str, Any]:
        """Return live scheduler status, run-level tracking, and metrics."""
        from services.scheduler_status_service import SchedulerStatusService
        return SchedulerStatusService.get_status_summary(session)

    SAFE_COPY_FIELDS_MAP: Dict[str, str] = {
        "website_url": "Website URL",
        "monitoring_endpoint_url": "Monitoring Endpoint URL",
        "organization": "Organization",
        "access_method": "Access Method",
        "api_url": "Official API Endpoint",
        "api_parameters": "API Parameters",
        "dashboard_parameters": "Dashboard Parameters",
        "publication_parameters": "Publication Listing Parameters",
        "publication_title": "Publication Title",
        "publication_heading": "Publication Heading",
        "publication_name": "Publication Name / Heading",
        "publication_section": "Publication Section",
        "publication_target": "Publication Target",
        "publication_variant": "Publication Variant",
        "publication_keywords": "Publication Keywords",
        "publication_exclude_keywords": "Exclude Keywords",
        "publication_type": "Publication Type",
        "target_type": "Target Type",
        "frequency": "Monitoring Frequency",
        "expected_release_month": "Expected Release Month",
        "expected_release_day": "Expected Release Day",
        "preferred_language": "Preferred Language",
        "language_handling": "Language Handling",
        "active": "Active Status",
    }

    SAFE_COPY_FIELD_KEYS: List[str] = list(SAFE_COPY_FIELDS_MAP.keys())

    PROTECTED_FIELDS: List[str] = [
        "id",
        "table_number",
        "table_name",
        "chapter_name",
        "source_id",
        "source",
        "source_url",
        "created_at",
        "updated_at",
        "last_checked_at",
        "next_check_at",
        "last_status",
        "last_error",
        "last_hash",
        "consecutive_failures",
        "failure_count",
        "retry_count",
        "monitoring_histories",
        "notification_logs",
        "scheduler_states",
        "monitoring_runs",
        "monitoring_state",
        "dataset_definition",
    ]

    @classmethod
    def _get_table_field_val(cls, tbl: HBSTable, fld: str) -> Any:
        """Extract a table-level configuration field value from an HBSTable."""
        if fld in ("publication_name", "publication_heading"):
            val = getattr(tbl, "publication_name", None)
        else:
            val = getattr(tbl, fld, None)
        if hasattr(val, "value"):
            val = val.value
        return val

    @classmethod
    def preview_copy_table_configuration(
        cls,
        session: Session,
        source_table_id: int,
        target_table_ids: List[int],
        fields_to_copy: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Generate a preview/diff of copying configuration from a source table to target tables.

        Args:
            session: Active SQLAlchemy session.
            source_table_id: Database ID of the source HBSTable.
            target_table_ids: List of target HBSTable IDs.
            fields_to_copy: Optional list of field names to copy. If None or empty, all safe fields are previewed.

        Returns:
            Structured dictionary containing source info, targets, effective fields, diffs, and existing config warnings.
        """
        source_tbl = session.scalar(select(HBSTable).where(HBSTable.id == source_table_id))
        if not source_tbl:
            raise ValueError(f"Source table with ID {source_table_id} does not exist.")

        # Exclude source table itself from target list
        filtered_target_ids = [tid for tid in target_table_ids if tid != source_table_id]
        if not filtered_target_ids:
            return {
                "source_table": {
                    "id": source_tbl.id,
                    "table_number": source_tbl.table_number,
                    "table_name": source_tbl.table_name,
                    "organization": source_tbl.source.organization if source_tbl.source else "—",
                },
                "targets": [],
                "fields_to_copy": [],
                "warnings": [],
            }

        targets = session.scalars(select(HBSTable).where(HBSTable.id.in_(filtered_target_ids))).all()
        target_map = {t.id: t for t in targets}
        missing_ids = [tid for tid in filtered_target_ids if tid not in target_map]
        if missing_ids:
            raise ValueError(f"Target table(s) with ID(s) {missing_ids} do not exist.")

        # Determine effective fields to copy (strictly safe fields, never protected fields)
        if not fields_to_copy or "ALL" in fields_to_copy:
            effective_fields = list(cls.SAFE_COPY_FIELD_KEYS)
        else:
            effective_fields = [
                f for f in fields_to_copy
                if f in cls.SAFE_COPY_FIELDS_MAP and f not in cls.PROTECTED_FIELDS
            ]

        # Extract source configuration values
        source_config: Dict[str, Any] = {}
        for f in effective_fields:
            source_config[f] = cls._get_table_field_val(source_tbl, f)

        target_previews = []
        warnings = []

        for target in targets:
            current_config: Dict[str, Any] = {}
            new_config: Dict[str, Any] = {}
            field_diffs: Dict[str, Dict[str, Any]] = {}

            # Detect if target already has existing monitoring configuration
            has_existing_config = bool(
                target.monitoring_endpoint_url
                or target.api_url
                or getattr(target, "api_parameters", None)
                or getattr(target, "dashboard_parameters", None)
                or getattr(target, "publication_parameters", None)
                or target.publication_target
                or target.publication_section
                or target.publication_keywords
            )

            for f in effective_fields:
                curr_val = cls._get_table_field_val(target, f)
                current_config[f] = curr_val

                new_val = source_config.get(f)
                new_config[f] = new_val

                field_diffs[f] = {
                    "field_label": cls.SAFE_COPY_FIELDS_MAP.get(f, f),
                    "current": curr_val,
                    "new": new_val,
                    "will_change": (curr_val != new_val),
                }

            if has_existing_config:
                warnings.append({
                    "target_id": target.id,
                    "table_number": target.table_number,
                    "table_name": target.table_name,
                    "warning": f"Table {target.table_number} already has existing monitoring configuration. Overwriting will replace the selected fields.",
                })

            target_previews.append({
                "id": target.id,
                "table_number": target.table_number,
                "table_name": target.table_name,
                "organization": target.source.organization if target.source else "—",
                "has_existing_config": has_existing_config,
                "current_config": current_config,
                "new_config": new_config,
                "field_diffs": field_diffs,
            })

        return {
            "source_table": {
                "id": source_tbl.id,
                "table_number": source_tbl.table_number,
                "table_name": source_tbl.table_name,
                "organization": source_tbl.source.organization if source_tbl.source else "—",
                "source_name": source_tbl.source.source_name if source_tbl.source else "—",
                "config": source_config,
            },
            "targets": target_previews,
            "fields_to_copy": effective_fields,
            "field_labels": {f: cls.SAFE_COPY_FIELDS_MAP.get(f, f) for f in effective_fields},
            "warnings": warnings,
        }

    @classmethod
    def copy_table_configuration(
        cls,
        session: Session,
        source_table_id: int,
        target_table_ids: List[int],
        fields_to_copy: Optional[List[str]] = None,
        overwrite_existing: bool = True,
        skip_table_ids: Optional[List[int]] = None,
        user_audit: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically copy safe configuration fields from a source table to target tables.

        Strict Rules:
        1. Configuration-only: NEVER copy id, table_number, table_name, monitoring_histories,
           notification_logs, scheduler_states, baseline hashes, last_checked_at, or retry_count.
        2. Atomic Transaction: Entire operation rolls back if any target fails.
        3. Source Sharing: If source_id is copied, reuses existing Source record without cloning.
        4. Independent Overrides: Target tables receive independent field values and remain independently editable.
        5. Baseline Isolation: Target baseline hashes and monitoring histories are 100% preserved.

        Args:
            session: Active SQLAlchemy session.
            source_table_id: Database ID of the source HBSTable.
            target_table_ids: List of target HBSTable IDs.
            fields_to_copy: Optional list of field names to copy. If None or empty, all safe fields are copied.
            overwrite_existing: If False, skips tables that already have existing configuration.
            skip_table_ids: Explicit list of table IDs to skip.
            user_audit: Optional user identity string for audit trail.

        Returns:
            Dictionary containing operation status, updated counts, affected table numbers, and fields copied.
        """
        source_tbl = session.scalar(select(HBSTable).where(HBSTable.id == source_table_id))
        if not source_tbl:
            raise ValueError(f"Source table with ID {source_table_id} does not exist.")

        filtered_target_ids = [tid for tid in (target_table_ids or []) if tid != source_table_id]
        if not filtered_target_ids:
            return {
                "success": False,
                "message": "No valid target tables selected." if not target_table_ids else "Source table cannot be copied onto itself.",
                "source_table_id": source_tbl.id,
                "source_table_number": source_tbl.table_number,
                "updated_count": 0,
                "skipped_count": 0,
                "target_table_ids": [],
                "target_table_numbers": [],
                "fields_copied": [],
            }

        targets = session.scalars(select(HBSTable).where(HBSTable.id.in_(filtered_target_ids))).all()
        target_map = {t.id: t for t in targets}
        missing_ids = [tid for tid in filtered_target_ids if tid not in target_map]
        if missing_ids:
            raise ValueError(f"Target table(s) with ID(s) {missing_ids} do not exist.")

        # Determine effective fields to copy (strictly safe table-scoped fields)
        if not fields_to_copy or "ALL" in fields_to_copy:
            effective_fields = list(cls.SAFE_COPY_FIELD_KEYS)
        else:
            effective_fields = [
                f for f in fields_to_copy
                if f in cls.SAFE_COPY_FIELDS_MAP and f not in cls.PROTECTED_FIELDS
            ]

        if not effective_fields:
            return {
                "success": False,
                "message": "No valid configuration fields selected for copying.",
                "source_table_id": source_tbl.id,
                "source_table_number": source_tbl.table_number,
                "updated_count": 0,
                "skipped_count": 0,
                "target_table_ids": [],
                "target_table_numbers": [],
                "fields_copied": [],
            }

        skip_set = set(skip_table_ids or [])
        updated_targets: List[HBSTable] = []
        skipped_targets: List[HBSTable] = []

        # Execute atomically within a savepoint/nested transaction
        try:
            with session.begin_nested():
                for target in targets:
                    if target.id in skip_set:
                        skipped_targets.append(target)
                        continue

                    has_existing_config = bool(
                        target.monitoring_endpoint_url
                        or target.api_url
                        or getattr(target, "api_parameters", None)
                        or getattr(target, "dashboard_parameters", None)
                        or getattr(target, "publication_parameters", None)
                        or target.publication_target
                        or target.publication_section
                        or target.publication_keywords
                    )

                    if not overwrite_existing and has_existing_config:
                        skipped_targets.append(target)
                        continue

                    # Copy each selected safe table-scoped field
                    for field in effective_fields:
                        if field in ("publication_name", "publication_heading"):
                            source_val = getattr(source_tbl, "publication_name", None)
                            target.publication_name = str(source_val) if (source_val is not None and str(source_val).strip()) else None
                        elif field == "publication_title":
                            source_val = getattr(source_tbl, "publication_title", None)
                            if source_val is not None:
                                target.publication_title = str(source_val).strip() or target.publication_title
                        elif field == "website_url":
                            source_val = getattr(source_tbl, "website_url", None)
                            if source_val is not None:
                                target.website_url = str(source_val).strip()
                        elif field == "organization":
                            source_val = getattr(source_tbl, "organization", None)
                            if source_val is not None:
                                target.organization = str(source_val).strip() or target.organization
                        elif field == "monitoring_endpoint_url":
                            source_val = source_tbl.monitoring_endpoint_url
                            target.monitoring_endpoint_url = str(source_val) if (source_val is not None and str(source_val).strip()) else None
                        elif field == "access_method":
                            target.access_method = source_tbl.access_method
                        elif field == "api_url":
                            source_val = source_tbl.api_url
                            target.api_url = str(source_val) if (source_val is not None and str(source_val).strip()) else None
                        elif field == "api_parameters":
                            source_val = source_tbl.api_parameters
                            target.api_parameters = str(source_val) if (source_val is not None and str(source_val).strip()) else None
                        elif field == "dashboard_parameters":
                            source_val = getattr(source_tbl, "dashboard_parameters", None)
                            if source_val is not None:
                                if isinstance(source_val, (dict, list)):
                                    import copy, json
                                    target.dashboard_parameters = json.dumps(copy.deepcopy(source_val))
                                else:
                                    try:
                                        import copy, json
                                        parsed = json.loads(source_val)
                                        target.dashboard_parameters = json.dumps(copy.deepcopy(parsed))
                                    except Exception:
                                        target.dashboard_parameters = str(source_val) if str(source_val).strip() else None
                            else:
                                target.dashboard_parameters = None
                        elif field == "publication_parameters":
                            source_val = getattr(source_tbl, "publication_parameters", None)
                            if source_val is not None:
                                if isinstance(source_val, (dict, list)):
                                    import copy, json
                                    target.publication_parameters = json.dumps(copy.deepcopy(source_val))
                                else:
                                    try:
                                        import copy, json
                                        parsed = json.loads(source_val)
                                        target.publication_parameters = json.dumps(copy.deepcopy(parsed))
                                    except Exception:
                                        target.publication_parameters = str(source_val) if str(source_val).strip() else None
                            else:
                                target.publication_parameters = None
                        elif field == "publication_section":
                            source_val = source_tbl.publication_section
                            target.publication_section = str(source_val) if (source_val is not None and str(source_val).strip()) else None
                        elif field == "publication_target":
                            source_val = source_tbl.publication_target
                            target.publication_target = str(source_val) if (source_val is not None and str(source_val).strip()) else None
                        elif field == "publication_variant":
                            source_val = source_tbl.publication_variant
                            target.publication_variant = str(source_val) if (source_val is not None and str(source_val).strip()) else None
                        elif field == "publication_keywords":
                            source_val = source_tbl.publication_keywords
                            target.publication_keywords = str(source_val) if (source_val is not None and str(source_val).strip()) else None
                        elif field == "publication_exclude_keywords":
                            source_val = source_tbl.publication_exclude_keywords
                            target.publication_exclude_keywords = str(source_val) if (source_val is not None and str(source_val).strip()) else None
                        elif field == "publication_type":
                            target.publication_type = source_tbl.publication_type
                        elif field == "target_type":
                            target.target_type = getattr(source_tbl, "target_type", None)
                        elif field == "preferred_language":
                            target.preferred_language = getattr(source_tbl, "preferred_language", None)
                        elif field == "language_handling":
                            target.language_handling = getattr(source_tbl, "language_handling", None)
                        elif field == "frequency":
                            target.frequency = source_tbl.frequency
                        elif field == "expected_release_month":
                            target.expected_release_month = source_tbl.expected_release_month
                        elif field == "expected_release_day":
                            target.expected_release_day = source_tbl.expected_release_day
                        elif field == "active":
                            target.active = bool(source_tbl.active)

                    # Note: Target table preserves its own schedule, next_check_at, and baseline hash
                    target.updated_at = now_utc()

                    # Audit remark
                    audit_fields_str = ", ".join(effective_fields)
                    audit_user_str = f" by {user_audit}" if user_audit else ""
                    audit_msg = (
                        f"Configuration copied from Table {source_tbl.table_number} ({audit_fields_str}){audit_user_str} "
                        f"at {now_utc().strftime('%Y-%m-%d %H:%M:%S UTC')}"
                    )
                    target.remarks = f"{target.remarks}\n{audit_msg}".strip() if target.remarks else audit_msg

                    updated_targets.append(target)

                session.flush()

        except Exception as exc:
            logger.exception("Failed to copy configuration from Table %s: %s", source_tbl.table_number, exc)
            raise

        msg = (
            f"Configuration copied successfully from Table {source_tbl.table_number} "
            f"to {len(updated_targets)} table(s)."
        )
        if skipped_targets:
            msg += f" ({len(skipped_targets)} table(s) skipped)."

        return {
            "success": True,
            "message": msg,
            "source_table_id": source_tbl.id,
            "source_table_number": source_tbl.table_number,
            "source_table_name": source_tbl.table_name,
            "target_table_ids": [t.id for t in updated_targets],
            "target_table_numbers": [t.table_number for t in updated_targets],
            "updated_count": len(updated_targets),
            "skipped_count": len(skipped_targets),
            "skipped_table_ids": [t.id for t in skipped_targets],
            "skipped_table_numbers": [t.table_number for t in skipped_targets],
            "fields_copied": effective_fields,
        }

    @classmethod
    def apply_copy_configuration(
        cls,
        session: Session,
        source_table_number: str,
        target_table_numbers: List[str],
        fields: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Convenience wrapper for copy_table_configuration using table numbers."""
        src = session.scalar(select(HBSTable).where(HBSTable.table_number == str(source_table_number)))
        if not src:
            raise ValueError(f"Source table {source_table_number} not found.")
        targets = session.scalars(select(HBSTable).where(HBSTable.table_number.in_([str(n) for n in target_table_numbers]))).all()
        target_ids = [t.id for t in targets]
        return cls.copy_table_configuration(
            session=session,
            source_table_id=src.id,
            target_table_ids=target_ids,
            fields_to_copy=fields,
        )


validate_official_api_url = DashboardService.validate_official_api_url

