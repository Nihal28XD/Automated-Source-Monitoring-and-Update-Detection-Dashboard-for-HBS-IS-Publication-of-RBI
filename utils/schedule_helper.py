"""Centralized scheduling helper, daytime monitoring window, and bounded jitter calculations.

This module is the SINGLE SOURCE OF TRUTH for:
1. Configurable daytime monitoring window: default 08:00 IST - 20:00 IST (Monday - Sunday).
2. Overnight quiet hours detection (20:00 - 08:00 IST) and routine execution gating.
3. Per-table daytime schedule distribution across the monitoring window.
4. Bounded jitter calculation (default ±30 minutes) strictly clamped to the daytime window.
5. Persistent table scheduling, daily recurrence, and bounded retry policy.
6. Safe IST <-> UTC conversions without naive/aware datetime errors.
"""

from __future__ import annotations

import hashlib
import logging
import random
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from sqlalchemy import select
from sqlalchemy.orm import Session

from config.settings import settings
from database.models import (
    DailyTableExecution,
    DailyTableSchedule,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    Source,
    UpdateFrequency,
)
from utils.helpers import normalize_to_utc, now_utc

logger = logging.getLogger(__name__)

try:
    from zoneinfo import ZoneInfo
except ImportError:
    try:
        from backports.zoneinfo import ZoneInfo
    except ImportError:
        ZoneInfo = None


def get_scheduler_timezone() -> Any:
    """Return timezone object for settings.scheduler_timezone ('Asia/Kolkata')."""
    tz_name = getattr(settings, "scheduler_timezone", "Asia/Kolkata")
    if ZoneInfo is not None:
        try:
            return ZoneInfo(tz_name)
        except Exception:
            pass
    return timezone(timedelta(hours=5, minutes=30))


# Single configuration definition for India Standard Time (Asia/Kolkata)
IST = get_scheduler_timezone()

# Allowed monitoring window constants (default 08:00 to 20:00 IST)
WINDOW_START_TIME = dtime(8, 0)
WINDOW_END_TIME = dtime(20, 0)
WINDOW_DURATION_MINUTES = 720  # 12 hours (08:00 - 20:00 IST)


def get_current_ist(dt: Optional[datetime] = None) -> datetime:
    """Return the given datetime (or now) converted to timezone-aware Asia/Kolkata (IST)."""
    norm = normalize_to_utc(dt) or now_utc()
    tz = get_scheduler_timezone()
    return norm.astimezone(tz)


def get_window_time_parts(time_str: Optional[str] = None) -> Tuple[int, int]:
    """Parse 'HH:MM' string into (hour, minute) tuple."""
    raw = (time_str or "08:00").strip()
    parts = raw.split(":")
    if len(parts) >= 2:
        try:
            return int(parts[0]), int(parts[1])
        except ValueError:
            pass
    return 8, 0


def get_window_start_time() -> dtime:
    """Return the configured window start time object (default 08:00 IST)."""
    h, m = get_window_time_parts(settings.scheduler_window_start)
    return dtime(h, m)


def get_window_end_time() -> dtime:
    """Return the configured window end time object (default 20:00 IST)."""
    h, m = get_window_time_parts(settings.scheduler_window_end)
    return dtime(h, m)


def get_window_duration_minutes() -> int:
    """Return total minutes in the daytime monitoring window."""
    start_t = get_window_start_time()
    end_t = get_window_end_time()
    start_mins = start_t.hour * 60 + start_t.minute
    end_mins = end_t.hour * 60 + end_t.minute
    duration = end_mins - start_mins
    return duration if duration > 0 else 720


def is_within_monitoring_window(dt: Optional[datetime] = None) -> bool:
    """Check whether a datetime (or current time) is within configured daytime monitoring window.

    By default: True if time is between 08:00 IST and 20:00 IST; False outside (20:00 - 08:00 IST).
    """
    ist_dt = get_current_ist(dt)
    current_time = ist_dt.time()
    start_t = get_window_start_time()
    end_t = get_window_end_time()
    return start_t <= current_time <= end_t


def get_monitoring_window(target_date: Optional[date] = None) -> Tuple[datetime, datetime]:
    """Return the (start, end) datetime window in IST for a given calendar date."""
    d = target_date or get_current_ist().date()
    tz = get_scheduler_timezone()
    window_start = datetime.combine(d, get_window_start_time(), tzinfo=tz)
    window_end = datetime.combine(d, get_window_end_time(), tzinfo=tz)
    return window_start, window_end


def get_table_nominal_offset_minutes(
    table_number: Optional[str] = None,
    total_tables: int = 183,
    window_duration_minutes: Optional[int] = None,
) -> int:
    """Compute deterministic nominal offset minutes from window start for a given table."""
    num_val = 0
    if table_number:
        digits = "".join(c for c in str(table_number) if c.isdigit())
        if digits:
            try:
                num_val = int(digits)
            except ValueError:
                pass
    total = max(total_tables, num_val, 1)
    duration = window_duration_minutes if window_duration_minutes is not None else get_window_duration_minutes()

    if table_number:
        if num_val > 0:
            idx = max(0, num_val - 1) % total
        else:
            idx = abs(hash(str(table_number))) % total
    else:
        idx = 0

    return int((idx / total) * duration)


def get_table_nominal_time(
    table_number: Optional[str] = None,
    target_date: Optional[date] = None,
    total_tables: int = 183,
) -> datetime:
    """Calculate the deterministic nominal daytime check time in IST for a table on target date."""
    d = target_date or get_current_ist().date()
    window_start, window_end = get_monitoring_window(d)
    offset_mins = get_table_nominal_offset_minutes(table_number, total_tables=total_tables)
    nominal_dt = window_start + timedelta(minutes=offset_mins)
    if nominal_dt > window_end:
        nominal_dt = window_end
    return nominal_dt


def extract_table_id_and_number(tbl: Any) -> Tuple[Optional[int], str]:
    """Extract (table_id, table_number_str) uniformly from ORM models, dicts, strings, or integers."""
    if isinstance(tbl, dict):
        tbl_id = tbl.get("id")
        tbl_num = str(tbl.get("table_number") or (f"{int(tbl_id):03d}" if tbl_id is not None else ""))
    elif hasattr(tbl, "table_number"):
        tbl_id = getattr(tbl, "id", None)
        tbl_num = str(getattr(tbl, "table_number", ""))
    elif hasattr(tbl, "id"):
        tbl_id = getattr(tbl, "id")
        tbl_num = str(tbl_id)
    else:
        tbl_id = None
        tbl_num = str(tbl)
    return tbl_id, tbl_num.strip()


def compute_table_daily_seed(
    table_identifier: Union[int, str, Any],
    target_date: date,
    scheduler_seed: Optional[str] = None,
) -> int:
    """Derive a 64-bit deterministic integer seed from (table_identifier, target_date, scheduler_seed).

    Uses SHA-256 to guarantee identical values across all processes, environments, and Python restarts.
    Accepts table objects, table IDs, table numbers, or dictionaries uniformly.
    """
    _, tbl_num = extract_table_id_and_number(table_identifier)
    ident_str = tbl_num
    digits = "".join(filter(str.isdigit, ident_str))
    if digits and digits == ident_str:
        ident_str = f"{int(digits):03d}"

    s_seed = scheduler_seed or getattr(settings, "scheduler_seed", "rbi_monitor_scheduler_salt")
    payload = f"{ident_str}_{target_date.isoformat()}_{s_seed}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return int(digest[:16], 16)


def calculate_jitter_offset(
    table_number: Optional[str] = None,
    date_seed: Optional[date] = None,
    max_jitter_minutes: Optional[int] = None,
    scheduler_seed: Optional[str] = None,
) -> int:
    """Calculate bounded jitter offset in minutes (default ±30 minutes).

    Uses deterministic SHA-256 hashing on (table_number, date_seed, scheduler_seed)
    for process-independent consistency across scheduler restarts.
    """
    if not getattr(settings, "scheduler_jitter_enabled", True):
        return 0

    j_max = (
        max_jitter_minutes
        if max_jitter_minutes is not None
        else getattr(settings, "scheduler_jitter_minutes", 30)
    )
    if j_max <= 0:
        return 0

    d = date_seed or get_current_ist().date()
    t_id = table_number if table_number is not None else "001"
    seed_val = compute_table_daily_seed(t_id, d, scheduler_seed)
    span = 2 * j_max + 1
    return (seed_val % span) - j_max


def calculate_daily_table_offset(
    table_identifier: Union[int, str],
    target_date: date,
    max_variation_minutes: Optional[int] = None,
    scheduler_seed: Optional[str] = None,
) -> int:
    """Calculate deterministic bounded daily variation offset in minutes for a table on target_date."""
    max_var = (
        max_variation_minutes
        if max_variation_minutes is not None
        else getattr(settings, "scheduler_daily_variation_minutes", 240)
    )
    return calculate_jitter_offset(
        table_number=str(table_identifier),
        date_seed=target_date,
        max_jitter_minutes=max_var,
        scheduler_seed=scheduler_seed,
    )


def calculate_table_next_check(
    table_number: Optional[str] = None,
    frequency: Optional[Any] = "DAILY",
    from_time: Optional[datetime] = None,
    expected_release_month: Optional[int] = None,
    expected_release_day: Optional[int] = None,
    apply_jitter: bool = True,
    max_jitter_minutes: Optional[int] = None,
    total_tables: int = 183,
) -> datetime:
    """Calculate the next scheduled check datetime in UTC with daytime window clamping.

    Guarantees:
    1. Returns timezone-aware UTC datetime.
    2. Scheduled time in IST is strictly within [scheduler_window_start, scheduler_window_end].
    3. Respects frequency (DAILY, WEEKLY, MONTHLY, QUARTERLY, ANNUAL, IRREGULAR).
    4. Jitter is bounded and clamped strictly inside the monitoring window.
    """
    ref_ist = get_current_ist(from_time)
    freq_str = str(frequency.value if hasattr(frequency, "value") else (frequency or "DAILY")).upper()
    total_t = max(total_tables, 183)

    # 1. Determine target calendar date
    if freq_str == "DAILY":
        # Check today's nominal time + jitter
        today_window_start, today_window_end = get_monitoring_window(ref_ist.date())
        today_nominal = get_table_nominal_time(table_number, ref_ist.date(), total_tables=total_t)
        j_today = calculate_jitter_offset(table_number, ref_ist.date(), max_jitter_minutes) if apply_jitter else 0
        today_scheduled = max(today_window_start, min(today_window_end, today_nominal + timedelta(minutes=j_today)))

        # If today is within window and today's scheduled time is still in the future:
        if ref_ist < today_window_end and today_scheduled > ref_ist:
            target_date = ref_ist.date()
        else:
            target_date = ref_ist.date() + timedelta(days=1)

    elif freq_str == "WEEKLY":
        target_date = ref_ist.date() + timedelta(days=7)

    elif freq_str == "MONTHLY":
        if expected_release_day and 1 <= expected_release_day <= 31:
            curr_y, curr_m = ref_ist.year, ref_ist.month
            try:
                target_this_m = date(curr_y, curr_m, min(expected_release_day, 28))
            except ValueError:
                target_this_m = date(curr_y, curr_m, 28)

            if target_this_m > ref_ist.date():
                target_date = target_this_m
            else:
                next_m = curr_m + 1 if curr_m < 12 else 1
                next_y = curr_y if curr_m < 12 else curr_y + 1
                try:
                    target_date = date(next_y, next_m, min(expected_release_day, 28))
                except ValueError:
                    target_date = date(next_y, next_m, 28)
        else:
            target_date = ref_ist.date() + timedelta(days=30)

    elif freq_str == "QUARTERLY":
        target_date = ref_ist.date() + timedelta(days=90)

    elif freq_str == "ANNUAL":
        if (
            expected_release_month
            and expected_release_day
            and 1 <= expected_release_month <= 12
            and 1 <= expected_release_day <= 31
        ):
            try:
                target_this_y = date(ref_ist.year, expected_release_month, min(expected_release_day, 28))
            except ValueError:
                target_this_y = date(ref_ist.year, expected_release_month, 28)

            if target_this_y > ref_ist.date():
                target_date = target_this_y
            else:
                try:
                    target_date = date(ref_ist.year + 1, expected_release_month, min(expected_release_day, 28))
                except ValueError:
                    target_date = date(ref_ist.year + 1, expected_release_month, 28)
        else:
            target_date = ref_ist.date() + timedelta(days=365)

    elif freq_str == "IRREGULAR":
        if (
            expected_release_month
            and expected_release_day
            and 1 <= expected_release_month <= 12
            and 1 <= expected_release_day <= 31
        ):
            try:
                target_this_y = date(ref_ist.year, expected_release_month, min(expected_release_day, 28))
            except ValueError:
                target_this_y = date(ref_ist.year, expected_release_month, 28)

            if target_this_y >= ref_ist.date():
                target_date = target_this_y
            else:
                try:
                    target_date = date(ref_ist.year + 1, expected_release_month, min(expected_release_day, 28))
                except ValueError:
                    target_date = date(ref_ist.year + 1, expected_release_month, 28)
        else:
            target_date = ref_ist.date() + timedelta(days=30)

    else:
        target_date = ref_ist.date() + timedelta(days=1)

    # 2. Calculate nominal daytime slot on target date
    nominal_ist = get_table_nominal_time(table_number, target_date, total_tables=total_t)
    window_start_ist, window_end_ist = get_monitoring_window(target_date)

    # 3. Apply bounded jitter and strictly clamp to [window_start, window_end]
    jitter_offset = calculate_jitter_offset(table_number, target_date, max_jitter_minutes) if apply_jitter else 0
    raw_scheduled_ist = nominal_ist + timedelta(minutes=jitter_offset)
    scheduled_ist = max(window_start_ist, min(window_end_ist, raw_scheduled_ist))

    return scheduled_ist.astimezone(timezone.utc)


def calculate_retry_check_time(
    current_time: Optional[datetime] = None,
    retry_attempt: int = 0,
) -> Optional[datetime]:
    """Calculate bounded retry datetime within the current daytime window.

    Returns:
        Timezone-aware UTC datetime if retry is eligible within current window; None otherwise.
    """
    if retry_attempt >= settings.scheduler_max_retries:
        return None

    curr_ist = get_current_ist(current_time)
    retry_ist = curr_ist + timedelta(minutes=settings.scheduler_retry_delay_minutes)
    _, window_end_ist = get_monitoring_window(retry_ist.date())

    if retry_ist <= window_end_ist:
        return retry_ist.astimezone(timezone.utc)

    return None


def calculate_next_check(
    frequency: Optional[Any] = "DAILY",
    from_time: Optional[datetime] = None,
    expected_release_month: Optional[int] = None,
    expected_release_day: Optional[int] = None,
    table_number: Optional[str] = None,
    apply_jitter: bool = True,
    max_jitter_minutes: Optional[int] = None,
    use_scheduler_time: bool = False,
) -> datetime:
    """Wrapper preserving backward compatibility with prior calculate_next_check callers."""
    return calculate_table_next_check(
        table_number=table_number,
        frequency=frequency,
        from_time=from_time,
        expected_release_month=expected_release_month,
        expected_release_day=expected_release_day,
        apply_jitter=apply_jitter,
        max_jitter_minutes=max_jitter_minutes,
    )


def calculate_next_daily_run(
    from_time: Optional[datetime] = None,
    scheduler_time_str: Optional[str] = None,
) -> datetime:
    """Calculate next daily run window start time or specific clock time."""
    ref_ist = get_current_ist(from_time)
    if scheduler_time_str:
        h, m = get_window_time_parts(scheduler_time_str)
        run_time = dtime(h, m)
    else:
        run_time = get_window_start_time()
    today_start_ist = datetime.combine(ref_ist.date(), run_time, tzinfo=IST)
    if ref_ist < today_start_ist:
        target_ist = today_start_ist
    else:
        target_ist = datetime.combine(ref_ist.date() + timedelta(days=1), run_time, tzinfo=IST)
    return target_ist.astimezone(timezone.utc)


def get_scheduler_time_parts(time_str: Optional[str] = None) -> Tuple[int, int]:
    """Return (hour, minute) parsed from scheduler time configuration."""
    return get_window_time_parts(time_str or settings.scheduler_window_start)


def get_scheduler_time(time_str: Optional[str] = None) -> dtime:
    """Return dtime object for the configured scheduler time."""
    h, m = get_scheduler_time_parts(time_str)
    return dtime(h, m)


def format_table_check_log(
    table_number: str,
    nominal_time: datetime,
    jitter_minutes: int,
    scheduled_time: datetime,
    started_time: datetime,
    completed_time: datetime,
    status: str,
) -> str:
    """Format structured table check log message as required."""
    nom_ist = nominal_time.astimezone(IST).strftime("%H:%M IST")
    sched_ist = scheduled_time.astimezone(IST).strftime("%H:%M IST")
    start_ist = started_time.astimezone(IST).strftime("%H:%M:%S IST")
    comp_ist = completed_time.astimezone(IST).strftime("%H:%M:%S IST")
    j_str = f"+{jitter_minutes}" if jitter_minutes >= 0 else str(jitter_minutes)
    return (
        f"TABLE {table_number}\n"
        f"Nominal: {nom_ist}\n"
        f"Jitter: {j_str} min\n"
        f"Scheduled: {sched_ist}\n"
        f"Started: {start_ist}\n"
        f"Completed: {comp_ist}\n"
        f"Status: {status}"
    )


def format_schedule_log(
    table_number: str,
    frequency: Any,
    next_check_utc: datetime,
    jitter_minutes: int = 0,
) -> str:
    """Format structured scheduling log message."""
    freq_str = str(frequency.value if hasattr(frequency, "value") else frequency)
    ist_dt = next_check_utc.astimezone(IST)
    return (
        f"Scheduled:\n"
        f"Table={table_number}\n"
        f"Frequency={freq_str}\n"
        f"MonitoringWindow={settings.scheduler_window_start}-{settings.scheduler_window_end} IST\n"
        f"NextCheck={ist_dt.strftime('%Y-%m-%d %H:%M')} IST"
    )


def format_deferral_log(
    table_number: str,
    current_utc: datetime,
    next_check_utc: datetime,
    reason: Optional[str] = None,
) -> str:
    """Format structured deferral log message."""
    curr_ist = current_utc.astimezone(IST)
    next_ist = next_check_utc.astimezone(IST)
    r = reason or f"Outside daytime monitoring window ({settings.scheduler_window_start}-{settings.scheduler_window_end} IST)"
    return (
        f"Deferred:\n"
        f"Table={table_number}\n"
        f"CurrentTime={curr_ist.strftime('%H:%M')} IST\n"
        f"Status=DEFERRED\n"
        f"Reason={r}\n"
        f"NextCheck={next_ist.strftime('%Y-%m-%d %H:%M')} IST"
    )


# ─── Daily Execution Tracking & Deduplication (Restart Safety) ───────────────


def build_execution_key(table_id: int, monitoring_date: Optional[date] = None) -> str:
    """Generate deterministic logical execution key: table_id + monitoring_date."""
    d = monitoring_date or get_current_ist().date()
    return f"{table_id}:{d.isoformat()}"


def record_daily_table_execution(
    session: Session,
    table_id: int,
    monitoring_date: Optional[date] = None,
    status: str = "COMPLETED",
    executed_at: Optional[datetime] = None,
) -> DailyTableExecution:
    """Persist or update daily execution state in PostgreSQL/SQLite.

    Guarantees:
    - Unique logical execution key (table_id + monitoring_date).
    - Idempotent: safe against duplicate runs on worker restart.
    """
    m_date = monitoring_date or get_current_ist(executed_at).date()
    exec_key = build_execution_key(table_id, m_date)
    exec_time = normalize_to_utc(executed_at) or now_utc()

    try:
        existing = session.scalar(
            select(DailyTableExecution).where(DailyTableExecution.execution_key == exec_key)
        )
        if existing:
            existing.status = status
            existing.executed_at = exec_time
            existing.updated_at = now_utc()
            return existing

        daily_exec = DailyTableExecution(
            table_id=table_id,
            monitoring_date=m_date,
            execution_key=exec_key,
            status=status,
            executed_at=exec_time,
            created_at=now_utc(),
            updated_at=now_utc(),
        )
        session.add(daily_exec)
        session.flush()
        return daily_exec
    except Exception as exc:
        logger.debug("record_daily_table_execution fallback/race note: %s", exc)
        existing = session.scalar(
            select(DailyTableExecution).where(DailyTableExecution.execution_key == exec_key)
        )
        if existing:
            return existing
        raise


def is_table_checked_today(
    session: Session,
    table_id: int,
    target_date: Optional[date] = None,
) -> bool:
    """Check whether a table has already been successfully checked on target_date (default today in IST).

    Checks:
    1. DailyTableExecution by logical execution key (table_id + monitoring_date).
    2. MonitoringHistory for target date in Asia/Kolkata timezone.
    3. HBSTable.last_checked_at on target date in Asia/Kolkata timezone.
    """
    t_date = target_date or get_current_ist().date()
    exec_key = build_execution_key(table_id, t_date)

    # 1. Primary check: DailyTableExecution
    existing_exec = session.scalar(
        select(DailyTableExecution).where(DailyTableExecution.execution_key == exec_key)
    )
    if existing_exec is not None:
        status_str = str(existing_exec.status).upper()
        if status_str in ("SUCCESS", "NO_NEW_DATA", "UPDATED", "SOURCE_UNAVAILABLE", "COMPLETED"):
            return True
        if status_str == "RUNNING":
            lease_exp = normalize_to_utc(existing_exec.lease_expires_at)
            if lease_exp and lease_exp > now_utc():
                return True
        return False

    # 2. Check MonitoringHistory for this table on target_date in IST
    tz = get_scheduler_timezone()
    day_start_ist = datetime.combine(t_date, dtime.min, tzinfo=tz)
    day_end_ist = datetime.combine(t_date, dtime.max, tzinfo=tz)
    day_start_utc = day_start_ist.astimezone(timezone.utc)
    day_end_utc = day_end_ist.astimezone(timezone.utc)

    hist = session.scalar(
        select(MonitoringHistory)
        .where(
            MonitoringHistory.hbs_table_id == table_id,
            MonitoringHistory.last_checked >= day_start_utc,
            MonitoringHistory.last_checked <= day_end_utc,
            MonitoringHistory.status.notin_([
                MonitoringStatus.SOURCE_UNAVAILABLE,
                MonitoringStatus.ERROR,
            ]),
        )
        .limit(1)
    )
    if hist is not None:
        try:
            record_daily_table_execution(
                session,
                table_id=table_id,
                monitoring_date=t_date,
                status=hist.status.value if hasattr(hist.status, "value") else str(hist.status),
                executed_at=hist.last_checked,
            )
            session.flush()
        except Exception:
            pass
        return True

    # 3. Check HBSTable.last_checked_at
    tbl = session.scalar(select(HBSTable).where(HBSTable.id == table_id))
    if tbl and tbl.last_checked_at:
        norm_checked = normalize_to_utc(tbl.last_checked_at)
        if norm_checked:
            ist_checked_date = norm_checked.astimezone(tz).date()
            if ist_checked_date == t_date and getattr(tbl, "retry_count", 0) == 0:
                return True

    return False


def get_checked_table_ids_today(
    session: Session,
    target_date: Optional[date] = None,
) -> Set[int]:
    """Return set of table IDs that have already been checked on target_date (default today in IST)."""
    t_date = target_date or get_current_ist().date()
    checked_ids: Set[int] = set(
        session.scalars(
            select(DailyTableExecution.table_id).where(
                DailyTableExecution.monitoring_date == t_date,
                DailyTableExecution.status.in_([
                    "COMPLETED", "SUCCESS", "NO_NEW_DATA", "UPDATED", "SOURCE_UNAVAILABLE"
                ]),
            )
        ).all()
    )
    tz = get_scheduler_timezone()
    day_start_ist = datetime.combine(t_date, dtime.min, tzinfo=tz)
    day_end_ist = datetime.combine(t_date, dtime.max, tzinfo=tz)
    day_start_utc = day_start_ist.astimezone(timezone.utc)
    day_end_utc = day_end_ist.astimezone(timezone.utc)

    hist_ids = session.scalars(
        select(MonitoringHistory.hbs_table_id)
        .where(
            MonitoringHistory.last_checked >= day_start_utc,
            MonitoringHistory.last_checked <= day_end_utc,
            MonitoringHistory.status.notin_([
                MonitoringStatus.SOURCE_UNAVAILABLE,
                MonitoringStatus.ERROR,
            ]),
        )
        .distinct()
    ).all()
    for hid in hist_ids:
        if hid:
            checked_ids.add(hid)

    return checked_ids


def generate_daily_table_schedules(
    tables: List[Any],
    target_date: Optional[date] = None,
    max_variation_minutes: Optional[int] = None,
    min_spacing_seconds: Optional[int] = None,
    scheduler_seed: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Generate deterministic daily execution schedules for all active tables across 08:00-20:00 IST.

    Pipeline:
    1. Sort tables deterministically.
    2. Compute nominal slot across the daytime monitoring window (08:00 - 20:00 IST).
    3. Apply bounded daily variation using deterministic SHA-256 seed derived from
       (table_identifier, target_date, scheduler_seed).
    4. Clamp raw scheduled times strictly inside the monitoring window.
    5. Apply Minimum Spacing / Rebalancing Pass to eliminate excessive clustering and bursts,
       enforcing at least min_spacing_seconds between adjacent checks while preserving bounds.

    Returns:
        List of schedule metadata dicts:
        [{
            "table": tbl,
            "table_id": table_id,
            "table_number": table_number,
            "nominal_time": datetime (IST),
            "scheduled_time": datetime (IST),
            "jitter_offset_minutes": int,
        }, ...]
    """
    if not tables:
        return []

    d = target_date or get_current_ist().date()
    window_start, window_end = get_monitoring_window(d)
    duration_seconds = int((window_end - window_start).total_seconds())  # 43,200s (12h)

    def _sort_key(t: Any) -> Tuple[int, str]:
        _, num_str = extract_table_id_and_number(t)
        clean_num = "".join(filter(str.isdigit, str(num_str)))
        int_val = int(clean_num) if clean_num else 9999
        return (int_val, str(num_str))

    sorted_tables = sorted(tables, key=_sort_key)
    n_tables = len(sorted_tables)

    max_var = (
        max_variation_minutes
        if max_variation_minutes is not None
        else getattr(settings, "scheduler_daily_variation_minutes", 240)
    )

    items: List[Dict[str, Any]] = []
    for idx, tbl in enumerate(sorted_tables):
        tbl_id, tbl_num = extract_table_id_and_number(tbl)

        nominal_seconds = int((idx / n_tables) * duration_seconds) if n_tables > 1 else 0
        nominal_time = window_start + timedelta(seconds=nominal_seconds)
        if nominal_time > window_end:
            nominal_time = window_end

        seed_val = compute_table_daily_seed(tbl_num, d, scheduler_seed)
        span = 2 * max_var + 1
        offset_mins = (seed_val % span) - max_var
        fine_sec = (seed_val >> 16) % 60

        raw_time = nominal_time + timedelta(minutes=offset_mins, seconds=fine_sec)
        # Bounded daily variation with edge reflection to avoid boundary clustering
        if duration_seconds > 0:
            if raw_time < window_start:
                underflow = (window_start - raw_time).total_seconds()
                raw_time = window_start + timedelta(seconds=int(underflow % duration_seconds))
            elif raw_time > window_end:
                overflow = (raw_time - window_end).total_seconds()
                raw_time = window_end - timedelta(seconds=int(overflow % duration_seconds))
        clamped_time = max(window_start, min(window_end, raw_time))

        items.append({
            "table": tbl,
            "table_id": tbl_id,
            "table_number": tbl_num,
            "nominal_time": nominal_time,
            "scheduled_time": clamped_time,
            "jitter_offset_minutes": int((clamped_time - nominal_time).total_seconds() / 60),
        })

    # Reconcile acquisition groups: tables sharing identical HTTP acquisition request
    # receive identical scheduled execution times inside the monitoring window.
    group_map: Dict[str, List[Dict[str, Any]]] = {}
    for item in items:
        tbl = item["table"]
        req_str = None
        has_endpoint = (
            isinstance(tbl, object)
            and (
                bool(getattr(tbl, "monitoring_endpoint_url", None))
                or bool(getattr(tbl, "official_api_endpoint", None))
                or bool(getattr(tbl, "api_url", None))
            )
        )
        if has_endpoint:
            try:
                from scrapers.acquisition_group import compute_request_key
                req_k = compute_request_key(table=tbl, source=getattr(tbl, "source", None))
                if req_k.method not in ("CONFIGURATION_ERROR", "INVALID") and req_k.normalized_url:
                    req_str = req_k.canonical_string()
            except Exception:
                pass

        if not req_str:
            req_str = f"TABLE_{item['table_id']}_{item['table_number']}"

        item["request_key"] = req_str
        group_map.setdefault(req_str, []).append(item)

    for req_str, group_items in group_map.items():
        if len(group_items) > 1 and not req_str.startswith("TABLE_"):
            reconciled_time = min(it["scheduled_time"] for it in group_items)
            for it in group_items:
                it["scheduled_time"] = reconciled_time

    # Minimum Spacing / Rebalancing Pass
    max_possible_spacing = int(duration_seconds / max(1, n_tables - 1)) if n_tables > 1 else duration_seconds
    min_spacing = (
        min(min_spacing_seconds, max_possible_spacing)
        if min_spacing_seconds is not None
        else min(120, max(15, int(duration_seconds / (n_tables + 10))))
    )

    items.sort(key=lambda x: (x["scheduled_time"], _sort_key(x["table_number"])))

    # Detect excessive clustering (adjacent scheduled times closer than min_spacing,
    # excluding tables in the exact same acquisition group)
    clustering_detected = False
    if n_tables > 1:
        for i in range(1, n_tables):
            if items[i].get("request_key") == items[i - 1].get("request_key"):
                continue
            if (items[i]["scheduled_time"] - items[i - 1]["scheduled_time"]).total_seconds() < min_spacing:
                clustering_detected = True
                break

    if clustering_detected and n_tables > 1:
        # Forward pass: ensure t[i] >= t[i-1] + min_spacing for distinct acquisition groups
        items[0]["scheduled_time"] = max(window_start, items[0]["scheduled_time"])
        for i in range(1, n_tables):
            if items[i].get("request_key") == items[i - 1].get("request_key"):
                items[i]["scheduled_time"] = items[i - 1]["scheduled_time"]
                continue
            min_allowed = items[i - 1]["scheduled_time"] + timedelta(seconds=min_spacing)
            if items[i]["scheduled_time"] < min_allowed:
                items[i]["scheduled_time"] = min_allowed

        # Backward pass if last table exceeded window_end: push backwards
        if items[-1]["scheduled_time"] > window_end:
            items[-1]["scheduled_time"] = window_end
            for i in range(n_tables - 2, -1, -1):
                if items[i].get("request_key") == items[i + 1].get("request_key"):
                    items[i]["scheduled_time"] = items[i + 1]["scheduled_time"]
                    continue
                max_allowed = items[i + 1]["scheduled_time"] - timedelta(seconds=min_spacing)
                if items[i]["scheduled_time"] > max_allowed:
                    items[i]["scheduled_time"] = max_allowed

        # Fallback if impossible spacing caused items[0] < window_start
        if items[0]["scheduled_time"] < window_start:
            step_seconds = duration_seconds / (n_tables - 1)
            for i in range(n_tables):
                items[i]["scheduled_time"] = window_start + timedelta(seconds=int(i * step_seconds))

    # Final bounds guarantee, group synchronization, and jitter recalculation
    for req_str, group_items in group_map.items():
        if len(group_items) > 1 and not req_str.startswith("TABLE_"):
            common_time = max(window_start, min(window_end, group_items[0]["scheduled_time"]))
            for it in group_items:
                it["scheduled_time"] = common_time

    for item in items:
        item["scheduled_time"] = max(window_start, min(window_end, item["scheduled_time"]))
        item["jitter_offset_minutes"] = int(
            (item["scheduled_time"] - item["nominal_time"]).total_seconds() / 60
        )

    return items


def ensure_daily_table_schedules(
    session: Session,
    target_date: Optional[date] = None,
    force_recompute: bool = False,
) -> List[DailyTableSchedule]:
    """Ensure persisted DailyTableSchedule records exist for target_date in PostgreSQL/SQLite.

    Worker restart on the same date retrieves the existing persisted schedule.
    A new calendar day generates and persists a new daily schedule.
    """
    t_date = target_date or get_current_ist().date()

    active_tables = session.scalars(
        select(HBSTable)
        .where(HBSTable.active.is_(True))
        .order_by(HBSTable.table_number.asc())
    ).all()

    if not active_tables:
        return []

    if not force_recompute:
        existing = session.scalars(
            select(DailyTableSchedule)
            .where(DailyTableSchedule.monitoring_date == t_date)
            .order_by(DailyTableSchedule.scheduled_time.asc())
        ).all()
        existing_table_ids = {s.table_id for s in existing}
        active_table_ids = {tbl.id for tbl in active_tables}
        if active_table_ids.issubset(existing_table_ids):
            return list(existing)

    generated = generate_daily_table_schedules(active_tables, target_date=t_date)

    records: List[DailyTableSchedule] = []
    for item in generated:
        tbl = item["table"]
        tbl_id, tbl_num = extract_table_id_and_number(tbl)
        sched_time = item["scheduled_time"]
        nom_time = item["nominal_time"]
        jitter_mins = item["jitter_offset_minutes"]

        sched_rec = session.scalar(
            select(DailyTableSchedule).where(
                DailyTableSchedule.table_id == tbl_id,
                DailyTableSchedule.monitoring_date == t_date,
            )
        )
        if sched_rec is None:
            sched_rec = DailyTableSchedule(
                table_id=tbl_id,
                table_number=tbl_num,
                monitoring_date=t_date,
                scheduled_time=sched_time,
                nominal_time=nom_time,
                jitter_offset_minutes=jitter_mins,
            )
            session.add(sched_rec)
        else:
            sched_rec.scheduled_time = sched_time
            sched_rec.nominal_time = nom_time
            sched_rec.jitter_offset_minutes = jitter_mins

        # If table has not yet been checked today and next_check_at is None, align next_check_at
        if tbl_id and not is_table_checked_today(session, tbl_id, t_date):
            if hasattr(tbl, "next_check_at") and tbl.next_check_at is None:
                tbl.next_check_at = sched_time.astimezone(timezone.utc)

        records.append(sched_rec)

    session.flush()
    return records


def get_table_daily_scheduled_time(
    table: Any,
    target_date: Optional[date] = None,
    session: Optional[Session] = None,
    total_tables: int = 183,
) -> datetime:
    """Return the deterministic scheduled check datetime in IST for a table on target_date."""
    t_date = target_date or get_current_ist().date()
    table_id, table_number = extract_table_id_and_number(table)

    # 1. Check persisted DailyTableSchedule in database if session available
    if session:
        clause = (
            DailyTableSchedule.table_id == table_id
            if table_id is not None
            else DailyTableSchedule.table_number == table_number
        )
        existing = session.scalar(
            select(DailyTableSchedule).where(
                clause,
                DailyTableSchedule.monitoring_date == t_date,
            )
        )
        if existing and existing.scheduled_time:
            tz = get_scheduler_timezone()
            return existing.scheduled_time.astimezone(tz)

    # 2. Pure deterministic calculation with reflection
    nominal = get_table_nominal_time(table_number, t_date, total_tables=total_tables)
    window_start, window_end = get_monitoring_window(t_date)
    duration = window_end - window_start
    offset_mins = calculate_daily_table_offset(table_number, t_date)
    raw = nominal + timedelta(minutes=offset_mins)
    if duration.total_seconds() > 0:
        if raw < window_start:
            underflow = (window_start - raw).total_seconds()
            raw = window_start + timedelta(seconds=int(underflow % duration.total_seconds()))
        elif raw > window_end:
            overflow = (raw - window_end).total_seconds()
            raw = window_end - timedelta(seconds=int(overflow % duration.total_seconds()))
    return max(window_start, min(window_end, raw))


def get_daily_due_tables(
    session: Session,
    current_time: Optional[datetime] = None,
    force: bool = False,
) -> List[Tuple[HBSTable, Source]]:
    """Determine all active tables that are due for monitoring today.

    Rules:
    1. Every active table has exactly one scheduled opportunity per day in [08:00, 20:00] IST.
    2. Tables already checked today are NEVER scheduled again today (restart safe).
    3. If current time is outside the monitoring window (08:00-20:00 IST), returns [] (unless force=True).
    4. If worker was offline (missed window), any table whose scheduled time has passed and has not
       been checked today is identified as due.
    5. If current time is close to end of window, all remaining unchecked tables are due.
    """
    curr_ist = get_current_ist(current_time)
    today_ist = curr_ist.date()

    if not force and not is_within_monitoring_window(curr_ist):
        return []

    statement = (
        select(HBSTable, Source)
        .join(Source, HBSTable.source_id == Source.id)
        .where(HBSTable.active.is_(True), Source.active.is_(True))
        .order_by(
            HBSTable.next_check_at.is_(None).desc(),
            HBSTable.next_check_at.asc(),
            HBSTable.table_number.asc(),
        )
    )
    all_active = session.execute(statement).all()
    if not all_active:
        return []

    total_active = len(all_active)
    checked_ids = get_checked_table_ids_today(session, today_ist) if not force else set()
    due_tables: List[Tuple[HBSTable, Source]] = []
    now_utc_dt = normalize_to_utc(curr_ist)

    for tbl, src in all_active:
        # Rule: Table already checked today is not due today
        if not force and tbl.id in checked_ids:
            continue

        if force:
            due_tables.append((tbl, src))
            continue

        next_utc = normalize_to_utc(tbl.next_check_at)

        # Explicit future schedule is not due yet
        if next_utc is not None and next_utc > now_utc_dt:
            continue

        # Check today's scheduled time for this table with daily jitter
        scheduled_ist = get_table_daily_scheduled_time(tbl, today_ist, session=session, total_tables=total_active)

        # If current time is past or at scheduled time, or next_check is in past/None, table is due!
        if tbl.next_check_at is None or curr_ist >= scheduled_ist or (next_utc and now_utc_dt >= next_utc):
            due_tables.append((tbl, src))

    return due_tables


def get_pending_tables(
    session: Session,
    target_date: Optional[date] = None,
) -> List[HBSTable]:
    """Return list of active tables that have NOT been checked on target_date."""
    t_date = target_date or get_current_ist().date()
    statement = (
        select(HBSTable)
        .where(HBSTable.active.is_(True))
        .order_by(HBSTable.table_number.asc())
    )
    all_active = session.scalars(statement).all()
    return [tbl for tbl in all_active if not is_table_checked_today(session, tbl.id, t_date)]


def get_checked_tables(
    session: Session,
    target_date: Optional[date] = None,
) -> List[HBSTable]:
    """Return list of active tables that HAVE been checked on target_date."""
    t_date = target_date or get_current_ist().date()
    statement = (
        select(HBSTable)
        .where(HBSTable.active.is_(True))
        .order_by(HBSTable.table_number.asc())
    )
    all_active = session.scalars(statement).all()
    return [tbl for tbl in all_active if is_table_checked_today(session, tbl.id, t_date)]


__all__ = [
    "IST",
    "WINDOW_START_TIME",
    "WINDOW_END_TIME",
    "WINDOW_DURATION_MINUTES",
    "build_execution_key",
    "calculate_daily_table_offset",
    "calculate_jitter_offset",
    "calculate_next_check",
    "calculate_next_daily_run",
    "calculate_retry_check_time",
    "calculate_table_next_check",
    "compute_table_daily_seed",
    "ensure_daily_table_schedules",
    "format_deferral_log",
    "format_schedule_log",
    "format_table_check_log",
    "generate_daily_table_schedules",
    "get_checked_table_ids_today",
    "get_checked_tables",
    "get_current_ist",
    "get_daily_due_tables",
    "get_monitoring_window",
    "get_pending_tables",
    "get_scheduler_time",
    "get_scheduler_time_parts",
    "get_scheduler_timezone",
    "get_table_daily_scheduled_time",
    "get_table_nominal_offset_minutes",
    "get_table_nominal_time",
    "get_window_duration_minutes",
    "get_window_end_time",
    "get_window_start_time",
    "get_window_time_parts",
    "is_table_checked_today",
    "is_within_monitoring_window",
    "record_daily_table_execution",
]
