import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import type { TableItem } from '../../types';
import { StatusPill } from '../common/StatusPill';
import { Zap, ExternalLink, Edit3, Copy, BookOpen, History, CheckCircle2, AlertTriangle, Globe } from 'lucide-react';
import { useMonitoringCheck } from '../../utils/useMonitoringCheck';

interface OverviewTablesTabsProps {
  tables: TableItem[];
  onEditTable: (table: TableItem) => void;
  onCopyTable: (table: TableItem) => void;
  onViewPubs: (table: TableItem) => void;
  onViewHistory: (table: TableItem) => void;
  onConfigureSource?: (table: TableItem) => void;
}

export const OverviewTablesTabs: React.FC<OverviewTablesTabsProps> = ({
  tables,
  onEditTable,
  onCopyTable,
  onViewPubs,
  onViewHistory,
  onConfigureSource,
}) => {
  const navigate = useNavigate();
  const [activeTab, setActiveTab] = useState<string>('Due for Check');
  const { isChecking, checkResult, checkError, executeCheck, clearResult, clearError } = useMonitoringCheck();

  const TABS = [
    'Due for Check',
    'Updated',
    'Delayed',
    'Unavailable',
    'All Tables',
    '🔑 Current SHA-256 State',
  ];

  const getFilteredTables = () => {
    switch (activeTab) {
      case 'Due for Check':
        return tables.filter((t) => t.is_due);
      case 'Updated':
        return tables.filter((t) => ['UPDATED', 'SUCCESS', 'NEW_PUBLICATION', 'CONTENT_CHANGED'].includes(t.status));
      case 'Delayed':
        return tables.filter((t) => t.status === 'PUBLICATION_DELAYED');
      case 'Unavailable':
        return tables.filter((t) => ['SOURCE_UNAVAILABLE', 'ERROR', 'FAILED', 'VALIDATION_FAILED', 'TECHNICAL_FAILURE', 'API_FAILED'].includes(t.status));
      case 'All Tables':
      case '🔑 Current SHA-256 State':
      default:
        return tables;
    }
  };

  const filtered = getFilteredTables();

  return (
    <div className="rounded-xl border border-slate-200 bg-white shadow-sm overflow-hidden">
      {/* Tab Navigation */}
      <div className="flex border-b border-slate-200 bg-slate-50/70 overflow-x-auto">
        {TABS.map((tab) => (
          <button
            key={tab}
            onClick={() => setActiveTab(tab)}
            className={`px-5 py-3 text-xs font-bold whitespace-nowrap transition-colors border-b-2 -mb-px ${
              activeTab === tab
                ? 'border-blue-600 text-blue-600 bg-white'
                : 'border-transparent text-slate-500 hover:text-slate-800 hover:bg-slate-100/50'
            }`}
          >
            {tab}
          </button>
        ))}
      </div>

      {/* Check Result Banner */}
      {checkResult && (
        <div className="m-4 p-3.5 rounded-lg border border-blue-200 bg-blue-50 text-blue-900 text-xs flex items-center justify-between gap-3 shadow-sm">
          <div className="flex items-center gap-2">
            <CheckCircle2 className="h-4 w-4 text-blue-600 flex-shrink-0" />
            <div>
              <strong>Check Result (Table {checkResult.tableNumber}):</strong> Status: <code>{checkResult.status}</code> |
              Access: <code>{checkResult.method}</code> | Latency: <code>{checkResult.latency} ms</code> | Alert:{' '}
              <code>{checkResult.alert}</code> | Title: <em>{checkResult.title}</em>
              {checkResult.diagnosticReason && (
                <div className="text-slate-600 mt-1">
                  Reason: <em>{checkResult.diagnosticReason}</em>
                </div>
              )}
            </div>
          </div>
          <button
            onClick={clearResult}
            className="text-blue-500 hover:text-blue-800 font-bold px-2 py-0.5"
            title="Dismiss"
          >
            ×
          </button>
        </div>
      )}

      {/* Check Error Banner */}
      {checkError && (
        <div className="m-4 p-3.5 rounded-lg border border-red-200 bg-red-50 text-red-900 text-xs flex items-center justify-between gap-3 shadow-sm">
          <div className="flex items-center gap-2">
            <AlertTriangle className="h-4 w-4 text-red-600 flex-shrink-0" />
            <div>
              <strong>Check Failed (Table {checkError.tableNumber}):</strong> {checkError.message}
            </div>
          </div>
          <button
            onClick={clearError}
            className="text-red-500 hover:text-red-800 font-bold px-2 py-0.5"
            title="Dismiss"
          >
            ×
          </button>
        </div>
      )}

      {/* Tab Content */}
      <div className="p-5">
        {activeTab === '🔑 Current SHA-256 State' ? (
          <div>
            <div className="mb-4">
              <h4 className="text-sm font-bold text-slate-900">
                🔑 Minimal Monitoring State Storage (<code>Table Number | Current SHA-256</code>)
              </h4>
              <p className="text-xs text-slate-500 mt-0.5">
                PostgreSQL retains only the current cryptographic SHA-256 hash per monitored table for change detection.
              </p>
            </div>
            <div className="overflow-x-auto border border-slate-200 rounded-lg">
              <table className="w-full text-left text-xs">
                <thead className="bg-slate-50 text-slate-700 font-bold border-b border-slate-200">
                  <tr>
                    <th className="px-4 py-2.5">Table Number</th>
                    <th className="px-4 py-2.5">Table Name</th>
                    <th className="px-4 py-2.5">Current SHA-256</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {tables.map((t) => (
                    <tr key={t.table_number} className="hover:bg-slate-50/60">
                      <td className="px-4 py-2 font-mono font-bold text-blue-600">{t.table_number}</td>
                      <td className="px-4 py-2 font-medium text-slate-900">{t.table_name}</td>
                      <td className="px-4 py-2 font-mono text-slate-600">{t.current_hash || '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        ) : filtered.length === 0 ? (
          <div className="text-center py-10 text-xs text-slate-500">
            No tables currently match <strong>{activeTab}</strong>.
          </div>
        ) : (
          <div className="space-y-4">
            <div className="flex items-center justify-between text-xs text-slate-500 pb-2 border-b border-slate-100">
              <span>Showing {Math.min(15, filtered.length)} of {filtered.length} tables in this view:</span>
              <button
                onClick={() => navigate('/tables')}
                className="font-semibold text-blue-600 hover:text-blue-800"
              >
                Open Full Catalog →
              </button>
            </div>

            {filtered.slice(0, 15).map((row) => (
              <div
                key={row.table_number}
                className="rounded-lg border border-slate-200/90 p-4 hover:border-slate-300 transition-all bg-white shadow-sm flex flex-col lg:flex-row items-start lg:items-center justify-between gap-4"
              >
                {/* Left Info */}
                <div className="flex-1 min-w-0">
                  <div className="flex items-center gap-2 flex-wrap mb-1">
                    <span
                      onClick={() => navigate(`/tables/${row.table_number}`)}
                      className="font-bold text-sm text-slate-900 hover:text-blue-600 cursor-pointer"
                    >
                      Table {row.table_number} — {row.table_name}
                    </span>
                    {!row.active && (
                      <span className="bg-red-100 text-red-700 text-[10px] font-bold px-1.5 py-0.5 rounded">
                        INACTIVE
                      </span>
                    )}
                    {row.publication_target_configured ? (
                      <span className="bg-emerald-100 text-emerald-800 text-[10px] font-semibold px-2 py-0.5 rounded">
                        Target: Configured
                      </span>
                    ) : (
                      <span className="bg-amber-100 text-amber-800 text-[10px] font-semibold px-2 py-0.5 rounded">
                        ⚠ Config Needed
                      </span>
                    )}
                  </div>

                  <div className="text-xs text-slate-500 space-y-0.5">
                    <div>
                      🏢 <span className="font-medium text-slate-700">{row.organization}</span> · 🔄 {row.frequency} · 📅 Expected: {row.expected_release}
                    </div>
                    <div className="truncate">
                      🎯 Target: <code className="bg-slate-100 px-1 py-0.5 rounded">{row.publication_target || 'Not configured'}</code>
                      {row.publication_section && (
                        <span> · 📂 Section: <code className="bg-slate-100 px-1 py-0.5 rounded">{row.publication_section}</code></span>
                      )}
                      {row.publication_variant && (
                        <span> · 🏷️ Variant: <code className="bg-slate-100 px-1 py-0.5 rounded">{row.publication_variant}</code></span>
                      )}
                    </div>
                    <div className="flex items-center gap-2 flex-wrap text-[11px] pt-0.5">
                      <span>
                        📅 Period:{' '}
                        <strong className="text-purple-700 bg-purple-50 px-1.5 py-0.2 rounded border border-purple-200">
                          {row.reporting_period || row.publication_period || '—'}
                        </strong>
                      </span>
                      <span>·</span>
                      <span>
                        🕒 Source Upload:{' '}
                        <span className="text-slate-800 bg-slate-100 px-1 py-0.2 rounded">
                          {row.source_last_updated_at
                            ? new Date(row.source_last_updated_at).toLocaleDateString('en-GB')
                            : row.uploaded_date && row.uploaded_date !== '—'
                            ? row.uploaded_date
                            : 'Upload date unavailable'}
                        </span>
                      </span>
                      {row.first_detected_at && (
                        <>
                          <span>·</span>
                          <span>First Detected: <span className="text-slate-700">{new Date(row.first_detected_at).toLocaleDateString('en-GB')}</span></span>
                        </>
                      )}
                    </div>
                  </div>
                </div>

                {/* Center Status */}
                <div className="flex flex-col items-start lg:items-end gap-1 flex-shrink-0">
                  <div className="flex items-center gap-2">
                    <StatusPill status={row.status} mode="table-list" />
                    {row.is_due && (
                      <span className="text-[11px] font-bold text-amber-600 bg-amber-50 border border-amber-200 px-1.5 py-0.5 rounded">
                        ⚡ DUE
                      </span>
                    )}
                  </div>
                  <div className="text-[11px] text-slate-400 text-right">
                    Last: {row.last_checked} · Next: {row.next_check}
                  </div>
                </div>

                {/* Right Actions */}
                <div className="flex items-center gap-1.5 flex-wrap w-full lg:w-auto justify-end border-t lg:border-t-0 pt-2 lg:pt-0 border-slate-100">
                  <button
                    onClick={() => executeCheck(row)}
                    disabled={isChecking(row.table_number)}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 text-white hover:bg-blue-700 active:bg-blue-800 px-3 py-1.5 text-xs font-semibold shadow-sm disabled:opacity-50 transition"
                    title="Check table now"
                  >
                    <Zap className={`h-3.5 w-3.5 ${isChecking(row.table_number) ? 'animate-spin' : ''}`} />
                    {isChecking(row.table_number) ? 'Checking...' : 'Check'}
                  </button>

                  <button
                    onClick={() => onEditTable(row)}
                    className="inline-flex items-center gap-1 rounded border border-slate-200 bg-white text-slate-700 hover:bg-slate-50 px-2.5 py-1 text-xs font-semibold transition"
                    title="Edit table configuration"
                  >
                    <Edit3 className="h-3 w-3" />
                    Edit
                  </button>

                  {onConfigureSource && (
                    <button
                      onClick={() => onConfigureSource(row)}
                      className="inline-flex items-center gap-1 rounded border border-indigo-200 bg-indigo-50/70 text-indigo-700 hover:bg-indigo-100 px-2.5 py-1 text-xs font-semibold transition"
                      title="Configure source with Universal Publication Onboarding"
                    >
                      <Globe className="h-3 w-3 text-indigo-600" />
                      Configure
                    </button>
                  )}

                  <button
                    onClick={() => onCopyTable(row)}
                    className="inline-flex items-center gap-1 rounded border border-slate-200 bg-white text-slate-700 hover:bg-slate-50 px-2.5 py-1 text-xs font-semibold transition"
                    title="Copy configuration to other tables"
                  >
                    <Copy className="h-3 w-3" />
                    Copy
                  </button>

                  <button
                    onClick={() => onViewPubs(row)}
                    className="inline-flex items-center gap-1 rounded border border-slate-200 bg-white text-slate-700 hover:bg-slate-50 px-2.5 py-1 text-xs font-semibold transition"
                    title="View monitored publication records"
                  >
                    <BookOpen className="h-3 w-3" />
                    Pubs
                  </button>

                  <button
                    onClick={() => onViewHistory(row)}
                    className="inline-flex items-center gap-1 rounded border border-slate-200 bg-white text-slate-700 hover:bg-slate-50 px-2.5 py-1 text-xs font-semibold transition"
                    title="View check history"
                  >
                    <History className="h-3 w-3" />
                    History
                  </button>

                  {row.monitoring_endpoint_url && (
                    <a
                      href={row.monitoring_endpoint_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1 rounded border border-slate-200 bg-white text-slate-700 hover:bg-slate-50 px-2.5 py-1 text-xs font-semibold transition"
                      title="Open source website"
                    >
                      <ExternalLink className="h-3 w-3" />
                      Open
                    </a>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
};
