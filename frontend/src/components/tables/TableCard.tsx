import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQueryClient } from '@tanstack/react-query';
import type { TableItem } from '../../types';
import { StatusPill } from '../common/StatusPill';
import { tablesApi } from '../../api/tables';

export const isValidSha256 = (hash?: string | null): boolean => {
  if (!hash || typeof hash !== 'string') return false;
  const trimmed = hash.trim().toLowerCase();
  const placeholders = ['hash_once', 'pending', 'null', 'undefined', 'none', 'n/a', 'na', '—', '-', ''];
  if (placeholders.includes(trimmed)) return false;
  return /^[a-f0-9]{64}$/.test(trimmed);
};
import {
  Zap,
  Copy,
  History,
  ExternalLink,
  CheckCircle2,
  AlertTriangle,
  Trash2,
  Eye,
  EyeOff,
  Globe,
  FileSpreadsheet,
} from 'lucide-react';

interface TableCardProps {
  table: TableItem;
  index?: number;
  onCheck?: (table: TableItem) => void;
  onEdit?: (table: TableItem) => void;
  onCopy: (table: TableItem) => void;
  onViewPubs?: (table: TableItem) => void;
  onViewHistory: (table: TableItem) => void;
  onConfigureSource?: (table: TableItem) => void;
  onViewChanges?: (table: TableItem) => void;
  onDelete?: (table: TableItem) => void;
  onHideToggle?: (table: TableItem, isHidden: boolean) => void;
  isSelected?: boolean;
  onToggleSelect?: (table: TableItem) => void;
}

export const TableCard: React.FC<TableCardProps> = ({
  table,
  index,
  onCheck,
  onEdit: _onEdit,
  onCopy,
  onViewPubs: _onViewPubs,
  onViewHistory,
  onConfigureSource,
  onViewChanges,
  onDelete,
  onHideToggle,
  isSelected = false,
  onToggleSelect,
}) => {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [checking, setChecking] = useState(false);
  const [copiedHash, setCopiedHash] = useState(false);
  const [showFullHash, setShowFullHash] = useState(false);
  const [checkResult, setCheckResult] = useState<{
    status: string;
    latency: number;
    method: string;
    detectedMethod?: string | null;
    diagnosticReason?: string | null;
    title: string;
    alert: string;
    alertError?: string | null;
  } | null>(null);
  const [checkError, setCheckError] = useState<string | null>(null);

  const hasValidHash = isValidSha256(table.current_hash);

  const handleCopyHash = (e: React.MouseEvent) => {
    e.stopPropagation();
    if (!hasValidHash || !table.current_hash) return;
    const cleanHash = table.current_hash.trim().toLowerCase();
    navigator.clipboard.writeText(cleanHash);
    setCopiedHash(true);
    setTimeout(() => setCopiedHash(false), 2000);
  };

  const handleCheckNow = async () => {
    try {
      setChecking(true);
      setCheckError(null);
      const res = await tablesApi.checkTableNow(table.table_number);
      setCheckResult({
        status: res.status,
        latency: res.latency_ms || 0,
        method: res.access_method || 'AUTO',
        detectedMethod: res.detected_acquisition_method || null,
        diagnosticReason: res.diagnostic_reason || null,
        title: res.latest_publication_title || 'N/A',
        alert: res.notification_status || (res.notification_sent ? 'SENT' : 'NOT REQUIRED'),
        alertError: res.notification_error,
      });
      // Invalidate queries to ensure latest persisted hash is immediately visible on the dashboard
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['tables'] }),
        queryClient.invalidateQueries({ queryKey: ['tables-brief'] }),
        queryClient.invalidateQueries({ queryKey: ['table', table.table_number] }),
        queryClient.invalidateQueries({ queryKey: ['dashboard-stats'] }),
      ]);
    } catch (err: any) {
      const errMsg = err?.response?.data?.detail || err?.message || String(err);
      setCheckError(errMsg);
    } finally {
      setChecking(false);
    }
  };

  const handleCheckClick = async () => {
    if (onCheck) {
      onCheck(table);
    }
    await handleCheckNow();
  };

  const [hiding, setHiding] = useState(false);
  const handleToggleHidden = async () => {
    try {
      setHiding(true);
      const nextHidden = !table.is_hidden;
      await tablesApi.toggleHidden(table.table_number, nextHidden);
      if (onHideToggle) {
        onHideToggle(table, nextHidden);
      }
    } catch (err: any) {
      alert(`Failed to update visibility for Table ${table.table_number}: ${err.message || err}`);
    } finally {
      setHiding(false);
    }
  };

  const websiteUrl = table.website_url || table.source_url || table.monitoring_endpoint_url || '';
  const publicationTitle = table.publication_title || table.publication_target || '—';
  const checkStatus = table.last_check_status || table.status;
  const lastDataChangeText = table.last_data_change_at
    ? new Date(table.last_data_change_at).toLocaleString('en-GB', {
        day: '2-digit',
        month: 'short',
        year: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
      })
    : 'No baseline recorded';

  return (
    <div
      className={`rounded-xl border p-5 shadow-sm hover:shadow transition-all space-y-3.5 ${
        isSelected
          ? 'border-blue-400 bg-blue-50/20'
          : 'border-slate-200/90 bg-white hover:border-slate-300'
      }`}
    >
      {/* Top Header Row: Serial, Table Number, Name & Status */}
      <div className="flex flex-col lg:flex-row items-start lg:items-center justify-between gap-3">
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2 flex-wrap mb-1">
            {onToggleSelect && (
              <input
                type="checkbox"
                checked={isSelected}
                onChange={() => onToggleSelect(table)}
                aria-label={`Select Table ${table.table_number}`}
                className="h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-blue-500 cursor-pointer"
              />
            )}
            {index !== undefined && (
              <span className="font-mono text-xs font-bold text-slate-500 bg-slate-100 border border-slate-200 px-2 py-0.5 rounded shadow-2xs">
                #{index + 1}
              </span>
            )}

            <span
              onClick={() => navigate(`/tables/${table.table_number}`)}
              className="font-bold text-sm sm:text-base text-slate-900 hover:text-blue-600 cursor-pointer transition tracking-tight"
            >
              Table {table.table_number} — {table.table_name}
            </span>

            {!table.active && (
              <span className="bg-rose-100 text-rose-700 text-[10px] font-bold px-1.5 py-0.5 rounded">
                [INACTIVE]
              </span>
            )}

            {table.is_hidden && (
              <span className="bg-slate-200 text-slate-700 text-[10px] font-bold px-1.5 py-0.5 rounded flex items-center gap-1">
                <EyeOff className="h-3 w-3" />
                [HIDDEN]
              </span>
            )}
          </div>
        </div>

        {/* Status Pill & Timestamps */}
        <div className="flex flex-col items-start lg:items-end gap-1 flex-shrink-0">
          <div className="flex items-center gap-2">
            <StatusPill status={checkStatus} mode="table-list" />
            {table.is_due && (
              <span className="text-[11px] font-bold text-amber-600 bg-amber-50 border border-amber-200 px-2 py-0.5 rounded">
                ⚡ DUE
              </span>
            )}
          </div>
          <div className="text-[11px] text-slate-400 text-left lg:text-right">
            Last Checked: <span className="font-medium text-slate-600">{table.last_checked || '—'}</span>
          </div>
        </div>
      </div>

      {/* Simplified Core Table Information */}
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3 bg-slate-50/70 border border-slate-200/80 rounded-lg p-3 text-xs">
        {/* Organization */}
        <div>
          <span className="text-[11px] font-semibold text-slate-500 block">Organization / Source</span>
          <span className="text-slate-800 font-medium">{table.organization || '—'}</span>
        </div>

        {/* Website URL */}
        <div className="truncate">
          <span className="text-[11px] font-semibold text-slate-500 block">Website URL</span>
          {websiteUrl ? (
            <a
              href={websiteUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="text-blue-600 hover:text-blue-800 hover:underline inline-flex items-center gap-1 font-medium truncate max-w-full"
              title={websiteUrl}
            >
              <span className="truncate">{websiteUrl}</span>
              <ExternalLink className="h-3 w-3 flex-shrink-0" />
            </a>
          ) : (
            <span className="text-slate-400">—</span>
          )}
        </div>

        {/* Publication Title */}
        <div className="truncate">
          <span className="text-[11px] font-semibold text-slate-500 block">Publication Title</span>
          <span className="text-slate-800 font-medium truncate block" title={publicationTitle}>
            {publicationTitle}
          </span>
        </div>

        {/* Current SHA-256 */}
        <div className="md:col-span-2">
          <span className="text-[11px] font-semibold text-slate-500 block">
            {websiteUrl.toLowerCase().includes('upag.gov.in') ? 'Raw Artifact SHA-256' : 'Current SHA-256 Hash'}
          </span>
          {hasValidHash && table.current_hash ? (
            <div className="flex items-center gap-2 mt-0.5 flex-wrap">
              <code
                className="font-mono text-[11px] bg-white px-2 py-0.5 rounded border border-slate-200 text-slate-700 select-all cursor-pointer hover:border-slate-300 transition"
                onClick={() => setShowFullHash(!showFullHash)}
                title="Click to toggle full / truncated hash"
              >
                {showFullHash ? table.current_hash : `${table.current_hash.slice(0, 16)}...${table.current_hash.slice(-8)}`}
              </code>
              <button
                type="button"
                onClick={handleCopyHash}
                aria-label="Copy hash"
                className="inline-flex items-center gap-1 text-[11px] text-slate-500 hover:text-blue-600 bg-white border border-slate-200 px-1.5 py-0.5 rounded shadow-2xs hover:bg-slate-50 cursor-pointer"
                title="Copy SHA-256 hash"
              >
                {copiedHash ? (
                  <>
                    <CheckCircle2 className="h-3 w-3 text-emerald-600" />
                    <span className="text-emerald-700 text-[10px] font-medium">Copied</span>
                  </>
                ) : (
                  <>
                    <Copy className="h-3 w-3" />
                    <span className="text-[10px]">Copy Hash</span>
                  </>
                )}
              </button>
            </div>
          ) : (
            <span className="text-slate-400 italic">Not available</span>
          )}
        </div>

        {/* Last Data Change Date/Time */}
        <div>
          <span className="text-[11px] font-semibold text-slate-500 block">Last Data Change</span>
          <span className={table.last_data_change_at ? 'text-slate-800 font-medium' : 'text-slate-400 italic'}>
            {lastDataChangeText}
          </span>
        </div>

        {/* UPAg Dynamic Dashboard Metadata */}
        {websiteUrl.toLowerCase().includes('upag.gov.in') && (
          <div className="md:col-span-2 rounded-lg border border-emerald-200 bg-emerald-50/50 px-3 py-2 text-[11px] space-y-1">
            <div className="flex flex-wrap items-center gap-2 font-semibold text-emerald-900">
              <span>Source: UPAg</span>
              <span>•</span>
              <span>Dashboard: Area &amp; Productivity</span>
              {table.detected_acquisition_method && (
                <>
                  <span>•</span>
                  <span>Method: {table.detected_acquisition_method}</span>
                </>
              )}
            </div>
            {table.dashboard_parameters && (
              <div className="text-slate-700 font-mono text-[10px] truncate" title={table.dashboard_parameters}>
                Filters: {table.dashboard_parameters}
              </div>
            )}
            {isValidSha256(table.current_content_hash) && table.current_content_hash && (
              <div className="text-slate-700">
                <span className="font-semibold">Content Hash: </span>
                <code className="font-mono text-[10px] bg-white px-1.5 py-0.5 rounded border border-emerald-200">
                  {table.current_content_hash.slice(0, 16)}...{table.current_content_hash.slice(-8)}
                </code>
              </div>
            )}
          </div>
        )}
      </div>


      {/* Action Toolbar */}
      <div className="flex items-center justify-between border-t border-slate-100 pt-3 flex-wrap gap-2">
        <div className="flex items-center gap-2 flex-wrap">
          <button
            onClick={handleCheckClick}
            disabled={checking}
            className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 text-white hover:bg-blue-700 active:bg-blue-800 px-3 py-1.5 text-xs font-semibold shadow-sm disabled:opacity-50 transition"
            title="Configure and check source publication"
          >
            <Zap className={`h-3.5 w-3.5 ${checking ? 'animate-spin' : ''}`} />
            Check
          </button>

          {onConfigureSource && (
            <button
              onClick={() => onConfigureSource(table)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-indigo-300 bg-indigo-50/80 text-indigo-700 hover:bg-indigo-100 px-3 py-1.5 text-xs font-semibold shadow-sm transition"
              title="Configure source with Universal Publication Onboarding"
            >
              <Globe className="h-3.5 w-3.5 text-indigo-600" />
              Configure Source
            </button>
          )}

          {onViewChanges && (
            <button
              onClick={() => onViewChanges(table)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-purple-200 bg-purple-50/80 text-purple-700 hover:bg-purple-100 px-3 py-1.5 text-xs font-semibold shadow-sm transition"
              title="View Excel workbook cell changes and artifact history"
            >
              <FileSpreadsheet className="h-3.5 w-3.5 text-purple-600" />
              Changes
            </button>
          )}

          <button
            onClick={() => onCopy(table)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white text-slate-700 hover:bg-slate-50 px-3 py-1.5 text-xs font-semibold shadow-sm transition"
          >
            <Copy className="h-3.5 w-3.5 text-slate-500" />
            Copy
          </button>

          {table.is_hidden ? (
            <button
              onClick={handleToggleHidden}
              disabled={hiding}
              className="inline-flex items-center gap-1.5 rounded-lg border border-indigo-200 bg-indigo-50/70 text-indigo-700 hover:bg-indigo-100 px-3 py-1.5 text-xs font-semibold shadow-sm disabled:opacity-50 transition"
              title={`Show Table ${table.table_number} in default list`}
            >
              <Eye className={`h-3.5 w-3.5 text-indigo-600 ${hiding ? 'animate-spin' : ''}`} />
              <span>Show Table</span>
            </button>
          ) : (
            <button
              onClick={handleToggleHidden}
              disabled={hiding}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white text-slate-700 hover:bg-slate-50 px-3 py-1.5 text-xs font-semibold shadow-sm disabled:opacity-50 transition"
              title={`Hide Table ${table.table_number} from default list`}
            >
              <EyeOff className={`h-3.5 w-3.5 text-slate-500 ${hiding ? 'animate-spin' : ''}`} />
              <span>Hide Table</span>
            </button>
          )}

          <button
            onClick={() => onViewHistory(table)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white text-slate-700 hover:bg-slate-50 px-3 py-1.5 text-xs font-semibold shadow-sm transition"
          >
            <History className="h-3.5 w-3.5 text-slate-500" />
            History
          </button>

          {onDelete && (
            <button
              onClick={() => onDelete(table)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-red-200 bg-white text-red-600 hover:bg-red-50 hover:border-red-300 px-3 py-1.5 text-xs font-semibold shadow-sm transition"
              title={`Delete Table ${table.table_number}`}
            >
              <Trash2 className="h-3.5 w-3.5 text-red-500" />
              Delete
            </button>
          )}
        </div>

        {websiteUrl && (
          <a
            href={websiteUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white text-slate-700 hover:bg-slate-50 px-3 py-1.5 text-xs font-semibold shadow-sm transition"
          >
            <ExternalLink className="h-3.5 w-3.5 text-slate-500" />
            Open ↗
          </a>
        )}
      </div>

      {/* Inline Check Result Banner */}
      {checkResult && (
        <div className="rounded-lg border border-blue-200 bg-blue-50/80 p-3 text-xs text-blue-900 flex flex-col gap-1 mt-2">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <CheckCircle2 className="h-4 w-4 text-blue-600" />
              <span>
                <strong>Check Result (Table {table.table_number}):</strong> Status: <code>{checkResult.status}</code> |
                Method: <code>{checkResult.detectedMethod || checkResult.method}</code> | Latency: <code>{checkResult.latency} ms</code> | Alert:{' '}
                <code>{checkResult.alert}</code> | Title: <em>{checkResult.title}</em>
              </span>
            </div>
            <button
              onClick={() => setCheckResult(null)}
              className="text-blue-500 hover:text-blue-800 font-bold px-1"
            >
              ×
            </button>
          </div>

          {checkResult.diagnosticReason && (
            <div className="text-[11px] text-blue-800 pl-6">
              💡 <strong>Diagnostic Reason:</strong> {checkResult.diagnosticReason}
            </div>
          )}

          {checkResult.alertError && (
            <div className="flex items-center gap-1.5 text-amber-800 text-[11px] mt-1 pl-6">
              <AlertTriangle className="h-3.5 w-3.5 text-amber-600" />
              <span>
                <strong>Alert Notice:</strong> {checkResult.alertError}
              </span>
            </div>
          )}
        </div>
      )}

      {/* Inline Check Error Banner */}
      {checkError && (
        <div className="rounded-lg border border-red-200 bg-red-50/80 p-3 text-xs text-red-900 flex items-center justify-between gap-2 mt-2">
          <div className="flex items-center gap-2">
            <AlertTriangle className="h-4 w-4 text-red-600 flex-shrink-0" />
            <span>
              <strong>Check Failed (Table {table.table_number}):</strong> {checkError}
            </span>
          </div>
          <button
            onClick={() => setCheckError(null)}
            className="text-red-500 hover:text-red-800 font-bold px-1"
            title="Dismiss"
          >
            ×
          </button>
        </div>
      )}
    </div>
  );
};
