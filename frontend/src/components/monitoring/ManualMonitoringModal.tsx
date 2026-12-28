import React, { useState, useMemo } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Modal } from '../common/Modal';
import { tablesApi } from '../../api/tables';
import { monitoringApi } from '../../api/monitoring';
import { schedulerApi } from '../../api/scheduler';
import { MonitoringRunResultsView } from './MonitoringRunResultsView';
import type { TableBrief, MonitoringRunResponse, TableRunResultItem } from '../../types';
import {
  Play,
  Search,
  X,
  AlertTriangle,
  AlertCircle,
  EyeOff,
  Loader2,
  RefreshCw,
} from 'lucide-react';

interface ManualMonitoringModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSuccess?: (result: MonitoringRunResponse) => void;
  initialSelectedTableIds?: number[];
}

export const ManualMonitoringModal: React.FC<ManualMonitoringModalProps> = ({
  isOpen,
  onClose,
  onSuccess,
  initialSelectedTableIds = [],
}) => {
  const queryClient = useQueryClient();

  // Scope: 'all' or 'selected'
  const [scope, setScope] = useState<'all' | 'selected'>('selected');
  // Visibility filter for table selection list: 'all' | 'visible' | 'hidden'
  const [visibilityTab, setVisibilityTab] = useState<'all' | 'visible' | 'hidden'>('all');
  // Client-side search query
  const [searchQuery, setSearchQuery] = useState('');
  // Set of selected table IDs
  const [selectedIds, setSelectedIds] = useState<Set<number>>(() => new Set(initialSelectedTableIds));

  // Run execution result and error
  const [runResult, setRunResult] = useState<MonitoringRunResponse | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [retryingTableKey, setRetryingTableKey] = useState<string | null>(null);

  // Fetch complete table catalog (lightweight brief list)
  const { data: allTables = [] as TableBrief[], isLoading: isLoadingTables } = useQuery<TableBrief[]>({
    queryKey: ['tables', 'brief'],
    queryFn: tablesApi.getAllBrief,
    enabled: isOpen,
  });

  // Poll live backend scheduler status while a run is active
  const { data: liveSchedulerStatus } = useQuery({
    queryKey: ['scheduler', 'status', 'modal-live'],
    queryFn: schedulerApi.getStatus,
    enabled: isOpen,
    refetchInterval: (query) => (query.state.data?.is_live_run ? 1500 : false),
  });

  // Client-side filtering across table number, table name, organization, publication name
  const filteredTables = useMemo(() => {
    let result = allTables;

    // 1. Visibility filter
    if (visibilityTab === 'visible') {
      result = result.filter((t) => !t.is_hidden);
    } else if (visibilityTab === 'hidden') {
      result = result.filter((t) => Boolean(t.is_hidden));
    }

    // 2. Search query filter
    const query = searchQuery.trim().toLowerCase();
    if (query) {
      result = result.filter((t) => {
        const numMatch = t.table_number.toLowerCase().includes(query) ||
          String(parseInt(t.table_number, 10)).includes(query);
        const nameMatch = (t.table_name || '').toLowerCase().includes(query);
        const orgMatch = (t.organization || '').toLowerCase().includes(query);
        const pubMatch = (t.publication_name || t.publication_heading || '').toLowerCase().includes(query);
        const targetMatch = (t.publication_target || '').toLowerCase().includes(query);
        return numMatch || nameMatch || orgMatch || pubMatch || targetMatch;
      });
    }

    return result;
  }, [allTables, visibilityTab, searchQuery]);

  // Selected table items for chip tags
  const selectedTableItems = useMemo(() => {
    return allTables.filter((t) => selectedIds.has(t.id));
  }, [allTables, selectedIds]);

  // Monitoring run mutation
  const runMutation = useMutation({
    mutationFn: async () => {
      setErrorMessage(null);
      if (scope === 'all') {
        return monitoringApi.triggerRun({ force_all: true });
      }
      return monitoringApi.triggerRun({
        force_all: false,
        table_ids: Array.from(selectedIds),
      });
    },
    onSuccess: (data) => {
      setRunResult(data);
      queryClient.invalidateQueries();
      if (onSuccess) {
        onSuccess(data);
      }
    },
    onError: (err: any) => {
      setErrorMessage(err?.message || 'Monitoring run failed to start. Please try again.');
    },
  });

  const handleToggleSelect = (tableId: number) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(tableId)) {
        next.delete(tableId);
      } else {
        next.add(tableId);
      }
      return next;
    });
  };

  const handleSelectAllVisible = () => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      filteredTables.forEach((t) => next.add(t.id));
      return next;
    });
  };

  const handleClearSelection = () => {
    setSelectedIds(new Set());
  };

  const handleResetForNewRun = () => {
    setRunResult(null);
    setErrorMessage(null);
  };

  const handleRetryFailedTable = async (item: TableRunResultItem) => {
    const key = String(item.table_id ?? item.table_number);
    try {
      setRetryingTableKey(key);
      setErrorMessage(null);
      const res = await tablesApi.checkTableNow(item.table_number);
      queryClient.invalidateQueries();
      if (runResult && runResult.results) {
        const updatedResults = runResult.results.map((r) => {
          if (r.table_number !== item.table_number) return r;
          const isChanged = res.status === 'UPDATED';
          const isFailed = res.status === 'ERROR' || res.status === 'SOURCE_UNAVAILABLE';
          return {
            ...r,
            status: res.status,
            change_detected: isChanged,
            error_message: isFailed ? (res.diagnostic_reason || 'Check failed') : undefined,
            summary: isChanged ? 'Data changed' : isFailed ? (res.diagnostic_reason || 'Check failed') : 'No change',
            selected_publication: res.latest_publication_title || r.selected_publication,
            current_checked_at: new Date().toISOString(),
          };
        });
        setRunResult({ ...runResult, results: updatedResults });
      }
    } catch (err: any) {
      setErrorMessage(err?.message || `Retry failed for Table ${item.table_number}.`);
    } finally {
      setRetryingTableKey(null);
    }
  };

  const handleClose = () => {
    if (runMutation.isPending) return;
    setRunResult(null);
    setErrorMessage(null);
    onClose();
  };

  if (!isOpen) return null;

  return (
    <Modal
      isOpen={isOpen}
      onClose={handleClose}
      title="Run Monitoring"
      subtitle="Manual on-demand check for employee use"
      maxWidth="2xl"
    >
      <div className="space-y-5">
        {/* Error notification banner */}
        {errorMessage && (
          <div className="rounded-lg border border-red-300 bg-red-50 p-3.5 text-xs text-red-900 flex items-start gap-2.5">
            <AlertCircle className="h-4 w-4 text-red-600 flex-shrink-0 mt-0.5" />
            <div>
              <strong className="font-semibold">Execution Error:</strong> {errorMessage}
            </div>
          </div>
        )}

        {/* ─── STATE 1: RUNNING PROGRESS ─────────────────────────── */}
        {runMutation.isPending ? (
          <div className="rounded-xl border border-blue-200 bg-blue-50/60 p-6 text-center space-y-4">
            <div className="flex items-center justify-center gap-3">
              <Loader2 className="h-6 w-6 text-blue-600 animate-spin" />
              <span className="text-sm font-bold text-slate-900">Monitoring in Progress...</span>
            </div>
            <p className="text-xs text-slate-600 max-w-md mx-auto">
              {scope === 'all'
                ? 'Executing monitoring checks across all active tables. Please wait...'
                : `Executing monitoring checks for ${selectedIds.size} selected tables. Please wait...`}
            </p>

            {liveSchedulerStatus?.is_live_run && (
              <div className="rounded-lg border border-blue-200 bg-white p-3 text-left text-xs space-y-1.5 max-w-md mx-auto">
                <div className="flex items-center justify-between font-semibold text-blue-900">
                  <span>Live Backend Progress</span>
                  <span>
                    {liveSchedulerStatus.tables_checked} / {liveSchedulerStatus.tables_total}
                  </span>
                </div>
                {liveSchedulerStatus.current_table_number && liveSchedulerStatus.current_table_number !== '—' && (
                  <div className="text-[11px] text-slate-600 truncate">
                    Evaluating: Table <strong>{liveSchedulerStatus.current_table_number}</strong> — {liveSchedulerStatus.current_table_name}
                  </div>
                )}
              </div>
            )}

            {scope === 'selected' && selectedTableItems.length > 0 && (
              <div className="mt-4 max-h-40 overflow-y-auto rounded-lg border border-blue-100 bg-white p-3 text-left space-y-1.5 text-xs">
                {selectedTableItems.map((tbl) => (
                  <div key={tbl.id} className="flex items-center gap-2 text-slate-700">
                    <Loader2 className="h-3 w-3 text-blue-500 animate-spin flex-shrink-0" />
                    <span>
                      Selected: Table <strong>{tbl.table_number}</strong> — {tbl.table_name}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>
        ) : runResult ? (
          /* ─── STATE 2: COMPLETION / RESULT SUMMARY ────────────────── */
          <div className="space-y-4">
            <MonitoringRunResultsView
              run={runResult}
              onRetryTable={handleRetryFailedTable}
              retryingTableKey={retryingTableKey}
              compact
            />

            {/* Actions on completion */}
            <div className="flex items-center justify-end gap-2 pt-3 border-t border-slate-100">
              <button
                type="button"
                onClick={handleResetForNewRun}
                className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3.5 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50 transition"
              >
                <RefreshCw className="h-3.5 w-3.5" />
                <span>Run Another Check</span>
              </button>
              <button
                type="button"
                onClick={handleClose}
                className="rounded-lg bg-blue-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-blue-700 transition"
              >
                Done
              </button>
            </div>
          </div>
        ) : (
          /* ─── STATE 3: MONITORING SELECTION INTERFACE ────────────── */
          <div className="space-y-4">
            {/* Scope Selection */}
            <div>
              <label className="block text-xs font-bold text-slate-800 mb-2">
                Monitoring Scope:
              </label>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <label
                  className={`flex items-start gap-3 rounded-xl border p-3 cursor-pointer transition ${
                    scope === 'selected'
                      ? 'border-blue-500 bg-blue-50/50 shadow-xs'
                      : 'border-slate-200 bg-white hover:border-slate-300'
                  }`}
                >
                  <input
                    type="radio"
                    name="monitoring_scope"
                    value="selected"
                    checked={scope === 'selected'}
                    onChange={() => setScope('selected')}
                    className="mt-0.5 h-4 w-4 text-blue-600 focus:ring-blue-500"
                  />
                  <div>
                    <div className="font-semibold text-xs text-slate-900">
                      Check Selected Tables
                    </div>
                    <div className="text-[11px] text-slate-500 mt-0.5">
                      Monitor only explicitly chosen tables.
                    </div>
                  </div>
                </label>

                <label
                  className={`flex items-start gap-3 rounded-xl border p-3 cursor-pointer transition ${
                    scope === 'all'
                      ? 'border-blue-500 bg-blue-50/50 shadow-xs'
                      : 'border-slate-200 bg-white hover:border-slate-300'
                  }`}
                >
                  <input
                    type="radio"
                    name="monitoring_scope"
                    value="all"
                    checked={scope === 'all'}
                    onChange={() => setScope('all')}
                    className="mt-0.5 h-4 w-4 text-blue-600 focus:ring-blue-500"
                  />
                  <div>
                    <div className="font-semibold text-xs text-slate-900">
                      Check All Tables
                    </div>
                    <div className="text-[11px] text-slate-500 mt-0.5">
                      Run monitoring for all eligible/active tables.
                    </div>
                  </div>
                </label>
              </div>
            </div>

            {/* Scope Explanation Banner */}
            <div
              className={`rounded-lg border px-3.5 py-2 text-xs font-medium flex items-center gap-2 ${
                scope === 'all'
                  ? 'border-blue-200 bg-blue-50 text-blue-900'
                  : 'border-indigo-200 bg-indigo-50 text-indigo-900'
              }`}
            >
              <span className="font-bold">Notice:</span>
              <span>
                {scope === 'all'
                  ? 'This will check all active tables.'
                  : 'This will check only the selected tables.'}
              </span>
            </div>

            {/* Selected Scope Controls */}
            {scope === 'selected' && (
              <div className="space-y-3 pt-1">
                {/* Search Bar & Visibility Filter */}
                <div className="flex flex-col sm:flex-row gap-2">
                  <div className="relative flex-1">
                    <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-slate-400" />
                    <input
                      type="text"
                      value={searchQuery}
                      onChange={(e) => setSearchQuery(e.target.value)}
                      placeholder="Search tables (e.g. 001, population, MOSPI)..."
                      className="w-full rounded-lg border border-slate-300 bg-slate-50/50 pl-9 pr-8 py-1.5 text-xs text-slate-900 placeholder:text-slate-400 focus:border-blue-500 focus:bg-white focus:outline-none"
                    />
                    {searchQuery && (
                      <button
                        type="button"
                        onClick={() => setSearchQuery('')}
                        className="absolute right-2.5 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600"
                      >
                        <X className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </div>

                  {/* Visibility Tabs */}
                  <div className="flex items-center rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs font-semibold">
                    <button
                      type="button"
                      onClick={() => setVisibilityTab('all')}
                      className={`px-2.5 py-1 rounded-md transition ${
                        visibilityTab === 'all'
                          ? 'bg-white text-slate-900 shadow-xs font-bold'
                          : 'text-slate-600 hover:text-slate-900'
                      }`}
                    >
                      All
                    </button>
                    <button
                      type="button"
                      onClick={() => setVisibilityTab('visible')}
                      className={`px-2.5 py-1 rounded-md transition ${
                        visibilityTab === 'visible'
                          ? 'bg-white text-slate-900 shadow-xs font-bold'
                          : 'text-slate-600 hover:text-slate-900'
                      }`}
                    >
                      Visible
                    </button>
                    <button
                      type="button"
                      onClick={() => setVisibilityTab('hidden')}
                      className={`px-2.5 py-1 rounded-md transition flex items-center gap-1 ${
                        visibilityTab === 'hidden'
                          ? 'bg-white text-slate-900 shadow-xs font-bold'
                          : 'text-slate-600 hover:text-slate-900'
                      }`}
                    >
                      <EyeOff className="h-3 w-3" />
                      Hidden
                    </button>
                  </div>
                </div>

                {/* Selection Helpers & Counter */}
                <div className="flex items-center justify-between text-xs pt-1">
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={handleSelectAllVisible}
                      className="rounded border border-slate-300 bg-white px-2.5 py-1 text-[11px] font-semibold text-slate-700 hover:bg-slate-50 transition"
                    >
                      Select All Filtered ({filteredTables.length})
                    </button>
                    {selectedIds.size > 0 && (
                      <button
                        type="button"
                        onClick={handleClearSelection}
                        className="rounded border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-semibold text-slate-600 hover:bg-slate-50 hover:text-slate-900 transition"
                      >
                        Clear Selection
                      </button>
                    )}
                  </div>
                  <div className="font-semibold text-slate-700 text-xs">
                    Selected:{' '}
                    <span className="font-bold text-blue-600">{selectedIds.size}</span> tables
                  </div>
                </div>

                {/* Selected Tables Chips */}
                {selectedTableItems.length > 0 && (
                  <div className="rounded-lg border border-slate-200 bg-slate-50/80 p-2 max-h-24 overflow-y-auto flex flex-wrap gap-1.5">
                    {selectedTableItems.map((table) => (
                      <span
                        key={table.id}
                        className="inline-flex items-center gap-1 rounded-md border border-blue-200 bg-blue-100/70 px-2 py-0.5 text-[11px] font-medium text-blue-900"
                      >
                        Table {table.table_number}
                        {table.is_hidden && <EyeOff className="h-2.5 w-2.5 text-slate-500" />}
                        <button
                          type="button"
                          onClick={() => handleToggleSelect(table.id)}
                          className="text-blue-700 hover:text-blue-950 font-bold ml-0.5"
                          title="Remove from selection"
                        >
                          ×
                        </button>
                      </span>
                    ))}
                  </div>
                )}

                {/* Scrollable Table Selection Checklist */}
                <div className="max-h-56 overflow-y-auto rounded-lg border border-slate-200 divide-y divide-slate-100 bg-white">
                  {isLoadingTables ? (
                    <div className="p-6 text-center text-xs text-slate-500">
                      <Loader2 className="h-4 w-4 animate-spin mx-auto mb-1 text-slate-400" />
                      Loading tables catalog...
                    </div>
                  ) : filteredTables.length === 0 ? (
                    <div className="p-6 text-center text-xs text-slate-500">
                      No tables match the current search or visibility filter.
                    </div>
                  ) : (
                    filteredTables.map((table) => {
                      const isSelected = selectedIds.has(table.id);
                      return (
                        <label
                          key={table.id}
                          className={`flex items-center justify-between gap-3 px-3.5 py-2 cursor-pointer text-xs hover:bg-slate-50 transition ${
                            isSelected ? 'bg-blue-50/30' : ''
                          }`}
                        >
                          <div className="flex items-center gap-2.5 min-w-0">
                            <input
                              type="checkbox"
                              checked={isSelected}
                              onChange={() => handleToggleSelect(table.id)}
                              className="h-3.5 w-3.5 rounded text-blue-600 focus:ring-blue-500 border-slate-300"
                            />
                            <span className="font-semibold text-slate-900">
                              Table {table.table_number}
                            </span>
                            <span className="text-slate-600 truncate">— {table.table_name}</span>
                          </div>

                          <div className="flex items-center gap-1.5 flex-shrink-0">
                            {table.is_hidden && (
                              <span className="rounded bg-slate-200 px-1.5 py-0.5 text-[9px] font-bold text-slate-700 flex items-center gap-0.5">
                                <EyeOff className="h-2.5 w-2.5" />
                                HIDDEN
                              </span>
                            )}
                            {!table.active && (
                              <span className="rounded bg-rose-100 px-1.5 py-0.5 text-[9px] font-bold text-rose-700">
                                INACTIVE
                              </span>
                            )}
                            {table.organization && (
                              <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600">
                                {table.organization}
                              </span>
                            )}
                          </div>
                        </label>
                      );
                    })
                  )}
                </div>
              </div>
            )}

            {/* Validation alert if in selected mode and 0 tables selected */}
            {scope === 'selected' && selectedIds.size === 0 && (
              <div className="rounded-lg border border-amber-200 bg-amber-50 p-2.5 text-xs text-amber-900 flex items-center gap-2">
                <AlertTriangle className="h-4 w-4 text-amber-600 flex-shrink-0" />
                <span>Please select at least one table to run monitoring.</span>
              </div>
            )}

            {/* Modal Action Buttons */}
            <div className="flex items-center justify-end gap-2 pt-3 border-t border-slate-100">
              <button
                type="button"
                onClick={handleClose}
                className="rounded-lg border border-slate-300 bg-white px-4 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50 transition"
              >
                Cancel
              </button>

              <button
                type="button"
                onClick={() => runMutation.mutate()}
                disabled={
                  runMutation.isPending ||
                  Boolean(liveSchedulerStatus?.is_live_run) ||
                  (scope === 'selected' && selectedIds.size === 0)
                }
                className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-4 py-2 text-xs font-semibold text-white shadow-sm hover:bg-blue-700 active:bg-blue-800 disabled:opacity-50 transition"
              >
                <Play className="h-3.5 w-3.5 fill-current" />
                <span>
                  {scope === 'all'
                    ? 'Run Monitoring (All Active)'
                    : `Run Monitoring (${selectedIds.size} Selected)`}
                </span>
              </button>
            </div>
          </div>
        )}
      </div>
    </Modal>
  );
};
