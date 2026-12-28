"""Service layer for Shared Publication Acquisition Groups and SHA-256 Checksum Reuse.

Enables multiple monitored tables (such as Tables 19-24) that monitor the exact same
publication artifact to share a single acquisition, document validation, and SHA-256
calculation while maintaining completely independent table configuration records,
monitoring history, and daily execution schedules.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

from sqlalchemy import select, and_, or_, func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database.models import (
    HBSTable,
    MonitoringHistory,
    MonitoringState,
    MonitoringStatus,
    PublicationArtifactVersion,
    PublicationSnapshot,
    SharedPublicationAcquisition,
    Source,
)
from utils.helpers import is_valid_sha256, normalize_to_utc, now_utc

logger = logging.getLogger(__name__)

# Known publication groups that monitor the exact same underlying publication artifact
# Group 19-24: Ministry of Statistics and Programme Implementation - State Domestic Product
KNOWN_SHARED_PUBLICATION_GROUPS: Dict[str, Set[str]] = {
    "MOSPI_STATE_DOMESTIC_PRODUCT": {"019", "020", "021", "022", "023", "024", "19", "20", "21", "22", "23", "24"},
}


def normalize_organization(org: Optional[str]) -> str:
    """Normalize organization name for matching."""
    if not org:
        return ""
    o = org.strip().lower()
    o = re.sub(r"[()\[\]\-–—/\\,.:;!?\"']+", " ", o)
    tokens = [w for w in o.split() if w not in {"ministry", "department", "of", "and", "the", "government", "india", "organization"}]
    norm = " ".join(tokens).strip() or o
    if norm in {"niti", "niti aayog", "niti ayog"}:
        return "niti aayog"
    return norm


def normalize_endpoint_domain(url: Optional[str]) -> str:
    """Extract and normalize host domain from URL."""
    if not url:
        return ""
    parsed = urlparse(url.strip())
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    return netloc


def canonicalize_publication_target(target: Optional[str]) -> str:
    """Canonicalize publication title or target for shared identity resolution.
    
    Removes generic noise words ('series', 'data', 'report', 'catalogue', 'tables')
    and trailing period numbers so 'State Domestic Product and other aggregates series'
    and 'State Domestic Product and other aggregates' canonicalize to the exact same key.
    """
    if not target:
        return ""
    t = target.strip().lower()
    t = re.sub(r"multidimentional", "multidimensional", t)
    t = re.sub(r"multi[\s\-]+dimensional", "multidimensional", t)
    t = re.sub(r"[()\[\]\-–—/\\,.:;!?\"']+", " ", t)
    noise_words = {
        "series", "data", "report", "reports", "catalogue", "catalog",
        "table", "tables", "release", "releases", "monthly", "annual",
        "quarterly", "provisional", "revised", "final", "bulletin",
    }
    tokens = [w for w in t.split() if w not in noise_words and not re.match(r"^\d{4}(-\d{2,4})?$", w)]
    return " ".join(tokens).strip()


@dataclass
class SharedAcquisitionIdentity:
    """Authoritative logical identity for a publication acquisition target."""
    canonical_organization: str
    normalized_domain: str
    canonical_target: str
    reporting_period: Optional[str] = None
    group_name: Optional[str] = None
    normalized_url_path: Optional[str] = None
    canonical_keywords: Optional[str] = None

    @property
    def identity_key(self) -> str:
        if self.group_name:
            return f"{self.canonical_organization}::{self.group_name}"
        parts = [self.canonical_organization, self.normalized_domain]
        if self.normalized_url_path:
            parts.append(self.normalized_url_path)
        parts.append(self.canonical_target)
        if self.canonical_keywords:
            parts.append(f"kw={self.canonical_keywords}")
        if self.reporting_period:
            parts.append(self.reporting_period.strip())
        return "::".join(parts)


@dataclass
class SharedAcquisitionCacheEntry:
    """In-memory cached result of a validated shared publication acquisition."""
    identity_key: str
    sha256: str
    document_url: str
    document_type: str
    file_size: int
    publication_title: str
    reporting_period: Optional[str]
    source_published_at: Optional[datetime]
    source_last_updated_at: Optional[datetime]
    source_date_evidence: Optional[str]
    acquisition_method: str
    acquired_at: datetime
    acquired_by_table_number: str
    raw_content: Optional[bytes] = None
    content_hash: Optional[str] = None
    effective_filters: Optional[Dict[str, Any]] = None


class SharedAcquisitionService:
    """Manages logical shared publication acquisition groups, concurrency locking, and checksum reuse."""

    _instance: Optional["SharedAcquisitionService"] = None
    _lock = threading.RLock()

    def __init__(self) -> None:
        self._group_locks: Dict[str, threading.RLock] = {}
        self._group_locks_guard = threading.RLock()
        self._cycle_cache: Dict[str, SharedAcquisitionCacheEntry] = {}
        self._cycle_cache_guard = threading.RLock()

    @classmethod
    def get_instance(cls) -> "SharedAcquisitionService":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def get_acquisition_lock(self, identity_key: str) -> threading.RLock:
        """Get or create an reentrant thread lock for an acquisition identity to prevent concurrent duplicate downloads."""
        with self._group_locks_guard:
            if identity_key not in self._group_locks:
                self._group_locks[identity_key] = threading.RLock()
            return self._group_locks[identity_key]

    @staticmethod
    def resolve_identity(
        organization: Optional[str],
        url: Optional[str],
        target_publication: Optional[str],
        reporting_period: Optional[str] = None,
        table_number: Optional[str] = None,
        dashboard_parameters: Optional[Any] = None,
        table_name: Optional[str] = None,
        publication_keywords: Optional[str] = None,
    ) -> SharedAcquisitionIdentity:
        """Resolve publication parameters into an authoritative SharedAcquisitionIdentity."""
        norm_org = normalize_organization(organization)
        norm_domain = normalize_endpoint_domain(url)
        canon_target = canonicalize_publication_target(target_publication)

        # UPAg dynamic dashboard identity: must include full filter set, not just URL
        if norm_domain in {"upag.gov.in", "dash.upag.gov.in", "data.upag.gov.in"}:
            try:
                from types import SimpleNamespace
                from scrapers.adapters.upag_adapter import UPAgDiscoveryAdapter

                dummy_src = SimpleNamespace(source_url=url or "", organization=organization or "")
                dummy_tbl = SimpleNamespace(
                    monitoring_endpoint_url=url or "",
                    publication_target=target_publication or "",
                    table_name=table_name or "",
                    dashboard_parameters=dashboard_parameters,
                    publication_keywords=publication_keywords,
                )
                upag_filters = UPAgDiscoveryAdapter(dummy_src, hbs_table=dummy_tbl, target_url=url).resolve_filters()
                if reporting_period and not upag_filters.explicit_year:
                    upag_filters.year = str(reporting_period).strip()
                upag_key = upag_filters.identity_key()
                return SharedAcquisitionIdentity(
                    canonical_organization="upag",
                    normalized_domain="upag.gov.in",
                    canonical_target=upag_key,
                    reporting_period=upag_filters.year,
                    group_name=upag_key,
                )
            except Exception as exc:
                logger.debug("UPAg identity resolution fallback: %s", exc)

        group_name = None
        # Check known shared groups (e.g. Tables 19-24)
        if table_number:
            clean_num = str(table_number).strip().lstrip("0") or "0"
            for g_name, members in KNOWN_SHARED_PUBLICATION_GROUPS.items():
                if table_number.strip() in members or clean_num in members:
                    group_name = g_name
                    break

        if not group_name and canon_target == "state domestic product and other aggregates":
            group_name = "MOSPI_STATE_DOMESTIC_PRODUCT"

        parsed_url = urlparse((url or "").strip())
        norm_path = re.sub(r"/+", "/", (parsed_url.path or "").strip().lower()).rstrip("/") or None
        canon_kws = None
        if publication_keywords and str(publication_keywords).strip():
            kw_toks = sorted({k.strip().lower() for k in re.split(r"[,;\n]+", str(publication_keywords)) if k.strip()})
            if kw_toks:
                canon_kws = "|".join(kw_toks)

        return SharedAcquisitionIdentity(
            canonical_organization=norm_org,
            normalized_domain=norm_domain,
            canonical_target=canon_target,
            reporting_period=reporting_period,
            group_name=group_name,
            normalized_url_path=norm_path,
            canonical_keywords=canon_kws,
        )

    def are_tables_in_same_group(
        self,
        table_a: HBSTable,
        table_b: HBSTable,
    ) -> bool:
        """Determine whether two tables genuinely share the same publication target artifact."""
        if not table_a or not table_b:
            return False
        if table_a.id == table_b.id:
            return True

        num_a = (table_a.table_number or "").strip()
        num_b = (table_b.table_number or "").strip()

        # Check explicit known groups
        for g_name, members in KNOWN_SHARED_PUBLICATION_GROUPS.items():
            if num_a in members and num_b in members:
                return True

        # Check dynamic criteria: organization, domain, and canonical target MUST match
        id_a = self.resolve_identity(
            organization=table_a.organization,
            url=table_a.website_url or table_a.monitoring_endpoint_url,
            target_publication=table_a.publication_target or table_a.publication_title or table_a.publication_name,
            reporting_period=table_a.reporting_period,
            table_number=num_a,
            dashboard_parameters=getattr(table_a, "dashboard_parameters", None),
            table_name=getattr(table_a, "table_name", None),
            publication_keywords=getattr(table_a, "publication_keywords", None),
        )
        id_b = self.resolve_identity(
            organization=table_b.organization,
            url=table_b.website_url or table_b.monitoring_endpoint_url,
            target_publication=table_b.publication_target or table_b.publication_title or table_b.publication_name,
            reporting_period=table_b.reporting_period,
            table_number=num_b,
            dashboard_parameters=getattr(table_b, "dashboard_parameters", None),
            table_name=getattr(table_b, "table_name", None),
            publication_keywords=getattr(table_b, "publication_keywords", None),
        )

        if not id_a.canonical_target or not id_b.canonical_target:
            return False
        if id_a.canonical_target != id_b.canonical_target:
            return False
        if id_a.normalized_domain and id_b.normalized_domain and id_a.normalized_domain != id_b.normalized_domain:
            return False

        return True

    def find_verified_shared_artifact(
        self,
        session: Session,
        organization: Optional[str],
        url: Optional[str],
        target_publication: Optional[str],
        reporting_period: Optional[str] = None,
        exclude_table_id: Optional[int] = None,
        preferred_reference_table: str = "019",
        table_name: Optional[str] = None,
        dashboard_parameters: Optional[Any] = None,
        publication_keywords: Optional[str] = None,
    ) -> Optional[Tuple[HBSTable, PublicationSnapshot]]:
        """Find an existing successfully acquired and validated publication artifact for this shared identity.
        
        Prioritizes Table 19 as the verified reference table if applicable.
        Verifies that:
        1. Publication identity genuinely matches.
        2. Snapshot has a valid 64-char SHA-256.
        3. Snapshot is active (is_current=True).
        """
        target_identity = self.resolve_identity(
            organization=organization,
            url=url,
            target_publication=target_publication,
            reporting_period=reporting_period,
            dashboard_parameters=dashboard_parameters,
            table_name=table_name,
            publication_keywords=publication_keywords,
        )

        if not target_identity.canonical_target and not target_identity.group_name:
            return None

        # 0. Check authoritative canonical SharedPublicationAcquisition table first (O(1) lookup)
        shared_rec = session.scalar(
            select(SharedPublicationAcquisition).where(
                SharedPublicationAcquisition.identity_key == target_identity.identity_key,
                SharedPublicationAcquisition.status == "COMPLETED",
            )
        )
        if shared_rec and is_valid_sha256(shared_rec.sha256) and shared_rec.reference_table_number:
            ref_tbl = session.scalar(
                select(HBSTable).where(
                    HBSTable.table_number == shared_rec.reference_table_number
                )
            )
            if ref_tbl and (exclude_table_id is None or ref_tbl.id != exclude_table_id):
                snap = session.scalar(
                    select(PublicationSnapshot).where(
                        PublicationSnapshot.hbs_table_id == ref_tbl.id,
                        PublicationSnapshot.is_current.is_(True),
                        PublicationSnapshot.sha256 == shared_rec.sha256,
                    ).order_by(PublicationSnapshot.id.desc())
                )
                if snap and is_valid_sha256(snap.sha256):
                    return ref_tbl, snap

        # 1. Check preferred reference table (e.g. Table 19)
        if preferred_reference_table:
            ref_tbl = session.scalar(
                select(HBSTable).where(
                    HBSTable.table_number.in_([preferred_reference_table, preferred_reference_table.lstrip("0")])
                )
            )
            if ref_tbl and (exclude_table_id is None or ref_tbl.id != exclude_table_id):
                ref_id = self.resolve_identity(
                    organization=ref_tbl.organization,
                    url=ref_tbl.website_url or ref_tbl.monitoring_endpoint_url,
                    target_publication=ref_tbl.publication_target or ref_tbl.publication_title,
                    reporting_period=ref_tbl.reporting_period,
                    table_number=ref_tbl.table_number,
                )
                if (
                    target_identity.group_name and target_identity.group_name == ref_id.group_name
                ) or (
                    ref_id.canonical_target == target_identity.canonical_target
                    and ref_id.normalized_domain == target_identity.normalized_domain
                ):
                    # Check if ref_tbl has a valid current snapshot
                    snap = session.scalar(
                        select(PublicationSnapshot).where(
                            PublicationSnapshot.hbs_table_id == ref_tbl.id,
                            PublicationSnapshot.is_current.is_(True),
                        ).order_by(PublicationSnapshot.id.desc())
                    )
                    if snap and is_valid_sha256(snap.sha256):
                        return ref_tbl, snap

        # 2. Search other tables in the same group or matching canonical target
        matching_tables_stmt = select(HBSTable).where(HBSTable.active.is_(True))
        if exclude_table_id is not None:
            matching_tables_stmt = matching_tables_stmt.where(HBSTable.id != exclude_table_id)

        all_tables = session.scalars(matching_tables_stmt).all()
        for cand_tbl in all_tables:
            cand_id = self.resolve_identity(
                organization=cand_tbl.organization,
                url=cand_tbl.website_url or cand_tbl.monitoring_endpoint_url,
                target_publication=cand_tbl.publication_target or cand_tbl.publication_title,
                reporting_period=cand_tbl.reporting_period,
                table_number=cand_tbl.table_number,
            )
            is_match = False
            if target_identity.group_name and target_identity.group_name == cand_id.group_name:
                is_match = True
            elif cand_id.canonical_target and cand_id.canonical_target == target_identity.canonical_target:
                if not target_identity.normalized_domain or not cand_id.normalized_domain or target_identity.normalized_domain == cand_id.normalized_domain:
                    is_match = True

            if is_match:
                snap = session.scalar(
                    select(PublicationSnapshot).where(
                        PublicationSnapshot.hbs_table_id == cand_tbl.id,
                        PublicationSnapshot.is_current.is_(True),
                    ).order_by(PublicationSnapshot.id.desc())
                )
                if snap and is_valid_sha256(snap.sha256):
                    return cand_tbl, snap

        return None

    def store_cycle_acquisition(
        self,
        identity_key: str,
        entry: SharedAcquisitionCacheEntry,
    ) -> None:
        """Record an acquisition result in memory for the current monitoring cycle."""
        with self._cycle_cache_guard:
            self._cycle_cache[identity_key] = entry
            logger.info(
                "SharedAcquisitionService | Cached acquisition for identity '%s' (SHA: %s) by Table %s",
                identity_key,
                entry.sha256[:16],
                entry.acquired_by_table_number,
            )

    def get_cycle_acquisition(
        self,
        identity_key: str,
        max_age_seconds: int = 1800,
    ) -> Optional[SharedAcquisitionCacheEntry]:
        """Retrieve an acquisition result from the current monitoring cycle if fresh."""
        if not identity_key or identity_key.strip(":") == "":
            return None
        with self._cycle_cache_guard:
            entry = self._cycle_cache.get(identity_key)
            if not entry:
                return None
            age = (now_utc() - entry.acquired_at).total_seconds()
            if age > max_age_seconds:
                del self._cycle_cache[identity_key]
                return None
            return entry

    def clear_cycle_cache(self) -> None:
        """Clear all in-memory cached cycle acquisitions."""
        with self._cycle_cache_guard:
            self._cycle_cache.clear()

    # -------------------------------------------------------------------------
    # Database-backed Cross-Process Locking & Canonical Acquisition Record
    # -------------------------------------------------------------------------

    def claim_shared_acquisition(
        self,
        session: Session,
        identity: SharedAcquisitionIdentity,
        worker_id: Optional[str] = None,
        lease_seconds: int = 120,
    ) -> Tuple[bool, str, SharedPublicationAcquisition]:
        """Atomically claim execution ownership for a canonical shared publication identity.

        Works across both PostgreSQL and SQLite using row-level atomic UPDATE with
        optimistic lease expiration, preventing duplicate concurrent acquisitions
        across processes or repeated button clicks.
        """
        now_dt = now_utc()
        lease_exp = now_dt + timedelta(seconds=lease_seconds)
        w_id = worker_id or f"pid-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        exec_id = f"shacq_{uuid.uuid4().hex[:12]}"

        # Ensure canonical record exists
        rec = session.scalar(
            select(SharedPublicationAcquisition).where(
                SharedPublicationAcquisition.identity_key == identity.identity_key
            )
        )
        if not rec:
            try:
                rec = SharedPublicationAcquisition(
                    identity_key=identity.identity_key,
                    canonical_organization=identity.canonical_organization or "",
                    normalized_domain=identity.normalized_domain or "",
                    canonical_target=identity.canonical_target or "",
                    reporting_period=identity.reporting_period,
                    status="IDLE",
                    created_at=now_dt,
                    updated_at=now_dt,
                )
                session.add(rec)
                session.commit()
            except IntegrityError:
                session.rollback()
                rec = session.scalar(
                    select(SharedPublicationAcquisition).where(
                        SharedPublicationAcquisition.identity_key == identity.identity_key
                    )
                )

        # Atomic conditional claim
        upd_stmt = (
            update(SharedPublicationAcquisition)
            .where(
                SharedPublicationAcquisition.identity_key == identity.identity_key,
                or_(
                    SharedPublicationAcquisition.status != "RUNNING",
                    SharedPublicationAcquisition.lease_expires_at.is_(None),
                    SharedPublicationAcquisition.lease_expires_at < now_dt,
                ),
            )
            .values(
                status="RUNNING",
                locked_by=w_id,
                execution_id=exec_id,
                lease_expires_at=lease_exp,
                updated_at=now_dt,
            )
            .execution_options(synchronize_session=False)
        )
        res = session.execute(upd_stmt)
        session.commit()

        rec = session.scalar(
            select(SharedPublicationAcquisition).where(
                SharedPublicationAcquisition.identity_key == identity.identity_key
            )
        )
        claimed = (res.rowcount or 0) > 0
        if claimed:
            logger.info(
                "SharedAcquisition | Claimed DB lock for '%s' (exec=%s, worker=%s)",
                identity.identity_key,
                exec_id,
                w_id,
            )
            return True, exec_id, rec
        else:
            logger.info(
                "SharedAcquisition | Lock held for '%s' (active_exec=%s, holder=%s)",
                identity.identity_key,
                rec.execution_id if rec else None,
                rec.locked_by if rec else None,
            )
            return False, (rec.execution_id if rec and rec.execution_id else exec_id), rec

    def wait_for_shared_acquisition(
        self,
        session: Session,
        identity_key: str,
        timeout_seconds: float = 30.0,
        poll_interval: float = 0.25,
    ) -> Optional[SharedPublicationAcquisition]:
        """Wait for an active shared acquisition held by another worker to finish."""
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            session.expire_all()
            rec = session.scalar(
                select(SharedPublicationAcquisition).where(
                    SharedPublicationAcquisition.identity_key == identity_key
                )
            )
            if not rec or rec.status != "RUNNING":
                return rec
            if rec.lease_expires_at and normalize_to_utc(rec.lease_expires_at) < now_utc():
                return rec
            time.sleep(poll_interval)
        return session.scalar(
            select(SharedPublicationAcquisition).where(
                SharedPublicationAcquisition.identity_key == identity_key
            )
        )

    def complete_shared_acquisition(
        self,
        session: Session,
        identity_key: str,
        sha256: str,
        document_url: str,
        document_type: str,
        publication_title: str,
        file_size: Optional[int],
        acquisition_method: str,
        reference_table_number: str,
        execution_id: str,
        reporting_period: Optional[str] = None,
        source_published_at: Optional[datetime] = None,
        source_last_updated_at: Optional[datetime] = None,
    ) -> None:
        """Persist verified shared acquisition metadata and checksum, releasing the DB lock."""
        now_dt = now_utc()
        session.execute(
            update(SharedPublicationAcquisition)
            .where(SharedPublicationAcquisition.identity_key == identity_key)
            .values(
                status="COMPLETED",
                sha256=sha256.strip().lower(),
                document_url=document_url,
                document_type=document_type,
                publication_title=publication_title,
                file_size=file_size,
                acquisition_method=acquisition_method,
                reference_table_number=reference_table_number,
                execution_id=execution_id,
                reporting_period=reporting_period,
                source_published_at=source_published_at,
                source_last_updated_at=source_last_updated_at,
                last_acquired_at=now_dt,
                locked_by=None,
                lease_expires_at=None,
                last_error=None,
                updated_at=now_dt,
            )
        )
        session.commit()

    def fail_shared_acquisition(
        self,
        session: Session,
        identity_key: str,
        error_message: str,
    ) -> None:
        """Release DB lock on failure while preserving any previously verified sha256/document_url."""
        now_dt = now_utc()
        session.execute(
            update(SharedPublicationAcquisition)
            .where(SharedPublicationAcquisition.identity_key == identity_key)
            .values(
                status="FAILED",
                locked_by=None,
                lease_expires_at=None,
                last_error=error_message[:1000] if error_message else None,
                updated_at=now_dt,
            )
        )
        session.commit()

    def apply_verified_artifact_to_table(
        self,
        session: Session,
        table: HBSTable,
        verified_snapshot: PublicationSnapshot,
        reference_table_number: str = "019",
        acquisition_method: str = "SHARED_ACQUISITION_REUSE",
    ) -> None:
        """Apply verified artifact metadata and checksum from shared acquisition to an independent table record.
        
        Preserves the table's own identity, table_number, table_name, and schedule while
        linking the authoritative publication checksum and snapshot.
        """
        now_dt = now_utc()
        sha = verified_snapshot.sha256.strip().lower()

        # Update table baseline
        table.current_hash = sha
        if getattr(verified_snapshot, "content_hash", None):
            table.current_content_hash = verified_snapshot.content_hash
        if verified_snapshot.document_url:
            table.monitoring_endpoint_url = verified_snapshot.document_url
        if verified_snapshot.publication_period:
            table.reporting_period = verified_snapshot.publication_period
        if verified_snapshot.source_published_at:
            table.source_published_at = verified_snapshot.source_published_at
        if verified_snapshot.source_last_updated_at:
            table.source_last_updated_at = verified_snapshot.source_last_updated_at
        if verified_snapshot.source_date_type:
            table.source_date_type = verified_snapshot.source_date_type
        if verified_snapshot.source_date_confidence:
            table.source_date_confidence = verified_snapshot.source_date_confidence
        if verified_snapshot.source_date_evidence:
            table.source_date_evidence = verified_snapshot.source_date_evidence
        table.last_successful_download_at = now_dt
        table.last_data_change_at = now_dt
        table.last_check_status = "UPDATED"
        table.updated_at = now_dt

        # Update or create monitoring state
        m_state = session.scalar(
            select(MonitoringState).where(
                or_(
                    MonitoringState.table_id == table.id,
                    MonitoringState.table_number == str(table.table_number),
                )
            )
        )
        if not m_state:
            m_state = MonitoringState(
                table_id=table.id,
                table_number=str(table.table_number),
                current_sha256=sha,
                updated_at=now_dt,
            )
            session.add(m_state)
        else:
            m_state.current_sha256 = sha
            m_state.updated_at = now_dt

        # Ensure publication snapshot for this table exists and is current
        cur_snap = session.scalar(
            select(PublicationSnapshot).where(
                PublicationSnapshot.hbs_table_id == table.id,
                PublicationSnapshot.is_current.is_(True),
            )
        )
        if cur_snap:
            if cur_snap.sha256 != sha or cur_snap.document_url != verified_snapshot.document_url:
                cur_snap.is_current = False
                session.flush()
                new_snap = PublicationSnapshot(
                    hbs_table_id=table.id,
                    publication_label=verified_snapshot.publication_label or table.publication_target or table.table_name,
                    publication_period=verified_snapshot.publication_period or table.reporting_period or "2011-12",
                    publication_year=verified_snapshot.publication_year,
                    publication_month=verified_snapshot.publication_month,
                    uploaded_date=verified_snapshot.uploaded_date,
                    document_url=verified_snapshot.document_url,
                    document_type=verified_snapshot.document_type or "XLSX",
                    file_size=verified_snapshot.file_size,
                    sha256=sha,
                    discovered_at=now_dt,
                    is_current=True,
                    acquisition_method=acquisition_method,
                    source_published_at=verified_snapshot.source_published_at,
                    source_last_updated_at=verified_snapshot.source_last_updated_at,
                    source_date_type=verified_snapshot.source_date_type,
                    source_date_confidence=verified_snapshot.source_date_confidence,
                    source_date_evidence=verified_snapshot.source_date_evidence,
                    first_detected_at=table.first_detected_at or now_dt,
                    created_at=now_dt,
                    updated_at=now_dt,
                )
                session.add(new_snap)
        else:
            new_snap = PublicationSnapshot(
                hbs_table_id=table.id,
                publication_label=verified_snapshot.publication_label or table.publication_target or table.table_name,
                publication_period=verified_snapshot.publication_period or table.reporting_period or "2011-12",
                publication_year=verified_snapshot.publication_year,
                publication_month=verified_snapshot.publication_month,
                uploaded_date=verified_snapshot.uploaded_date,
                document_url=verified_snapshot.document_url,
                document_type=verified_snapshot.document_type or "XLSX",
                file_size=verified_snapshot.file_size,
                sha256=sha,
                discovered_at=now_dt,
                is_current=True,
                acquisition_method=acquisition_method,
                source_published_at=verified_snapshot.source_published_at,
                source_last_updated_at=verified_snapshot.source_last_updated_at,
                source_date_type=verified_snapshot.source_date_type,
                source_date_confidence=verified_snapshot.source_date_confidence,
                source_date_evidence=verified_snapshot.source_date_evidence,
                first_detected_at=table.first_detected_at or now_dt,
                created_at=now_dt,
                updated_at=now_dt,
            )
            session.add(new_snap)

        # Artifact version record
        art_ver = PublicationArtifactVersion(
            hbs_table_id=table.id,
            version_number=1,
            sha256=sha,
            file_size=verified_snapshot.file_size,
            document_url=verified_snapshot.document_url,
            content_type=verified_snapshot.document_type or "XLSX",
            reporting_period=verified_snapshot.publication_period or table.reporting_period,
            source_published_at=verified_snapshot.source_published_at,
            source_last_updated_at=verified_snapshot.source_last_updated_at,
            detected_at=now_dt,
            change_summary=f"Reused verified artifact from Table {reference_table_number} (Shared Publication Acquisition Group).",
            change_type="SHARED_ACQUISITION_REUSE",
            is_current=True,
            created_at=now_dt,
            updated_at=now_dt,
        )
        session.add(art_ver)

        # Monitoring history record for this table
        hist = MonitoringHistory(
            hbs_table_id=table.id,
            source_id=table.source_id,
            status=MonitoringStatus.UPDATED,
            latest_publication_title=verified_snapshot.publication_label or table.publication_target or table.table_name,
            latest_publication_year=verified_snapshot.publication_year,
            publication_period=verified_snapshot.publication_period or table.reporting_period,
            latest_publication_url=verified_snapshot.document_url,
            latest_file_name=(verified_snapshot.document_url or "").split("/")[-1] if verified_snapshot.document_url else None,
            http_status=200,
            access_method_used=acquisition_method,
            remarks=f"Shared acquisition artifact reused from Table {reference_table_number}.",
            hash_value=sha,
            detected_at=now_dt,
            last_checked=now_dt,
            created_at=now_dt,
            updated_at=now_dt,
            source_published_at=verified_snapshot.source_published_at,
            source_last_updated_at=verified_snapshot.source_last_updated_at,
            source_date_type=verified_snapshot.source_date_type,
            source_date_confidence=verified_snapshot.source_date_confidence,
            source_date_evidence=verified_snapshot.source_date_evidence,
            change_type="SHARED_ACQUISITION_REUSE",
        )
        session.add(hist)
        session.flush()

        logger.info(
            "SharedAcquisitionService | Reused verified artifact from Table %s for Table %s (SHA: %s)",
            reference_table_number,
            table.table_number,
            sha[:16],
        )

    def get_group_member_tables(
        self,
        session: Session,
        table: HBSTable,
    ) -> List[HBSTable]:
        """Find all active tables in the database that share this table's publication acquisition group."""
        clean_num = str(table.table_number or "").strip()
        l_num = clean_num.lstrip("0") or "0"

        # Check known groups
        group_numbers: Optional[Set[str]] = None
        for g_name, members in KNOWN_SHARED_PUBLICATION_GROUPS.items():
            if clean_num in members or l_num in members:
                group_numbers = members
                break

        if group_numbers:
            return session.scalars(
                select(HBSTable).where(
                    HBSTable.table_number.in_(list(group_numbers)),
                    HBSTable.active.is_(True),
                ).order_by(HBSTable.table_number.asc())
            ).all()

        # Dynamic search by canonical target and domain
        all_active = session.scalars(select(HBSTable).where(HBSTable.active.is_(True))).all()
        members = [t for t in all_active if self.are_tables_in_same_group(table, t)]
        return members

    def execute_shared_group_check(
        self,
        session: Session,
        trigger_table: HBSTable,
        monitor_service: Any,
        force_check: bool = True,
    ) -> Dict[str, Any]:
        """Execute one acquisition for the shared group, validate document and compute SHA-256 once,
        and update all associated table records."""
        members = self.get_group_member_tables(session, trigger_table)
        if not members:
            members = [trigger_table]

        # Prioritize Table 019 as reference table if present, otherwise trigger_table or lowest table_number
        ref_table = next((t for t in members if t.table_number in ("019", "19")), trigger_table if trigger_table in members else members[0])

        identity = self.resolve_identity(
            organization=ref_table.organization,
            url=ref_table.website_url or ref_table.monitoring_endpoint_url,
            target_publication=ref_table.publication_target or ref_table.publication_title,
            reporting_period=ref_table.reporting_period,
            table_number=ref_table.table_number,
        )

        acq_lock = self.get_acquisition_lock(identity.identity_key)
        results: Dict[str, Any] = {}
        ref_hash: Optional[str] = None
        exec_id: str = ""

        with acq_lock:
            claimed, exec_id, lock_rec = self.claim_shared_acquisition(session, identity)
            if not claimed:
                # Another worker/process is executing this exact group check — wait and reuse!
                logger.info(
                    "execute_shared_group_check | Joining active execution %s for '%s'",
                    exec_id,
                    identity.identity_key,
                )
                completed_rec = self.wait_for_shared_acquisition(session, identity.identity_key)
                if completed_rec and completed_rec.status == "COMPLETED" and is_valid_sha256(completed_rec.sha256):
                    ref_hash = completed_rec.sha256
                return {
                    "execution_id": exec_id,
                    "group_identity": identity.identity_key,
                    "reference_table_number": (completed_rec.reference_table_number if completed_rec else ref_table.table_number),
                    "sha256": ref_hash,
                    "tables_checked": [t.table_number for t in members],
                    "results": results,
                    "joined_existing_execution": True,
                }

            try:
                # 1. Execute acquisition on the reference table
                logger.info(
                    "execute_shared_group_check | [%s] Running single acquisition on reference Table %s for group of %d tables...",
                    exec_id,
                    ref_table.table_number,
                    len(members),
                )
                ref_source = ref_table.source or session.scalar(select(Source).where(Source.id == ref_table.source_id))
                ref_res = monitor_service.monitor_hbs_table(ref_table, ref_source, force_check=force_check)
                session.commit()
                session.refresh(ref_table)

                results[ref_table.table_number] = ref_res

                # 2. Check if reference acquisition yielded a valid hash/snapshot
                ref_snap = session.scalar(
                    select(PublicationSnapshot).where(
                        PublicationSnapshot.hbs_table_id == ref_table.id,
                        PublicationSnapshot.is_current.is_(True),
                    ).order_by(PublicationSnapshot.id.desc())
                )
                ref_meta = getattr(ref_res, "monitoring_history", None)
                acq_sha = None
                if ref_meta and is_valid_sha256(getattr(ref_meta, "hash_value", None)):
                    acq_sha = ref_meta.hash_value.strip().lower()
                elif ref_snap and is_valid_sha256(ref_snap.sha256):
                    acq_sha = ref_snap.sha256.strip().lower()
                elif is_valid_sha256(ref_table.current_hash):
                    acq_sha = ref_table.current_hash.strip().lower()

                ref_failed = bool(
                    ref_res
                    and getattr(ref_res, "comparison_result", None)
                    and getattr(ref_res.comparison_result.status, "is_failure", False)
                )

                if ref_failed or not acq_sha:
                    err_msg = getattr(ref_res, "error_message", None) or "Reference acquisition failed or returned no valid SHA-256."
                    self.fail_shared_acquisition(session, identity.identity_key, err_msg)
                    return {
                        "execution_id": exec_id,
                        "group_identity": identity.identity_key,
                        "reference_table_number": ref_table.table_number,
                        "sha256": None,
                        "tables_checked": [ref_table.table_number],
                        "results": results,
                        "error": err_msg,
                    }

                ref_hash = acq_sha

                # Ensure ref_table has an active PublicationSnapshot matching acq_sha
                if not ref_snap or ref_snap.sha256 != acq_sha:
                    doc_u = (getattr(ref_meta, "latest_publication_url", None) if ref_meta else None) or ref_table.monitoring_endpoint_url or ref_table.website_url
                    pub_lbl = (getattr(ref_meta, "latest_publication_title", None) if ref_meta else None) or ref_table.publication_target or ref_table.table_name
                    pub_per = (getattr(ref_meta, "publication_period", None) if ref_meta else None) or ref_table.reporting_period or "Latest"
                    if ref_snap:
                        ref_snap.is_current = False
                    ref_snap = PublicationSnapshot(
                        hbs_table_id=ref_table.id,
                        publication_label=pub_lbl,
                        publication_period=pub_per,
                        document_url=doc_u or "",
                        document_type="XLSX" if str(doc_u).lower().endswith((".xlsx", ".xls")) else "PDF",
                        sha256=acq_sha,
                        discovered_at=now_utc(),
                        is_current=True,
                        acquisition_method=(getattr(ref_res, "access_method_used", None) or "AUTO"),
                    )
                    session.add(ref_snap)
                    session.flush()

                # Persist canonical shared acquisition completion
                self.complete_shared_acquisition(
                    session=session,
                    identity_key=identity.identity_key,
                    sha256=acq_sha,
                    document_url=ref_snap.document_url,
                    document_type=ref_snap.document_type or "XLSX",
                    publication_title=ref_snap.publication_label,
                    file_size=ref_snap.file_size,
                    acquisition_method=ref_snap.acquisition_method or "AUTO",
                    reference_table_number=ref_table.table_number,
                    execution_id=exec_id,
                    reporting_period=ref_snap.publication_period,
                    source_published_at=ref_snap.source_published_at,
                    source_last_updated_at=ref_snap.source_last_updated_at,
                )

                # 3. For all other tables in the group, monitor them reusing the cached acquisition
                other_members = [t for t in members if t.id != ref_table.id]
                for other_tbl in other_members:
                    other_src = other_tbl.source or session.scalar(select(Source).where(Source.id == other_tbl.source_id))
                    other_res = monitor_service.monitor_hbs_table(other_tbl, other_src, force_check=force_check)
                    if ref_snap:
                        cur_other_snap = session.scalar(
                            select(PublicationSnapshot).where(
                                PublicationSnapshot.hbs_table_id == other_tbl.id,
                                PublicationSnapshot.is_current.is_(True),
                            )
                        )
                        if not cur_other_snap or cur_other_snap.sha256 != ref_snap.sha256 or cur_other_snap.document_url != ref_snap.document_url:
                            self.apply_verified_artifact_to_table(
                                session=session,
                                table=other_tbl,
                                verified_snapshot=ref_snap,
                                reference_table_number=ref_table.table_number,
                            )
                    session.commit()
                    session.refresh(other_tbl)
                    results[other_tbl.table_number] = other_res
            except Exception as exc:
                self.fail_shared_acquisition(session, identity.identity_key, str(exc))
                raise

        logger.info(
            "execute_shared_group_check | [%s] Completed group check for %d tables (SHA-256: %s)",
            exec_id,
            len(members),
            (ref_hash or "N/A")[:16],
        )
        return {
            "execution_id": exec_id,
            "group_identity": identity.identity_key,
            "reference_table_number": ref_table.table_number,
            "sha256": ref_hash,
            "tables_checked": [t.table_number for t in members],
            "results": results,
        }
