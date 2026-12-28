import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { DeleteConfirmModal } from '../components/tables/DeleteConfirmModal';
import { tablesApi } from '../api/tables';
import type { TableItem } from '../types';

const sampleTable: TableItem = {
  table_id: 101,
  id: 101,
  table_number: '101',
  table_name: 'Consumer Price Index - Annual Review',
  organization: 'Ministry of Statistics and Programme Implementation',
  source_id: 1,
  source_name: 'MOSPI Portal',
  source_url: 'https://mospi.gov.in/cpi',
  monitoring_endpoint_url: 'https://mospi.gov.in/api/v1/cpi',
  publication_target: 'CPI Annual Press Release',
  publication_section: 'Macroeconomics',
  publication_variant: 'Combined',
  publication_target_configured: true,
  configuration_incomplete: false,
  access_method: 'API',
  api_url: 'https://mospi.gov.in/api/v1/cpi',
  api_status: 'AVAILABLE',
  publication_type: 'JSON',
  frequency: 'ANNUAL',
  expected_release: '12th of every January',
  active: true,
  current_hash: 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
  current_hash_short: 'e3b0c442',
  status: 'CLEAN',
  latest_publication: 'CPI 2026',
  latest_publication_date: '2026-01-12',
  last_checked: '2026-09-09 10:00:00',
  next_check: '2026-09-09 12:00:00',
  last_acquisition: '2026-09-09 10:00:00',
  is_due: false,
};

describe('DeleteConfirmModal Component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders confirmation dialog with dynamic table identifier, name, and warning message', () => {
    render(
      <DeleteConfirmModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={sampleTable}
      />
    );

    // Dynamic table identity and name
    expect(screen.getByText(/Delete Table 101\?/i)).toBeInTheDocument();
    expect(screen.getAllByText('Consumer Price Index - Annual Review').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText('Ministry of Statistics and Programme Implementation')).toBeInTheDocument();

    // Required warning phrasing
    expect(
      screen.getByText(/This will remove the table from the monitoring configuration and delete its associated table-level monitoring data/i)
    ).toBeInTheDocument();
    expect(screen.getByText(/This action cannot be undone/i)).toBeInTheDocument();

    // Cancel and Delete Table action buttons
    expect(screen.getByRole('button', { name: /^cancel$/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^delete table$/i })).toBeInTheDocument();
  });

  it('does not delete when Cancel button is clicked and triggers onClose', () => {
    const onClose = vi.fn();
    const onSuccess = vi.fn();
    const deleteSpy = vi.spyOn(tablesApi, 'deleteTable');

    render(
      <DeleteConfirmModal
        isOpen={true}
        onClose={onClose}
        onSuccess={onSuccess}
        table={sampleTable}
      />
    );

    const cancelBtn = screen.getByRole('button', { name: /^cancel$/i });
    fireEvent.click(cancelBtn);

    expect(deleteSpy).not.toHaveBeenCalled();
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('calls DELETE endpoint with table_id/identifier and triggers onSuccess', async () => {
    const onClose = vi.fn();
    const onSuccess = vi.fn();
    const deleteSpy = vi.spyOn(tablesApi, 'deleteTable').mockResolvedValue({
      success: true,
      message: 'Table 101 deleted successfully',
      table_number: '101',
      table_id: 101,
    });

    render(
      <DeleteConfirmModal
        isOpen={true}
        onClose={onClose}
        onSuccess={onSuccess}
        table={sampleTable}
      />
    );

    const deleteBtn = screen.getByRole('button', { name: /^delete table$/i });
    fireEvent.click(deleteBtn);

    await waitFor(() => {
      expect(deleteSpy).toHaveBeenCalledWith(101);
      expect(onSuccess).toHaveBeenCalledWith('101');
      expect(onClose).toHaveBeenCalled();
    });
  });

  it('disables Delete and Cancel buttons and shows Deleting... while request is in progress', async () => {
    let resolveDelete: any;
    const deletePromise = new Promise<{ success: boolean; message: string }>((resolve) => {
      resolveDelete = resolve;
    });
    vi.spyOn(tablesApi, 'deleteTable').mockReturnValue(deletePromise as any);

    render(
      <DeleteConfirmModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={sampleTable}
      />
    );

    const deleteBtn = screen.getByRole('button', { name: /^delete table$/i });
    const cancelBtn = screen.getByRole('button', { name: /^cancel$/i });

    fireEvent.click(deleteBtn);

    // In-flight loading state
    expect(screen.getByText(/deleting\.\.\./i)).toBeInTheDocument();
    expect(deleteBtn).toBeDisabled();
    expect(cancelBtn).toBeDisabled();

    // Resolve the promise
    resolveDelete({ success: true, message: 'Table 101 deleted successfully' });

    await waitFor(() => {
      expect(screen.queryByText(/deleting\.\.\./i)).not.toBeInTheDocument();
    });
  });

  it('displays error message when DELETE request fails', async () => {
    vi.spyOn(tablesApi, 'deleteTable').mockRejectedValue(
      new Error('Unable to delete Table 101. Please try again.')
    );

    render(
      <DeleteConfirmModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={sampleTable}
      />
    );

    const deleteBtn = screen.getByRole('button', { name: /^delete table$/i });
    fireEvent.click(deleteBtn);

    await waitFor(() => {
      expect(screen.getByText(/Unable to delete Table 101\. Please try again\./i)).toBeInTheDocument();
    });
  });

  it('handles HTTP 404 gracefully if table was already deleted', async () => {
    const error404: any = new Error('Not found');
    error404.status = 404;
    vi.spyOn(tablesApi, 'deleteTable').mockRejectedValue(error404);

    render(
      <DeleteConfirmModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={sampleTable}
      />
    );

    const deleteBtn = screen.getByRole('button', { name: /^delete table$/i });
    fireEvent.click(deleteBtn);

    await waitFor(() => {
      expect(screen.getByText(/Table 101 was already deleted or not found\./i)).toBeInTheDocument();
    });
  });
});

describe('Tables Page Deletion Flow Integration', () => {
  it('opens DeleteConfirmModal from TableCard, deletes table, and displays success banner', async () => {
    const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query');
    const { MemoryRouter } = await import('react-router-dom');
    const { Tables } = await import('../pages/Tables');

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    vi.spyOn(tablesApi, 'getTables').mockResolvedValue({
      items: [sampleTable],
      total: 1,
      page: 1,
      page_size: 25,
      total_pages: 1,
      config_stats: {
        total_tables: 1,
        configured_targets: 1,
        unconfigured_targets: 0,
        api_accessible: 1,
        api_percentage: 100,
      } as any,
    });
    vi.spyOn(tablesApi, 'getAllBrief').mockResolvedValue([
      { table_number: '101', table_name: sampleTable.table_name, organization: sampleTable.organization } as any,
    ]);

    const deleteSpy = vi.spyOn(tablesApi, 'deleteTable').mockResolvedValue({
      success: true,
      message: 'Table 101 deleted successfully',
      table_number: '101',
      table_id: 101,
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <Tables />
        </MemoryRouter>
      </QueryClientProvider>
    );

    // Wait for table to load
    await waitFor(() => {
      expect(screen.getByText(/Table 101 — Consumer Price Index - Annual Review/i)).toBeInTheDocument();
    });

    // Click Delete button on TableCard
    const cardDeleteBtn = screen.getByRole('button', { name: /^delete$/i });
    fireEvent.click(cardDeleteBtn);

    // Confirm modal opens
    expect(screen.getByText(/Delete Table 101\?/i)).toBeInTheDocument();

    // Click Delete Table in confirmation dialog
    const modalDeleteBtn = screen.getByRole('button', { name: /^delete table$/i });
    fireEvent.click(modalDeleteBtn);

    // Deletion called and success banner displayed
    await waitFor(() => {
      expect(deleteSpy).toHaveBeenCalledWith(101);
      expect(screen.getByText(/Table 101 deleted successfully\./i)).toBeInTheDocument();
    });
  });
});

