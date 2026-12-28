import React, { useState } from 'react';
import { ChevronDown, ChevronRight, ShieldCheck, X } from 'lucide-react';
import type { ValidationEvidenceDetail } from '../../types';

interface ValidationDetailsModalProps {
  isOpen: boolean;
  onClose: () => void;
  tableNumber: string;
  evidence: ValidationEvidenceDetail | null;
  isLoading: boolean;
  error: string | null;
}

const StatusBadge: React.FC<{ status: string }> = ({ status }) => {
  const s = (status || 'UNVERIFIED').toUpperCase().replace(/_/g, ' ');
  const cls =
    s === 'PASS' || s === 'VALIDATED' || s === 'TRUE'
      ? 'bg-emerald-100 text-emerald-800 border-emerald-200'
      : s === 'FAIL' || s === 'REJECTED' || s === 'FALSE'
      ? 'bg-rose-100 text-rose-800 border-rose-200'
      : s === 'NEEDS REVIEW'
      ? 'bg-amber-100 text-amber-800 border-amber-200'
      : 'bg-slate-100 text-slate-700 border-slate-200';
  return (
    <span className={`inline-flex items-center rounded border px-1.5 py-0.5 text-[10px] font-bold ${cls}`}>
      {s}
    </span>
  );
};

interface SectionProps {
  title: string;
  badge?: string;
  defaultOpen?: boolean;
  children: React.ReactNode;
}

const ExpandableSection: React.FC<SectionProps> = ({ title, badge, defaultOpen = true, children }) => {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <div className="rounded-lg border border-slate-200 bg-white overflow-hidden">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        className="w-full flex items-center justify-between px-3.5 py-2.5 bg-slate-50 hover:bg-slate-100 text-left text-xs font-bold text-slate-800 transition"
      >
        <span className="inline-flex items-center gap-1.5">
          {open ? <ChevronDown className="h-3.5 w-3.5 text-slate-500" /> : <ChevronRight className="h-3.5 w-3.5 text-slate-500" />}
          <span>{title}</span>
        </span>
        {badge && <StatusBadge status={badge} />}
      </button>
      {open && <div className="p-3.5 text-xs text-slate-700 space-y-2 border-t border-slate-100">{children}</div>}
    </div>
  );
};

export const ValidationDetailsModal: React.FC<ValidationDetailsModalProps> = ({
  isOpen,
  onClose,
  tableNumber,
  evidence,
  isLoading,
  error,
}) => {
  const [showDiagnostics, setShowDiagnostics] = useState(false);

  if (!isOpen) return null;

  const checksByCat = (cat: string) =>
    (evidence?.validation_checks || []).filter((c) => c.category === cat);

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={`Validation Details — Table ${tableNumber}`}
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4"
    >
      <div className="w-full max-w-3xl max-h-[88vh] flex flex-col rounded-xl border border-slate-200 bg-white shadow-xl overflow-hidden">
        <div className="flex items-center justify-between border-b border-slate-200 px-5 py-3.5 bg-slate-50/70">
          <div className="flex items-center gap-2">
            <ShieldCheck className="h-4 w-4 text-blue-600" />
            <h3 className="text-sm font-bold text-slate-900">
              Validation Details — Table {tableNumber}
            </h3>
            {evidence?.final_decision && <StatusBadge status={evidence.final_decision} />}
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close Validation Details"
            className="rounded-md p-1 text-slate-400 hover:text-slate-700 hover:bg-slate-200/60"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex-1 overflow-y-auto p-5 space-y-3">
          {isLoading ? (
            <div className="py-8 text-center text-xs text-slate-500">Loading validation evidence...</div>
          ) : error ? (
            <div role="alert" className="rounded-lg border border-amber-200 bg-amber-50 p-3.5 text-xs text-amber-900">
              {error}
            </div>
          ) : evidence ? (
            <>
              {/* Individual Check Summary */}
              {evidence.validation_checks?.length > 0 && (
                <div className="flex flex-wrap gap-2 pb-1">
                  {evidence.validation_checks.map((chk, idx) => (
                    <div
                      key={`${chk.name}-${idx}`}
                      title={chk.detail}
                      className="inline-flex items-center gap-1.5 rounded-md border border-slate-200 bg-slate-50 px-2 py-1 text-[11px]"
                    >
                      <span className="font-semibold text-slate-700">{chk.name}:</span>
                      <StatusBadge status={chk.status} />
                    </div>
                  ))}
                </div>
              )}

              {/* A. Website discovery */}
              <ExpandableSection title="A. Website Discovery" defaultOpen={true}>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                  <div><span className="text-slate-500">Source URL:</span> <span className="font-mono break-all">{evidence.website_discovery.source_url || '—'}</span></div>
                  <div><span className="text-slate-500">Selected Section:</span> <span className="font-medium">{evidence.website_discovery.selected_section || '—'}</span></div>
                  <div><span className="text-slate-500">Navigation Path:</span> <span className="font-medium">{evidence.website_discovery.navigation_path || '—'}</span></div>
                  <div><span className="text-slate-500">Discovery Duration:</span> <span className="font-mono">{evidence.website_discovery.discovery_duration_ms ?? evidence.stage_timings_ms?.discovery_ms ?? '—'} ms</span></div>
                  {Object.keys(evidence.website_discovery.dropdown_selections || {}).length > 0 && (
                    <div className="sm:col-span-2">
                      <span className="text-slate-500">Dropdown / Filter Selections:</span>{' '}
                      <span className="font-mono">{JSON.stringify(evidence.website_discovery.dropdown_selections)}</span>
                    </div>
                  )}
                </div>
              </ExpandableSection>

              {/* B. Acquisition */}
              <ExpandableSection title="B. Acquisition" defaultOpen={true}>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                  <div><span className="text-slate-500">Selected Publication:</span> <span className="font-medium">{evidence.acquisition.selected_publication || '—'}</span></div>
                  <div><span className="text-slate-500">File Name:</span> <span className="font-mono break-all">{evidence.acquisition.filename || '—'}</span></div>
                  <div><span className="text-slate-500">Format &amp; Size:</span> <span className="font-mono">{evidence.acquisition.format} ({evidence.acquisition.file_size} bytes)</span></div>
                  <div><span className="text-slate-500">Download Mechanism:</span> <span className="font-mono">{evidence.acquisition.download_mechanism || '—'}</span></div>
                  <div><span className="text-slate-500">HTTP Status:</span> <span className="font-mono">{evidence.acquisition.http_status ?? '—'}</span></div>
                  <div><span className="text-slate-500">Content-Type:</span> <span className="font-mono">{evidence.acquisition.content_type || '—'}</span></div>
                </div>
              </ExpandableSection>

              {/* C. Data verification */}
              <ExpandableSection
                title="C. Data Verification"
                badge={checksByCat('data').some((c) => c.status === 'FAIL') ? 'FAIL' : checksByCat('data').some((c) => c.status === 'NEEDS_REVIEW') ? 'NEEDS_REVIEW' : checksByCat('data').length > 0 ? 'PASS' : 'UNVERIFIED'}
                defaultOpen={true}
              >
                <div className="space-y-2">
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                    <div><span className="text-slate-500">Extracted Title:</span> <span className="font-medium">{evidence.data_verification.extracted_document_title || '—'}</span></div>
                    <div><span className="text-slate-500">Reporting Period:</span> <span className="font-semibold">{evidence.data_verification.reporting_period || '—'}</span></div>
                  </div>
                  {Object.keys(evidence.data_verification.worksheet_or_page_info || {}).length > 0 && (
                    <div>
                      <span className="text-slate-500">Sheets / Pages:</span>{' '}
                      <span className="font-mono">{JSON.stringify(evidence.data_verification.worksheet_or_page_info)}</span>
                    </div>
                  )}
                  {evidence.data_verification.relevant_headers?.length > 0 && (
                    <div>
                      <span className="text-slate-500 block mb-1">Relevant Headers:</span>
                      <div className="flex flex-wrap gap-1">
                        {evidence.data_verification.relevant_headers.map((h, i) => (
                          <span key={i} className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px]">{h}</span>
                        ))}
                      </div>
                    </div>
                  )}
                  {evidence.data_verification.representative_rows?.length > 0 && (
                    <div>
                      <span className="text-slate-500 block mb-1">Representative Rows:</span>
                      <div className="max-h-32 overflow-auto rounded border border-slate-200 bg-slate-50 p-2 font-mono text-[10px] space-y-1">
                        {evidence.data_verification.representative_rows.map((r, i) => (
                          <div key={i} className="truncate">{r.join(' | ')}</div>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              </ExpandableSection>

              {/* D. Integrity */}
              <ExpandableSection
                title="D. Integrity"
                badge={evidence.integrity.hash_match && evidence.integrity.format_validation ? 'PASS' : 'UNVERIFIED'}
                defaultOpen={true}
              >
                <div className="space-y-1.5 font-mono text-[11px]">
                  <div><span className="font-sans text-slate-500">SHA-256:</span> {evidence.integrity.sha256 || '—'}</div>
                  <div><span className="font-sans text-slate-500">Independent SHA-256:</span> {evidence.integrity.independent_sha256 || '—'}</div>
                  <div className="flex items-center gap-4 pt-1 font-sans">
                    <span className="inline-flex items-center gap-1.5">Hash Match: <StatusBadge status={evidence.integrity.hash_match ? 'PASS' : 'FAIL'} /></span>
                    <span className="inline-flex items-center gap-1.5">Format Validation: <StatusBadge status={evidence.integrity.format_validation ? 'PASS' : 'FAIL'} /></span>
                  </div>
                </div>
              </ExpandableSection>

              {/* E. Baseline comparison */}
              <ExpandableSection title="E. Baseline Comparison" badge={evidence.baseline_comparison.final_decision} defaultOpen={true}>
                <div className="space-y-1.5">
                  <div className="font-mono text-[11px]">
                    <span className="font-sans text-slate-500">Previous Baseline:</span> {evidence.baseline_comparison.previous_baseline_hash || 'None (no prior baseline)'}
                  </div>
                  <div className="font-mono text-[11px]">
                    <span className="font-sans text-slate-500">Current Acquired Hash:</span> {evidence.baseline_comparison.current_acquired_hash || '—'}
                  </div>
                  <div className="flex flex-wrap items-center gap-4 pt-1">
                    <span>Had Previous Baseline: <strong>{evidence.baseline_comparison.had_previous_baseline ? 'Yes' : 'No'}</strong></span>
                    <span>Comparison: <strong>{evidence.baseline_comparison.hash_comparison_result}</strong></span>
                  </div>
                </div>
              </ExpandableSection>

              {/* Separate Redacted Diagnostics */}
              <div className="pt-1">
                <button
                  type="button"
                  onClick={() => setShowDiagnostics((s) => !s)}
                  className="text-[11px] font-semibold text-slate-500 hover:text-slate-800 underline"
                >
                  {showDiagnostics ? 'Hide Redacted Diagnostics' : 'Show Redacted Diagnostics'}
                </button>
                {showDiagnostics && (
                  <pre className="mt-2 rounded-lg border border-slate-200 bg-slate-900 p-3 text-[10px] text-slate-100 overflow-x-auto whitespace-pre-wrap">
                    {evidence.diagnostics_redacted || 'No additional diagnostics recorded.'}
                  </pre>
                )}
              </div>
            </>
          ) : null}
        </div>

        <div className="border-t border-slate-200 px-5 py-3 bg-slate-50 flex justify-end">
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-slate-300 bg-white px-4 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-100"
          >
            Close
          </button>
        </div>
      </div>
    </div>
  );
};
