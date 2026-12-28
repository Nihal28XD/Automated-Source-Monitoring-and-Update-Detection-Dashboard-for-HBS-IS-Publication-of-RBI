import React, { useState, useEffect } from 'react';
import { Modal } from '../common/Modal';
import { tablesApi } from '../../api/tables';
import type { TableItem, WorkbookChange, ArtifactVersion, ArtifactChangeSummary, BaselineArtifact, LatestComparison } from '../../types';
import {
  FileSpreadsheet,
  Layers,
  AlertCircle,
  FileCheck,
  RefreshCw,
  Search,
  Filter,
  ArrowRight,
  Download,
  Copy,
  Check,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  ShieldCheck,
  Calendar,
  Clock,
  Hash,
  Database,
  Info,
} from 'lucide-react';

interface WorkbookChangesModalProps {
  isOpen: boolean;
  onClose: () => void;
  table: TableItem | null;
}

export const WorkbookChangesModal: React.FC<WorkbookChangesModalProps> = ({
  isOpen,
  onClose,
  table,
}) => {
  const [summary, setSummary] = useState<ArtifactChangeSummary | null>(null);
  const [changes, setChanges] = useState<WorkbookChange[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showDiagnostics, setShowDiagnostics] = useState(false);
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedType, setSelectedType] = useState<string>('ALL');
  const [copiedHash, setCopiedHash] = useState<string | null>(null);

  useEffect(() => {
    if (isOpen && table) {
      loadData();
    } else {
      setSummary(null);
      setChanges([]);
      setShowDiagnostics(false);
      setError(null);
    }
  }, [isOpen, table]);

  const loadData = async () => {
    if (!table) return;
    setLoading(true);
    setError(null);
    try {
      const [sumRes, chgRes] = await Promise.all([
        tablesApi.getTableArtifactSummary(table.table_number),
        tablesApi.getTableChanges(table.table_number).catch(() => [] as WorkbookChange[]),
      ]);
      setSummary(sumRes);
      setChanges(chgRes || []);
    } catch (err: any) {
      setError(err?.message || 'Failed to load artifact change summary.');
    } finally {
      setLoading(false);
    }
  };

  const handleCopy = (text: string, id: string) => {
    if (!text) return;
    navigator.clipboard.writeText(text);
    setCopiedHash(id);
    setTimeout(() => {
      setCopiedHash((prev) => (prev === id ? null : prev));
    }, 2000);
  };

  const getComparisonBadge = (res?: string) => {
    switch (res) {
      case 'NO_NEW_ARTIFACT':
        return (
          <span className="px-2.5 py-1 text-xs font-semibold bg-emerald-100 text-emerald-800 rounded-full border border-emerald-300 flex items-center gap-1">
            <Check className="w-3.5 h-3.5" /> No New Artifact (Clean / Unchanged)
          </span>
        );
      case 'NEW_ARTIFACT_DETECTED':
        return (
          <span className="px-2.5 py-1 text-xs font-semibold bg-blue-100 text-blue-800 rounded-full border border-blue-300 flex items-center gap-1">
            <Info className="w-3.5 h-3.5" /> New Artifact Detected
          </span>
        );
      case 'ARTIFACT_CONTENT_CHANGED':
        return (
          <span className="px-2.5 py-1 text-xs font-semibold bg-amber-100 text-amber-900 rounded-full border border-amber-300 flex items-center gap-1">
            <AlertCircle className="w-3.5 h-3.5 text-amber-700" /> Artifact Content Changed (Silent SHA-256 Revision)
          </span>
        );
      case 'ARTIFACT_METADATA_CHANGED':
        return (
          <span className="px-2.5 py-1 text-xs font-semibold bg-purple-100 text-purple-900 rounded-full border border-purple-300 flex items-center gap-1">
            <Layers className="w-3.5 h-3.5" /> Artifact Metadata Changed
          </span>
        );
      case 'DOWNLOAD_FAILED':
        return (
          <span className="px-2.5 py-1 text-xs font-semibold bg-rose-100 text-rose-800 rounded-full border border-rose-300 flex items-center gap-1">
            <AlertCircle className="w-3.5 h-3.5" /> Download Failed
          </span>
        );
      case 'VALIDATION_FAILED':
        return (
          <span className="px-2.5 py-1 text-xs font-semibold bg-red-100 text-red-800 rounded-full border border-red-300 flex items-center gap-1">
            <AlertCircle className="w-3.5 h-3.5" /> Validation Failed
          </span>
        );
      default:
        return (
          <span className="px-2.5 py-1 text-xs font-semibold bg-slate-100 text-slate-700 rounded-full border border-slate-300">
            {res || 'NO_CHECK_YET'}
          </span>
        );
    }
  };

  const getChangeBadge = (type: string) => {
    switch (type) {
      case 'DATA_VALUE_CHANGED':
        return <span className="px-2 py-0.5 text-xs font-semibold bg-blue-100 text-blue-800 rounded">Value Changed</span>;
      case 'ROW_ADDED':
        return <span className="px-2 py-0.5 text-xs font-semibold bg-green-100 text-green-800 rounded">Row Added</span>;
      case 'ROW_REMOVED':
        return <span className="px-2 py-0.5 text-xs font-semibold bg-red-100 text-red-800 rounded">Row Removed</span>;
      case 'COLUMN_ADDED':
        return <span className="px-2 py-0.5 text-xs font-semibold bg-emerald-100 text-emerald-800 rounded">Column Added</span>;
      case 'COLUMN_REMOVED':
        return <span className="px-2 py-0.5 text-xs font-semibold bg-rose-100 text-rose-800 rounded">Column Removed</span>;
      case 'WORKSHEET_ADDED':
        return <span className="px-2 py-0.5 text-xs font-semibold bg-purple-100 text-purple-800 rounded">Sheet Added</span>;
      case 'WORKSHEET_REMOVED':
        return <span className="px-2 py-0.5 text-xs font-semibold bg-orange-100 text-orange-800 rounded">Sheet Removed</span>;
      case 'FORMATTING_ONLY':
        return <span className="px-2 py-0.5 text-xs font-semibold bg-gray-100 text-gray-700 rounded">Formatting Only</span>;
      default:
        return <span className="px-2 py-0.5 text-xs font-semibold bg-slate-100 text-slate-700 rounded">{type}</span>;
    }
  };

  const filteredChanges = changes.filter((c) => {
    if (selectedType !== 'ALL' && c.change_type !== selectedType) return false;
    if (searchQuery.trim()) {
      const q = searchQuery.toLowerCase();
      const matchSummary = (c.summary || '').toLowerCase().includes(q);
      const matchCell = (c.cell_reference || '').toLowerCase().includes(q);
      const matchRow = (c.row_context || '').toLowerCase().includes(q);
      const matchCol = (c.column_context || '').toLowerCase().includes(q);
      const matchSheet = (c.worksheet_name || '').toLowerCase().includes(q);
      return matchSummary || matchCell || matchRow || matchCol || matchSheet;
    }
    return true;
  });

  if (!table) return null;

  const baseline: BaselineArtifact | null = summary?.current_baseline || null;
  const comparison: LatestComparison | null = summary?.latest_comparison || null;
  const previousVersions: ArtifactVersion[] = summary?.previous_versions || [];

  return (
    <Modal
      isOpen={isOpen}
      onClose={onClose}
      title={`Artifact Change History — Table ${table.table_number}`}
      maxWidth="5xl"
    >
      <div className="space-y-5 text-slate-800">
        {/* Table summary bar */}
        <div className="bg-slate-50 border border-slate-200 rounded-lg p-3 text-sm flex items-center justify-between">
          <div>
            <div className="font-semibold text-slate-900">{table.table_name}</div>
            <div className="text-xs text-slate-600 mt-0.5 flex flex-wrap gap-x-3 gap-y-1">
              <span>Organization: <strong className="text-slate-800">{table.organization}</strong></span>
              <span>Reporting Period: <strong className="text-purple-700">{baseline?.reporting_period || table.reporting_period || table.publication_period || '—'}</strong></span>
              <span>Source Upload Date: <strong className="text-slate-800">{baseline?.source_upload_date ? new Date(baseline.source_upload_date).toLocaleDateString('en-GB') : (table.source_last_updated_at ? new Date(table.source_last_updated_at).toLocaleDateString('en-GB') : (table.uploaded_date || 'Upload date unavailable'))}</strong></span>
            </div>
          </div>
          <button
            onClick={loadData}
            disabled={loading}
            className="p-1.5 text-slate-500 hover:text-slate-800 hover:bg-slate-200/60 rounded-md transition"
            title="Refresh Change History"
          >
            <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
          </button>
        </div>

        {/* Error message */}
        {error && (
          <div className="p-3 bg-red-50 border border-red-200 rounded-lg text-sm text-red-800 flex items-center space-x-2">
            <AlertCircle className="w-4 h-4 flex-shrink-0" />
            <span>{error}</span>
          </div>
        )}

        {loading && !summary ? (
          <div className="py-16 text-center text-sm text-gray-500 flex flex-col items-center justify-center space-y-2">
            <RefreshCw className="w-6 h-6 animate-spin text-indigo-600" />
            <span>Loading artifact change history...</span>
          </div>
        ) : (
          <>
            {/* SECTION A: Current Baseline Artifact */}
            <div data-testid="current-baseline-card" className="border border-slate-200 rounded-xl bg-white shadow-sm overflow-hidden">
              <div className="bg-gradient-to-r from-slate-50 to-indigo-50/30 px-4 py-3 border-b border-slate-200 flex items-center justify-between">
                <div className="flex items-center space-x-2">
                  <Database className="w-4 h-4 text-indigo-600" />
                  <h3 className="font-semibold text-slate-900 text-sm">Current Baseline Artifact</h3>
                </div>
                <span className="px-2.5 py-0.5 text-[11px] font-bold bg-emerald-100 text-emerald-800 rounded-full border border-emerald-300">
                  {baseline?.baseline_status || 'ACTIVE_BASELINE'}
                </span>
              </div>

              {baseline ? (
                <div className="p-4 space-y-3 text-xs">
                  <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
                    <div className="bg-slate-50 p-2.5 rounded-lg border border-slate-100">
                      <span className="text-slate-500 block text-[11px]">Publication Title</span>
                      <strong className="text-slate-800 text-xs line-clamp-2" title={baseline.publication_title}>
                        {baseline.publication_title || '—'}
                      </strong>
                    </div>

                    <div className="bg-slate-50 p-2.5 rounded-lg border border-slate-100">
                      <span className="text-slate-500 block text-[11px]">Filename & Format</span>
                      <div className="flex items-center space-x-1.5 mt-0.5">
                        <span className="px-1.5 py-0.5 font-bold uppercase text-[10px] bg-indigo-100 text-indigo-800 rounded">
                          {baseline.file_format || 'XLSX'}
                        </span>
                        <strong className="text-slate-800 truncate" title={baseline.file_name}>
                          {baseline.file_name || '—'}
                        </strong>
                      </div>
                    </div>

                    <div className="bg-slate-50 p-2.5 rounded-lg border border-slate-100">
                      <span className="text-slate-500 block text-[11px]">Reporting Period</span>
                      <strong className="text-purple-700 text-xs">
                        {baseline.reporting_period || 'Not Specified'}
                      </strong>
                    </div>

                    <div className="bg-slate-50 p-2.5 rounded-lg border border-slate-100">
                      <span className="text-slate-500 block text-[11px] flex items-center gap-1">
                        <Calendar className="w-3 h-3 text-slate-400" /> Source Upload Date
                      </span>
                      <strong className="text-slate-800">
                        {baseline.source_upload_date ? new Date(baseline.source_upload_date).toLocaleDateString('en-GB') : 'Upload date unavailable'}
                      </strong>
                    </div>

                    <div className="bg-slate-50 p-2.5 rounded-lg border border-slate-100">
                      <span className="text-slate-500 block text-[11px] flex items-center gap-1">
                        <Clock className="w-3 h-3 text-slate-400" /> First Detected / Downloaded
                      </span>
                      <strong className="text-slate-800">
                        {baseline.first_detected_at ? new Date(baseline.first_detected_at).toLocaleString('en-GB') : (baseline.last_downloaded_at ? new Date(baseline.last_downloaded_at).toLocaleString('en-GB') : '—')}
                      </strong>
                    </div>

                    <div className="bg-slate-50 p-2.5 rounded-lg border border-slate-100">
                      <span className="text-slate-500 block text-[11px] flex items-center gap-1">
                        <Hash className="w-3 h-3 text-slate-400" /> SHA-256 Checksum
                      </span>
                      <div className="flex items-center justify-between mt-0.5">
                        <code className="font-mono text-[11px] text-slate-800 truncate max-w-[170px]" title={baseline.sha256}>
                          {baseline.sha256 ? `${baseline.sha256.slice(0, 14)}...${baseline.sha256.slice(-6)}` : '—'}
                        </code>
                        {baseline.sha256 && (
                          <button
                            type="button"
                            onClick={() => handleCopy(baseline.sha256, 'baseline-hash')}
                            className="p-1 hover:bg-slate-200 rounded text-slate-500 transition"
                            title="Copy full SHA-256 hash"
                          >
                            {copiedHash === 'baseline-hash' ? <Check className="w-3.5 h-3.5 text-emerald-600" /> : <Copy className="w-3.5 h-3.5" />}
                          </button>
                        )}
                      </div>
                    </div>
                  </div>

                  {/* Actions / Download bar */}
                  <div className="pt-2 flex items-center justify-between border-t border-slate-100 flex-wrap gap-2">
                    <span className="text-[11px] text-slate-500">
                      Stored Baseline Artifact for automated content-level comparisons.
                    </span>
                    <div className="flex items-center space-x-2">
                      {table && (
                        <a
                          href={tablesApi.getArtifactDownloadUrl(table.table_number, '1')}
                          download
                          className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-indigo-50 text-indigo-700 hover:bg-indigo-100 border border-indigo-200 rounded-lg text-xs font-semibold transition"
                          title="Download stored baseline artifact file"
                        >
                          <Download className="w-3.5 h-3.5 text-indigo-600" />
                          <span>Download Stored Baseline</span>
                        </a>
                      )}
                      {baseline.document_url && (
                        <a
                          href={baseline.document_url}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-slate-50 text-slate-700 hover:bg-slate-100 border border-slate-200 rounded-lg text-xs font-medium transition"
                          title="Open original source document URL"
                        >
                          <ExternalLink className="w-3.5 h-3.5 text-slate-500" />
                          <span>Original Source URL</span>
                        </a>
                      )}
                    </div>
                  </div>
                </div>
              ) : (
                <div className="p-6 text-center text-xs text-slate-500">
                  <p>No active baseline artifact record found. A baseline will be established upon first successful download.</p>
                </div>
              )}
            </div>

            {/* SECTION B: Latest Comparison Result */}
            <div data-testid="latest-comparison-card" className="border border-slate-200 rounded-xl bg-white shadow-sm overflow-hidden">
              <div className="bg-slate-50 px-4 py-3 border-b border-slate-200 flex items-center justify-between">
                <div className="flex items-center space-x-2">
                  <ShieldCheck className="w-4 h-4 text-slate-700" />
                  <h3 className="font-semibold text-slate-900 text-sm">Latest Comparison Result</h3>
                </div>
                {getComparisonBadge(comparison?.comparison_result)}
              </div>

              <div className="p-4 space-y-3 text-xs">
                {comparison ? (
                  <>
                    <div className="flex items-center justify-between text-slate-600 pb-2 border-b border-slate-100">
                      <span>Last Compared: <strong>{comparison.last_compared_at ? new Date(comparison.last_compared_at).toLocaleString('en-GB') : '—'}</strong></span>
                      {comparison.summary && <span className="text-slate-700 italic max-w-md text-right">{comparison.summary}</span>}
                    </div>

                    {/* Diff comparison details if changed */}
                    {(comparison.old_file_name !== comparison.new_file_name || comparison.old_sha256 !== comparison.new_sha256) && (
                      <div className="bg-amber-50/60 border border-amber-200 rounded-lg p-3 space-y-2">
                        <div className="text-[11px] font-bold uppercase text-amber-900 tracking-wide">
                          Detected Differences (Baseline vs Latest Check)
                        </div>

                        {comparison.old_file_name && comparison.new_file_name && comparison.old_file_name !== comparison.new_file_name && (
                          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-[11px]">
                            <div className="p-2 bg-red-50 border border-red-200 rounded">
                              <span className="text-red-700 font-semibold block">Old Filename:</span>
                              <span className="font-mono text-red-900 break-all">{comparison.old_file_name}</span>
                            </div>
                            <div className="p-2 bg-emerald-50 border border-emerald-200 rounded">
                              <span className="text-emerald-700 font-semibold block">New Filename:</span>
                              <span className="font-mono text-emerald-900 break-all">{comparison.new_file_name}</span>
                            </div>
                          </div>
                        )}

                        {comparison.old_sha256 && comparison.new_sha256 && (
                          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-[11px]">
                            <div className="p-2 bg-red-50 border border-red-200 rounded">
                              <span className="text-red-700 font-semibold block">Baseline SHA-256:</span>
                              <code className="font-mono text-[10px] text-red-900 break-all">{comparison.old_sha256}</code>
                            </div>
                            <div className="p-2 bg-emerald-50 border border-emerald-200 rounded">
                              <span className="text-emerald-700 font-semibold block">Latest Checked SHA-256:</span>
                              <code className="font-mono text-[10px] text-emerald-900 break-all">{comparison.new_sha256}</code>
                            </div>
                          </div>
                        )}
                      </div>
                    )}
                  </>
                ) : (
                  <p className="text-slate-500 text-center py-2">No comparison run recorded yet.</p>
                )}
              </div>
            </div>

            {/* SECTION C: Previous Artifact Versions */}
            <div data-testid="previous-versions-card" className="border border-slate-200 rounded-xl bg-white shadow-sm overflow-hidden">
              <div className="bg-slate-50 px-4 py-3 border-b border-slate-200 flex items-center justify-between">
                <div className="flex items-center space-x-2">
                  <Layers className="w-4 h-4 text-slate-700" />
                  <h3 className="font-semibold text-slate-900 text-sm">
                    Previous Artifact Versions ({previousVersions.length})
                  </h3>
                </div>
                <span className="text-xs text-slate-500">Chronological artifact storage</span>
              </div>

              {previousVersions.length === 0 ? (
                <div className="p-6 text-center text-xs text-slate-500">
                  <p>No previous artifact versions saved. Version history is recorded each time a newly modified artifact is retrieved.</p>
                </div>
              ) : (
                <div className="divide-y divide-slate-100 max-h-[340px] overflow-y-auto">
                  {previousVersions.map((art) => (
                    <div key={art.id || art.version_number} className="p-3.5 hover:bg-slate-50/80 transition text-xs space-y-2">
                      <div className="flex items-center justify-between flex-wrap gap-2">
                        <div className="flex items-center space-x-2">
                          <span className="px-2 py-0.5 text-xs font-bold bg-indigo-100 text-indigo-900 rounded">
                            {art.version_id || `v${art.version_number}`}
                          </span>
                          {art.is_current && (
                            <span className="px-2 py-0.5 text-[10px] font-bold bg-emerald-100 text-emerald-800 rounded border border-emerald-300 uppercase">
                              Active Baseline
                            </span>
                          )}
                          <span className="font-semibold text-slate-800">
                            {art.file_name || `table_${table.table_number}_v${art.version_number}.xlsx`}
                          </span>
                        </div>
                        <div className="flex items-center space-x-3 text-[11px] text-slate-500">
                          <span>Detected: {art.detected_at ? new Date(art.detected_at).toLocaleString('en-GB') : '—'}</span>
                          <span className="px-2 py-0.5 bg-slate-100 text-slate-700 rounded font-medium">
                            {art.validation_result || 'VALID'}
                          </span>
                        </div>
                      </div>

                      <div className="grid grid-cols-1 md:grid-cols-3 gap-2 text-[11px] text-slate-600 bg-slate-50/60 p-2 rounded">
                        <div>
                          Acquisition Method: <strong className="text-slate-800">{art.acquisition_method || 'AUTOMATED_DISCOVERY'}</strong>
                        </div>
                        <div>
                          Reporting Period: <strong className="text-purple-700">{art.reporting_period || '—'}</strong>
                        </div>
                        <div className="flex items-center justify-between">
                          <span className="truncate">
                            SHA: <code className="font-mono text-slate-800">{art.sha256 ? `${art.sha256.slice(0, 10)}...` : '—'}</code>
                          </span>
                          {art.sha256 && (
                            <button
                              type="button"
                              onClick={() => handleCopy(art.sha256, `v-${art.version_number}`)}
                              className="p-0.5 hover:bg-slate-200 rounded text-slate-500"
                              title="Copy SHA-256"
                            >
                              {copiedHash === `v-${art.version_number}` ? <Check className="w-3 h-3 text-emerald-600" /> : <Copy className="w-3 h-3" />}
                            </button>
                          )}
                        </div>
                      </div>

                      <div className="flex items-center justify-between text-[11px] pt-1">
                        <span className="text-slate-500 italic">
                          {art.change_summary || (art.is_current ? 'Initial baseline artifact' : 'Content updated from previous version')}
                        </span>
                        <div className="flex items-center space-x-2">
                          {table && (
                            <a
                              href={tablesApi.getArtifactDownloadUrl(table.table_number, art.version_number)}
                              download
                              className="inline-flex items-center gap-1 text-indigo-600 hover:text-indigo-800 font-semibold"
                            >
                              <Download className="w-3 h-3" /> Download Artifact
                            </a>
                          )}
                          {art.document_url && (
                            <a
                              href={art.document_url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="inline-flex items-center gap-1 text-slate-500 hover:text-slate-800"
                            >
                              <ExternalLink className="w-3 h-3" /> Source URL
                            </a>
                          )}
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>

            {/* SECTION E: Collapsible Granular Cell-Level Diagnostics */}
            <div data-testid="granular-cell-diagnostics" className="border border-slate-200 rounded-xl bg-white shadow-sm overflow-hidden">
              <button
                type="button"
                onClick={() => setShowDiagnostics((prev) => !prev)}
                className="w-full bg-slate-50 hover:bg-slate-100/80 px-4 py-3 flex items-center justify-between text-left transition border-b border-slate-200"
              >
                <div className="flex items-center space-x-2">
                  <FileSpreadsheet className="w-4 h-4 text-purple-600" />
                  <span className="font-semibold text-slate-900 text-sm">
                    View Granular Cell-Level Diagnostics ({changes.length} changes)
                  </span>
                </div>
                <div className="flex items-center space-x-1 text-xs text-slate-500">
                  <span>{showDiagnostics ? 'Hide details' : 'Show details'}</span>
                  {showDiagnostics ? <ChevronDown className="w-4 h-4" /> : <ChevronRight className="w-4 h-4" />}
                </div>
              </button>

              {showDiagnostics && (
                <div className="p-4 space-y-3">
                  {/* Search and type filters */}
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="relative flex-1 min-w-[200px]">
                      <Search className="w-4 h-4 absolute left-3 top-2.5 text-gray-400" />
                      <input
                        type="text"
                        placeholder="Filter by row, column header, cell, or sheet..."
                        value={searchQuery}
                        onChange={(e) => setSearchQuery(e.target.value)}
                        className="w-full pl-9 pr-3 py-1.5 text-xs border border-gray-300 rounded-md focus:outline-none focus:ring-1 focus:ring-indigo-500"
                      />
                    </div>
                    <div className="flex items-center space-x-2">
                      <Filter className="w-3.5 h-3.5 text-gray-500" />
                      <select
                        value={selectedType}
                        onChange={(e) => setSelectedType(e.target.value)}
                        className="text-xs border border-gray-300 rounded-md py-1.5 px-2 bg-white focus:outline-none focus:ring-1 focus:ring-indigo-500"
                      >
                        <option value="ALL">All Change Types</option>
                        <option value="DATA_VALUE_CHANGED">Value Changed</option>
                        <option value="ROW_ADDED">Row Added</option>
                        <option value="ROW_REMOVED">Row Removed</option>
                        <option value="COLUMN_ADDED">Column Added</option>
                        <option value="COLUMN_REMOVED">Column Removed</option>
                        <option value="WORKSHEET_ADDED">Worksheet Added</option>
                        <option value="WORKSHEET_REMOVED">Worksheet Removed</option>
                        <option value="FORMATTING_ONLY">Formatting Only</option>
                      </select>
                    </div>
                  </div>

                  {/* Changes List */}
                  {filteredChanges.length === 0 ? (
                    <div className="py-8 text-center text-xs text-gray-500 bg-gray-50 rounded-lg border border-dashed border-gray-300">
                      <FileCheck className="w-7 h-7 text-gray-400 mx-auto mb-1.5" />
                      <p className="font-medium text-gray-700">No cell-level modifications recorded</p>
                      <p className="text-[11px] text-gray-500 mt-0.5">
                        Cell-level diffs are computed automatically during Excel content-change checks.
                      </p>
                    </div>
                  ) : (
                    <div className="border border-gray-200 rounded-lg overflow-hidden divide-y divide-gray-100 max-h-[320px] overflow-y-auto">
                      {filteredChanges.map((change) => (
                        <div key={change.id} className="p-3 hover:bg-slate-50 transition text-xs">
                          <div className="flex items-center justify-between mb-1">
                            <div className="flex items-center space-x-2">
                              {getChangeBadge(change.change_type)}
                              {change.worksheet_name && (
                                <span className="font-semibold text-gray-800">
                                  Sheet: {change.worksheet_name}
                                </span>
                              )}
                              {change.cell_reference && (
                                <span className="font-mono bg-slate-100 px-1.5 py-0.5 rounded text-slate-700">
                                  {change.cell_reference}
                                </span>
                              )}
                            </div>
                            <span className="text-[11px] text-gray-500">
                              {change.detected_at ? new Date(change.detected_at).toLocaleString('en-GB') : '—'}
                            </span>
                          </div>

                          {(change.row_context || change.column_context) && (
                            <div className="text-[11px] text-slate-600 mb-1 flex items-center space-x-2">
                              {change.row_context && <span>Row: <strong className="text-slate-800">{change.row_context}</strong></span>}
                              {change.row_context && change.column_context && <span>•</span>}
                              {change.column_context && <span>Column: <strong className="text-slate-800">{change.column_context}</strong></span>}
                            </div>
                          )}

                          <div className="mt-1 flex items-center space-x-2 font-mono">
                            <span className="text-red-700 bg-red-50 border border-red-200 px-2 py-0.5 rounded max-w-[40%] truncate" title={change.old_value || 'None'}>
                              {change.old_value !== null ? change.old_value : '<empty>'}
                            </span>
                            <ArrowRight className="w-3.5 h-3.5 text-gray-400 flex-shrink-0" />
                            <span className="text-emerald-700 bg-emerald-50 border border-emerald-200 px-2 py-0.5 rounded max-w-[40%] truncate font-semibold" title={change.new_value || 'None'}>
                              {change.new_value !== null ? change.new_value : '<empty>'}
                            </span>
                          </div>

                          {change.summary && (
                            <div className="text-[11px] text-gray-500 mt-1 italic">
                              {change.summary}
                            </div>
                          )}
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>
          </>
        )}
      </div>
    </Modal>
  );
};
