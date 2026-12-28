"""Centralized, strict, organization-independent publication matching service."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from scrapers.discovery import PublicationFamilyMatcher, PublicationMatchResult, parse_period_and_years
from scrapers.keyword_resolver import PublicationKeywordResolver, validate_candidate_dimensions


@dataclass
class MatchingSummary:
    """Standardized output from PublicationMatchingService."""

    matched_candidates: List[Any] = field(default_factory=list)
    selected_candidate: Optional[Any] = None
    rejected_reasons: List[str] = field(default_factory=list)
    exact_matches_count: int = 0
    semantic_matches_count: int = 0


class PublicationMatchingService:
    """Single shared publication matching service across onboarding and monitoring."""

    @classmethod
    def match_and_rank(
        cls,
        *,
        candidates: List[Any],
        expected_publication_title: Optional[str],
        table_name: Optional[str] = None,
        organization: Optional[str] = None,
        publication_keywords: Optional[str] = None,
        reporting_period: Optional[str] = None,
        source_url: Optional[str] = None,
        dashboard_parameters: Optional[Any] = None,
    ) -> MatchingSummary:
        """Match, validate dimensions, and rank candidate publications using authoritative Publication Title."""
        family_title = (expected_publication_title or "").strip()
        target = family_title or (table_name or "").strip()
        if not candidates or not target:
            return MatchingSummary(rejected_reasons=["No candidates or target publication specified."])

        resolved_dims = PublicationKeywordResolver.resolve(
            publication_title=target,
            publication_keywords=publication_keywords,
            table_name=None if family_title else table_name,
            url=source_url,
            dashboard_parameters=dashboard_parameters,
        )

        optional_kws = [
            k.strip().lower()
            for k in __import__("re").split(r"[,;\n]+", publication_keywords or "")
            if k.strip()
        ]
        org_tokens = [
            w for w in (organization or "").lower().split()
            if len(w) > 2 and w not in {"ministry", "department", "india", "reserve", "bank", "authority", "central"}
        ]

        matched: List[Any] = []
        rejected_reasons: List[str] = []
        exact_count = 0
        semantic_count = 0

        for cand in candidates:
            title = getattr(cand, "title", None) or (cand.get("title") if isinstance(cand, dict) else "") or ""
            doc_url = getattr(cand, "document_url", None) or (cand.get("document_url") if isinstance(cand, dict) else "") or ""

            dim_valid, dim_code, dim_reason = validate_candidate_dimensions(
                cand, resolved_dims, publication_target=target
            )
            if not dim_valid:
                if hasattr(cand, "validation_status"):
                    cand.validation_status = dim_code or "DIMENSION_MISMATCH"
                    cand.validation_message = dim_reason
                rejected_reasons.append(dim_reason or f"'{title}': {dim_code}")
                continue

            m_res: PublicationMatchResult = PublicationFamilyMatcher.match_candidate(
                target_publication=target,
                candidate_title=title,
                candidate_url=doc_url,
            )

            if not m_res.is_match:
                rejected_reasons.append(f"'{title}': {m_res.match_reason}")
                continue

            # Reject weak keyword-only matches with very low confidence
            if m_res.confidence_score < 0.55:
                rejected_reasons.append(f"'{title}': Confidence too low ({m_res.confidence_score:.2f}).")
                continue

            # Populate period/year metadata
            fp_p, fp_sy, fp_ey = parse_period_and_years(title, doc_url)
            eff_yr = m_res.extracted_year or fp_ey or fp_sy
            eff_p = m_res.extracted_period or fp_p

            score_adj = m_res.confidence_score
            if reporting_period and eff_p and reporting_period.strip() and reporting_period.strip() != eff_p:
                # Prefer matching reporting period if explicitly requested, penalize mismatch slightly
                score_adj = max(0.0, score_adj - 0.1)

            # Optional supporting boosts from keywords & organization (never mandatory)
            cand_blob = f"{title} {doc_url}".lower()
            kw_hits = sum(1 for kw in optional_kws if kw in cand_blob)
            if kw_hits:
                score_adj = min(1.0, score_adj + min(0.05, 0.02 * kw_hits))
            if org_tokens and any(ot in cand_blob for ot in org_tokens):
                score_adj = min(1.0, score_adj + 0.02)

            if isinstance(cand, dict):
                cand["confidence_score"] = score_adj
                cand["match_reason"] = m_res.match_reason
                cand["matched_terms"] = m_res.matched_terms
                cand["missing_terms"] = m_res.missing_terms
                if eff_yr and not cand.get("publication_year"):
                    cand["publication_year"] = eff_yr
                if eff_p and not cand.get("reporting_period"):
                    cand["reporting_period"] = eff_p
            else:
                cand.confidence_score = score_adj
                cand.match_reason = m_res.match_reason
                if hasattr(cand, "matched_terms"):
                    cand.matched_terms = m_res.matched_terms
                if hasattr(cand, "missing_terms"):
                    cand.missing_terms = m_res.missing_terms
                if eff_yr and not getattr(cand, "publication_year", None):
                    cand.publication_year = eff_yr
                if eff_p and not getattr(cand, "reporting_period", None):
                    cand.reporting_period = eff_p

            if m_res.match_type in ("EXACT", "FAMILY_EDITION") or score_adj >= 0.95:
                exact_count += 1
            else:
                semantic_count += 1
            matched.append(cand)

        def _sort_key(c: Any) -> tuple:
            yr = (c.get("publication_year") if isinstance(c, dict) else getattr(c, "publication_year", None)) or 0
            sc = (c.get("confidence_score") if isinstance(c, dict) else getattr(c, "confidence_score", 0.0)) or 0.0
            return (int(yr), float(sc))

        matched.sort(key=_sort_key, reverse=True)
        return MatchingSummary(
            matched_candidates=matched,
            selected_candidate=matched[0] if matched else None,
            rejected_reasons=rejected_reasons,
            exact_matches_count=exact_count,
            semantic_matches_count=semantic_count,
        )
