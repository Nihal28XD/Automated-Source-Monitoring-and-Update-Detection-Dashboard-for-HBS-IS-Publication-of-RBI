import React, { useMemo, useState } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  Clock,
  ExternalLink,
  Mail,
  MinusCircle,
  RefreshCw,
  Search,
  Sparkles,
  X,
} from 'lucide-react';
import type {
  MonitoringRunResponse,
  MonitoringRunSummaryItem,
  TableRunResultItem,
} from '../../types';
import {
  formatFullTimestamp as formatTimestamp,
  isChangedResult,
  isFailedResult,
  isNotRunOrPendingResult,
} from './monitoringRunHelpers';

interface MonitoringRunResultsViewProps {
  run: MonitoringRunResponse;
  previousRuns?: MonitoringRunSummaryItem[];
  selectedRunId?: string | null;
  onSelectRun?: (runId: string) => void;
  onRetryTable?: (item: TableRunResultItem) => Promise<void> | void;
  retryingTableKey?: string | null;
  onInspectTable?: (tableNumber: string) => void;
  onCancelRun?: (runId: string) => Promise<void> | void;
  isCancelling?: boolean;
  compact?: boolean;
}

export const MonitoringRunResultsView: React.FC<MonitoringRunResultsViewProps> = ({
  run,
  previousRuns = [],
  selectedRunId,
  onSelectRun,
  onRetryTable,
  retryingTableKey,
  onInspectTable,
  onCancelRun,
  isCancelling = false,
  compact = false,
}) => {
  const [filterText, setFilterText] = useState('');
  const [activeSection, setActiveSection] = useState<'all' | 'changed' | 'unchanged' | 'failed' | 'not_run'>('all');
  const [confirmingCancel, setConfirmingCancel] = useState(false);

  const allResults = run.results ?? [];

  const { changedItems, unchangedItems, failedItems, notRunItems } = useMemo(() => {
    const q = filterText.trim().toLowerCase();
    const matchesQuery = (item: TableRunResultItem) => {
      if (!q) return true;
      return (
        item.table_number.toLowerCase().includes(q) ||
        (item.table_name || '').toLowerCase().includes(q) ||
        (item.selected_publication || '').toLowerCase().includes(q)
      );
    };

    const changed: TableRunResultItem[] = [];
    const unchanged: TableRunResultItem[] = [];
    const failed: TableRunResultItem[] = [];
    const notRun: TableRunResultItem[] = [];

    for (const item of allResults) {
      if (!matchesQuery(item)) continue;
      if (isChangedResult(item)) {
        changed.push(item);
      } else if (isNotRunOrPendingResult(item)) {
        notRun.push(item);
      } else if (isFailedResult(item)) {
        failed.push(item);
      } else {
        unchanged.push(item);
      }
    }

    return { changedItems: changed, unchangedItems: unchanged, failedItems: failed, notRunItems: notRun };
  }, [allResults, filterText]);

  const totalSelected = run.selected_count ?? run.total_configured_tables ?? run.evaluated_count ?? 0;
  const totalSuccess =
    run.successfully_checked_tables ??
    run.successful_count ??
    Math.max(0, run.evaluated_count - (run.failed_checks_count ?? run.failed_count ?? 0));
  const newDataCount = run.new_data_detected_count ?? run.changed_count ?? 0;
  const noNewDataCount =
    run.no_new_data_count ?? Math.max(0, totalSuccess - newDataCount);
  const failedCount = run.failed_checks_count ?? run.failed_count ?? 0;
  const notRunCount = run.not_run_count ?? notRunItems.length;
  const completedCount = newDataCount + noNewDataCount + failedCount;
  const overallStatus = run.status || 'COMPLETED';
  const isRunActive = overallStatus === 'RUNNING' || overallStatus === 'CANCELLING';

  const emailStatus = run.notification_delivery_status || 'NOT_REQUIRED';

  const renderInspectLink = (tableNumber: string) => {
    const href = `/tables/${encodeURIComponent(tableNumber)}`;
    if (onInspectTable) {
      return (
        <button
          type="button"
          onClick={() => onInspectTable(tableNumber)}
          className="inline-flex items-center gap-1 rounded-md border border-blue-200 bg-white px-2.5 py-1 text-[11px] font-semibold text-blue-700 hover:bg-blue-50 transition"
        >
          <span>Inspect Table</span>
          <ExternalLink className="h-3 w-3" />
        </button>
      );
    }
    return (
      <a
        href={href}
        className="inline-flex items-center gap-1 rounded-md border border-blue-200 bg-white px-2.5 py-1 text-[11px] font-semibold text-blue-700 hover:bg-blue-50 transition"
      >
        <span>Inspect Table</span>
        <ExternalLink className="h-3 w-3" />
      </a>
    );
  };

  return (
    <div className="space-y-4" data-testid="monitoring-run-results">
      {/* Run Metadata & Previous Run Selector */}
      <div className="rounded-xl border border-slate-200 bg-slate-50/70 p-4 flex flex-col lg:flex-row lg:items-center justify-between gap-3">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <CheckCircle2 className="h-4 w-4 text-emerald-600" />
            <span className="text-sm font-bold text-slate-900">Monitoring Run Summary</span>
            <span
              data-testid="run-overall-status"
              className={`rounded-md px-2 py-0.5 text-[11px] font-bold ${
                overallStatus === 'COMPLETED'
                  ? 'bg-emerald-100 text-emerald-800'
                  : overallStatus === 'CANCELLED'
                  ? 'bg-amber-100 text-amber-800'
                  : overallStatus === 'FAILED'
                  ? 'bg-rose-100 text-rose-800'
                  : 'bg-blue-100 text-blue-800'
              }`}
            >
              {overallStatus}
            </span>
            {run.run_id && (
              <span className="rounded-md bg-slate-200/80 px-2 py-0.5 font-mono text-[11px] font-semibold text-slate-700">
                Run ID: {run.run_id}
              </span>
            )}
            <span className="rounded-md bg-white border border-slate-200 px-2 py-0.5 text-[11px] font-semibold text-slate-700">
              Progress: {completedCount} / {totalSelected}
            </span>
            <span
              className={`inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-[11px] font-semibold ${
                emailStatus === 'SENT'
                  ? 'bg-emerald-100 text-emerald-800'
                  : emailStatus === 'FAILED'
                  ? 'bg-amber-100 text-amber-800'
                  : 'bg-slate-100 text-slate-600'
              }`}
            >
              <Mail className="h-3 w-3" />
              {emailStatus === 'SENT'
                ? 'Email Sent'
                : emailStatus === 'FAILED'
                ? 'Email Delivery Failed (Results Saved)'
                : 'Email Not Required'}
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-slate-600">
            <span className="inline-flex items-center gap-1">
              <Clock className="h-3 w-3 text-slate-400" />
              Started: <strong className="text-slate-800">{formatTimestamp(run.started_at || run.timestamp)}</strong>
            </span>
            <span className="inline-flex items-center gap-1">
              <Clock className="h-3 w-3 text-slate-400" />
              Completed: <strong className="text-slate-800">{formatTimestamp(run.completed_at || run.timestamp)}</strong>
            </span>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2 flex-shrink-0">
          {isRunActive && onCancelRun && run.run_id && (
            confirmingCancel ? (
              <div className="flex items-center gap-1.5 rounded-lg border border-rose-300 bg-rose-50 px-2.5 py-1 text-xs">
                <span className="font-semibold text-rose-900">Cancel this run?</span>
                <button
                  type="button"
                  disabled={isCancelling || Boolean(run.cancel_requested)}
                  onClick={async () => {
                    setConfirmingCancel(false);
                    await onCancelRun(run.run_id!);
                  }}
                  className="rounded bg-rose-600 px-2 py-0.5 text-[11px] font-semibold text-white hover:bg-rose-700 disabled:opacity-50"
                >
                  Confirm Cancel
                </button>
                <button
                  type="button"
                  onClick={() => setConfirmingCancel(false)}
                  className="rounded border border-slate-300 bg-white px-2 py-0.5 text-[11px] font-semibold text-slate-700 hover:bg-slate-50"
                >
                  Keep Running
                </button>
              </div>
            ) : (
              <button
                type="button"
                disabled={isCancelling || Boolean(run.cancel_requested)}
                onClick={() => setConfirmingCancel(true)}
                className="inline-flex items-center gap-1.5 rounded-lg border border-rose-300 bg-white px-3 py-1.5 text-xs font-semibold text-rose-700 hover:bg-rose-50 disabled:opacity-50 transition"
              >
                <X className="h-3.5 w-3.5" />
                <span>{run.cancel_requested || isCancelling ? 'Cancelling...' : 'Cancel Monitoring'}</span>
              </button>
            )
          )}

          {previousRuns.length > 0 && onSelectRun && (
            <div className="flex items-center gap-2">
              <label htmlFor="previous-run-select" className="text-[11px] font-semibold text-slate-600">
                Previous Runs:
              </label>
              <select
                id="previous-run-select"
                value={selectedRunId || run.run_id || ''}
                onChange={(e) => onSelectRun(e.target.value)}
                className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-800 focus:border-blue-500 focus:outline-none"
              >
                {previousRuns.map((pr) => (
                  <option key={pr.run_id} value={pr.run_id}>
                    {pr.run_id} ({pr.status} · {pr.tables_checked} checked)
                  </option>
                ))}
              </select>
            </div>
          )}
        </div>
      </div>

      {/* Summary Metric Cards */}
      <div className="grid grid-cols-2 sm:grid-cols-6 gap-2.5 text-center text-xs">
        <div className="rounded-lg border border-slate-200 bg-white p-3 shadow-2xs">
          <div className="text-[11px] font-semibold text-slate-500">Total Selected</div>
          <div className="text-lg font-bold text-slate-900 mt-0.5" data-testid="summary-total-selected">
            {totalSelected}
          </div>
        </div>
        <div className="rounded-lg border border-emerald-200 bg-emerald-50/70 p-3 shadow-2xs">
          <div className="text-[11px] font-semibold text-emerald-700">Successfully Checked</div>
          <div className="text-lg font-bold text-emerald-900 mt-0.5" data-testid="summary-successfully-checked">
            {totalSuccess}
          </div>
        </div>
        <div className="rounded-lg border border-blue-200 bg-blue-50/70 p-3 shadow-2xs">
          <div className="text-[11px] font-semibold text-blue-700">New Data Detected</div>
          <div className="text-lg font-bold text-blue-900 mt-0.5" data-testid="summary-new-data">
            {newDataCount}
          </div>
        </div>
        <div className="rounded-lg border border-slate-200 bg-slate-50 p-3 shadow-2xs">
          <div className="text-[11px] font-semibold text-slate-600">No New Data</div>
          <div className="text-lg font-bold text-slate-800 mt-0.5" data-testid="summary-no-new-data">
            {noNewDataCount}
          </div>
        </div>
        <div className="rounded-lg border border-rose-200 bg-rose-50/70 p-3 shadow-2xs">
          <div className="text-[11px] font-semibold text-rose-700">Failed Checks</div>
          <div className="text-lg font-bold text-rose-900 mt-0.5" data-testid="summary-failed-checks">
            {failedCount}
          </div>
        </div>
        <div className="rounded-lg border border-amber-200 bg-amber-50/70 p-3 shadow-2xs">
          <div className="text-[11px] font-semibold text-amber-800">Not Run</div>
          <div className="text-lg font-bold text-amber-900 mt-0.5" data-testid="summary-not-run">
            {notRunCount}
          </div>
        </div>
      </div>

      {/* Filter Toolbar for Detailed Result Sections */}
      {allResults.length > 0 && (
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2.5">
          <div className="relative flex-1 max-w-sm">
            <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-slate-400" />
            <input
              type="text"
              value={filterText}
              onChange={(e) => setFilterText(e.target.value)}
              placeholder="Filter results by table or publication..."
              className="w-full rounded-lg border border-slate-300 bg-white pl-8 pr-7 py-1.5 text-xs text-slate-900 placeholder:text-slate-400 focus:border-blue-500 focus:outline-none"
            />
            {filterText && (
              <button
                type="button"
                onClick={() => setFilterText('')}
                aria-label="Clear results filter"
                className="absolute right-2 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-1 rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-[11px] font-semibold">
            {(
              [
                { id: 'all', label: `All (${changedItems.length + unchangedItems.length + failedItems.length + notRunItems.length})` },
                { id: 'changed', label: `New Data (${changedItems.length})` },
                { id: 'unchanged', label: `No New Data (${unchangedItems.length})` },
                { id: 'failed', label: `Failed (${failedItems.length})` },
                ...(notRunItems.length > 0 ? [{ id: 'not_run' as const, label: `Not Run (${notRunItems.length})` }] : []),
              ] as const
            ).map((tab) => (
              <button
                key={tab.id}
                type="button"
                onClick={() => setActiveSection(tab.id)}
                className={`px-2.5 py-1 rounded-md transition ${
                  activeSection === tab.id
                    ? 'bg-white text-slate-900 shadow-2xs'
                    : 'text-slate-600 hover:text-slate-900'
                }`}
              >
                {tab.label}
              </button>
            ))}
          </div>
        </div>
      )}

      {/* Section A: New Data Detected */}
      {(activeSection === 'all' || activeSection === 'changed') && (
        <section
          aria-label="New Data Detected"
          className="rounded-xl border border-blue-200 bg-white overflow-hidden"
        >
          <div className="px-4 py-2.5 bg-blue-50/80 border-b border-blue-100 flex items-center justify-between">
            <div className="flex items-center gap-2 text-xs font-bold text-blue-900">
              <Sparkles className="h-4 w-4 text-blue-600" />
              <span>New Data Detected ({changedItems.length})</span>
            </div>
          </div>
          {changedItems.length === 0 ? (
            <div className="p-4 text-xs text-slate-500">No tables detected new data in this view.</div>
          ) : (
            <div className={`${compact ? 'max-h-56' : 'max-h-80'} overflow-y-auto divide-y divide-slate-100`}>
              {changedItems.map((res, idx) => (
                <div key={`${res.table_number}-${idx}`} className="p-3.5 text-xs flex flex-col sm:flex-row sm:items-center justify-between gap-3 hover:bg-blue-50/20">
                  <div className="space-y-1 min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="rounded bg-blue-100 px-2 py-0.5 font-bold text-blue-800">
                        Table {res.table_number}
                      </span>
                      <span className="font-semibold text-slate-900 truncate">
                        {res.selected_publication || res.table_name}
                      </span>
                      {res.reporting_period && (
                        <span className="rounded bg-emerald-50 border border-emerald-200 px-2 py-0.5 text-[11px] font-semibold text-emerald-800">
                          Period: {res.reporting_period}
                        </span>
                      )}
                    </div>
                    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-slate-600">
                      <span>
                        Previous Check: <strong>{formatTimestamp(res.previous_checked_at)}</strong>
                      </span>
                      <span>
                        Current Check: <strong>{formatTimestamp(res.current_checked_at || run.completed_at || run.timestamp)}</strong>
                      </span>
                      {res.source_upload_date && (
                        <span>
                          Upload Date: <strong>{res.source_upload_date}</strong>
                        </span>
                      )}
                      {res.detected_acquisition_method && (
                        <span>
                          Method: <strong>{res.detected_acquisition_method}</strong>
                        </span>
                      )}
                    </div>
                  </div>
                  <div className="flex-shrink-0">{renderInspectLink(res.table_number)}</div>
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {/* Section B: No New Data */}
      {(activeSection === 'all' || activeSection === 'unchanged') && (
        <section
          aria-label="No New Data"
          className="rounded-xl border border-slate-200 bg-white overflow-hidden"
        >
          <div className="px-4 py-2.5 bg-slate-50 border-b border-slate-200 flex items-center justify-between">
            <div className="flex items-center gap-2 text-xs font-bold text-slate-800">
              <MinusCircle className="h-4 w-4 text-slate-500" />
              <span>No New Data ({unchangedItems.length})</span>
            </div>
          </div>
          {unchangedItems.length === 0 ? (
            <div className="p-4 text-xs text-slate-500">No unchanged tables in this view.</div>
          ) : (
            <div className={`${compact ? 'max-h-48' : 'max-h-72'} overflow-y-auto divide-y divide-slate-100`}>
              {unchangedItems.map((res, idx) => (
                <div key={`${res.table_number}-${idx}`} className="px-4 py-2.5 text-xs flex flex-col sm:flex-row sm:items-center justify-between gap-2 hover:bg-slate-50/70">
                  <div className="flex items-center gap-2 min-w-0">
                    <span className="rounded bg-slate-100 px-2 py-0.5 font-semibold text-slate-700 flex-shrink-0">
                      Table {res.table_number}
                    </span>
                    <span className="font-medium text-slate-800 truncate">
                      {res.selected_publication || res.table_name}
                    </span>
                  </div>
                  <span className="text-[11px] text-slate-500 flex-shrink-0">
                    Last checked: <strong>{formatTimestamp(res.current_checked_at || run.completed_at || run.timestamp)}</strong>
                  </span>
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {/* Section C: Failed Checks */}
      {(activeSection === 'all' || activeSection === 'failed') && (
        <section
          aria-label="Failed Checks"
          className="rounded-xl border border-rose-200 bg-white overflow-hidden"
        >
          <div className="px-4 py-2.5 bg-rose-50/80 border-b border-rose-100 flex items-center justify-between">
            <div className="flex items-center gap-2 text-xs font-bold text-rose-900">
              <AlertCircle className="h-4 w-4 text-rose-600" />
              <span>Failed Checks ({failedItems.length})</span>
            </div>
          </div>
          {failedItems.length === 0 ? (
            <div className="p-4 text-xs text-slate-500">No failed checks in this view.</div>
          ) : (
            <div className={`${compact ? 'max-h-48' : 'max-h-72'} overflow-y-auto divide-y divide-rose-100`}>
              {failedItems.map((res, idx) => {
                const rowKey = String(res.table_id ?? res.table_number);
                const isRetrying = retryingTableKey === rowKey;
                return (
                  <div key={`${res.table_number}-${idx}`} className="p-3.5 text-xs flex flex-col sm:flex-row sm:items-center justify-between gap-3 hover:bg-rose-50/20">
                    <div className="space-y-1 min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="rounded bg-rose-100 px-2 py-0.5 font-bold text-rose-800">
                          Table {res.table_number}
                        </span>
                        <span className="rounded bg-rose-600 px-1.5 py-0.5 text-[10px] font-bold text-white">
                          FAILED
                        </span>
                        <span className="font-semibold text-slate-900 truncate">
                          {res.selected_publication || res.table_name}
                        </span>
                      </div>
                      <p className="text-[11px] text-rose-700 font-medium">
                        {res.error_message || res.summary || 'Monitoring check could not be completed.'}
                      </p>
                      <div className="flex flex-wrap items-center gap-x-3 text-[10px] text-slate-500">
                        <span>Checked at: <strong>{formatTimestamp(res.current_checked_at || run.completed_at || run.timestamp)}</strong></span>
                        {res.failure_category && (
                          <span className="font-mono text-slate-500">Code: <span>{res.failure_category}</span></span>
                        )}
                      </div>
                    </div>
                    {onRetryTable && (
                      <button
                        type="button"
                        disabled={Boolean(retryingTableKey)}
                        onClick={() => onRetryTable(res)}
                        className="inline-flex items-center gap-1.5 rounded-md border border-rose-300 bg-white px-2.5 py-1 text-[11px] font-semibold text-rose-700 hover:bg-rose-50 disabled:opacity-50 transition flex-shrink-0"
                      >
                        <RefreshCw className={`h-3 w-3 ${isRetrying ? 'animate-spin' : ''}`} />
                        <span>{isRetrying ? 'Retrying...' : 'Retry'}</span>
                      </button>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </section>
      )}

      {/* Section D: Not Run / Pending */}
      {(activeSection === 'all' || activeSection === 'not_run') && notRunItems.length > 0 && (
        <section
          aria-label="Not Run"
          className="rounded-xl border border-amber-200 bg-white overflow-hidden"
        >
          <div className="px-4 py-2.5 bg-amber-50/70 border-b border-amber-100 flex items-center justify-between">
            <div className="flex items-center gap-2 text-xs font-bold text-amber-900">
              <Clock className="h-4 w-4 text-amber-600" />
              <span>Not Run / Pending ({notRunItems.length})</span>
            </div>
          </div>
          <div className={`${compact ? 'max-h-48' : 'max-h-72'} overflow-y-auto divide-y divide-amber-100`}>
            {notRunItems.map((res, idx) => (
              <div key={`${res.table_number}-${idx}`} className="px-4 py-2.5 text-xs flex flex-col sm:flex-row sm:items-center justify-between gap-2">
                <div className="flex items-center gap-2 min-w-0">
                  <span className="rounded bg-amber-100 px-2 py-0.5 font-semibold text-amber-900 flex-shrink-0">
                    Table {res.table_number}
                  </span>
                  <span className="rounded bg-amber-600 px-1.5 py-0.5 text-[10px] font-bold text-white flex-shrink-0">
                    {res.status === 'PENDING' ? 'PENDING' : 'NOT RUN'}
                  </span>
                  <span className="font-medium text-slate-800 truncate">
                    {res.selected_publication || res.table_name}
                  </span>
                </div>
                <span className="text-[11px] text-slate-500 flex-shrink-0">
                  {res.summary || 'Not executed'}
                </span>
              </div>
            ))}
          </div>
        </section>
      )}
    </div>
  );
};
