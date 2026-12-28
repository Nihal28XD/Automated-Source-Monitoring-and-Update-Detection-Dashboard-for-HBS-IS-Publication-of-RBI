import React, { useEffect, useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';
import {
  Activity,
  AlertCircle,
  AlertTriangle,
  ArrowLeft,
  CheckCircle2,
  Clock,
  ExternalLink,
  EyeOff,
  Loader2,
  MinusCircle,
  Play,
  Plus,
  RefreshCw,
  Search,
  ShieldCheck,
  SkipForward,
  Sparkles,
  Trash2,
  X,
} from 'lucide-react';
import { Header } from '../components/layout/Header';
import { LoadingSkeleton } from '../components/common/LoadingSkeleton';
import { ErrorBanner } from '../components/common/ErrorBanner';
import { SourceConfigurationModal } from '../components/tables/SourceConfigurationModal';
import { ValidationDetailsModal } from '../components/monitoring/ValidationDetailsModal';
import {
  formatRunTimestamp as formatTs,
  formatDuration,
  formatMmSs,
  resolveConfiguredSourceUrl,
  getRowCategory,
} from '../components/monitoring/monitoringRunHelpers';
import { monitoringApi } from '../api/monitoring';
import { tablesApi } from '../api/tables';
import type {
  MonitoringRunResponse,
  TableBrief,
  TableItem,
  TableRunResultItem,
  ValidationEvidenceDetail,
} from '../types';

export const MonitoringRunPage: React.FC = () => {
  const { runId: routeRunId } = useParams<{ runId?: string }>();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const initialIdsParam = searchParams.get('table_ids') || '';
  const queryRunId = searchParams.get('run_id') || undefined;
  const activeRunId = routeRunId || queryRunId;

  const initialSelectedIds = useMemo(() => {
    if (!initialIdsParam.trim()) return [];
    return initialIdsParam
      .split(',')
      .map((s) => Number(s.trim()))
      .filter((n) => Number.isFinite(n) && n > 0);
  }, [initialIdsParam]);

  // Stage 1: Selection state
  const [scope, setScope] = useState<'all' | 'selected'>('selected');
  const [visibilityTab, setVisibilityTab] = useState<'all' | 'visible' | 'hidden'>('all');
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedIds, setSelectedIds] = useState<Set<number>>(() => new Set(initialSelectedIds));
  const [startError, setStartError] = useState<{ message: string; activeRunId?: string } | null>(null);

  // Stage 2: Live progress & filtering state
  const [resultFilter, setResultFilter] = useState('');
  const [statusFilter, setStatusFilter] = useState<'ALL' | 'PROCESSING' | 'DEFERRED' | 'NEW_DATA' | 'NO_NEW_DATA' | 'FAILED' | 'SKIPPED' | 'NOT_STARTED'>('ALL');
  const [confirmingCancel, setConfirmingCancel] = useState(false);
  const [cancelMessage, setCancelMessage] = useState<string | null>(null);
  const [retryingKey, setRetryingKey] = useState<string | null>(null);
  const [inspectingTable, setInspectingTable] = useState<TableItem | null>(null);
  const [inspectLoadingKey, setInspectLoadingKey] = useState<string | null>(null);
  const [inspectError, setInspectError] = useState<string | null>(null);
  const [openSourceLoadingKey, setOpenSourceLoadingKey] = useState<string | null>(null);
  const [sourceUrlError, setSourceUrlError] = useState<string | null>(null);
  const [validationModalTable, setValidationModalTable] = useState<string | null>(null);
  const [validationEvidence, setValidationEvidence] = useState<ValidationEvidenceDetail | null>(null);
  const [validationLoading, setValidationLoading] = useState(false);
  const [validationError, setValidationError] = useState<string | null>(null);
  const [showAddTablesModal, setShowAddTablesModal] = useState(false);
  const [addSearchQuery, setAddSearchQuery] = useState('');
  const [addSelectedIds, setAddSelectedIds] = useState<Set<number>>(new Set());
  const [queueMessage, setQueueMessage] = useState<string | null>(null);
  const [selectedPendingToRemove, setSelectedPendingToRemove] = useState<Set<number | string>>(new Set());
  const [confirmBulkRemove, setConfirmBulkRemove] = useState(false);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  // Fetch table catalog for Stage 1 & configuration modal
  const { data: allTables = [] as TableBrief[], isLoading: isLoadingTables } = useQuery<TableBrief[]>({
    queryKey: ['tables', 'brief'],
    queryFn: tablesApi.getAllBrief,
  });

  // Check if an active run is already running when on Stage 1
  const { data: activeBackendRun } = useQuery({
    queryKey: ['monitoring', 'active-run'],
    queryFn: monitoringApi.getActiveRun,
    enabled: !activeRunId,
    refetchInterval: 5000,
  });

  // Fetch previous runs list for switcher
  const { data: runsListData } = useQuery({
    queryKey: ['monitoring', 'runs'],
    queryFn: () => monitoringApi.getRuns(25, 0),
  });

  // Stage 2: Fetch & poll run detail by runId
  const {
    data: runDetail,
    isLoading: isLoadingDetail,
    isError: isDetailError,
    error: detailErrorObj,
    refetch: refetchDetail,
  } = useQuery<MonitoringRunResponse>({
    queryKey: ['monitoring', 'run-detail', activeRunId],
    queryFn: () => monitoringApi.getRunDetail(activeRunId!),
    enabled: Boolean(activeRunId),
    refetchInterval: (query) => {
      const st = query.state.data?.status;
      if (st === 'COMPLETED' || st === 'FAILED' || st === 'CANCELLED') return false;
      return st === 'RUNNING' || st === 'WAITING' || st === 'STALLED' || st === 'CANCELLING' || Boolean(query.state.data?.cancel_requested) ? 1200 : false;
    },
  });

  const isRunLive = Boolean(
    runDetail && (runDetail.status === 'RUNNING' || runDetail.status === 'WAITING' || runDetail.status === 'STALLED' || runDetail.status === 'CANCELLING')
  );
  useEffect(() => {
    if (!isRunLive) return;
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [isRunLive]);

  const filteredTables = useMemo(() => {
    let result = allTables;
    if (visibilityTab === 'visible') result = result.filter((t) => !t.is_hidden);
    else if (visibilityTab === 'hidden') result = result.filter((t) => Boolean(t.is_hidden));

    const q = searchQuery.trim().toLowerCase();
    if (q) {
      result = result.filter((t) => {
        const numMatch =
          t.table_number.toLowerCase().includes(q) ||
          String(parseInt(t.table_number, 10)).includes(q);
        const nameMatch = (t.table_name || '').toLowerCase().includes(q);
        const orgMatch = (t.organization || '').toLowerCase().includes(q);
        const pubMatch = (t.publication_name || t.publication_heading || '').toLowerCase().includes(q);
        return numMatch || nameMatch || orgMatch || pubMatch;
      });
    }
    return result;
  }, [allTables, visibilityTab, searchQuery]);

  const selectedTableItems = useMemo(
    () => allTables.filter((t) => selectedIds.has(t.id)),
    [allTables, selectedIds]
  );

  const startMutation = useMutation({
    mutationFn: () => {
      setStartError(null);
      if (scope === 'all') {
        return monitoringApi.triggerRun({ force_all: true });
      }
      return monitoringApi.triggerRun({
        force_all: false,
        table_ids: Array.from(selectedIds),
      });
    },
    onSuccess: (res) => {
      setStartError(null);
      setCancelMessage(null);
      queryClient.invalidateQueries({ queryKey: ['monitoring', 'runs'] });
      queryClient.invalidateQueries({ queryKey: ['monitoring', 'active-run'] });
      if (res.run_id) {
        queryClient.setQueryData(['monitoring', 'run-detail', res.run_id], res);
        navigate(`/monitoring/run/${encodeURIComponent(res.run_id)}`, { replace: true });
      }
    },
    onError: (err: any) => {
      const activeId = err?.data?.detail?.active_run_id;
      setStartError({
        message: err?.message || 'Failed to start monitoring run.',
        activeRunId: activeId || undefined,
      });
    },
  });

  const cancelMutation = useMutation({
    mutationFn: (rid: string) => monitoringApi.cancelRun(rid),
    onSuccess: (res) => {
      setCancelMessage(res.message);
      setConfirmingCancel(false);
      queryClient.setQueryData<MonitoringRunResponse | undefined>(
        ['monitoring', 'run-detail', res.run_id],
        (prev) =>
          prev
            ? {
                ...prev,
                status: res.status || prev.status,
                cancel_requested: res.cancel_requested ?? true,
              }
            : prev
      );
      queryClient.invalidateQueries({ queryKey: ['monitoring', 'run-detail', res.run_id] });
      queryClient.invalidateQueries({ queryKey: ['monitoring', 'runs'] });
      queryClient.invalidateQueries({ queryKey: ['monitoring', 'active-run'] });
    },
    onError: (err: any) => {
      setStartError({ message: err?.message || 'Failed to cancel monitoring run.' });
      setConfirmingCancel(false);
    },
  });

  const addTablesMutation = useMutation({
    mutationFn: (ids: (number | string)[]) => monitoringApi.addTablesToRun(activeRunId!, ids),
    onSuccess: (res) => {
      setQueueMessage(res.message);
      setShowAddTablesModal(false);
      setAddSelectedIds(new Set());
      if (res.run) {
        queryClient.setQueryData(['monitoring', 'run-detail', res.run_id], res.run);
      } else {
        queryClient.invalidateQueries({ queryKey: ['monitoring', 'run-detail', res.run_id] });
      }
    },
    onError: (err: any) => {
      setQueueMessage(err?.message || 'Failed to add tables to active queue.');
    },
  });

  const removeTablesMutation = useMutation({
    mutationFn: (ids: (number | string)[]) => monitoringApi.removeTablesFromRun(activeRunId!, ids),
    onSuccess: (res) => {
      setQueueMessage(res.message);
      setSelectedPendingToRemove(new Set());
      setConfirmBulkRemove(false);
      if (res.run) {
        queryClient.setQueryData(['monitoring', 'run-detail', res.run_id], res.run);
      } else {
        queryClient.invalidateQueries({ queryKey: ['monitoring', 'run-detail', res.run_id] });
      }
    },
    onError: (err: any) => {
      setQueueMessage(err?.message || 'Failed to remove pending table(s).');
      setConfirmBulkRemove(false);
    },
  });

  const cancelTableMutation = useMutation({
    mutationFn: (tableId?: number | string) => monitoringApi.cancelCurrentTable(activeRunId!, tableId),
    onSuccess: (res) => {
      setQueueMessage(res.message);
      if (res.run) {
        queryClient.setQueryData(['monitoring', 'run-detail', res.run_id], res.run);
      } else {
        queryClient.invalidateQueries({ queryKey: ['monitoring', 'run-detail', res.run_id] });
      }
    },
    onError: (err: any) => {
      setQueueMessage(err?.message || 'Failed to cancel current table.');
    },
  });

  const handleToggleSelect = (id: number) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const handleSelectAllFiltered = () => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      filteredTables.forEach((t) => next.add(t.id));
      return next;
    });
  };

  const handleClearSelection = () => setSelectedIds(new Set());

  const handleCloseOrBack = () => {
    if (window.opener && !window.opener.closed) {
      window.close();
      return;
    }
    navigate('/tables');
  };

  const handleRetryFailedTable = async (item: TableRunResultItem) => {
    const key = String(item.table_id ?? item.table_number);
    try {
      setRetryingKey(key);
      await tablesApi.checkTableNow(item.table_number);
      await refetchDetail();
    } finally {
      setRetryingKey(null);
    }
  };

  const handleOpenSource = async (item: TableRunResultItem) => {
    const key = String(item.table_id ?? item.table_number);
    setSourceUrlError(null);

    const briefMatch = allTables.find((t) =>
      item.table_id ? t.id === item.table_id : t.table_number === item.table_number
    );
    const hasBriefUrl = Boolean(
      briefMatch &&
        (briefMatch.website_url?.trim() ||
          briefMatch.monitoring_endpoint_url?.trim() ||
          briefMatch.source_url?.trim())
    );

    if (briefMatch && hasBriefUrl) {
      const resolved = resolveConfiguredSourceUrl(briefMatch, item.table_number);
      if (!resolved.ok) {
        setSourceUrlError(resolved.reason);
        return;
      }
      window.open(resolved.url, '_blank', 'noopener,noreferrer');
      return;
    }

    try {
      setOpenSourceLoadingKey(key);
      const loaded = item.table_id
        ? await tablesApi.getTableById(item.table_id)
        : await tablesApi.getTable(item.table_number);
      const resolved = resolveConfiguredSourceUrl(loaded, item.table_number);
      if (!resolved.ok) {
        setSourceUrlError(resolved.reason);
        return;
      }
      window.open(resolved.url, '_blank', 'noopener,noreferrer');
    } catch (err: any) {
      setSourceUrlError(
        err?.message || `Failed to load configured source URL for Table ${item.table_number}.`
      );
    } finally {
      setOpenSourceLoadingKey(null);
    }
  };

  const handleOpenValidationDetails = async (item: TableRunResultItem) => {
    const rid = runDetail?.run_id || activeRunId || 'latest';
    setValidationModalTable(item.table_number);
    setValidationEvidence(null);
    setValidationError(null);
    setValidationLoading(true);
    try {
      const ev = await monitoringApi.getValidationEvidence(rid, item.table_number);
      setValidationEvidence(ev);
    } catch (err: any) {
      setValidationError(err?.message || `No validation evidence available for Table ${item.table_number}.`);
    } finally {
      setValidationLoading(false);
    }
  };

  const handleInspectTable = async (item: TableRunResultItem) => {
    const key = String(item.table_id ?? item.table_number);
    setInspectError(null);
    try {
      setInspectLoadingKey(key);
      const loaded = item.table_id
        ? await tablesApi.getTableById(item.table_id)
        : await tablesApi.getTable(item.table_number);
      setInspectingTable(loaded);
    } catch (err: any) {
      setInspectError(err?.message || `Failed to load configuration for Table ${item.table_number}.`);
    } finally {
      setInspectLoadingKey(null);
    }
  };

  // Stage 2 computed counts & filtered rows
  const liveRows = runDetail?.results ?? [];
  const computedCounts = useMemo(() => {
    let processing = 0;
    let normalPending = 0;
    let deferred = 0;
    let newData = 0;
    let noNewData = 0;
    let failed = 0;
    let skipped = 0;
    let notStarted = 0;
    for (const r of liveRows) {
      const cat = getRowCategory(r);
      const rawSt = (r.status || '').toUpperCase();
      if (cat === 'PROCESSING') processing++;
      else if (cat === 'DEFERRED') deferred++;
      else if (cat === 'NEW_DATA') newData++;
      else if (cat === 'NO_NEW_DATA') noNewData++;
      else if (cat === 'FAILED') failed++;
      else if (cat === 'SKIPPED') skipped++;
      else {
        notStarted++;
        if (rawSt === 'PENDING') normalPending++;
      }
    }
    const total = runDetail?.total_configured_tables ?? runDetail?.selected_count ?? liveRows.length;
    const completed =
      runDetail && runDetail.status !== 'RUNNING' && runDetail.status !== 'WAITING' && runDetail.status !== 'STALLED'
        ? (runDetail.new_data_detected_count ?? newData) +
          (runDetail.no_new_data_count ?? noNewData) +
          (runDetail.failed_checks_count ?? failed)
        : newData + noNewData + failed;
    const remaining = Math.max(0, total - completed - (runDetail?.skipped_count ?? skipped));
    return {
      total,
      completed,
      remaining,
      processing,
      normalPending: runDetail?.normal_pending_count ?? normalPending,
      deferred: runDetail?.deferred_count ?? deferred,
      newData: runDetail?.new_data_detected_count ?? newData,
      noNewData: runDetail?.no_new_data_count ?? noNewData,
      failed: runDetail?.failed_checks_count ?? failed,
      skipped: runDetail?.skipped_count ?? skipped,
      notStarted: notStarted + processing + deferred,
    };
  }, [runDetail, liveRows]);

  const includedTableIdSet = useMemo(() => {
    const s = new Set<number>();
    const nums = new Set<string>();
    for (const r of liveRows) {
      if (r.table_id != null) s.add(r.table_id);
      if (r.table_number) nums.add(r.table_number);
    }
    return { ids: s, nums };
  }, [liveRows]);

  const addModalTables = useMemo(() => {
    const q = addSearchQuery.trim().toLowerCase();
    if (!q) return allTables;
    return allTables.filter((t) => {
      return (
        t.table_number.toLowerCase().includes(q) ||
        (t.table_name || '').toLowerCase().includes(q) ||
        (t.organization || '').toLowerCase().includes(q)
      );
    });
  }, [allTables, addSearchQuery]);

  const filteredLiveRows = useMemo(() => {
    const q = resultFilter.trim().toLowerCase();
    return liveRows.filter((r) => {
      const cat = getRowCategory(r);
      if (statusFilter !== 'ALL' && cat !== statusFilter) return false;
      if (!q) return true;
      return (
        r.table_number.toLowerCase().includes(q) ||
        (r.table_name || '').toLowerCase().includes(q) ||
        (r.selected_publication || '').toLowerCase().includes(q) ||
        (r.organization || '').toLowerCase().includes(q)
      );
    });
  }, [liveRows, resultFilter, statusFilter]);

  const isActiveRun =
    runDetail?.status === 'RUNNING' ||
    runDetail?.status === 'WAITING' ||
    runDetail?.status === 'STALLED' ||
    runDetail?.status === 'CANCELLING';
  const progressPct =
    computedCounts.total > 0
      ? Math.min(100, Math.round((computedCounts.completed / computedCounts.total) * 100))
      : 0;

  return (
    <div className="flex-1 pb-12">
      <Header
        title="Run Monitoring"
        subtitle={
          activeRunId
            ? 'Live background monitoring progress and table-wise execution results'
            : 'Select tables and launch a background monitoring run'
        }
        actions={
          <div className="flex items-center gap-2">
            {activeRunId && (
              <button
                type="button"
                onClick={() => navigate('/monitoring/run')}
                className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50 transition"
              >
                <Play className="h-3.5 w-3.5 text-blue-600" />
                <span>New Monitoring Run</span>
              </button>
            )}
            <button
              type="button"
              onClick={() => navigate('/tables')}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50 transition"
            >
              <ArrowLeft className="h-3.5 w-3.5" />
              <span>HBS Tables</span>
            </button>
          </div>
        }
      />

      <div className="p-8 max-w-7xl mx-auto space-y-6">
        {/* Error / Conflict Banner */}
        {startError && (
          <div
            role="alert"
            className="rounded-xl border border-rose-300 bg-rose-50 p-4 text-xs text-rose-900 flex flex-col sm:flex-row sm:items-center justify-between gap-3"
          >
            <div className="flex items-start gap-2.5">
              <AlertCircle className="h-4 w-4 text-rose-600 flex-shrink-0 mt-0.5" />
              <div>
                <strong className="font-semibold">Monitoring Error:</strong> {startError.message}
              </div>
            </div>
            {startError.activeRunId && (
              <button
                type="button"
                onClick={() => {
                  setStartError(null);
                  navigate(`/monitoring/run/${encodeURIComponent(startError.activeRunId!)}`);
                }}
                className="rounded-lg bg-blue-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-blue-700 transition flex-shrink-0"
              >
                Open Active Run ({startError.activeRunId})
              </button>
            )}
          </div>
        )}

        {/* Active run banner on Stage 1 */}
        {!activeRunId && activeBackendRun?.run_id && (
          <div className="rounded-xl border border-blue-200 bg-blue-50 p-4 text-xs text-blue-900 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
            <div className="flex items-center gap-2.5">
              <Activity className="h-4 w-4 text-blue-600 animate-spin flex-shrink-0" />
              <span>
                A monitoring run (<strong>{activeBackendRun.run_id}</strong>) is currently active in the background (
                {activeBackendRun.evaluated_count} / {activeBackendRun.total_configured_tables} completed).
              </span>
            </div>
            <button
              type="button"
              onClick={() => navigate(`/monitoring/run/${encodeURIComponent(activeBackendRun.run_id!)}`)}
              className="rounded-lg bg-blue-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-blue-700 transition flex-shrink-0"
            >
              View Live Progress
            </button>
          </div>
        )}

        {/* ══════════════════════════════════════════════════════════════════ */}
        {/* STAGE 1: TABLE SELECTION PAGE                                    */}
        {/* ══════════════════════════════════════════════════════════════════ */}
        {!activeRunId ? (
          <div className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm space-y-5">
            <div>
              <label className="block text-xs font-bold text-slate-800 mb-2">Monitoring Scope:</label>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <label
                  className={`flex items-start gap-3 rounded-xl border p-3.5 cursor-pointer transition ${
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
                    <div className="font-semibold text-xs text-slate-900">Check Selected Tables</div>
                    <div className="text-[11px] text-slate-500 mt-0.5">
                      Monitor only explicitly chosen tables.
                    </div>
                  </div>
                </label>

                <label
                  className={`flex items-start gap-3 rounded-xl border p-3.5 cursor-pointer transition ${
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
                    <div className="font-semibold text-xs text-slate-900">Check All Tables</div>
                    <div className="text-[11px] text-slate-500 mt-0.5">
                      Run monitoring for all eligible/active tables.
                    </div>
                  </div>
                </label>
              </div>
            </div>

            {scope === 'selected' && (
              <div className="space-y-3">
                <div className="flex flex-col sm:flex-row gap-2">
                  <div className="relative flex-1">
                    <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-slate-400" />
                    <input
                      type="text"
                      value={searchQuery}
                      onChange={(e) => setSearchQuery(e.target.value)}
                      placeholder="Search tables (e.g. 001, population, MOSPI)..."
                      className="w-full rounded-lg border border-slate-300 bg-slate-50/50 pl-9 pr-8 py-2 text-xs text-slate-900 placeholder:text-slate-400 focus:border-blue-500 focus:bg-white focus:outline-none"
                    />
                    {searchQuery && (
                      <button
                        type="button"
                        onClick={() => setSearchQuery('')}
                        aria-label="Clear table search"
                        className="absolute right-2.5 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600"
                      >
                        <X className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </div>

                  <div className="flex items-center rounded-lg border border-slate-200 bg-slate-100 p-0.5 text-xs font-semibold">
                    {(['all', 'visible', 'hidden'] as const).map((tab) => (
                      <button
                        key={tab}
                        type="button"
                        onClick={() => setVisibilityTab(tab)}
                        className={`px-3 py-1.5 rounded-md capitalize transition flex items-center gap-1 ${
                          visibilityTab === tab
                            ? 'bg-white text-slate-900 shadow-xs font-bold'
                            : 'text-slate-600 hover:text-slate-900'
                        }`}
                      >
                        {tab === 'hidden' && <EyeOff className="h-3 w-3" />}
                        <span>{tab}</span>
                      </button>
                    ))}
                  </div>
                </div>

                <div className="flex items-center justify-between text-xs pt-1">
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={handleSelectAllFiltered}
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
                  <div className="font-semibold text-slate-700 text-xs" data-testid="stage1-selected-count">
                    Selected: <span className="font-bold text-blue-600">{selectedIds.size}</span> tables
                  </div>
                </div>

                {selectedTableItems.length > 0 && (
                  <div className="rounded-lg border border-slate-200 bg-slate-50/80 p-2 max-h-24 overflow-y-auto flex flex-wrap gap-1.5">
                    {selectedTableItems.map((table) => (
                      <span
                        key={table.id}
                        className="inline-flex items-center gap-1 rounded-md border border-blue-200 bg-blue-100/70 px-2 py-0.5 text-[11px] font-medium text-blue-900"
                      >
                        Table {table.table_number}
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

                <div className="max-h-96 overflow-y-auto rounded-lg border border-slate-200 divide-y divide-slate-100 bg-white">
                  {isLoadingTables ? (
                    <div className="p-8 text-center text-xs text-slate-500">
                      <Loader2 className="h-4 w-4 animate-spin mx-auto mb-1 text-slate-400" />
                      Loading tables catalog...
                    </div>
                  ) : filteredTables.length === 0 ? (
                    <div className="p-8 text-center text-xs text-slate-500">
                      No tables match the current search or visibility filter.
                    </div>
                  ) : (
                    filteredTables.map((table) => {
                      const isSelected = selectedIds.has(table.id);
                      return (
                        <label
                          key={table.id}
                          className={`flex items-center justify-between gap-3 px-4 py-2.5 cursor-pointer text-xs hover:bg-slate-50 transition ${
                            isSelected ? 'bg-blue-50/50 border-l-2 border-l-blue-600' : ''
                          }`}
                        >
                          <div className="flex items-center gap-3 min-w-0">
                            <input
                              type="checkbox"
                              checked={isSelected}
                              onChange={() => handleToggleSelect(table.id)}
                              className="h-4 w-4 rounded text-blue-600 focus:ring-blue-500 border-slate-300"
                            />
                            <span className="font-semibold text-slate-900 flex-shrink-0">
                              Table {table.table_number}
                            </span>
                            <span className="text-slate-700 truncate">{table.table_name}</span>
                          </div>
                          <div className="flex items-center gap-1.5 flex-shrink-0">
                            {table.is_hidden && (
                              <span className="rounded bg-slate-200 px-1.5 py-0.5 text-[10px] font-bold text-slate-700">
                                HIDDEN
                              </span>
                            )}
                            {table.organization && (
                              <span className="rounded bg-slate-100 px-2 py-0.5 text-[11px] text-slate-600">
                                {table.organization}
                              </span>
                            )}
                          </div>
                        </label>
                      );
                    })
                  )}
                </div>

                {selectedIds.size === 0 && (
                  <div className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900 flex items-center gap-2">
                    <AlertTriangle className="h-4 w-4 text-amber-600 flex-shrink-0" />
                    <span>Please select at least one table to run monitoring.</span>
                  </div>
                )}
              </div>
            )}

            <div className="flex items-center justify-end gap-2 pt-3 border-t border-slate-100">
              <button
                type="button"
                onClick={handleCloseOrBack}
                className="rounded-lg border border-slate-300 bg-white px-4 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50 transition"
              >
                Cancel / Close
              </button>
              <button
                type="button"
                onClick={() => startMutation.mutate()}
                disabled={startMutation.isPending || (scope === 'selected' && selectedIds.size === 0)}
                className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-4 py-2 text-xs font-semibold text-white shadow-sm hover:bg-blue-700 disabled:opacity-50 transition"
              >
                {startMutation.isPending ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Play className="h-3.5 w-3.5 fill-current" />
                )}
                <span>
                  {scope === 'all'
                    ? 'Run Monitoring (All Active)'
                    : `Run Monitoring (${selectedIds.size} Selected)`}
                </span>
              </button>
            </div>
          </div>
        ) : isLoadingDetail ? (
          <LoadingSkeleton rows={8} />
        ) : isDetailError ? (
          <ErrorBanner message={(detailErrorObj as any)?.message} onRetry={() => refetchDetail()} />
        ) : runDetail ? (
          /* ══════════════════════════════════════════════════════════════════ */
          /* STAGE 2: LIVE MONITORING PROGRESS & TABLE-WISE RESULTS           */
          /* ══════════════════════════════════════════════════════════════════ */
          <div className="space-y-5">
            {runDetail.status === 'CANCELLED' ? (
              <div
                data-testid="run-cancelled-confirmation"
                className="rounded-xl border border-amber-300 bg-amber-50 p-3.5 text-xs text-amber-900 flex items-center gap-2"
              >
                <CheckCircle2 className="h-4 w-4 text-amber-700 flex-shrink-0" />
                <span>
                  <strong className="font-semibold">Monitoring Run Cancelled:</strong> Execution stopped. Completed and failed table results have been preserved, and remaining tables were not started.
                </span>
              </div>
            ) : (cancelMessage || (isActiveRun && (runDetail.cancel_requested || runDetail.status === 'CANCELLING'))) ? (
              <div className="rounded-xl border border-amber-300 bg-amber-50 p-3.5 text-xs text-amber-900 flex items-center gap-2">
                <Loader2 className="h-4 w-4 text-amber-700 animate-spin flex-shrink-0" />
                <span>
                  <strong className="font-semibold">Cancelling...</strong>{' '}
                  {cancelMessage || 'Stopping active table check and skipping remaining tables.'}
                </span>
              </div>
            ) : null}

            {queueMessage && (
              <div
                data-testid="queue-feedback-banner"
                className="rounded-xl border border-blue-200 bg-blue-50 px-3.5 py-2.5 text-xs text-blue-900 flex items-center justify-between gap-2"
              >
                <span>{queueMessage}</span>
                <button
                  type="button"
                  onClick={() => setQueueMessage(null)}
                  className="text-blue-700 hover:text-blue-900 font-semibold"
                >
                  Dismiss
                </button>
              </div>
            )}

            {inspectError && (
              <div
                role="alert"
                className="rounded-xl border border-rose-300 bg-rose-50 p-3.5 text-xs text-rose-900"
              >
                <strong className="font-semibold">Inspect Error:</strong> {inspectError}
              </div>
            )}

            {sourceUrlError && (
              <div
                role="alert"
                className="rounded-xl border border-amber-300 bg-amber-50 p-3.5 text-xs text-amber-900 flex items-center justify-between gap-2"
              >
                <div>
                  <strong className="font-semibold">Source URL Error:</strong> {sourceUrlError}
                </div>
                <button
                  type="button"
                  onClick={() => setSourceUrlError(null)}
                  className="text-amber-800 hover:text-amber-950 font-semibold"
                >
                  Dismiss
                </button>
              </div>
            )}

            {/* Top Run Header, Progress Bar, Currently Processing, Cancel Button */}
            <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm space-y-4">
              <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-3">
                <div className="space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span
                      data-testid="live-run-status"
                      className={`rounded-md px-2.5 py-0.5 text-xs font-bold ${
                        runDetail.status === 'COMPLETED'
                          ? 'bg-emerald-100 text-emerald-800'
                          : runDetail.status === 'CANCELLED'
                          ? 'bg-amber-100 text-amber-800'
                          : runDetail.status === 'FAILED'
                          ? 'bg-rose-100 text-rose-800'
                          : 'bg-blue-100 text-blue-800'
                      }`}
                    >
                      {runDetail.status || 'RUNNING'}
                    </span>
                    <span className="font-mono text-xs font-semibold text-slate-700 bg-slate-100 px-2.5 py-0.5 rounded-md">
                      Run ID: {runDetail.run_id}
                    </span>
                    <span className="text-xs font-bold text-slate-800" data-testid="overall-progress-ratio">
                      Overall Progress: {computedCounts.completed} / {computedCounts.total}
                    </span>
                  </div>
                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-slate-500">
                    <span>Started: {formatTs(runDetail.started_at)}</span>
                    {runDetail.completed_at && <span>Completed: {formatTs(runDetail.completed_at)}</span>}
                    <span data-testid="run-elapsed-time">
                      Elapsed: {formatDuration(runDetail.elapsed_seconds ?? runDetail.duration_seconds)}
                    </span>
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  {runDetail.status === 'RUNNING' && !runDetail.cancel_requested && (
                    <button
                      type="button"
                      data-testid="add-tables-btn"
                      onClick={() => {
                        setAddSearchQuery('');
                        setAddSelectedIds(new Set());
                        setShowAddTablesModal(true);
                      }}
                      className="inline-flex items-center gap-1.5 rounded-lg border border-blue-300 bg-blue-50 px-3.5 py-1.5 text-xs font-semibold text-blue-800 hover:bg-blue-100 transition"
                    >
                      <Plus className="h-3.5 w-3.5" />
                      <span>Add Tables</span>
                    </button>
                  )}
                  {isActiveRun && (
                    confirmingCancel ? (
                      <div className="flex items-center gap-2 rounded-lg border border-rose-300 bg-rose-50 px-3 py-1.5 text-xs">
                        <span className="font-semibold text-rose-900">Stop remaining checks?</span>
                        <button
                          type="button"
                          disabled={cancelMutation.isPending || Boolean(runDetail.cancel_requested)}
                          onClick={() => cancelMutation.mutate(runDetail.run_id!)}
                          className="rounded bg-rose-600 px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-rose-700 disabled:opacity-50"
                        >
                          Confirm Cancel
                        </button>
                        <button
                          type="button"
                          onClick={() => setConfirmingCancel(false)}
                          className="rounded border border-slate-300 bg-white px-2.5 py-1 text-[11px] font-semibold text-slate-700"
                        >
                          Keep Running
                        </button>
                      </div>
                    ) : (
                      <button
                        type="button"
                        disabled={cancelMutation.isPending || Boolean(runDetail.cancel_requested)}
                        onClick={() => setConfirmingCancel(true)}
                        className="inline-flex items-center gap-1.5 rounded-lg border border-rose-300 bg-white px-3.5 py-1.5 text-xs font-semibold text-rose-700 hover:bg-rose-50 disabled:opacity-50 transition"
                      >
                        <X className="h-3.5 w-3.5" />
                        <span>{runDetail.cancel_requested ? 'Cancelling...' : 'Cancel Monitoring'}</span>
                      </button>
                    )
                  )}

                  {runsListData?.items && runsListData.items.length > 0 && (
                    <select
                      aria-label="Switch Monitoring Run"
                      value={runDetail.run_id || ''}
                      onChange={(e) => navigate(`/monitoring/run/${encodeURIComponent(e.target.value)}`)}
                      className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-800"
                    >
                      {runsListData.items.map((r) => (
                        <option key={r.run_id} value={r.run_id}>
                          {r.run_id} ({r.status})
                        </option>
                      ))}
                    </select>
                  )}
                </div>
              </div>

              {/* Real Progress Bar */}
              <div className="space-y-1.5">
                <div className="w-full h-2.5 rounded-full bg-slate-100 overflow-hidden">
                  <div
                    className={`h-full transition-all duration-300 ${
                      runDetail.status === 'CANCELLED'
                        ? 'bg-amber-500'
                        : runDetail.status === 'FAILED'
                        ? 'bg-rose-500'
                        : 'bg-blue-600'
                    }`}
                    style={{ width: `${progressPct}%` }}
                  />
                </div>
              </div>

              {runDetail.status === 'STALLED' && runDetail.stalled_reason && (
                <div
                  role="alert"
                  className="rounded-lg border border-rose-300 bg-rose-50 px-4 py-3 text-xs text-rose-900 flex items-start gap-2"
                >
                  <AlertCircle className="h-4 w-4 text-rose-600 flex-shrink-0 mt-0.5" />
                  <div>
                    <strong className="font-semibold">Run Stalled:</strong> {runDetail.stalled_reason}
                  </div>
                </div>
              )}

              {/* Currently Processing Banner */}
              {isActiveRun && (
                <div
                  data-testid="currently-processing-banner"
                  className="rounded-lg border border-blue-200 bg-blue-50/80 px-4 py-3 text-xs flex flex-col sm:flex-row sm:items-center justify-between gap-2"
                >
                  <div className="flex items-center gap-2.5 text-blue-950">
                    <Loader2 className="h-4 w-4 text-blue-600 animate-spin flex-shrink-0" />
                    <div className="space-y-0.5">
                      <div>
                        <span className="font-semibold">Currently Processing: </span>
                        {runDetail.current_table_number ? (
                          <strong>
                            Table {runDetail.current_table_number}
                            {runDetail.current_organization ? ` – ${runDetail.current_organization}` : ''}
                            {runDetail.current_table_name ? ` (${runDetail.current_table_name})` : ''}
                          </strong>
                        ) : (
                          <span>Initializing next table check...</span>
                        )}
                      </div>
                      <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[11px] text-blue-800">
                        {runDetail.current_queue_stage && (
                          <span data-testid="active-queue-stage">
                            Pass: <strong>{runDetail.current_queue_stage === 'FINAL_PASS' ? 'Final Pass (Deferred)' : 'First Pass'}</strong>
                          </span>
                        )}
                        {runDetail.current_operation && <span>Operation: <strong>{runDetail.current_operation}</strong></span>}
                        {runDetail.current_estimated_remaining_seconds !== null && runDetail.current_estimated_remaining_seconds !== undefined && (
                          <span data-testid="active-estimated-remaining">
                            Est. remaining: <strong>~{formatMmSs(runDetail.current_estimated_remaining_seconds)}</strong>
                          </span>
                        )}
                        {runDetail.last_heartbeat_at && <span>Heartbeat: <strong>{formatTs(runDetail.last_heartbeat_at)}</strong></span>}
                        {runDetail.elapsed_seconds !== null && runDetail.elapsed_seconds !== undefined && (
                          <span>Elapsed: <strong>{formatDuration(runDetail.elapsed_seconds)}</strong></span>
                        )}
                      </div>
                    </div>
                  </div>
                  <div className="flex items-center gap-2 self-start sm:self-center">
                    {runDetail.current_stage && (
                      <span className="rounded bg-white border border-blue-200 px-2 py-0.5 font-mono text-[11px] font-semibold text-blue-800">
                        {runDetail.current_stage}
                      </span>
                    )}
                    {(runDetail.status === 'RUNNING' || runDetail.status === 'WAITING' || runDetail.status === 'STALLED') && !runDetail.cancel_requested && runDetail.current_table_number && (
                      <button
                        type="button"
                        data-testid="cancel-current-table-btn"
                        disabled={cancelTableMutation.isPending}
                        onClick={() => cancelTableMutation.mutate(runDetail.current_table_number || undefined)}
                        className="inline-flex items-center gap-1 rounded border border-amber-300 bg-white px-2.5 py-1 text-[11px] font-semibold text-amber-800 hover:bg-amber-50 disabled:opacity-50"
                      >
                        <SkipForward className="h-3 w-3" />
                        <span>Skip Active Table</span>
                      </button>
                    )}
                  </div>
                </div>
              )}

              {/* Live Queue & Outcome Count Cards */}
              <div className="grid grid-cols-2 sm:grid-cols-5 gap-2.5 text-center text-xs">
                <div className="rounded-lg border border-slate-200 bg-white p-2.5">
                  <div className="text-[11px] font-semibold text-slate-500">Normal Pending</div>
                  <div className="text-lg font-bold text-slate-900" data-testid="count-normal-pending">
                    {computedCounts.normalPending}
                  </div>
                </div>
                <div className="rounded-lg border border-amber-200 bg-amber-50/70 p-2.5">
                  <div className="text-[11px] font-semibold text-amber-800">Deferred</div>
                  <div className="text-lg font-bold text-amber-900" data-testid="count-deferred">
                    {computedCounts.deferred}
                  </div>
                </div>
                <div className="rounded-lg border border-emerald-200 bg-emerald-50/70 p-2.5">
                  <div className="text-[11px] font-semibold text-emerald-700">Completed</div>
                  <div className="text-lg font-bold text-emerald-900" data-testid="count-completed">
                    {computedCounts.completed}
                  </div>
                </div>
                <div className="rounded-lg border border-rose-200 bg-rose-50/70 p-2.5">
                  <div className="text-[11px] font-semibold text-rose-700">Failed</div>
                  <div className="text-lg font-bold text-rose-900" data-testid="count-failed">
                    {computedCounts.failed}
                  </div>
                </div>
                <div className="rounded-lg border border-slate-200 bg-slate-50 p-2.5">
                  <div className="text-[11px] font-semibold text-slate-600">Skipped</div>
                  <div className="text-lg font-bold text-slate-900" data-testid="count-skipped">
                    {computedCounts.skipped}
                  </div>
                </div>
              </div>
            </div>

            {/* Live Table-Wise Progress & Results List */}
            <div className="rounded-xl border border-slate-200 bg-white shadow-sm overflow-hidden">
              <div className="px-5 py-3.5 border-b border-slate-200 bg-slate-50/70 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                <div className="relative flex-1 max-w-sm">
                  <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-slate-400" />
                  <input
                    type="text"
                    value={resultFilter}
                    onChange={(e) => setResultFilter(e.target.value)}
                    placeholder="Filter table-wise results..."
                    className="w-full rounded-lg border border-slate-300 bg-white pl-8 pr-7 py-1.5 text-xs text-slate-900 placeholder:text-slate-400 focus:border-blue-500 focus:outline-none"
                  />
                </div>

                <div className="flex flex-wrap items-center gap-1 text-[11px] font-semibold">
                  {selectedPendingToRemove.size > 0 && isActiveRun && (
                    confirmBulkRemove ? (
                      <div className="flex items-center gap-1.5 mr-2 rounded-md border border-rose-300 bg-rose-50 px-2 py-1">
                        <span className="text-rose-800">Remove {selectedPendingToRemove.size} pending?</span>
                        <button
                          type="button"
                          onClick={() => removeTablesMutation.mutate(Array.from(selectedPendingToRemove))}
                          disabled={removeTablesMutation.isPending}
                          className="rounded bg-rose-600 px-2 py-0.5 text-white hover:bg-rose-700"
                        >
                          Confirm
                        </button>
                        <button
                          type="button"
                          onClick={() => setConfirmBulkRemove(false)}
                          className="rounded border border-slate-300 bg-white px-2 py-0.5 text-slate-700"
                        >
                          Cancel
                        </button>
                      </div>
                    ) : (
                      <button
                        type="button"
                        onClick={() => setConfirmBulkRemove(true)}
                        className="mr-2 inline-flex items-center gap-1 rounded-md border border-rose-300 bg-rose-50 px-2.5 py-1 text-rose-700 hover:bg-rose-100"
                      >
                        <Trash2 className="h-3 w-3" />
                        <span>Remove Selected ({selectedPendingToRemove.size})</span>
                      </button>
                    )
                  )}
                  {(
                    [
                      { id: 'ALL', label: `All (${liveRows.length})` },
                      { id: 'PROCESSING', label: 'Processing' },
                      ...(computedCounts.deferred > 0 ? [{ id: 'DEFERRED' as const, label: `Deferred (${computedCounts.deferred})` }] : []),
                      { id: 'NEW_DATA', label: `New Data (${computedCounts.newData})` },
                      { id: 'NO_NEW_DATA', label: `No New Data (${computedCounts.noNewData})` },
                      { id: 'FAILED', label: `Failed (${computedCounts.failed})` },
                      ...(computedCounts.skipped > 0 ? [{ id: 'SKIPPED' as const, label: `Skipped (${computedCounts.skipped})` }] : []),
                      { id: 'NOT_STARTED', label: `Not Started (${computedCounts.notStarted})` },
                    ] as const
                  ).map((tab) => (
                    <button
                      key={tab.id}
                      type="button"
                      onClick={() => setStatusFilter(tab.id)}
                      className={`px-2.5 py-1 rounded-md border transition ${
                        statusFilter === tab.id
                          ? 'border-blue-500 bg-blue-50 text-blue-800'
                          : 'border-slate-200 bg-white text-slate-600 hover:bg-slate-50'
                      }`}
                    >
                      {tab.label}
                    </button>
                  ))}
                </div>
              </div>

              <div className="divide-y divide-slate-100 max-h-[36rem] overflow-y-auto">
                {filteredLiveRows.length === 0 ? (
                  <div className="p-8 text-center text-xs text-slate-500">
                    No tables match the current filter.
                  </div>
                ) : (
                  filteredLiveRows.map((row, idx) => {
                    const cat = getRowCategory(row);
                    const isProc = cat === 'PROCESSING';
                    const isPending = (row.status || '').toUpperCase() === 'PENDING';
                    const rowKey = String(row.table_id ?? row.table_number);
                    const rowIdOrNum = row.table_id ?? row.table_number;
                    return (
                      <div
                        key={`${row.table_number}-${idx}`}
                        data-testid={`table-progress-row-${row.table_number}`}
                        className={`px-5 py-3.5 text-xs flex flex-col sm:flex-row sm:items-center justify-between gap-3 transition ${
                          isProc ? 'bg-blue-50/70 border-l-4 border-l-blue-600' : 'hover:bg-slate-50/60'
                        }`}
                      >
                        <div className="space-y-1 min-w-0">
                          <div className="flex flex-wrap items-center gap-2">
                            {isPending && isActiveRun && (
                              <input
                                type="checkbox"
                                aria-label={`Select pending Table ${row.table_number}`}
                                checked={selectedPendingToRemove.has(rowIdOrNum)}
                                onChange={() => {
                                  setSelectedPendingToRemove((prev) => {
                                    const next = new Set(prev);
                                    if (next.has(rowIdOrNum)) next.delete(rowIdOrNum);
                                    else next.add(rowIdOrNum);
                                    return next;
                                  });
                                }}
                                className="h-3.5 w-3.5 rounded border-slate-300 text-blue-600"
                              />
                            )}
                            <span className="font-bold text-slate-900">Table {row.table_number}</span>
                            {cat === 'PROCESSING' && (
                              <span
                                data-testid={`processing-stage-badge-${row.table_number}`}
                                className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[10px] font-bold text-white ${
                                  row.is_stalled ? 'bg-rose-600' : 'bg-blue-600'
                                }`}
                              >
                                <Loader2 className="h-3 w-3 animate-spin" />
                                {row.is_stalled
                                  ? 'STALLED'
                                  : row.queue_stage === 'FINAL_PASS'
                                  ? 'FINAL PASS'
                                  : 'FIRST PASS'}
                              </span>
                            )}
                            {cat === 'DEFERRED' && (
                              <span className="inline-flex items-center gap-1 rounded bg-amber-100 px-2 py-0.5 text-[10px] font-bold text-amber-800 border border-amber-300">
                                <Clock className="h-3 w-3" />
                                DEFERRED (Final Pass)
                              </span>
                            )}
                            {cat === 'NEW_DATA' && (
                              <span className="inline-flex items-center gap-1 rounded bg-blue-100 px-2 py-0.5 text-[10px] font-bold text-blue-800">
                                <Sparkles className="h-3 w-3" />
                                NEW DATA DETECTED
                              </span>
                            )}
                            {cat === 'NO_NEW_DATA' && (
                              <span className="inline-flex items-center gap-1 rounded bg-emerald-100 px-2 py-0.5 text-[10px] font-bold text-emerald-800">
                                <CheckCircle2 className="h-3 w-3" />
                                {(row.status || '').toUpperCase() === 'BASELINE_ESTABLISHED'
                                  ? 'BASELINE ESTABLISHED'
                                  : 'NO NEW DATA'}
                              </span>
                            )}
                            {cat === 'FAILED' && (
                              <span
                                className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[10px] font-bold ${
                                  (row.status || '').toUpperCase() === 'NEEDS_REVIEW'
                                    ? 'bg-amber-500 text-white'
                                    : 'bg-rose-600 text-white'
                                }`}
                              >
                                <AlertCircle className="h-3 w-3" />
                                {((row.status || '').toUpperCase() === 'TIMED_OUT' || (row.status || '').toUpperCase() === 'TIMEOUT')
                                  ? 'TIMEOUT'
                                  : (row.status || '').toUpperCase() === 'NEEDS_REVIEW'
                                  ? 'NEEDS REVIEW'
                                  : 'FAILED'}
                              </span>
                            )}
                            {cat === 'SKIPPED' && (
                              <span className="inline-flex items-center gap-1 rounded bg-amber-100 px-2 py-0.5 text-[10px] font-bold text-amber-800">
                                <SkipForward className="h-3 w-3" />
                                SKIPPED
                              </span>
                            )}
                            {cat === 'NOT_STARTED' && (
                              <span
                                className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[10px] font-bold ${
                                  row.status === 'CANCELLED'
                                    ? 'bg-amber-100 text-amber-800'
                                    : 'bg-slate-200 text-slate-700'
                                }`}
                              >
                                <MinusCircle className="h-3 w-3" />
                                {row.status === 'CANCELLED'
                                  ? 'CANCELLED'
                                  : row.status === 'NOT_RUN'
                                  ? 'NOT RUN'
                                  : 'NOT STARTED'}
                              </span>
                            )}
                            <span className="font-medium text-slate-800 truncate">
                              {row.selected_publication || row.table_name}
                            </span>
                          </div>

                          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-slate-500">
                            {row.organization && <span>Source: {row.organization}</span>}
                            {row.current_stage && (
                              <span className="font-mono text-[10px] text-slate-600">
                                Stage: {row.current_stage}
                              </span>
                            )}
                            {row.failure_category && (
                              <span className="font-mono text-[10px] text-slate-500">
                                Code: {row.failure_category}
                              </span>
                            )}
                            <span className="inline-flex items-center gap-1">
                              <Clock className="h-3 w-3" />
                              Updated: {formatTs(row.last_progress_at || row.current_checked_at)}
                            </span>
                            {isProc && (() => {
                              const isFinalPass = (row.queue_stage || '').toUpperCase() === 'FINAL_PASS';
                              const startedMs = row.started_at ? Date.parse(row.started_at) : NaN;
                              const liveElapsed = Number.isFinite(startedMs)
                                ? Math.max(0, (nowMs - startedMs) / 1000)
                                : (row.elapsed_seconds ?? 0);
                              if (isFinalPass) {
                                const estRem = row.estimated_remaining_seconds;
                                return (
                                  <span
                                    data-testid={`table-countdown-${row.table_number}`}
                                    className={`font-mono text-[10px] font-semibold px-1.5 py-0.5 rounded ${
                                      row.is_stalled
                                        ? 'bg-rose-100 text-rose-900 border border-rose-300'
                                        : 'bg-blue-100 text-blue-800'
                                    }`}
                                  >
                                    Elapsed: {formatMmSs(liveElapsed)}
                                    {row.is_stalled
                                      ? ' • Stalled (no recent progress)'
                                      : estRem !== null && estRem !== undefined
                                      ? ` • Est. remaining: ~${formatMmSs(estRem)}`
                                      : ' • Adaptive (making progress)'}
                                  </span>
                                );
                              }
                              const timeoutSec = row.timeout_seconds ?? 60;
                              const liveRemaining = Math.max(0, timeoutSec - liveElapsed);
                              const approaching = liveElapsed >= Math.max(15, timeoutSec - 15);
                              return (
                                <span
                                  data-testid={`table-countdown-${row.table_number}`}
                                  className={`font-mono text-[10px] font-semibold px-1.5 py-0.5 rounded ${
                                    approaching ? 'bg-amber-100 text-amber-900 border border-amber-300' : 'bg-blue-100 text-blue-800'
                                  }`}
                                >
                                  {formatMmSs(liveElapsed)} / {formatMmSs(timeoutSec)} (Left: {formatMmSs(liveRemaining)})
                                  {approaching ? ' • Deadline approaching' : ''}
                                </span>
                              );
                            })()}
                            {!isProc && row.elapsed_seconds !== null && row.elapsed_seconds !== undefined && (
                              <span className="font-mono text-[10px] text-slate-600">
                                Elapsed: {formatDuration(row.elapsed_seconds)}
                              </span>
                            )}
                            {row.stage_timings_ms && (
                              <span className="font-mono text-[10px] text-slate-500">
                                Timings: disc {row.stage_timings_ms.discovery_ms ?? 0}ms / val {row.stage_timings_ms.validation_ms ?? 0}ms / total {row.stage_timings_ms.total_ms ?? 0}ms
                              </span>
                            )}
                          </div>

                          {(cat === 'FAILED' || cat === 'DEFERRED') && (row.deferral_reason || row.error_message || row.summary) && (
                            <p className={`text-[11px] font-medium ${cat === 'DEFERRED' ? 'text-amber-800' : 'text-rose-700'}`}>
                              {row.deferral_reason || row.error_message || row.summary}
                            </p>
                          )}
                        </div>

                        <div className="flex items-center gap-2 flex-shrink-0">
                          {isProc && isActiveRun && (
                            <button
                              type="button"
                              data-testid={`skip-table-btn-${row.table_number}`}
                              disabled={cancelTableMutation.isPending || Boolean(row.cancellation_requested)}
                              onClick={() => cancelTableMutation.mutate(row.table_id ?? row.table_number)}
                              className="inline-flex items-center gap-1 rounded-md border border-amber-300 bg-white px-2.5 py-1 text-[11px] font-semibold text-amber-800 hover:bg-amber-50 disabled:opacity-50"
                            >
                              <SkipForward className="h-3 w-3" />
                              <span>{row.cancellation_requested ? 'Skipping...' : 'Skip'}</span>
                            </button>
                          )}
                          {isPending && isActiveRun && !runDetail.cancel_requested && (
                            <button
                              type="button"
                              data-testid={`remove-pending-${row.table_number}`}
                              disabled={removeTablesMutation.isPending}
                              onClick={() => removeTablesMutation.mutate([rowIdOrNum])}
                              className="inline-flex items-center gap-1 rounded-md border border-rose-200 bg-white px-2.5 py-1 text-[11px] font-semibold text-rose-700 hover:bg-rose-50 disabled:opacity-50"
                            >
                              <Trash2 className="h-3 w-3" />
                              <span>Remove</span>
                            </button>
                          )}
                          {cat === 'FAILED' && !isActiveRun && (
                            <button
                              type="button"
                              disabled={Boolean(retryingKey)}
                              onClick={() => handleRetryFailedTable(row)}
                              className="inline-flex items-center gap-1 rounded-md border border-rose-300 bg-white px-2.5 py-1 text-[11px] font-semibold text-rose-700 hover:bg-rose-50 disabled:opacity-50"
                            >
                              <RefreshCw className={`h-3 w-3 ${retryingKey === rowKey ? 'animate-spin' : ''}`} />
                              <span>Retry</span>
                            </button>
                          )}
                          <button
                            type="button"
                            disabled={openSourceLoadingKey === rowKey}
                            onClick={() => handleOpenSource(row)}
                            className="inline-flex items-center gap-1 rounded-md border border-blue-200 bg-white px-2.5 py-1 text-[11px] font-semibold text-blue-700 hover:bg-blue-50 disabled:opacity-50"
                          >
                            {openSourceLoadingKey === rowKey ? (
                              <Loader2 className="h-3 w-3 animate-spin" />
                            ) : (
                              <ExternalLink className="h-3 w-3" />
                            )}
                            <span>Open Source</span>
                          </button>
                          <button
                            type="button"
                            onClick={() => handleOpenValidationDetails(row)}
                            className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-semibold text-slate-700 hover:bg-slate-50"
                          >
                            <ShieldCheck className="h-3 w-3 text-blue-600" />
                            <span>Validation Details</span>
                          </button>
                          <button
                            type="button"
                            disabled={inspectLoadingKey === rowKey}
                            onClick={() => handleInspectTable(row)}
                            className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                          >
                            {inspectLoadingKey === rowKey && (
                              <Loader2 className="h-3 w-3 animate-spin" />
                            )}
                            <span>Table Details</span>
                          </button>
                        </div>
                      </div>
                    );
                  })
                )}
              </div>
            </div>
          </div>
        ) : null}
      </div>

      {/* Add Tables to Active Run Modal */}
      {showAddTablesModal && activeRunId && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="Add Tables to Active Queue"
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4"
        >
          <div className="w-full max-w-2xl rounded-xl border border-slate-200 bg-white shadow-xl overflow-hidden">
            <div className="flex items-center justify-between border-b border-slate-200 px-5 py-3.5">
              <div>
                <h3 className="text-sm font-bold text-slate-900">Add Tables to Active Queue</h3>
                <p className="text-[11px] text-slate-500">
                  Select additional configured HBS tables to append to Run {activeRunId}.
                </p>
              </div>
              <button
                type="button"
                onClick={() => setShowAddTablesModal(false)}
                className="rounded-lg p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="p-4 space-y-3">
              <div className="relative">
                <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-slate-400" />
                <input
                  type="text"
                  value={addSearchQuery}
                  onChange={(e) => setAddSearchQuery(e.target.value)}
                  placeholder="Search configured HBS tables by number, name, or source..."
                  className="w-full rounded-lg border border-slate-300 bg-white pl-8 pr-3 py-1.5 text-xs text-slate-900 focus:border-blue-500 focus:outline-none"
                />
              </div>

              <div className="max-h-72 overflow-y-auto divide-y divide-slate-100 rounded-lg border border-slate-200">
                {addModalTables.map((tbl) => {
                  const alreadyIncluded =
                    includedTableIdSet.ids.has(tbl.id) || includedTableIdSet.nums.has(tbl.table_number);
                  const checked = addSelectedIds.has(tbl.id);
                  return (
                    <label
                      key={tbl.id}
                      className={`flex items-center justify-between gap-3 px-3.5 py-2.5 text-xs ${
                        alreadyIncluded ? 'bg-slate-50 text-slate-400 cursor-not-allowed' : 'hover:bg-blue-50/40 cursor-pointer'
                      }`}
                    >
                      <div className="flex items-center gap-2.5 min-w-0">
                        <input
                          type="checkbox"
                          disabled={alreadyIncluded}
                          checked={checked}
                          onChange={() => {
                            setAddSelectedIds((prev) => {
                              const next = new Set(prev);
                              if (next.has(tbl.id)) next.delete(tbl.id);
                              else next.add(tbl.id);
                              return next;
                            });
                          }}
                          className="h-3.5 w-3.5 rounded border-slate-300 text-blue-600"
                        />
                        <span className="font-bold text-slate-800">Table {tbl.table_number}</span>
                        <span className="truncate text-slate-700">{tbl.table_name}</span>
                      </div>
                      {alreadyIncluded ? (
                        <span className="rounded bg-slate-200 px-2 py-0.5 text-[10px] font-semibold text-slate-600 flex-shrink-0">
                          Already in queue
                        </span>
                      ) : (
                        tbl.organization && (
                          <span className="text-[11px] text-slate-500 flex-shrink-0">{tbl.organization}</span>
                        )
                      )}
                    </label>
                  );
                })}
              </div>
            </div>

            <div className="flex items-center justify-end gap-2 border-t border-slate-200 bg-slate-50 px-5 py-3">
              <button
                type="button"
                onClick={() => setShowAddTablesModal(false)}
                className="rounded-lg border border-slate-300 bg-white px-3.5 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50"
              >
                Cancel
              </button>
              <button
                type="button"
                data-testid="confirm-add-tables-btn"
                disabled={addSelectedIds.size === 0 || addTablesMutation.isPending}
                onClick={() => addTablesMutation.mutate(Array.from(addSelectedIds))}
                className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-blue-700 disabled:opacity-50"
              >
                {addTablesMutation.isPending && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                <span>Add {addSelectedIds.size} Table(s)</span>
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Unified Source Configuration Modal (reused from HBS Tables) */}
      <SourceConfigurationModal
        isOpen={Boolean(inspectingTable)}
        onClose={() => setInspectingTable(null)}
        mode="configure"
        table={inspectingTable}
        briefTables={allTables}
        onSuccess={() => {
          setInspectingTable(null);
          queryClient.invalidateQueries({ queryKey: ['tables'] });
          queryClient.invalidateQueries({ queryKey: ['dashboard'] });
        }}
      />

      <ValidationDetailsModal
        isOpen={Boolean(validationModalTable)}
        onClose={() => setValidationModalTable(null)}
        tableNumber={validationModalTable || ''}
        evidence={validationEvidence}
        isLoading={validationLoading}
        error={validationError}
      />
    </div>
  );
};
