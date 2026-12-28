import React, { useState } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Header } from '../components/layout/Header';
import { StatusPill } from '../components/common/StatusPill';
import { LoadingSkeleton } from '../components/common/LoadingSkeleton';
import { ErrorBanner } from '../components/common/ErrorBanner';
import { SourceConfigurationModal } from '../components/tables/SourceConfigurationModal';
import { BulkCopyModal } from '../components/tables/BulkCopyModal';
import { PublicationHistoryModal } from '../components/tables/PublicationHistoryModal';
import { DeleteConfirmModal } from '../components/tables/DeleteConfirmModal';
import { OnboardUrlModal } from '../components/tables/OnboardUrlModal';
import { WorkbookChangesModal } from '../components/tables/WorkbookChangesModal';
import { tablesApi } from '../api/tables';
import type { TableBrief, TableHistoryItem } from '../types';
import {
  Zap,
  Edit3,
  Copy,
  BookOpen,
  ArrowLeft,
  ExternalLink,
  PauseCircle,
  PlayCircle,
  CheckCircle2,
  Server,
  Key,
  Trash2,
  Globe,
  FileSpreadsheet,
} from 'lucide-react';

export const TableDetails: React.FC = () => {
  const { tableNumber } = useParams<{ tableNumber: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const [isEditOpen, setIsEditOpen] = useState(false);
  const [isOnboardOpen, setIsOnboardOpen] = useState(false);
  const [isChangesOpen, setIsChangesOpen] = useState(false);
  const [isCopyOpen, setIsCopyOpen] = useState(false);
  const [isPubsOpen, setIsPubsOpen] = useState(false);
  const [isDeleteOpen, setIsDeleteOpen] = useState(false);
  const [checking, setChecking] = useState(false);
  const [checkResult, setCheckResult] = useState<any>(null);

  const {
    data: table,
    isLoading,
    isError,
    error,
    refetch,
  } = useQuery({
    queryKey: ['table', tableNumber],
    queryFn: () => tablesApi.getTable(tableNumber!),
    enabled: Boolean(tableNumber),
  });

  const { data: history, refetch: refetchHistory } = useQuery({
    queryKey: ['table', tableNumber, 'history'],
    queryFn: () => tablesApi.getTableHistory(tableNumber!),
    enabled: Boolean(tableNumber),
  });

  const { data: briefTables } = useQuery({
    queryKey: ['tables', 'brief'],
    queryFn: tablesApi.getAllBrief,
  });

  const handleRunCheckNow = async () => {
    if (!tableNumber) return;
    try {
      setChecking(true);
      const res = await tablesApi.checkTableNow(tableNumber);
      setCheckResult(res);
      refetch();
      refetchHistory();
    } catch (err: any) {
      alert(`Check failed: ${err.message || err}`);
    } finally {
      setChecking(false);
    }
  };

  const handleToggleMonitoring = async () => {
    if (!table) return;
    try {
      await tablesApi.toggleActive(table.table_number, !table.active);
      refetch();
    } catch (err: any) {
      alert(`Failed to toggle monitoring: ${err.message || err}`);
    }
  };

  if (isLoading) {
    return (
      <div className="flex-1 p-8">
        <LoadingSkeleton rows={8} />
      </div>
    );
  }

  if (isError || !table) {
    return (
      <div className="flex-1 p-8">
        <button
          onClick={() => navigate('/tables')}
          className="inline-flex items-center gap-1.5 text-xs text-slate-500 hover:text-slate-800 mb-4"
        >
          <ArrowLeft className="h-4 w-4" /> Back to Tables
        </button>
        <ErrorBanner message={(error as any)?.message || `Table ${tableNumber} not found`} />
      </div>
    );
  }

  return (
    <div className="flex-1 pb-12">
      <Header
        title={`Table ${table.table_number}: ${table.table_name}`}
        subtitle={`Organization: ${table.organization} | Source: ${table.source_name || 'Government Portal'}`}
        actions={
          <div className="flex items-center gap-2">
            <button
              onClick={() => navigate('/tables')}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50 transition"
            >
              <ArrowLeft className="h-3.5 w-3.5" />
              <span>Back</span>
            </button>
          </div>
        }
      />

      <div className="p-8 max-w-7xl mx-auto space-y-6">
        {/* Action Header Banner */}
        <div className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm flex flex-col md:flex-row items-start md:items-center justify-between gap-4">
          <div>
            <div className="flex items-center gap-3">
              <h2 className="text-xl font-bold text-slate-900">
                Table {table.table_number} — {table.table_name}
              </h2>
              <StatusPill status={table.status} />
              {!table.active && (
                <span className="bg-rose-100 text-rose-800 text-xs font-bold px-2 py-0.5 rounded">
                  MONITORING INACTIVE
                </span>
              )}
            </div>
            <p className="text-xs text-slate-500 mt-1">
              🏢 {table.organization} &nbsp;|&nbsp; 🔄 Frequency: <strong>{table.frequency}</strong> &nbsp;|&nbsp; 📅 Expected Release: <strong>{table.expected_release}</strong>
            </p>
          </div>

          <div className="flex items-center gap-2 flex-wrap">
            <button
              onClick={handleRunCheckNow}
              disabled={checking}
              className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-4 py-2 text-xs font-semibold text-white shadow-sm hover:bg-blue-700 active:bg-blue-800 disabled:opacity-50 transition"
            >
              <Zap className={`h-3.5 w-3.5 ${checking ? 'animate-spin' : ''}`} />
              <span>Run Check Now</span>
            </button>

            <button
              onClick={() => setIsEditOpen(true)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50 transition"
            >
              <Edit3 className="h-3.5 w-3.5" />
              <span>Edit Configuration</span>
            </button>

            <button
              onClick={() => setIsOnboardOpen(true)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-indigo-300 bg-indigo-50/80 px-3.5 py-2 text-xs font-semibold text-indigo-700 hover:bg-indigo-100 transition shadow-sm"
              title="Configure source with Universal Publication Onboarding"
            >
              <Globe className="h-3.5 w-3.5 text-indigo-600" />
              <span>Configure Source</span>
            </button>

            <button
              onClick={() => setIsChangesOpen(true)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-purple-200 bg-purple-50/80 px-3.5 py-2 text-xs font-semibold text-purple-700 hover:bg-purple-100 transition shadow-sm"
              title="View Excel workbook cell changes and artifact versions"
            >
              <FileSpreadsheet className="h-3.5 w-3.5 text-purple-600" />
              <span>Workbook Changes</span>
            </button>

            <button
              onClick={() => setIsCopyOpen(true)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50 transition"
            >
              <Copy className="h-3.5 w-3.5" />
              <span>Copy Configuration</span>
            </button>

            <button
              onClick={handleToggleMonitoring}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50 transition"
            >
              {table.active ? (
                <>
                  <PauseCircle className="h-3.5 w-3.5 text-amber-600" />
                  <span>Disable Monitoring</span>
                </>
              ) : (
                <>
                  <PlayCircle className="h-3.5 w-3.5 text-emerald-600" />
                  <span>Enable Monitoring</span>
                </>
              )}
            </button>

            <button
              onClick={() => setIsDeleteOpen(true)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-red-200 bg-white px-3.5 py-2 text-xs font-semibold text-red-600 hover:bg-red-50 hover:border-red-300 transition"
              title={`Delete Table ${table.table_number}`}
            >
              <Trash2 className="h-3.5 w-3.5 text-red-500" />
              <span>Delete Table</span>
            </button>
          </div>
        </div>

        {/* Inline Check Result Notice */}
        {checkResult && (
          <div className="p-4 rounded-xl border border-blue-200 bg-blue-50 text-xs text-blue-900 shadow-sm flex items-start gap-3">
            <CheckCircle2 className="h-5 w-5 text-blue-600 flex-shrink-0 mt-0.5" />
            <div className="flex-1 space-y-1">
              <div className="font-bold text-sm">
                Check Result: <code>{checkResult.status}</code> (Change Detected:{' '}
                {checkResult.change_detected ? 'YES' : 'NO'})
              </div>
              <div className="grid grid-cols-2 md:grid-cols-4 gap-2 text-[11px] mt-2">
                <div>Method: <strong>{checkResult.detected_acquisition_method || checkResult.access_method || 'AUTO'}</strong></div>
                <div>Latency: <strong>{checkResult.latency_ms || 0} ms</strong></div>
                <div>Alert: <strong>{checkResult.notification_status}</strong></div>
                <div>Checked At: <strong>{checkResult.checked_at?.slice(0, 19)}</strong></div>
              </div>
              {checkResult.diagnostic_reason && (
                <div className="text-[11px] text-blue-800 mt-1">
                  💡 <strong>Diagnostic:</strong> {checkResult.diagnostic_reason}
                </div>
              )}
              {checkResult.latest_publication_title && (
                <div className="text-[11px] mt-1">
                  Title: <em>{checkResult.latest_publication_title}</em>
                </div>
              )}
            </div>
            <button onClick={() => setCheckResult(null)} className="text-blue-500 font-bold px-1">
              ×
            </button>
          </div>
        )}

        {/* Prominent Current Publication Card */}
        {((table.current_publication || table.publication) || table.target_type === 'PUBLICATION_LISTING' || table.publication_type === 'PUBLICATION_LISTING' || table.access_method === 'PUBLICATION_LISTING') && (() => {
          const pub = table.current_publication || table.publication;
          return (
            <div className="rounded-xl border border-blue-200 bg-gradient-to-r from-blue-50/70 via-indigo-50/40 to-white p-6 shadow-sm space-y-3">
              <div className="flex items-center justify-between flex-wrap gap-2 border-b border-blue-100 pb-3">
                <div className="flex items-center gap-3">
                  <span className="text-sm font-bold uppercase tracking-wider text-blue-900 flex items-center gap-2">
                    📄 CURRENT PUBLICATION
                  </span>
                  {table.status === 'UPDATED' ? (
                    <span className="bg-emerald-100 text-emerald-800 text-xs font-bold px-2.5 py-0.5 rounded">
                      NEW PUBLICATION DETECTED
                    </span>
                  ) : (
                    <span className="bg-slate-200 text-slate-700 text-xs font-medium px-2.5 py-0.5 rounded">
                      Up to date
                    </span>
                  )}
                </div>
                {pub?.document_url && (
                  <a
                    href={pub.document_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-1.5 text-xs font-semibold text-white shadow-sm hover:bg-blue-700 transition"
                  >
                    <span>Download Document ({pub.document_type || pub.artifact_type || 'PDF'})</span>
                    <ExternalLink className="h-3.5 w-3.5" />
                  </a>
                )}
              </div>

              <div className="grid grid-cols-2 md:grid-cols-4 gap-4 text-xs">
                <div>
                  <span className="text-slate-500 font-medium block">Current Publication Edition</span>
                  <div className="text-base font-bold text-slate-900 mt-0.5 truncate" title={pub?.publication_label || pub?.label || table.latest_publication || '—'}>
                    {pub?.publication_label || pub?.label || table.latest_publication || '—'}
                  </div>
                </div>

                <div>
                  <span className="text-slate-500 font-medium block">Reporting Period</span>
                  <div className="mt-1">
                    <span className="font-bold text-purple-700 bg-purple-50 border border-purple-200 px-2.5 py-0.5 rounded text-xs inline-block">
                      {table.reporting_period || pub?.reporting_period || pub?.publication_period || pub?.period || '—'}
                    </span>
                  </div>
                </div>

                <div>
                  <span className="text-slate-500 font-medium block">Source Upload / Update Date</span>
                  <div className="text-sm font-semibold text-slate-800 mt-0.5 flex items-center gap-1.5 flex-wrap">
                    <span title={table.source_date_evidence || pub?.source_date_evidence || 'Source date provenance'}>
                      {table.source_last_updated_at
                        ? new Date(table.source_last_updated_at).toLocaleDateString('en-GB')
                        : table.source_published_at
                        ? new Date(table.source_published_at).toLocaleDateString('en-GB')
                        : (pub?.uploaded_date || table.uploaded_date || 'Upload date unavailable')}
                    </span>
                    {(table.source_date_type || pub?.source_date_type) && (table.source_date_type || pub?.source_date_type) !== 'UNAVAILABLE' && (
                      <span className="text-[10px] bg-slate-100 text-slate-600 px-1.5 py-0.5 rounded font-mono border border-slate-200">
                        {table.source_date_type || pub?.source_date_type}
                      </span>
                    )}
                  </div>
                </div>

                <div>
                  <span className="text-slate-500 font-medium block">Artifact SHA-256</span>
                  {(() => {
                    const artHash = pub?.sha256 || table.current_hash;
                    return (
                      <code className="font-mono text-xs text-slate-800 bg-white px-2 py-1 rounded border border-slate-200 block truncate mt-0.5" title={artHash || '—'}>
                        {artHash ? `${artHash.slice(0, 20)}...` : '—'}
                      </code>
                    );
                  })()}
                </div>
              </div>
            </div>
          );
        })()}

        {/* Two Major Grids: Configuration & Monitoring State */}
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          {/* Section 1: Configuration */}
          <div className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm space-y-4">
            <h3 className="text-xs font-bold text-slate-800 uppercase tracking-wider flex items-center gap-2 border-b border-slate-100 pb-3">
              <Server className="h-4 w-4 text-blue-600" />
              Acquisition & Publication Configuration
            </h3>

            <div className="grid grid-cols-2 gap-4 text-xs">
              <div>
                <span className="text-slate-400 font-medium">Monitoring Endpoint URL</span>
                <div className="mt-1 truncate font-medium text-slate-800" title={table.monitoring_endpoint_url}>
                  <a
                    href={table.monitoring_endpoint_url}
                    target="_blank"
                    rel="noreferrer"
                    className="text-blue-600 hover:underline flex items-center gap-1"
                  >
                    <span>{table.monitoring_endpoint_url}</span>
                    <ExternalLink className="h-3 w-3 flex-shrink-0" />
                  </a>
                </div>
              </div>

              <div>
                <span className="text-slate-400 font-medium">Official API Endpoint</span>
                <div className="mt-1 truncate font-medium text-slate-800">
                  {table.api_url ? (
                    <code className="text-blue-700 bg-blue-50 px-1 py-0.5 rounded">{table.api_url}</code>
                  ) : (
                    <span className="text-slate-400 italic">Not configured</span>
                  )}
                </div>
              </div>

              <div>
                <span className="text-slate-400 font-medium">Publication Target</span>
                <div className="mt-1 font-semibold text-slate-900">
                  {table.publication_target || <span className="text-slate-400 italic">None</span>}
                </div>
              </div>

              <div>
                <span className="text-slate-400 font-medium">Publication Section</span>
                <div className="mt-1 font-semibold text-slate-900">
                  {table.publication_section || <span className="text-slate-400 italic">None</span>}
                </div>
              </div>

              <div>
                <span className="text-slate-400 font-medium">Publication Variant</span>
                <div className="mt-1 font-semibold text-slate-900">
                  {table.publication_variant || <span className="text-slate-400 italic">None</span>}
                </div>
              </div>

              <div>
                <span className="text-slate-400 font-medium">Acquisition Strategy</span>
                <div className="mt-1 font-semibold text-slate-900">{table.access_method}</div>
              </div>

              <div>
                <span className="text-slate-400 font-medium">Detected Method</span>
                <div className="mt-1">
                  {table.detected_acquisition_method ? (
                    <span className="bg-emerald-100 text-emerald-800 text-xs font-bold px-2 py-0.5 rounded">
                      {table.detected_acquisition_method}
                    </span>
                  ) : (
                    <span className="text-slate-500 italic text-xs">Pending check</span>
                  )}
                </div>
              </div>

              <div>
                <span className="text-slate-400 font-medium">Publication Keywords</span>
                <div className="mt-1 text-slate-700">{table.publication_keywords || '—'}</div>
              </div>

              <div>
                <span className="text-slate-400 font-medium">Exclude Keywords</span>
                <div className="mt-1 text-slate-700">{table.publication_exclude_keywords || '—'}</div>
              </div>

              {table.diagnostic_reason && (
                <div className="md:col-span-2">
                  <span className="text-slate-400 font-medium">Diagnostic Reason</span>
                  <div className="mt-1 text-xs text-slate-700 bg-slate-50 p-2.5 rounded border border-slate-100">
                    💡 {table.diagnostic_reason}
                  </div>
                </div>
              )}
            </div>
          </div>

          {/* Section 2: Monitoring State */}
          <div className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm space-y-4">
            <h3 className="text-xs font-bold text-slate-800 uppercase tracking-wider flex items-center gap-2 border-b border-slate-100 pb-3">
              <Key className="h-4 w-4 text-emerald-600" />
              Monitoring State & Baseline
            </h3>

            <div className="space-y-4 text-xs">
              <div className="p-3 bg-slate-50 border border-slate-200 rounded-lg">
                <span className="text-slate-500 font-medium text-[11px]">Current Cryptographic SHA-256 Hash</span>
                <div className="mt-1 font-mono font-bold text-xs text-slate-900 break-all bg-white p-2 rounded border border-slate-200 select-all">
                  {table.current_hash || 'No baseline established yet.'}
                </div>
              </div>

              <div className="grid grid-cols-2 gap-4">
                <div>
                  <span className="text-slate-400 font-medium">Last Checked</span>
                  <div className="mt-1 font-semibold text-slate-900">{table.last_checked}</div>
                </div>

                <div>
                  <span className="text-slate-400 font-medium">Next Scheduled Check</span>
                  <div className="mt-1 font-semibold text-slate-900">{table.next_check}</div>
                </div>

                <div>
                  <span className="text-slate-400 font-medium">Current Status</span>
                  <div className="mt-1">
                    <StatusPill status={table.status} />
                  </div>
                </div>

                <div>
                  <span className="text-slate-400 font-medium">Days Delayed</span>
                  <div className="mt-1 font-bold text-slate-900">{table.days_delayed || 0} days</div>
                </div>

                <div>
                  <span className="text-slate-400 font-medium">First Detected At</span>
                  <div className="mt-1 text-slate-800 font-medium">
                    {table.first_detected_at ? new Date(table.first_detected_at).toLocaleString('en-GB') : '—'}
                  </div>
                </div>

                <div>
                  <span className="text-slate-400 font-medium">Last Content Change</span>
                  <div className="mt-1 text-slate-800 font-medium">
                    {table.last_content_change_detected_at ? new Date(table.last_content_change_detected_at).toLocaleString('en-GB') : 'No change recorded'}
                  </div>
                </div>

                {table.last_successful_download_at && (
                  <div className="col-span-2">
                    <span className="text-slate-400 font-medium">Last Successful Download</span>
                    <div className="mt-1 text-slate-800 font-medium">
                      {new Date(table.last_successful_download_at).toLocaleString('en-GB')}
                    </div>
                  </div>
                )}
              </div>

              <div className="pt-2">
                <button
                  onClick={() => setIsPubsOpen(true)}
                  className="w-full inline-flex items-center justify-center gap-2 rounded-lg border border-blue-200 bg-blue-50/60 p-2.5 font-semibold text-blue-700 hover:bg-blue-100 transition"
                >
                  <BookOpen className="h-4 w-4" />
                  <span>View All Monitored Editions & Relevance Candidates</span>
                </button>
              </div>
            </div>
          </div>
        </div>

        {/* Section 3: Recent Check History */}
        <div className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm space-y-4">
          <h3 className="text-xs font-bold text-slate-800 uppercase tracking-wider border-b border-slate-100 pb-3">
            Recent Monitoring Check History (Last 15 Runs)
          </h3>

          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="bg-slate-50 text-slate-700 font-bold border-b border-slate-200">
                <tr>
                  <th className="px-4 py-2.5">Detected At (UTC)</th>
                  <th className="px-4 py-2.5">Status</th>
                  <th className="px-4 py-2.5">Method</th>
                  <th className="px-4 py-2.5">Latency</th>
                  <th className="px-4 py-2.5">Publication Title</th>
                  <th className="px-4 py-2.5">Remarks</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {!history || history.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="text-center py-6 text-slate-400">
                      No check history logged for this table yet.
                    </td>
                  </tr>
                ) : (
                  history.slice(0, 15).map((h: TableHistoryItem) => (
                    <tr key={h.id} className="hover:bg-slate-50">
                      <td className="px-4 py-2 font-mono text-[11px] text-slate-600">{h.detected_at}</td>
                      <td className="px-4 py-2">
                        <StatusPill status={h.status} />
                      </td>
                      <td className="px-4 py-2 text-slate-700 font-medium">{h.access_method_used}</td>
                      <td className="px-4 py-2 font-mono text-slate-600">{h.response_time_ms} ms</td>
                      <td className="px-4 py-2 text-slate-900 font-medium truncate max-w-xs" title={h.publication_title}>
                        {h.publication_title}
                      </td>
                      <td className="px-4 py-2 text-slate-500 text-[11px] truncate max-w-xs">{h.remarks || '—'}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>

      {/* Modals */}
      <SourceConfigurationModal
        isOpen={isEditOpen}
        onClose={() => setIsEditOpen(false)}
        mode="configure"
        table={table}
        briefTables={(briefTables as TableBrief[]) || []}
        onSuccess={() => {
          setIsEditOpen(false);
          refetch();
          refetchHistory();
          queryClient.invalidateQueries({ queryKey: ['tables'] });
          queryClient.invalidateQueries({ queryKey: ['table', tableNumber] });
          queryClient.invalidateQueries({ queryKey: ['dashboard'] });
        }}
      />

      <OnboardUrlModal
        isOpen={isOnboardOpen}
        onClose={() => setIsOnboardOpen(false)}
        existingTable={table}
        onSuccess={() => {
          setIsOnboardOpen(false);
          refetch();
          refetchHistory();
          queryClient.invalidateQueries({ queryKey: ['tables'] });
          queryClient.invalidateQueries({ queryKey: ['table', tableNumber] });
          queryClient.invalidateQueries({ queryKey: ['dashboard'] });
        }}
      />

      <WorkbookChangesModal
        isOpen={isChangesOpen}
        onClose={() => setIsChangesOpen(false)}
        table={table}
      />

      <BulkCopyModal
        isOpen={isCopyOpen}
        onClose={() => setIsCopyOpen(false)}
        onSuccess={() => refetch()}
        sourceTable={table || null}
        allTables={(briefTables as TableBrief[]) || []}
      />

      <PublicationHistoryModal
        isOpen={isPubsOpen}
        onClose={() => setIsPubsOpen(false)}
        table={table}
      />

      <DeleteConfirmModal
        isOpen={isDeleteOpen}
        onClose={() => setIsDeleteOpen(false)}
        onSuccess={() => {
          setIsDeleteOpen(false);
          navigate('/tables');
        }}
        table={table}
      />
    </div>
  );
};
