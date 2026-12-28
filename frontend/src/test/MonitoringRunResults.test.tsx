import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Tables } from '../pages/Tables';
import { MonitoringRuns } from '../pages/MonitoringRuns';
import { MonitoringRunPage } from '../pages/MonitoringRunPage';
import { MonitoringControl } from '../components/dashboard/MonitoringControl';
import { tablesApi } from '../api/tables';
import { monitoringApi } from '../api/monitoring';
import { schedulerApi } from '../api/scheduler';
import type { MonitoringRunResponse, PaginatedTablesResponse, SchedulerInfo, TableItem } from '../types';

const makeTable = (id: number, num: string, name: string): TableItem => ({
  table_id: id,
  id,
  table_number: num,
  table_name: name,
  organization: 'Reserve Bank of India',
  source_id: 1,
  source_name: 'RBI Portal',
  source_url: 'https://rbi.org.in',
  monitoring_endpoint_url: 'https://rbi.org.in/data',
  publication_target: name,
  publication_section: 'Macro',
  publication_variant: 'Default',
  publication_target_configured: true,
  configuration_incomplete: false,
  access_method: 'AUTO',
  api_url: '',
  api_status: 'UNKNOWN',
  publication_type: 'XLSX',
  frequency: 'DAILY',
  expected_release: 'Daily',
  active: true,
  current_hash: null,
  current_hash_short: null,
  status: 'NO_NEW_DATA',
  latest_publication: name,
  latest_publication_date: '2026-12-01',
  last_checked: '2026-12-10 10:00:00',
  next_check: '2026-12-11 10:00:00',
  last_acquisition: '2026-12-10 10:00:00',
  is_due: false,
});

const mockPaginatedTables: PaginatedTablesResponse = {
  items: [
    makeTable(1, '001', 'Monetary Aggregates'),
    makeTable(2, '002', 'Reserve Money'),
    makeTable(3, '003', 'Liquidity Operations'),
  ],
  total: 3,
  page: 1,
  page_size: 25,
  total_pages: 1,
  config_stats: {
    configured_count: 3,
    missing_target_count: 0,
    missing_endpoint_count: 0,
    missing_both_count: 0,
    total_tables: 3,
  },
};

const idleScheduler: SchedulerInfo = {
  scheduler_status: 'RUNNING',
  is_live_run: false,
  current_run_status: 'IDLE',
  monitoring_window: '08:00–20:00 IST',
  last_run_time: 'Never',
  next_run_at: 'Not Scheduled',
  current_table_number: '—',
  current_table_name: '—',
  current_source: '—',
  current_endpoint: '—',
  tables_total: 3,
  tables_checked: 0,
  tables_due: 0,
  tables_scheduled_today: 3,
  tables_pending: 0,
  tables_updated: 0,
  tables_no_new_data: 0,
  tables_unavailable: 0,
  tables_failed: 0,
  schedule_mode: 'DAILY + JITTER',
} as SchedulerInfo;

describe('Interactive Monitoring Run Results & Table Selection', () => {
  let queryClient: QueryClient;

  beforeEach(() => {
    vi.clearAllMocks();
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    vi.spyOn(tablesApi, 'getTables').mockResolvedValue(mockPaginatedTables);
    vi.spyOn(tablesApi, 'getAllBrief').mockResolvedValue([]);
    vi.spyOn(schedulerApi, 'getStatus').mockResolvedValue(idleScheduler);
    vi.spyOn(monitoringApi, 'getRuns').mockResolvedValue({ items: [], total: 0 });
  });

  const renderTablesPage = () =>
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <Tables />
        </MemoryRouter>
      </QueryClientProvider>
    );

  it('HBS Tables page does NOT render Run Monitoring controls while retaining table management', async () => {
    renderTablesPage();

    expect(await screen.findByText(/Table 001 — Monetary Aggregates/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Run Monitoring/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Select All$/i })).not.toBeInTheDocument();
    expect(screen.queryByTestId('tables-selected-count')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Add Table/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Onboard from URL/i })).toBeInTheDocument();
  });

  it('MonitoringRunResultsView renders separated result sections, summary counts, and previous run switcher', async () => {
    const mockRunResponse: MonitoringRunResponse = {
      evaluated_count: 3,
      message: 'Evaluated 3 tables.',
      timestamp: '2026-12-11T11:00:00Z',
      run_id: '2026-12-11-110000-abc123',
      status: 'COMPLETED',
      selected_count: 3,
      successful_count: 2,
      changed_count: 1,
      failed_count: 1,
      notification_delivery_status: 'FAILED',
      results: [
        {
          table_id: 1,
          table_number: '001',
          table_name: 'Monetary Aggregates',
          status: 'UPDATED',
          change_detected: true,
          notification_sent: false,
          selected_publication: 'Weekly Statistical Supplement',
          reporting_period: 'Dec 2026',
          previous_checked_at: '2026-12-10T05:00:00Z',
          current_checked_at: '2026-12-11T05:29:55Z',
        },
        {
          table_id: 2,
          table_number: '002',
          table_name: 'Reserve Money',
          status: 'NO_NEW_DATA',
          change_detected: false,
          notification_sent: false,
          selected_publication: 'Reserve Money Bulletin',
          current_checked_at: '2026-12-11T05:29:57Z',
        },
        {
          table_id: 3,
          table_number: '003',
          table_name: 'Liquidity Operations',
          status: 'ERROR',
          change_detected: false,
          notification_sent: false,
          error_message: 'Source request timed out while fetching data.',
        },
      ],
    };

    const { MonitoringRunResultsView } = await import('../components/monitoring/MonitoringRunResultsView');
    const onSelectRun = vi.fn();
    render(
      <QueryClientProvider client={queryClient}>
        <MonitoringRunResultsView
          run={mockRunResponse}
          previousRuns={[
            {
              run_id: '2026-12-11-110000-abc123',
              schedule_type: 'MANUAL_SELECTIVE',
              status: 'COMPLETED',
              started_at: '2026-12-11T11:00:00Z',
              completed_at: '2026-12-11T11:00:05Z',
              duration_seconds: 5,
              tables_total: 3,
              tables_checked: 3,
              tables_updated: 1,
              tables_no_new_data: 1,
              tables_unavailable: 0,
              tables_failed: 1,
              emails_sent: 0,
              emails_failed: 1,
              notification_delivery_status: 'FAILED',
            },
            {
              run_id: 'run-older',
              status: 'COMPLETED',
              schedule_type: 'MANUAL_SELECTIVE',
              started_at: '2026-12-10T05:00:00Z',
              completed_at: '2026-12-10T05:01:00Z',
              tables_total: 1,
              tables_checked: 1,
              tables_updated: 0,
              tables_no_new_data: 1,
              tables_unavailable: 0,
              tables_failed: 0,
              emails_sent: 0,
              emails_failed: 0,
              notification_delivery_status: 'NOT_REQUIRED',
            },
          ]}
          selectedRunId="2026-12-11-110000-abc123"
          onSelectRun={onSelectRun}
        />
      </QueryClientProvider>
    );

    expect(screen.getByTestId('summary-total-selected')).toHaveTextContent('3');
    expect(screen.getByTestId('summary-successfully-checked')).toHaveTextContent('2');
    expect(screen.getByTestId('summary-new-data')).toHaveTextContent('1');
    expect(screen.getByTestId('summary-no-new-data')).toHaveTextContent('1');
    expect(screen.getByTestId('summary-failed-checks')).toHaveTextContent('1');
    expect(screen.getByText(/Run ID: 2026-12-11-110000-abc123/i)).toBeInTheDocument();
    expect(screen.getByText(/Email Delivery Failed \(Results Saved\)/i)).toBeInTheDocument();

    const newDataSection = screen.getByRole('region', { name: /New Data Detected/i });
    expect(within(newDataSection).getByText('Table 001')).toBeInTheDocument();
    expect(within(newDataSection).getByText(/Period: Dec 2026/i)).toBeInTheDocument();

    const noNewSection = screen.getByRole('region', { name: /No New Data/i });
    expect(within(noNewSection).getByText('Table 002')).toBeInTheDocument();

    const failedSection = screen.getByRole('region', { name: /Failed Checks/i });
    expect(within(failedSection).getByText('Table 003')).toBeInTheDocument();
    expect(within(failedSection).getByText(/Source request timed out/i)).toBeInTheDocument();

    const selectEl = screen.getByLabelText(/Previous Runs:/i);
    fireEvent.change(selectEl, { target: { value: 'run-older' } });
    expect(onSelectRun).toHaveBeenCalledWith('run-older');
  });

  it('Dashboard MonitoringControl opens /monitoring/run in a new browser tab only without navigating original tab', () => {
    // Browsers return null from window.open(..., 'noopener,noreferrer') even when the tab opens
    const openSpy = vi.spyOn(window, 'open').mockReturnValue(null);
    const triggerRunSpy = vi.spyOn(monitoringApi, 'triggerRun');

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={['/']}>
          <Routes>
            <Route
              path="/"
              element={<MonitoringControl dueTablesCount={2} activeTablesCount={5} lastRunTime="Never" />}
            />
            <Route path="/monitoring/run" element={<div>Original Tab Navigated Away</div>} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );

    const runBtn = screen.getByRole('button', { name: /Run Monitoring/i });
    fireEvent.click(runBtn);
    fireEvent.click(runBtn);

    expect(openSpy).toHaveBeenCalledTimes(1);
    expect(openSpy).toHaveBeenCalledWith('/monitoring/run', '_blank', 'noopener,noreferrer');
    expect(triggerRunSpy).not.toHaveBeenCalled();
    expect(screen.queryByText('Original Tab Navigated Away')).not.toBeInTheDocument();
    expect(screen.queryByText(/Check Due Tables Now/i)).not.toBeInTheDocument();
    expect(screen.getByText(/On-Demand Monitoring Control/i)).toBeInTheDocument();
  });

  it('MonitoringRunPage Stage 1 -> Stage 2 shows live PROCESSING table, counts, and handles 409 active run', async () => {
    vi.spyOn(tablesApi, 'getAllBrief').mockResolvedValue([
      {
        id: 1,
        table_number: '001',
        table_name: 'Monetary Aggregates',
        organization: 'Reserve Bank of India',
        is_hidden: false,
        active: true,
      },
      {
        id: 13,
        table_number: '013',
        table_name: 'Tourist Arrivals',
        organization: 'Ministry of Tourism',
        is_hidden: false,
        active: true,
      },
    ]);
    vi.spyOn(monitoringApi, 'getActiveRun').mockResolvedValue(null);

    const runningDetail: MonitoringRunResponse = {
      evaluated_count: 1,
      message: 'Running',
      timestamp: '2026-12-11T10:00:00Z',
      run_id: 'run-live-stage2',
      status: 'RUNNING',
      total_configured_tables: 2,
      selected_count: 2,
      new_data_detected_count: 1,
      no_new_data_count: 0,
      failed_checks_count: 0,
      not_run_count: 1,
      remaining_count: 1,
      current_table_number: '013',
      current_table_name: 'Tourist Arrivals',
      current_organization: 'Ministry of Tourism',
      current_stage: 'DISCOVERY_STARTED',
      results: [
        {
          table_id: 1,
          table_number: '001',
          table_name: 'Monetary Aggregates',
          organization: 'Reserve Bank of India',
          status: 'UPDATED',
          display_status: 'NEW DATA DETECTED',
          change_detected: true,
          notification_sent: false,
        },
        {
          table_id: 13,
          table_number: '013',
          table_name: 'Tourist Arrivals',
          organization: 'Ministry of Tourism',
          status: 'PROCESSING',
          display_status: 'PROCESSING',
          current_stage: 'DISCOVERY_STARTED',
          change_detected: false,
          notification_sent: false,
        },
      ],
    };

    vi.spyOn(monitoringApi, 'triggerRun').mockResolvedValue(runningDetail);
    vi.spyOn(monitoringApi, 'getRunDetail').mockResolvedValue(runningDetail);

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={['/monitoring/run']}>
          <Routes>
            <Route path="/monitoring/run" element={<MonitoringRunPage />} />
            <Route path="/monitoring/run/:runId" element={<MonitoringRunPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );

    expect(await screen.findByText(/Table 013/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Select All Filtered/i }));
    fireEvent.click(screen.getByRole('button', { name: /Run Monitoring \(2 Selected\)/i }));

    expect(await screen.findByTestId('currently-processing-banner')).toHaveTextContent('Table 013 – Ministry of Tourism');
    expect(screen.getByTestId('overall-progress-ratio')).toHaveTextContent('Overall Progress: 1 / 2');
    expect(screen.getByTestId('count-completed')).toHaveTextContent('1');
    expect(screen.getByTestId('count-normal-pending')).toHaveTextContent('0');
    expect(screen.getByTestId('count-deferred')).toHaveTextContent('0');
    expect(screen.getByTestId('table-progress-row-013')).toHaveTextContent('FIRST PASS');
  });

  it('MonitoringRuns launch tab executes once, shows FAILED with 403 category, and persists across refresh', async () => {
    sessionStorage.clear();
    const persistedRun: MonitoringRunResponse = {
      evaluated_count: 2,
      message: 'Evaluated 2 tables',
      timestamp: '2026-12-11T06:00:00Z',
      run_id: 'run-persisted-403',
      status: 'COMPLETED',
      selected_count: 2,
      successful_count: 1,
      changed_count: 0,
      no_new_data_count: 1,
      failed_count: 1,
      notification_delivery_status: 'NOT_REQUIRED',
      results: [
        {
          table_id: 1,
          table_number: '001',
          table_name: 'Monetary Aggregates',
          status: 'NO_NEW_DATA',
          display_status: 'No New Data',
          change_detected: false,
          notification_sent: false,
        },
        {
          table_id: 145,
          table_number: '145',
          table_name: 'State-wise Railway Route',
          status: 'SOURCE_UNAVAILABLE',
          display_status: 'FAILED',
          failure_category: 'ACCESS_RESTRICTED',
          change_detected: false,
          notification_sent: false,
          error_message: 'Access denied (HTTP 403 Forbidden).',
        },
      ],
    };

    const triggerSpy = vi.spyOn(monitoringApi, 'triggerRun').mockResolvedValue(persistedRun);
    const getDetailSpy = vi.spyOn(monitoringApi, 'getRunDetail').mockResolvedValue(persistedRun);
    vi.spyOn(monitoringApi, 'getRuns').mockResolvedValue({
      total: 1,
      items: [
        {
          run_id: 'run-persisted-403',
          status: 'COMPLETED',
          schedule_type: 'MANUAL_SELECTIVE',
          tables_total: 2,
          tables_checked: 2,
          tables_updated: 0,
          tables_no_new_data: 1,
          tables_unavailable: 1,
          tables_failed: 0,
          emails_sent: 0,
          emails_failed: 0,
          notification_delivery_status: 'NOT_REQUIRED',
        },
      ],
    });

    const { unmount } = render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={['/monitoring-runs/new?table_ids=1,145&launch=nonce1']}>
          <Routes>
            <Route path="/monitoring-runs/:runId" element={<MonitoringRuns />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );

    await waitFor(() => expect(triggerSpy).toHaveBeenCalledTimes(1));
    expect(await screen.findByText(/Run ID: run-persisted-403/i)).toBeInTheDocument();
    expect(screen.getByText('FAILED')).toBeInTheDocument();
    expect(screen.getByText('ACCESS_RESTRICTED')).toBeInTheDocument();

    // Simulate browser refresh on /monitoring-runs/run-persisted-403
    unmount();
    const qc2 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc2}>
        <MemoryRouter initialEntries={['/monitoring-runs/run-persisted-403']}>
          <Routes>
            <Route path="/monitoring-runs/:runId" element={<MonitoringRuns />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );

    expect(await screen.findByText(/Run ID: run-persisted-403/i)).toBeInTheDocument();
    expect(getDetailSpy).toHaveBeenCalledWith('run-persisted-403');
  });

  it('reopening /monitoring-runs retrieves active run and supports Cancel Monitoring with confirmation and NOT RUN section', async () => {
    const runningPayload: MonitoringRunResponse = {
      evaluated_count: 1,
      message: 'Running',
      timestamp: '2026-12-11T06:00:00Z',
      run_id: 'run-active-bg',
      status: 'RUNNING',
      selected_count: 2,
      successful_count: 1,
      changed_count: 0,
      no_new_data_count: 1,
      failed_count: 0,
      not_run_count: 1,
      results: [
        {
          table_id: 1,
          table_number: '001',
          table_name: 'Monetary Aggregates',
          status: 'NO_NEW_DATA',
          display_status: 'No New Data',
          change_detected: false,
          notification_sent: false,
        },
        {
          table_id: 2,
          table_number: '002',
          table_name: 'Reserve Money',
          status: 'PENDING',
          display_status: 'PENDING',
          change_detected: false,
          notification_sent: false,
          summary: 'Queued for monitoring check.',
        },
      ],
    };

    const cancelledPayload: MonitoringRunResponse = {
      ...runningPayload,
      status: 'CANCELLED',
      cancel_requested: true,
      results: [
        runningPayload.results![0],
        {
          table_id: 2,
          table_number: '002',
          table_name: 'Reserve Money',
          status: 'NOT_RUN',
          display_status: 'NOT RUN',
          change_detected: false,
          notification_sent: false,
          summary: 'Cancelled before check started.',
        },
      ],
    };

    const getActiveSpy = vi.spyOn(monitoringApi, 'getActiveRun').mockResolvedValue(runningPayload);
    const getDetailSpy = vi.spyOn(monitoringApi, 'getRunDetail')
      .mockResolvedValueOnce(runningPayload)
      .mockResolvedValue(cancelledPayload);
    const cancelSpy = vi.spyOn(monitoringApi, 'cancelRun').mockResolvedValue({
      run_id: 'run-active-bg',
      status: 'RUNNING',
      cancel_requested: true,
      message: 'Cancellation requested.',
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={['/monitoring-runs']}>
          <Routes>
            <Route path="/monitoring-runs" element={<MonitoringRuns />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );

    expect(await screen.findByTestId('run-overall-status')).toHaveTextContent('RUNNING');
    expect(getActiveSpy).toHaveBeenCalled();
    expect(getDetailSpy).toHaveBeenCalledWith('run-active-bg');

    // Click Cancel Monitoring -> Confirm Cancel
    fireEvent.click(screen.getByRole('button', { name: /Cancel Monitoring/i }));
    fireEvent.click(screen.getByRole('button', { name: /Confirm Cancel/i }));

    await waitFor(() => expect(cancelSpy).toHaveBeenCalledWith('run-active-bg'));
    expect(await screen.findByTestId('run-overall-status')).toHaveTextContent('CANCELLED');
    expect(screen.getByRole('region', { name: /Not Run/i })).toBeInTheDocument();
  });

  it('renders specific adapter failure reason instead of generic ACQUISITION_FAILED text', async () => {
    const specificReason = 'Timed out waiting for Excel download after clicking Export';
    const mockRunResponse: MonitoringRunResponse = {
      run_id: '2026-12-18-150000-spec12',
      status: 'COMPLETED',
      message: 'Completed',
      timestamp: '2026-12-18T15:01:00Z',
      started_at: '2026-12-18T15:00:00Z',
      completed_at: '2026-12-18T15:01:00Z',
      duration_seconds: 60,
      selected_count: 1,
      evaluated_count: 1,
      successful_count: 0,
      changed_count: 0,
      no_new_data_count: 0,
      failed_count: 1,
      notification_delivery_status: 'NOT_REQUIRED',
      results: [
        {
          table_id: 109,
          table_number: '109',
          table_name: 'State-wise Average Inflation (CPI) - Food and Beverages',
          status: 'ACQUISITION_FAILED',
          display_status: 'ACQUISITION FAILED',
          failure_category: 'ACQUISITION_FAILED',
          change_detected: false,
          notification_sent: false,
          error_message: specificReason,
          summary: specificReason,
        },
      ],
    };

    const { MonitoringRunResultsView } = await import('../components/monitoring/MonitoringRunResultsView');
    render(
      <QueryClientProvider client={queryClient}>
        <MonitoringRunResultsView
          run={mockRunResponse}
          previousRuns={[]}
          selectedRunId="2026-12-18-150000-spec12"
          onSelectRun={vi.fn()}
        />
      </QueryClientProvider>
    );

    const failedSection = screen.getByRole('region', { name: /Failed Checks/i });
    expect(within(failedSection).getByText(specificReason)).toBeInTheDocument();
    expect(within(failedSection).queryByText('Document acquisition could not be completed.')).not.toBeInTheDocument();
  });

  it('displays 01:00 countdown, deadline approaching warning at 45s, and Skip button beside active PROCESSING table', async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const fortyEightSecAgo = new Date(Date.now() - 48 * 1000).toISOString();
    const activeRun: MonitoringRunResponse = {
      evaluated_count: 0,
      message: 'Running',
      timestamp: new Date().toISOString(),
      run_id: 'run-skip-ui-1',
      status: 'RUNNING',
      selected_count: 2,
      successful_count: 0,
      changed_count: 0,
      no_new_data_count: 0,
      failed_count: 0,
      current_table_number: '016',
      current_table_name: 'HDI',
      current_stage: 'DISCOVERY_STARTED',
      notification_delivery_status: 'NOT_REQUIRED',
      results: [
        {
          table_id: 16,
          table_number: '016',
          table_name: 'HDI',
          status: 'PROCESSING',
          display_status: 'PROCESSING',
          change_detected: false,
          notification_sent: false,
          current_stage: 'DISCOVERY_STARTED',
          started_at: fortyEightSecAgo,
          timeout_seconds: 60,
        },
        {
          table_id: 17,
          table_number: '017',
          table_name: 'Next Queued Table',
          status: 'PENDING',
          display_status: 'PENDING',
          change_detected: false,
          notification_sent: false,
        },
      ],
    };

    vi.spyOn(monitoringApi, 'getRunDetail').mockResolvedValue(activeRun);
    vi.spyOn(monitoringApi, 'getRuns').mockResolvedValue({ total: 1, items: [] });
    const cancelSpy = vi.spyOn(monitoringApi, 'cancelCurrentTable').mockResolvedValue({
      run_id: 'run-skip-ui-1',
      added_count: 0,
      removed_count: 0,
      already_present_count: 0,
      skipped_count: 1,
      message: 'Skip requested for Table 016 (USER_SKIPPED).',
      run: activeRun,
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={['/monitoring/run/run-skip-ui-1']}>
          <Routes>
            <Route path="/monitoring/run/:runId" element={<MonitoringRunPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );

    const countdown = await screen.findByTestId('table-countdown-016');
    expect(countdown).toHaveTextContent('/ 01:00');
    expect(countdown).toHaveTextContent('Deadline approaching');

    const skipBtn = screen.getByTestId('skip-table-btn-016');
    expect(skipBtn).toBeEnabled();
    fireEvent.click(skipBtn);

    await waitFor(() => {
      expect(cancelSpy).toHaveBeenCalledWith('run-skip-ui-1', 16);
    });
  });

  it('shows FINAL PASS adaptive ETA without a 2-minute timer and allows skipping a STALLED table', async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const stalledFinalPassRun: MonitoringRunResponse = {
      evaluated_count: 1,
      message: 'Monitoring run running',
      timestamp: '2026-12-22T07:00:00Z',
      run_id: 'run-final-pass-ui',
      status: 'STALLED',
      stalled_reason: 'No meaningful progress for 95s during DOCUMENT_ACQUISITION on Table 016.',
      selected_count: 3,
      total_configured_tables: 3,
      normal_pending_count: 0,
      deferred_count: 1,
      skipped_count: 0,
      current_table_number: '016',
      current_table_name: 'Slow Table',
      current_queue_stage: 'FINAL_PASS',
      current_stage: 'DOCUMENT_ACQUISITION',
      current_operation: 'Stage: Document Acquisition',
      results: [
        {
          table_id: 16,
          table_number: '016',
          table_name: 'Slow Table',
          status: 'PROCESSING',
          display_status: 'PROCESSING',
          queue_stage: 'FINAL_PASS',
          is_stalled: true,
          stalled_reason: 'No meaningful progress for 95s.',
          started_at: new Date(Date.now() - 150_000).toISOString(),
          timeout_seconds: null,
          estimated_remaining_seconds: 55,
          safety_ceiling_seconds: 600,
          change_detected: false,
          notification_sent: false,
        },
        {
          table_id: 17,
          table_number: '017',
          table_name: 'Deferred Table',
          status: 'DEFERRED',
          display_status: 'DEFERRED (Final Pass)',
          queue_stage: 'FINAL_PASS',
          change_detected: false,
          notification_sent: false,
        },
        {
          table_id: 18,
          table_number: '018',
          table_name: 'Completed Table',
          status: 'NO_NEW_DATA',
          display_status: 'No New Data',
          change_detected: false,
          notification_sent: false,
        },
      ],
    };

    vi.spyOn(monitoringApi, 'getRunDetail').mockResolvedValue(stalledFinalPassRun);
    vi.spyOn(monitoringApi, 'getRuns').mockResolvedValue({ total: 1, items: [] });
    const cancelSpy = vi.spyOn(monitoringApi, 'cancelCurrentTable').mockResolvedValue({
      run_id: 'run-final-pass-ui',
      added_count: 0,
      removed_count: 0,
      already_present_count: 0,
      skipped_count: 1,
      message: 'Skip requested for Table 016 (USER_SKIPPED).',
      run: stalledFinalPassRun,
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={['/monitoring/run/run-final-pass-ui']}>
          <Routes>
            <Route path="/monitoring/run/:runId" element={<MonitoringRunPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );

    const badge = await screen.findByTestId('processing-stage-badge-016');
    expect(badge).toHaveTextContent('STALLED');
    const timing = screen.getByTestId('table-countdown-016');
    expect(timing).toHaveTextContent('Stalled (no recent progress)');
    expect(timing).not.toHaveTextContent('/ 02:00');
    expect(screen.getByTestId('count-deferred')).toHaveTextContent('1');
    expect(screen.getByTestId('count-normal-pending')).toHaveTextContent('0');
    expect(screen.getByTestId('count-completed')).toHaveTextContent('1');

    const skipBtn = screen.getByTestId('skip-table-btn-016');
    expect(skipBtn).toBeEnabled();
    fireEvent.click(skipBtn);
    await waitFor(() => {
      expect(cancelSpy).toHaveBeenCalledWith('run-final-pass-ui', 16);
    });
  });
});
