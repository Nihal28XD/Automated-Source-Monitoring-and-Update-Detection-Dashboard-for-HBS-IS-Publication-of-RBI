"""Excel content-level change detection and granular workbook diff service.

Performs deep workbook comparison using openpyxl:
- Normalizes cell values (whitespace, unicode hyphens, numeric precision tolerance).
- Compares all worksheets, row contexts, and column headers.
- Classifies changes into the 10 canonical types:
    DATA_VALUE_CHANGED, ROW_ADDED, ROW_REMOVED, COLUMN_ADDED, COLUMN_REMOVED,
    WORKSHEET_ADDED, WORKSHEET_REMOVED, STRUCTURAL_CHANGE, FORMATTING_ONLY, NO_CONTENT_CHANGE.
- False-positive protection: byte revisions with identical normalized content are
  classified as FORMATTING_ONLY and do not trigger false alerts.
- Records granular WorkbookChangeRecords and versions PublicationArtifactVersion.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import openpyxl
from openpyxl.utils import get_column_letter
from sqlalchemy import select
from sqlalchemy.orm import Session

from config.settings import settings
from database.models import (
    HBSTable,
    PublicationArtifactVersion,
    WorkbookChangeRecord,
    WorkbookChangeType,
)
from services.publication_date_service import PublicationDateService
from utils.helpers import now_utc

logger = logging.getLogger(__name__)

# Numerical comparison epsilon for floating point cell equality
FLOAT_EPSILON = 1e-7


def normalize_cell_value(val: Any) -> Optional[Any]:
    """Canonical normalization helper for Excel cell values.
    
    Normalizes:
    - None and whitespace-only strings -> None
    - Leading/trailing whitespace and unicode whitespace -> regular space
    - Unicode dashes/hyphens (–, —, −) -> '-'
    - Numbers: int/float canonicalization with float tolerance
    - Numeric strings: '125.40' -> 125.4
    - Dates / datetimes -> ISO strings
    """
    if val is None:
        return None

    if isinstance(val, (datetime, date)):
        return val.isoformat()

    if isinstance(val, bool):
        return val

    if isinstance(val, (int, float)):
        if isinstance(val, float):
            if math.isnan(val) or math.isinf(val):
                return None
            if val.is_integer():
                return int(val)
            return round(val, 7)
        return val

    # Handle string value
    s = str(val).strip()
    if not s:
        return None

    # Replace unicode non-breaking spaces and zero-width spaces
    s = re.sub(r"[\u00a0\u1680\u2000-\u200b\u202f\u205f\u3000\ufeff]", " ", s)
    # Replace unicode dashes and hyphens with ASCII hyphen
    s = re.sub(r"[\u2010\u2011\u2012\u2013\u2014\u2015\u2212]", "-", s)
    s = re.sub(r"\s+", " ", s).strip()

    if not s or s.lower() in ("null", "none", "n/a", "-", "--", "—"):
        # Check if '-' is just an empty cell marker
        if s in ("-", "--", "—"):
            return None

    # Try converting numeric strings to int or float
    # E.g. "125.40" -> 125.4, "100" -> 100, "1,250.5" -> 1250.5
    clean_num = s.replace(",", "")
    try:
        if "." in clean_num:
            flt = float(clean_num)
            if not math.isnan(flt) and not math.isinf(flt):
                if flt.is_integer():
                    return int(flt)
                return round(flt, 7)
        else:
            return int(clean_num)
    except (ValueError, TypeError):
        pass

    return s


def values_are_equal(v1: Any, v2: Any) -> bool:
    """Check if two normalized cell values are practically equal."""
    if v1 is None and v2 is None:
        return True
    if v1 is None or v2 is None:
        return False

    if isinstance(v1, (int, float)) and isinstance(v2, (int, float)):
        return abs(float(v1) - float(v2)) < FLOAT_EPSILON

    return str(v1) == str(v2)


@dataclass
class CellChangeDetail:
    """Detailed diff for an individual cell or row change."""

    change_type: str
    worksheet_name: str
    cell_reference: Optional[str]
    row_context: Optional[str]
    column_context: Optional[str]
    old_value: Optional[str]
    new_value: Optional[str]
    summary: str


@dataclass
class WorkbookDiffResult:
    """Structured result of deep workbook comparison."""

    has_byte_change: bool
    has_content_change: bool
    primary_change_type: str
    change_summary: str
    changes: List[CellChangeDetail] = field(default_factory=list)
    reporting_period: Optional[str] = None
    source_last_updated_at: Optional[datetime] = None
    source_date_evidence: Optional[str] = None
    sheets_compared: List[str] = field(default_factory=list)
    total_data_value_changes: int = 0
    total_rows_added: int = 0
    total_rows_removed: int = 0
    total_columns_added: int = 0
    total_columns_removed: int = 0
    worksheets_added: List[str] = field(default_factory=list)
    worksheets_removed: List[str] = field(default_factory=list)


class ExcelDiffService:
    """Deep comparison engine for Excel workbooks."""

    @classmethod
    def calculate_sha256(cls, content: bytes) -> str:
        """Calculate hexadecimal SHA-256 digest for raw bytes."""
        return hashlib.sha256(content).hexdigest()

    @staticmethod
    def _canonicalize_cell_scalar(val: Any) -> Optional[Tuple[str, Any]]:
        """Normalize a single cell value into a deterministic (type_tag, value) tuple."""
        import unicodedata
        from datetime import time as dt_time

        if val is None:
            return None
        if isinstance(val, bool):
            return ("B", val)
        if isinstance(val, (datetime, date)):
            return ("D", val.isoformat())
        if isinstance(val, dt_time):
            return ("T", val.isoformat())
        if isinstance(val, int):
            return ("N", val)
        if isinstance(val, float):
            if math.isnan(val) or math.isinf(val):
                return None
            if val.is_integer():
                return ("N", int(val))
            return ("N", round(val, 10))

        s = unicodedata.normalize("NFC", str(val))
        s = re.sub(r"[\u00a0\u1680\u2000-\u200b\u202f\u205f\u3000\ufeff]", " ", s)
        s = re.sub(r"[\u2010\u2011\u2012\u2013\u2014\u2015\u2212]", "-", s)
        s = " ".join(s.split()).strip()
        if not s:
            return None
        return ("S", s)

    @staticmethod
    def _extract_merged_cells_streaming(content: bytes, sheet_names: List[str]) -> Dict[str, List[str]]:
        """Stream merged-cell ranges (<mergeCell ref=...>) per sheet without loading full DOM."""
        import posixpath
        import zipfile
        import xml.etree.ElementTree as ET

        result: Dict[str, List[str]] = {}
        with zipfile.ZipFile(io.BytesIO(content), "r") as zf:
            names_set = set(zf.namelist())
            rels: Dict[str, str] = {}
            rels_path = "xl/_rels/workbook.xml.rels"
            if rels_path not in names_set:
                raise ValueError("Missing xl/_rels/workbook.xml.rels for merged-cell extraction.")
            with zf.open(rels_path) as rf:
                for _, el in ET.iterparse(rf, events=("end",)):
                    if el.tag.endswith("Relationship"):
                        rid = el.attrib.get("Id")
                        tgt = el.attrib.get("Target", "")
                        if rid and tgt:
                            norm_tgt = tgt.lstrip("/") if tgt.startswith("/") else posixpath.normpath(posixpath.join("xl", tgt))
                            rels[rid] = norm_tgt
                    el.clear()

            sheet_paths: Dict[str, str] = {}
            if "xl/workbook.xml" not in names_set:
                raise ValueError("Missing xl/workbook.xml for merged-cell extraction.")
            with zf.open("xl/workbook.xml") as wf:
                for _, el in ET.iterparse(wf, events=("end",)):
                    if el.tag.endswith("}sheet") or el.tag == "sheet":
                        sname = el.attrib.get("name")
                        rid = next((v for k, v in el.attrib.items() if k.endswith("}id") or k == "r:id"), None)
                        if sname and rid and rid in rels:
                            sheet_paths[sname] = rels[rid]
                    el.clear()

            for s_name in sheet_names:
                spath = sheet_paths.get(s_name)
                if not spath or spath not in names_set:
                    raise ValueError(f"Could not locate XML path for worksheet '{s_name}'.")
                merged: List[str] = []
                with zf.open(spath) as sf:
                    for _, el in ET.iterparse(sf, events=("end",)):
                        if el.tag.endswith("}mergeCell") or el.tag == "mergeCell":
                            ref = el.attrib.get("ref")
                            if ref:
                                merged.append(ref)
                        el.clear()
                result[s_name] = sorted(merged)
        return result

    @classmethod
    def compute_canonical_content_hash(
        cls,
        content: bytes,
        *,
        reporting_period: Optional[str] = None,
        _force_read_only: Optional[bool] = None,
    ) -> str:
        """Compute a deterministic SHA-256 fingerprint of logical XLSX workbook content.

        Includes worksheet names & order, visibility state, merged-cell ranges,
        cell coordinates, normalized values, formulas, data types, and optional
        reporting period while excluding ZIP packaging metadata, timestamps,
        archive ordering, and styling.
        """
        import json
        import openpyxl
        from openpyxl.utils import get_column_letter

        if not content or len(content) == 0:
            raise ValueError("Cannot canonicalize empty XLSX payload.")

        use_read_only = (len(content) > 10 * 1024 * 1024) if _force_read_only is None else bool(_force_read_only)
        wb_frm = openpyxl.load_workbook(io.BytesIO(content), data_only=False, read_only=use_read_only)
        wb_val = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=use_read_only)
        try:
            sheet_names = list(wb_frm.sheetnames)
            if not sheet_names:
                raise ValueError("Workbook contains no worksheets.")

            streaming_merged: Optional[Dict[str, List[str]]] = None
            if use_read_only:
                streaming_merged = cls._extract_merged_cells_streaming(content, sheet_names)

            canonical_sheets: List[Dict[str, Any]] = []
            for s_idx, s_name in enumerate(sheet_names):
                ws_f = wb_frm[s_name]
                ws_v = wb_val[s_name] if s_name in wb_val.sheetnames else None
                sheet_state = str(getattr(ws_f, "sheet_state", "visible") or "visible")
                if use_read_only:
                    merged_ranges = streaming_merged[s_name]  # type: ignore[index]
                else:
                    merged_ranges = sorted(str(rng) for rng in ws_f.merged_cells.ranges)

                val_map: Dict[Tuple[int, int], Any] = {}
                if ws_v is not None:
                    for r_pos, row_vals in enumerate(ws_v.iter_rows(values_only=True), start=1):
                        for c_pos, v in enumerate(row_vals, start=1):
                            if v is not None:
                                val_map[(r_pos, c_pos)] = v

                cells_out: List[List[Any]] = []
                for r_pos, row_frm in enumerate(ws_f.iter_rows(values_only=True), start=1):
                    for c_pos, f_val in enumerate(row_frm, start=1):
                        v_val = val_map.get((r_pos, c_pos))
                        coord = f"{get_column_letter(c_pos)}{r_pos}"
                        if isinstance(f_val, str) and f_val.startswith("="):
                            norm_formula = " ".join(f_val.split()).strip()
                            cached_norm = cls._canonicalize_cell_scalar(v_val)
                            cells_out.append([coord, "F", norm_formula, cached_norm])
                        else:
                            scalar_norm = cls._canonicalize_cell_scalar(v_val if v_val is not None else f_val)
                            if scalar_norm is not None:
                                cells_out.append([coord, scalar_norm[0], scalar_norm[1]])

                canonical_sheets.append({
                    "index": s_idx,
                    "name": s_name,
                    "state": sheet_state,
                    "merged_cells": merged_ranges,
                    "cells": cells_out,
                })

            payload = {
                "version": 1,
                "format": "XLSX",
                "reporting_period": str(reporting_period or "").strip(),
                "sheets": canonical_sheets,
            }
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            return hashlib.sha256(encoded).hexdigest()
        finally:
            try:
                wb_frm.close()
            except Exception:
                pass
            try:
                wb_val.close()
            except Exception:
                pass

    @classmethod
    def parse_sheet_data(
        cls,
        wb: Any,
        sheet_name: str,
    ) -> Tuple[Dict[Tuple[int, int], Any], Dict[int, str], Dict[int, str], Tuple[int, int]]:
        """Parse worksheet into normalized cell dict, row contexts, and column headers.
        
        Returns:
            cells: dict mapping (row_idx, col_idx) -> normalized_value
            row_labels: dict mapping row_idx -> primary text label (e.g. 'Mining & Quarrying')
            col_headers: dict mapping col_idx -> primary header text (e.g. '2023-24 (FRE)')
            max_dimensions: (max_row, max_col)
        """
        cells: Dict[Tuple[int, int], Any] = {}
        row_labels: Dict[int, str] = {}
        col_headers: Dict[int, str] = {}
        max_r, max_c = 0, 0

        ws = wb[sheet_name]

        # Scan rows
        for row_pos, row in enumerate(ws.iter_rows(values_only=False), start=1):
            if not row:
                continue
            r_idx = getattr(row[0], "row", None) or row_pos
            if r_idx > max_r:
                max_r = r_idx

            first_label = None
            for col_pos, cell in enumerate(row, start=1):
                c_idx = getattr(cell, "column", None) or col_pos
                if c_idx > max_c:
                    max_c = c_idx

                norm_val = normalize_cell_value(cell.value)
                if norm_val is not None:
                    cells[(r_idx, c_idx)] = norm_val

                    # Detect row context from first non-numeric cell in row
                    if first_label is None and isinstance(norm_val, str) and len(norm_val) > 1:
                        first_label = norm_val

                    # Detect column header from top 3 rows
                    if r_idx in (1, 2, 3) and c_idx not in col_headers and isinstance(norm_val, str):
                        col_headers[c_idx] = norm_val

            if first_label:
                row_labels[r_idx] = first_label

        return cells, row_labels, col_headers, (max_r, max_c)

    @classmethod
    def compare_workbooks(
        cls,
        old_bytes: Optional[bytes],
        new_bytes: bytes,
        table_number: Optional[str] = None,
        table_name: Optional[str] = None,
    ) -> WorkbookDiffResult:
        """Perform deep content comparison between two versions of an Excel workbook."""
        new_sha256 = cls.calculate_sha256(new_bytes)
        old_sha256 = cls.calculate_sha256(old_bytes) if old_bytes else None

        # Period and date extraction from new workbook
        reporting_period = PublicationDateService.determine_reporting_period(
            file_bytes=new_bytes,
            publication_title=table_name,
        )
        date_res = PublicationDateService.extract_publication_dates(
            file_bytes=new_bytes,
            file_type="EXCEL",
        )

        if not old_bytes:
            # Baseline establishment
            return WorkbookDiffResult(
                has_byte_change=True,
                has_content_change=False,
                primary_change_type=WorkbookChangeType.INITIAL_BASELINE.value,
                change_summary="Initial baseline artifact established.",
                reporting_period=reporting_period,
                source_last_updated_at=date_res.last_updated_at,
                source_date_evidence=date_res.evidence,
                sheets_compared=[],
            )

        if old_sha256 == new_sha256:
            # Completely identical bytes
            return WorkbookDiffResult(
                has_byte_change=False,
                has_content_change=False,
                primary_change_type=WorkbookChangeType.NO_CONTENT_CHANGE.value,
                change_summary="Excel workbook SHA-256 and content unchanged.",
                reporting_period=reporting_period,
                source_last_updated_at=date_res.last_updated_at,
                source_date_evidence=date_res.evidence,
                sheets_compared=[],
            )

        # Bytes differ: Now perform deep content inspection using openpyxl
        try:
            wb_old = openpyxl.load_workbook(io.BytesIO(old_bytes), data_only=True, read_only=True)
        except Exception as exc:
            logger.warning("Could not read previous workbook bytes: %s", exc)
            return WorkbookDiffResult(
                has_byte_change=True,
                has_content_change=True,
                primary_change_type=WorkbookChangeType.DATA_VALUE_CHANGED.value,
                change_summary=f"Workbook updated (previous workbook unreadable: {exc})",
                reporting_period=reporting_period,
                source_last_updated_at=date_res.last_updated_at,
                source_date_evidence=date_res.evidence,
            )

        try:
            wb_new = openpyxl.load_workbook(io.BytesIO(new_bytes), data_only=True, read_only=True)
        except Exception as exc:
            logger.warning("Could not read new workbook bytes: %s", exc)
            wb_old.close()
            return WorkbookDiffResult(
                has_byte_change=True,
                has_content_change=False,
                primary_change_type=WorkbookChangeType.NO_CONTENT_CHANGE.value,
                change_summary=f"Downloaded workbook corrupt or unreadable: {exc}",
                reporting_period=reporting_period,
            )

        old_sheets = set(wb_old.sheetnames)
        new_sheets = set(wb_new.sheetnames)

        added_sheets = sorted(list(new_sheets - old_sheets))
        removed_sheets = sorted(list(old_sheets - new_sheets))
        common_sheets = [s for s in wb_new.sheetnames if s in old_sheets]

        changes: List[CellChangeDetail] = []
        data_value_changes = 0
        rows_added = 0
        rows_removed = 0
        columns_added = 0
        columns_removed = 0

        # 1. Check added sheets
        for s in added_sheets:
            changes.append(
                CellChangeDetail(
                    change_type=WorkbookChangeType.WORKSHEET_ADDED.value,
                    worksheet_name=s,
                    cell_reference=None,
                    row_context=None,
                    column_context=None,
                    old_value=None,
                    new_value=s,
                    summary=f"New worksheet '{s}' added to workbook.",
                )
            )

        # 2. Check removed sheets
        for s in removed_sheets:
            changes.append(
                CellChangeDetail(
                    change_type=WorkbookChangeType.WORKSHEET_REMOVED.value,
                    worksheet_name=s,
                    cell_reference=None,
                    row_context=None,
                    column_context=None,
                    old_value=s,
                    new_value=None,
                    summary=f"Worksheet '{s}' removed from workbook.",
                )
            )

        # 3. Check cells in common sheets
        for sheet_name in common_sheets:
            cells_old, row_labels_old, col_headers_old, dim_old = cls.parse_sheet_data(wb_old, sheet_name)
            cells_new, row_labels_new, col_headers_new, dim_new = cls.parse_sheet_data(wb_new, sheet_name)

            all_cell_keys = set(cells_old.keys()) | set(cells_new.keys())
            old_rows = {r for (r, _) in cells_old.keys()}
            new_rows = {r for (r, _) in cells_new.keys()}
            added_row_indices = new_rows - old_rows
            removed_row_indices = old_rows - new_rows

            old_cols = {c for (_, c) in cells_old.keys()}
            new_cols = {c for (_, c) in cells_new.keys()}
            added_col_indices = new_cols - old_cols
            removed_col_indices = old_cols - new_cols

            # Track cell diffs
            sheet_cell_diffs = []
            for (r, c) in sorted(all_cell_keys):
                v_old = cells_old.get((r, c))
                v_new = cells_new.get((r, c))

                if not values_are_equal(v_old, v_new):
                    col_let = get_column_letter(c)
                    cell_ref = f"{col_let}{r}"
                    row_ctx = row_labels_new.get(r) or row_labels_old.get(r) or f"Row {r}"
                    col_ctx = col_headers_new.get(c) or col_headers_old.get(c) or f"Col {col_let}"

                    if r in added_row_indices:
                        # Part of newly added row
                        pass
                    elif r in removed_row_indices:
                        # Part of removed row
                        pass
                    elif c in added_col_indices:
                        # Part of newly added column
                        pass
                    elif c in removed_col_indices:
                        # Part of removed column
                        pass
                    else:
                        # Direct cell data modification
                        data_value_changes += 1
                        detail = CellChangeDetail(
                            change_type=WorkbookChangeType.DATA_VALUE_CHANGED.value,
                            worksheet_name=sheet_name,
                            cell_reference=cell_ref,
                            row_context=row_ctx,
                            column_context=col_ctx,
                            old_value=str(v_old) if v_old is not None else None,
                            new_value=str(v_new) if v_new is not None else None,
                            summary=(
                                f"Sheet '{sheet_name}' cell {cell_ref} ({row_ctx} | {col_ctx}): "
                                f"{v_old} -> {v_new}"
                            ),
                        )
                        sheet_cell_diffs.append(detail)

            # Record row additions/removals
            for r in sorted(added_row_indices):
                rows_added += 1
                row_ctx = row_labels_new.get(r) or f"Row {r}"
                vals = [str(cells_new.get((r, c))) for (_, c) in sorted(cells_new.keys()) if _ == r]
                preview = ", ".join(vals[:4])
                changes.append(
                    CellChangeDetail(
                        change_type=WorkbookChangeType.ROW_ADDED.value,
                        worksheet_name=sheet_name,
                        cell_reference=f"Row {r}",
                        row_context=row_ctx,
                        column_context=None,
                        old_value=None,
                        new_value=preview,
                        summary=f"Sheet '{sheet_name}' row added ({row_ctx}): {preview}",
                    )
                )

            for r in sorted(removed_row_indices):
                rows_removed += 1
                row_ctx = row_labels_old.get(r) or f"Row {r}"
                vals = [str(cells_old.get((r, c))) for (_, c) in sorted(cells_old.keys()) if _ == r]
                preview = ", ".join(vals[:4])
                changes.append(
                    CellChangeDetail(
                        change_type=WorkbookChangeType.ROW_REMOVED.value,
                        worksheet_name=sheet_name,
                        cell_reference=f"Row {r}",
                        row_context=row_ctx,
                        column_context=None,
                        old_value=preview,
                        new_value=None,
                        summary=f"Sheet '{sheet_name}' row removed ({row_ctx}): {preview}",
                    )
                )

            # Record column additions/removals
            for c in sorted(added_col_indices):
                columns_added += 1
                col_let = get_column_letter(c)
                col_ctx = col_headers_new.get(c) or f"Column {col_let}"
                changes.append(
                    CellChangeDetail(
                        change_type=WorkbookChangeType.COLUMN_ADDED.value,
                        worksheet_name=sheet_name,
                        cell_reference=col_let,
                        row_context=None,
                        column_context=col_ctx,
                        old_value=None,
                        new_value=col_ctx,
                        summary=f"Sheet '{sheet_name}' column added ({col_ctx})",
                    )
                )

            for c in sorted(removed_col_indices):
                columns_removed += 1
                col_let = get_column_letter(c)
                col_ctx = col_headers_old.get(c) or f"Column {col_let}"
                changes.append(
                    CellChangeDetail(
                        change_type=WorkbookChangeType.COLUMN_REMOVED.value,
                        worksheet_name=sheet_name,
                        cell_reference=col_let,
                        row_context=None,
                        column_context=col_ctx,
                        old_value=col_ctx,
                        new_value=None,
                        summary=f"Sheet '{sheet_name}' column removed ({col_ctx})",
                    )
                )

            changes.extend(sheet_cell_diffs)

        wb_old.close()
        wb_new.close()

        # Classify overall result
        has_content_change = bool(changes)

        if not has_content_change:
            # Bytes changed, but all normalized cells and sheets are identical!
            return WorkbookDiffResult(
                has_byte_change=True,
                has_content_change=False,
                primary_change_type=WorkbookChangeType.FORMATTING_ONLY.value,
                change_summary=(
                    "Workbook bytes updated (SHA-256 changed), but all sheet contents and cell data "
                    "remain identical (formatting/metadata revision only)."
                ),
                reporting_period=reporting_period,
                source_last_updated_at=date_res.last_updated_at,
                source_date_evidence=date_res.evidence,
                sheets_compared=common_sheets,
            )

        # Determine primary classification
        if added_sheets:
            primary_type = WorkbookChangeType.WORKSHEET_ADDED.value
        elif removed_sheets:
            primary_type = WorkbookChangeType.WORKSHEET_REMOVED.value
        elif columns_added > 0:
            primary_type = WorkbookChangeType.COLUMN_ADDED.value
        elif columns_removed > 0:
            primary_type = WorkbookChangeType.COLUMN_REMOVED.value
        elif rows_added > 10 or (data_value_changes > 100):
            primary_type = WorkbookChangeType.STRUCTURAL_CHANGE.value
        elif rows_added > 0:
            primary_type = WorkbookChangeType.ROW_ADDED.value
        elif rows_removed > 0:
            primary_type = WorkbookChangeType.ROW_REMOVED.value
        else:
            primary_type = WorkbookChangeType.DATA_VALUE_CHANGED.value

        summary_parts = []
        if data_value_changes > 0:
            first_few = [c.summary for c in changes if c.change_type == WorkbookChangeType.DATA_VALUE_CHANGED.value][:3]
            summary_parts.append(f"{data_value_changes} cell value(s) changed ({'; '.join(first_few)})")
        if added_sheets:
            summary_parts.append(f"Worksheet(s) added: {', '.join(added_sheets)}")
        if removed_sheets:
            summary_parts.append(f"Worksheet(s) removed: {', '.join(removed_sheets)}")
        if rows_added > 0:
            summary_parts.append(f"{rows_added} row(s) added")
        if rows_removed > 0:
            summary_parts.append(f"{rows_removed} row(s) removed")
        if columns_added > 0:
            summary_parts.append(f"{columns_added} column(s) added")
        if columns_removed > 0:
            summary_parts.append(f"{columns_removed} column(s) removed")

        overall_summary = " | ".join(summary_parts) if summary_parts else "Content revised."

        return WorkbookDiffResult(
            has_byte_change=True,
            has_content_change=True,
            primary_change_type=primary_type,
            change_summary=overall_summary,
            changes=changes,
            reporting_period=reporting_period,
            source_last_updated_at=date_res.last_updated_at,
            source_date_evidence=date_res.evidence,
            sheets_compared=common_sheets,
            total_data_value_changes=data_value_changes,
            total_rows_added=rows_added,
            total_rows_removed=rows_removed,
            total_columns_added=columns_added,
            total_columns_removed=columns_removed,
            worksheets_added=added_sheets,
            worksheets_removed=removed_sheets,
        )

    @classmethod
    def get_artifact_storage_path(cls, hbs_table_id: int, sha256: str, ext: str = "xlsx") -> Path:
        """Get or create local storage path for an artifact file."""
        base_dir = Path(settings.data_dir) / "artifacts" / "tables" / str(hbs_table_id)
        base_dir.mkdir(parents=True, exist_ok=True)
        return base_dir / f"{sha256}.{ext}"

    @classmethod
    def save_artifact_bytes(cls, hbs_table_id: int, sha256: str, content: bytes, ext: str = "xlsx") -> str:
        """Save artifact bytes to disk and return path string."""
        path = cls.get_artifact_storage_path(hbs_table_id, sha256, ext)
        try:
            if not path.exists():
                path.write_bytes(content)
        except Exception as exc:
            logger.warning("Could not write artifact to disk at %s: %s", path, exc)
        return str(path)

    @classmethod
    def load_artifact_bytes(cls, storage_path: Optional[str]) -> Optional[bytes]:
        """Load artifact bytes from local storage if available."""
        if not storage_path:
            return None
        try:
            p = Path(storage_path)
            if p.exists() and p.is_file():
                return p.read_bytes()
        except Exception as exc:
            logger.warning("Could not read artifact from %s: %s", storage_path, exc)
        return None

    @classmethod
    def record_diff_and_version(
        cls,
        session: Session,
        hbs_table: HBSTable,
        new_bytes: bytes,
        document_url: Optional[str] = None,
        content_type: Optional[str] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        http_headers: Optional[Dict[str, Any]] = None,
        portal_period: Optional[str] = None,
    ) -> WorkbookDiffResult:
        """Execute full comparison against latest stored artifact, record version and change records."""
        new_sha256 = cls.calculate_sha256(new_bytes)
        now_utc_dt = now_utc()

        # Retrieve current/latest artifact version for this table
        latest_version = session.scalar(
            select(PublicationArtifactVersion)
            .where(PublicationArtifactVersion.hbs_table_id == hbs_table.id)
            .order_by(PublicationArtifactVersion.version_number.desc())
        )

        old_bytes = None
        if latest_version and latest_version.storage_path:
            old_bytes = cls.load_artifact_bytes(latest_version.storage_path)

        # Extract dates and period
        date_res = PublicationDateService.extract_publication_dates(
            http_headers=http_headers,
            file_bytes=new_bytes,
            file_type="EXCEL",
        )
        reporting_period = PublicationDateService.determine_reporting_period(
            file_bytes=new_bytes,
            file_type="EXCEL",
            publication_title=hbs_table.publication_name or hbs_table.table_name,
            document_url=document_url,
            portal_period=portal_period,
        )

        # Run deep workbook comparison
        diff_res = cls.compare_workbooks(
            old_bytes=old_bytes,
            new_bytes=new_bytes,
            table_number=hbs_table.table_number,
            table_name=hbs_table.table_name,
        )

        # Merge extracted dates/period if missing in diff_res
        if not diff_res.reporting_period:
            diff_res.reporting_period = reporting_period
        if not diff_res.source_last_updated_at and date_res.last_updated_at:
            diff_res.source_last_updated_at = date_res.last_updated_at
            diff_res.source_date_evidence = date_res.evidence

        # Save artifact file to disk
        storage_path = cls.save_artifact_bytes(hbs_table.id, new_sha256, new_bytes)

        # If byte hash changed or no previous artifact exists, create PublicationArtifactVersion
        if not latest_version or latest_version.sha256 != new_sha256:
            new_version_num = (latest_version.version_number + 1) if latest_version else 1

            # Mark existing current versions as is_current=False
            if latest_version:
                latest_version.is_current = False

            artifact_version = PublicationArtifactVersion(
                hbs_table_id=hbs_table.id,
                version_number=new_version_num,
                sha256=new_sha256,
                file_size=len(new_bytes),
                document_url=document_url or hbs_table.monitoring_endpoint_url,
                content_type=content_type,
                storage_path=storage_path,
                reporting_period=diff_res.reporting_period,
                source_published_at=date_res.published_at,
                source_last_updated_at=diff_res.source_last_updated_at,
                detected_at=now_utc_dt,
                change_summary=diff_res.change_summary,
                change_type=diff_res.primary_change_type,
                is_current=True,
            )
            session.add(artifact_version)
            session.flush()

            # Persist individual WorkbookChangeRecords (up to 500 per version)
            for chg in diff_res.changes[:500]:
                record = WorkbookChangeRecord(
                    hbs_table_id=hbs_table.id,
                    from_artifact_id=latest_version.id if latest_version else None,
                    to_artifact_id=artifact_version.id,
                    change_type=chg.change_type,
                    worksheet_name=chg.worksheet_name,
                    cell_reference=chg.cell_reference,
                    row_context=chg.row_context,
                    column_context=chg.column_context,
                    old_value=chg.old_value,
                    new_value=chg.new_value,
                    summary=chg.summary,
                    detected_at=now_utc_dt,
                )
                session.add(record)

            session.flush()

        # Update table-level date tracking fields
        if not hbs_table.first_detected_at:
            hbs_table.first_detected_at = now_utc_dt
        hbs_table.last_successful_download_at = now_utc_dt

        if diff_res.has_content_change and diff_res.primary_change_type != WorkbookChangeType.FORMATTING_ONLY.value:
            hbs_table.last_content_change_detected_at = now_utc_dt

        if diff_res.reporting_period:
            hbs_table.reporting_period = diff_res.reporting_period

        if date_res.last_updated_at:
            hbs_table.source_last_updated_at = date_res.last_updated_at
            hbs_table.source_date_type = date_res.date_type
            hbs_table.source_date_confidence = date_res.confidence
            hbs_table.source_date_evidence = date_res.evidence

        session.flush()
        return diff_res
