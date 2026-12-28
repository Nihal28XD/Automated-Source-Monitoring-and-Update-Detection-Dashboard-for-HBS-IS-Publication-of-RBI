import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { BulkCopyModal } from '../components/tables/BulkCopyModal';
import { tablesApi } from '../api/tables';
import type { TableBrief, TableItem } from '../types';

vi.mock('../api/tables', () => ({
  tablesApi: {
    applyCopyConfig: vi.fn(),
    previewCopyConfig: vi.fn(),
  },
}));

const mockSourceTable: TableItem = {
  table_id: 10,
  id: 10,
  table_number: '001',
  table_name: 'Source Gross Enrolment',
  organization: 'UDISE',
  source_id: 100,
  source_name: 'UDISE Plus',
  source_url: 'https://udiseplus.gov.in',
  monitoring_endpoint_url: 'https://udiseplus.gov.in/api/001',
  publication_target: 'Table 1',
  publication_section: 'Education',
  publication_variant: 'National',
  publication_target_configured: true,
  configuration_incomplete: false,
  access_method: 'API',
  api_url: 'https://api.udise.gov.in/data/001',
  api_parameters: 'year=2024',
  dashboard_parameters: '{"state":"All"}',
  api_status: 'VERIFIED',
  publication_type: 'JSON',
  frequency: 'ANNUAL',
  expected_release: 'Sep 2024',
  active: true,
  current_hash: 'hash_001',
  current_hash_short: 'hash01',
  status: 'UPDATED',
  latest_publication: 'UDISE Indicators 2024',
  latest_publication_date: '2024-09-01',
  last_checked: '2024-09-02',
  next_check: '2024-09-03',
  last_acquisition: '2024-09-02',
  is_due: false,
};

const mockAllTables: TableBrief[] = [
  {
    id: 10,
    table_number: '001',
    table_name: 'Source Gross Enrolment',
    organization: 'UDISE',
    active: true,
  },
  {
    id: 20,
    table_number: '002',
    table_name: 'State-wise Enrolment Boys',
    organization: 'UDISE',
    active: true,
  },
  {
    id: 30,
    table_number: '003',
    table_name: 'State-wise Enrolment Girls',
    organization: 'UDISE',
    active: true,
  },
  {
    id: 40,
    table_number: '004',
    table_name: 'Census Population Table',
    organization: 'Census India',
    active: true,
  },
];

describe('BulkCopyModal Component', () => {
  let queryClient: QueryClient;
  let onClose: () => void;
  let onSuccess: () => void;

  beforeEach(() => {
    vi.clearAllMocks();
    queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
      },
    });
    vi.spyOn(queryClient, 'invalidateQueries');
    onClose = vi.fn();
    onSuccess = vi.fn();
  });

  const renderComponent = (isOpen = true) => {
    return render(
      <QueryClientProvider client={queryClient}>
        <BulkCopyModal
          isOpen={isOpen}
          onClose={onClose}
          onSuccess={onSuccess}
          sourceTable={mockSourceTable}
          allTables={mockAllTables}
        />
      </QueryClientProvider>
    );
  };

  it('1. Modal opens with source details and does not render when closed', () => {
    const { rerender } = renderComponent(false);
    expect(screen.queryByText(/Copy Table Configuration to Other Tables/i)).not.toBeInTheDocument();

    rerender(
      <QueryClientProvider client={queryClient}>
        <BulkCopyModal
          isOpen={true}
          onClose={onClose}
          onSuccess={onSuccess}
          sourceTable={mockSourceTable}
          allTables={mockAllTables}
        />
      </QueryClientProvider>
    );
    expect(screen.getByText(/Copy Table Configuration to Other Tables/i)).toBeInTheDocument();
    expect(screen.getByText(/Source: Table 001/i)).toBeInTheDocument();
  });

  it('2. Excludes source table from target selection list', () => {
    renderComponent(true);
    const targetContainer = screen.getByPlaceholderText(/Search target tables by number or name/i).parentElement?.nextElementSibling;
    expect(targetContainer).not.toBeNull();
    expect(targetContainer?.textContent).not.toContain('Table 001');
    expect(targetContainer?.textContent).toContain('Table 002');
    expect(targetContainer?.textContent).toContain('Table 003');
    expect(targetContainer?.textContent).toContain('Table 004');
  });

  it('3. Target selection and filter works', () => {
    renderComponent(true);
    const searchInput = screen.getByPlaceholderText(/Search target tables by number or name/i);
    fireEvent.change(searchInput, { target: { value: 'Girls' } });

    expect(screen.queryByText(/State-wise Enrolment Boys/i)).not.toBeInTheDocument();
    expect(screen.getByText(/Table 003 — State-wise Enrolment Girls/i)).toBeInTheDocument();

    const targetRow = screen.getByText(/Table 003 — State-wise Enrolment Girls/i);
    fireEvent.click(targetRow);

    expect(screen.getByText(/Select Target Tables \(1 selected\)/i)).toBeInTheDocument();
  });

  it('4. Sends correct source ID and target IDs/numbers to API', async () => {
    (tablesApi.applyCopyConfig as any).mockResolvedValueOnce({
      success: true,
      message: 'Configuration copied successfully to 2 tables.',
      updated_count: 2,
    });

    renderComponent(true);

    fireEvent.click(screen.getByText(/Table 002 — State-wise Enrolment Boys/i));
    fireEvent.click(screen.getByText(/Table 003 — State-wise Enrolment Girls/i));

    const copyBtn = screen.getByRole('button', { name: /Copy to 2 Tables/i });
    expect(copyBtn).not.toBeDisabled();
    fireEvent.click(copyBtn);

    await waitFor(() => {
      expect(tablesApi.applyCopyConfig).toHaveBeenCalledWith(
        '001',
        ['002', '003'],
        expect.arrayContaining(['api_url', 'dashboard_parameters', 'monitoring_endpoint_url']),
        10,
        [20, 30]
      );
    });
  });

  it('5. API success triggers query invalidation, onSuccess, and displays confirmation', async () => {
    (tablesApi.applyCopyConfig as any).mockResolvedValueOnce({
      success: true,
      message: 'Copied successfully.',
    });

    renderComponent(true);
    fireEvent.click(screen.getByText(/Table 002 — State-wise Enrolment Boys/i));

    const copyBtn = screen.getByRole('button', { name: /Copy to 1 Tables/i });
    fireEvent.click(copyBtn);

    await waitFor(() => {
      expect(queryClient.invalidateQueries).toHaveBeenCalledWith({ queryKey: ['tables'] });
      expect(queryClient.invalidateQueries).toHaveBeenCalledWith({ queryKey: ['table'] });
      expect(onSuccess).toHaveBeenCalled();
    });

    expect(screen.getByText(/Copied successfully/i)).toBeInTheDocument();
  });

  it('6. API failure displays error message without closing modal', async () => {
    (tablesApi.applyCopyConfig as any).mockRejectedValueOnce(
      new Error('PostgreSQL database deadlock detected')
    );

    renderComponent(true);
    fireEvent.click(screen.getByText(/Table 002 — State-wise Enrolment Boys/i));

    const copyBtn = screen.getByRole('button', { name: /Copy to 1 Tables/i });
    fireEvent.click(copyBtn);

    await waitFor(() => {
      expect(screen.getByText(/Copy failed: PostgreSQL database deadlock detected/i)).toBeInTheDocument();
    });
    expect(onClose).not.toHaveBeenCalled();
  });

  it('7. Prevents double submission when applying', async () => {
    let resolveApi: any;
    const pendingPromise = new Promise((resolve) => {
      resolveApi = resolve;
    });
    (tablesApi.applyCopyConfig as any).mockReturnValueOnce(pendingPromise);

    renderComponent(true);
    fireEvent.click(screen.getByText(/Table 002 — State-wise Enrolment Boys/i));

    const copyBtn = screen.getByRole('button', { name: /Copy to 1 Tables/i });
    fireEvent.click(copyBtn);

    expect(screen.getByText(/Applying Copy\.\.\./i)).toBeInTheDocument();
    expect(copyBtn).toBeDisabled();

    fireEvent.click(copyBtn);
    expect(tablesApi.applyCopyConfig).toHaveBeenCalledTimes(1);

    resolveApi({ success: true, message: 'Done' });
  });

  it('8. Supports field customization including dashboard_parameters', () => {
    renderComponent(true);
    const dashParamCheckbox = screen.getByRole('checkbox', { name: /Dashboard Parameters/i });
    expect(dashParamCheckbox).toBeInTheDocument();
    expect(dashParamCheckbox).toBeChecked();

    fireEvent.click(dashParamCheckbox);
    expect(dashParamCheckbox).not.toBeChecked();
  });
});
