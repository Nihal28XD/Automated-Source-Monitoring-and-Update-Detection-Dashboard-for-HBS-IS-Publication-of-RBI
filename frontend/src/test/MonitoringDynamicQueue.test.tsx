import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MonitoringRunPage } from '../pages/MonitoringRunPage';
import { monitoringApi } from '../api/monitoring';
import { tablesApi } from '../api/tables';
import type { MonitoringRunResponse, TableBrief } from '../types';

const mockTables: TableBrief[] = [
  { id: 1, table_number: '001', table_name: 'Table One', organization: 'RBI', active: true, is_hidden: false },
  { id: 2, table_number: '002', table_name: 'Table Two', organization: 'RBI', active: true, is_hidden: false },
  { id: 3, table_number: '003', table_name: 'Table Three', organization: 'DAHD', active: true, is_hidden: false },
];

const baseActiveRun: MonitoringRunResponse = {
  run_id: 'run-dyn-001',
  status: 'RUNNING',
  evaluated_count: 0,
  message: 'Running',
  timestamp: '2026-12-14T10:00:00Z',
  started_at: '2026-12-14T10:00:00Z',
  elapsed_seconds: 12.5,
  total_configured_tables: 2,
  successfully_checked_tables: 0,
  new_data_detected_count: 0,
  no_new_data_count: 0,
  failed_checks_count: 0,
  skipped_count: 0,
  not_run_count: 2,
  remaining_count: 2,
  current_table_number: '001',
  current_table_name: 'Table One',
  current_organization: 'RBI',
  current_stage: 'DISCOVERY_STARTED',
  cancel_requested: false,
  results: [
    {
      table_id: 1,
      table_number: '001',
      table_name: 'Table One',
      organization: 'RBI',
      status: 'PROCESSING',
      display_status: 'PROCESSING',
      current_stage: 'DISCOVERY_STARTED',
      change_detected: false,
      notification_sent: false,
      elapsed_seconds: 4.2,
    },
    {
      table_id: 2,
      table_number: '002',
      table_name: 'Table Two',
      organization: 'RBI',
      status: 'PENDING',
      display_status: 'NOT STARTED',
      current_stage: 'NOT_STARTED',
      change_detected: false,
      notification_sent: false,
    },
  ],
};

function renderRunPage() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={['/monitoring/run/run-dyn-001']}>
        <Routes>
          <Route path="/monitoring/run/:runId" element={<MonitoringRunPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

describe('MonitoringRunPage dynamic queue & per-table controls', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(tablesApi, 'getAllBrief').mockResolvedValue(mockTables);
    vi.spyOn(monitoringApi, 'getRuns').mockResolvedValue({ items: [], total: 0 });
    vi.spyOn(monitoringApi, 'getRunDetail').mockResolvedValue(baseActiveRun);
  });

  it('allows adding tables during an active run and marks existing tables as already in queue', async () => {
    const updatedRun: MonitoringRunResponse = {
      ...baseActiveRun,
      total_configured_tables: 3,
      remaining_count: 3,
      results: [
        ...(baseActiveRun.results ?? []),
        {
          table_id: 3,
          table_number: '003',
          table_name: 'Table Three',
          organization: 'DAHD',
          status: 'PENDING',
          display_status: 'NOT STARTED',
          current_stage: 'NOT_STARTED',
          change_detected: false,
          notification_sent: false,
        },
      ],
    };
    const addSpy = vi.spyOn(monitoringApi, 'addTablesToRun').mockResolvedValue({
      run_id: 'run-dyn-001',
      added_count: 1,
      removed_count: 0,
      already_present_count: 0,
      skipped_count: 0,
      message: 'Added 1 table(s) to active queue.',
      run: updatedRun,
    });

    renderRunPage();
    await waitFor(() => expect(screen.getByTestId('add-tables-btn')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('add-tables-btn'));
    await waitFor(() => expect(screen.getByRole('dialog', { name: /Add Tables to Active Queue/i })).toBeInTheDocument());

    expect(screen.getAllByText('Already in queue').length).toBeGreaterThanOrEqual(2);

    const checkbox003 = screen.getByLabelText(/Table 003/i) as HTMLInputElement;
    expect(checkbox003.disabled).toBe(false);
    fireEvent.click(checkbox003);

    fireEvent.click(screen.getByTestId('confirm-add-tables-btn'));
    await waitFor(() => expect(addSpy).toHaveBeenCalledWith('run-dyn-001', [3]));
    await waitFor(() => expect(screen.getByTestId('table-progress-row-003')).toBeInTheDocument());
  });

  it('allows removing a pending table and cancelling only the current table', async () => {
    const afterRemoveRun: MonitoringRunResponse = {
      ...baseActiveRun,
      total_configured_tables: 1,
      remaining_count: 1,
      results: [baseActiveRun.results![0]],
    };
    const remSpy = vi.spyOn(monitoringApi, 'removeTablesFromRun').mockResolvedValue({
      run_id: 'run-dyn-001',
      added_count: 0,
      removed_count: 1,
      already_present_count: 0,
      skipped_count: 0,
      message: 'Removed 1 pending table(s) from queue.',
      run: afterRemoveRun,
    });
    const cancelTblSpy = vi.spyOn(monitoringApi, 'cancelCurrentTable').mockResolvedValue({
      run_id: 'run-dyn-001',
      added_count: 0,
      removed_count: 0,
      already_present_count: 0,
      skipped_count: 1,
      message: 'Cancellation requested for Table 001.',
      run: afterRemoveRun,
    });

    renderRunPage();
    await waitFor(() => expect(screen.getByTestId('remove-pending-002')).toBeInTheDocument());

    fireEvent.click(screen.getByTestId('remove-pending-002'));
    await waitFor(() => expect(remSpy).toHaveBeenCalledWith('run-dyn-001', [2]));

    fireEvent.click(screen.getByTestId('cancel-current-table-btn'));
    await waitFor(() => expect(cancelTblSpy).toHaveBeenCalledWith('run-dyn-001', '001'));
  });
});
