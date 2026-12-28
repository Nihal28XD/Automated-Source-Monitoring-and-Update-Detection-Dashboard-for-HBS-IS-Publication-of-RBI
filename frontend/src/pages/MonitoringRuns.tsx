import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { Activity, ArrowLeft, AlertCircle } from 'lucide-react';
import { Header } from '../components/layout/Header';
import { LoadingSkeleton } from '../components/common/LoadingSkeleton';
import { ErrorBanner } from '../components/common/ErrorBanner';
import { MonitoringRunResultsView } from '../components/monitoring/MonitoringRunResultsView';
import { SourceConfigurationModal } from '../components/tables/SourceConfigurationModal';
import { monitoringApi } from '../api/monitoring';
import { tablesApi } from '../api/tables';
import type { MonitoringRunResponse, TableBrief, TableItem, TableRunResultItem } from '../types';

export const MonitoringRuns: React.FC = () => {
  const { runId } = useParams<{ runId?: string }>();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const isLaunchMode = runId === 'new';
  const launchNonce = searchParams.get('launch') || '';
  const tableIdsParam = searchParams.get('table_ids') || '';
  const forceAllParam = searchParams.get('force_all') === 'true';

  const parsedTableIds = useMemo(() => {
    if (!tableIdsParam.trim()) return [];
    return tableIdsParam
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean)
      .map((s) => (/^\d+$/.test(s) ? Number(s) : s));
  }, [tableIdsParam]);

  const [liveRunResult, setLiveRunResult] = useState<MonitoringRunResponse | null>(null);
  const [launchError, setLaunchError] = useState<string | null>(null);
  const [cancelNotice, setCancelNotice] = useState<string | null>(null);
  const [retryingTableKey, setRetryingTableKey] = useState<string | null>(null);
  const [inspectingTable, setInspectingTable] = useState<TableItem | null>(null);
  const hasTriggeredRef = useRef(false);

  const { data: briefTables = [] as TableBrief[] } = useQuery<TableBrief[]>({
    queryKey: ['tables', 'brief'],
    queryFn: tablesApi.getAllBrief,
  });

  const { data: activeRunFromBackend } = useQuery({
    queryKey: ['monitoring', 'active-run'],
    queryFn: monitoringApi.getActiveRun,
    enabled: !isLaunchMode && !runId,
  });

  const { data: runsListData, isLoading: runsLoading } = useQuery({
    queryKey: ['monitoring', 'runs'],
    queryFn: () => monitoringApi.getRuns(25, 0),
  });

  const resolvedRunId = useMemo(() => {
    if (runId && runId !== 'new') return runId;
    if (!isLaunchMode && activeRunFromBackend?.run_id) {
      return activeRunFromBackend.run_id;
    }
    if (!isLaunchMode && runsListData?.items?.length) {
      return runsListData.items[0].run_id;
    }
    return null;
  }, [runId, isLaunchMode, activeRunFromBackend, runsListData]);

  const {
    data: persistedRunDetail,
    isLoading: detailLoading,
    isError: detailError,
    error: detailErrObj,
    refetch: refetchDetail,
  } = useQuery({
    queryKey: ['monitoring', 'run-detail', resolvedRunId],
    queryFn: () => monitoringApi.getRunDetail(resolvedRunId!),
    enabled: Boolean(resolvedRunId),
    refetchInterval: (query) =>
      query.state.data?.status === 'RUNNING' || query.state.data?.status === 'CANCELLING' ? 1500 : false,
  });

  const cancelMutation = useMutation({
    mutationFn: (targetRunId: string) => monitoringApi.cancelRun(targetRunId),
    onSuccess: (res) => {
      setCancelNotice(res.message);
      queryClient.invalidateQueries({ queryKey: ['monitoring', 'run-detail', res.run_id] });
      queryClient.invalidateQueries({ queryKey: ['monitoring', 'runs'] });
      queryClient.invalidateQueries({ queryKey: ['monitoring', 'active-run'] });
    },
    onError: (err: any) => {
      setLaunchError(err?.message || 'Failed to cancel monitoring run.');
    },
  });

  const runMutation = useMutation({
    mutationFn: () =>
      forceAllParam
        ? monitoringApi.triggerRun({ force_all: true })
        : monitoringApi.triggerRun({ force_all: false, table_ids: parsedTableIds }),
    onSuccess: (res) => {
      setLiveRunResult(res);
      setLaunchError(null);
      queryClient.invalidateQueries({ queryKey: ['monitoring', 'runs'] });
      queryClient.invalidateQueries({ queryKey: ['tables'] });
      queryClient.invalidateQueries({ queryKey: ['dashboard'] });
      if (res.run_id) {
        navigate(`/monitoring-runs/${encodeURIComponent(res.run_id)}`, { replace: true });
      }
    },
    onError: (err: any) => {
      setLaunchError(err?.message || 'Monitoring run failed to start.');
    },
  });

  // Trigger exactly once when opened in new-tab launch mode
  useEffect(() => {
    if (!isLaunchMode) return;
    if (hasTriggeredRef.current) return;
    if (!forceAllParam && parsedTableIds.length === 0) {
      setLaunchError('No tables were selected for this monitoring run.');
      return;
    }

    const storageKey = launchNonce ? `rbi_run_launch_${launchNonce}` : '';
    if (storageKey) {
      try {
        if (sessionStorage.getItem(storageKey)) {
          // Already triggered in this tab session; fall back to latest run view
          navigate('/monitoring-runs', { replace: true });
          return;
        }
        sessionStorage.setItem(storageKey, '1');
      } catch {
        // Ignore sessionStorage restrictions
      }
    }

    hasTriggeredRef.current = true;
    runMutation.mutate();
  }, [isLaunchMode, forceAllParam, parsedTableIds, launchNonce, navigate]);

  const { data: liveActiveRun } = useQuery({
    queryKey: ['monitoring', 'active-run', 'monitoring-runs-tab'],
    queryFn: monitoringApi.getActiveRun,
    refetchInterval: (query) =>
      runMutation.isPending || query.state.data?.status === 'RUNNING' || query.state.data?.status === 'CANCELLING'
        ? 1500
        : false,
  });

  const activeResult = persistedRunDetail || liveRunResult || null;
  const isRunning =
    runMutation.isPending ||
    activeResult?.status === 'RUNNING' ||
    activeResult?.status === 'CANCELLING' ||
    Boolean((liveActiveRun?.status === 'RUNNING' || liveActiveRun?.status === 'CANCELLING') && isLaunchMode);

  const handleRetryFailedTable = async (item: TableRunResultItem) => {
    const key = String(item.table_id ?? item.table_number);
    try {
      setRetryingTableKey(key);
      const res = await tablesApi.checkTableNow(item.table_number);
      queryClient.invalidateQueries({ queryKey: ['tables'] });
      queryClient.invalidateQueries({ queryKey: ['monitoring', 'runs'] });
      if (activeResult && activeResult.results) {
        const updatedResults = activeResult.results.map((r) => {
          if (r.table_number !== item.table_number) return r;
          const isChanged = res.status === 'UPDATED';
          const isFailed = res.status !== 'UPDATED' && res.status !== 'NO_NEW_DATA';
          return {
            ...r,
            status: res.status,
            display_status: isChanged ? 'New Data Detected' : isFailed ? 'FAILED' : 'No New Data',
            change_detected: isChanged,
            error_message: isFailed ? (res.diagnostic_reason || 'Check failed') : undefined,
            summary: isChanged ? 'Data changed' : isFailed ? (res.diagnostic_reason || 'Check failed') : 'No change',
            selected_publication: res.latest_publication_title || r.selected_publication,
            current_checked_at: new Date().toISOString(),
          };
        });
        setLiveRunResult({ ...activeResult, results: updatedResults });
      }
    } catch (err: any) {
      setLaunchError(err?.message || `Retry failed for Table ${item.table_number}.`);
    } finally {
      setRetryingTableKey(null);
    }
  };

  return (
    <div className="flex-1 pb-12">
      <Header
        title="Monitoring Run Results"
        subtitle="Persisted table-wise monitoring outcomes, change detection, and failure diagnostics"
        actions={
          <button
            type="button"
            onClick={() => navigate('/tables')}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3.5 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50 transition"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            <span>Back to HBS Tables</span>
          </button>
        }
      />

      <div className="p-8 max-w-7xl mx-auto space-y-6">
        {launchError && (
          <div
            role="alert"
            className="rounded-xl border border-rose-300 bg-rose-50 p-4 text-xs text-rose-900 flex items-start gap-2.5"
          >
            <AlertCircle className="h-4 w-4 text-rose-600 flex-shrink-0 mt-0.5" />
            <div>
              <strong className="font-semibold">Monitoring Run Error:</strong> {launchError}
            </div>
          </div>
        )}

        {cancelNotice && (
          <div className="rounded-xl border border-amber-300 bg-amber-50 p-4 text-xs text-amber-900">
            <strong className="font-semibold">Cancellation Status:</strong> {cancelNotice}
          </div>
        )}

        {isRunning && (
          <div className="rounded-xl border border-blue-200 bg-blue-50/70 p-5 space-y-2 text-xs">
            <div className="flex items-center justify-between font-bold text-blue-900">
              <span className="inline-flex items-center gap-2">
                <Activity className="h-4 w-4 text-blue-600 animate-spin" />
                <span>Monitoring Run in Progress</span>
              </span>
              {liveActiveRun && (liveActiveRun.total_configured_tables ?? 0) > 0 && (
                <span>
                  {liveActiveRun.successfully_checked_tables ?? 0} / {liveActiveRun.total_configured_tables} checked
                </span>
              )}
            </div>
            <p className="text-blue-800">
              Checking {forceAllParam ? 'all active' : parsedTableIds.length} selected table(s). Results will appear automatically once completed.
            </p>
            {liveActiveRun?.current_table_number && (
                <p className="text-[11px] text-blue-700">
                  Currently evaluating: Table <strong>{liveActiveRun.current_table_number}</strong> —{' '}
                  {liveActiveRun.current_table_name}
                </p>
              )}
          </div>
        )}

        {!isRunning && (runsLoading || detailLoading) ? (
          <LoadingSkeleton rows={6} />
        ) : detailError && !activeResult ? (
          <ErrorBanner message={(detailErrObj as any)?.message} onRetry={() => refetchDetail()} />
        ) : activeResult ? (
          <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm">
            <MonitoringRunResultsView
              run={activeResult}
              previousRuns={runsListData?.items || []}
              selectedRunId={resolvedRunId || activeResult.run_id}
              onSelectRun={(rid) => {
                setLiveRunResult(null);
                navigate(`/monitoring-runs/${encodeURIComponent(rid)}`);
              }}
              onRetryTable={handleRetryFailedTable}
              retryingTableKey={retryingTableKey}
              onInspectTable={async (num) => {
                const matched = activeResult.results?.find((r) => r.table_number === num);
                const loaded = matched?.table_id
                  ? await tablesApi.getTableById(matched.table_id)
                  : await tablesApi.getTable(num);
                setInspectingTable(loaded);
              }}
              onCancelRun={async (rid) => {
                await cancelMutation.mutateAsync(rid);
              }}
              isCancelling={cancelMutation.isPending}
            />
          </div>
        ) : !isRunning ? (
          <div className="rounded-xl border border-slate-200 bg-white p-10 text-center text-xs text-slate-500">
            No monitoring runs recorded yet. Select tables on the HBS Tables page and click <strong>Run Monitoring</strong>.
          </div>
        ) : null}
      </div>

      <SourceConfigurationModal
        isOpen={Boolean(inspectingTable)}
        onClose={() => setInspectingTable(null)}
        mode="configure"
        table={inspectingTable}
        briefTables={briefTables}
        onSuccess={() => {
          setInspectingTable(null);
          queryClient.invalidateQueries({ queryKey: ['tables'] });
          queryClient.invalidateQueries({ queryKey: ['dashboard'] });
        }}
      />
    </div>
  );
};
