import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ManualMonitoringModal } from '../components/monitoring/ManualMonitoringModal';
import { tablesApi } from '../api/tables';
import { monitoringApi } from '../api/monitoring';
import type { TableBrief } from '../types';

const mockTables: TableBrief[] = [
  {
    id: 1,
    table_number: '001',
    table_name: 'Population and Vital Statistics',
    organization: 'Reserve Bank of India',
    is_hidden: false,
    active: true,
  },
  {
    id: 17,
    table_number: '017',
    table_name: 'Employment in Public and Private Sectors',
    organization: 'Ministry of Labour',
    is_hidden: false,
    active: true,
  },
  {
    id: 42,
    table_number: '042',
    table_name: 'Wholesale Price Index Inflation',
    organization: 'Ministry of Commerce and Industry',
    is_hidden: true,
    active: true,
  },
];

describe('ManualMonitoringModal Component', () => {
  let queryClient: QueryClient;

  beforeEach(() => {
    vi.clearAllMocks();
    queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
      },
    });

    vi.spyOn(tablesApi, 'getAllBrief').mockResolvedValue(mockTables);
  });

  const renderModal = (props: Partial<React.ComponentProps<typeof ManualMonitoringModal>> = {}) => {
    return render(
      <QueryClientProvider client={queryClient}>
        <ManualMonitoringModal
          isOpen={true}
          onClose={vi.fn()}
          {...props}
        />
      </QueryClientProvider>
    );
  };

  it('renders modal with scope selection and default tabs', async () => {
    renderModal();

    expect(await screen.findByText('Run Monitoring')).toBeInTheDocument();
    expect(screen.getByText('Check Selected Tables')).toBeInTheDocument();
    expect(screen.getByText('Check All Tables')).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/Search tables/i)).toBeInTheDocument();
  });

  it('filters tables client-side by search query', async () => {
    renderModal();

    expect(await screen.findByText(/Population and Vital Statistics/i)).toBeInTheDocument();
    expect(screen.getByText(/Employment in Public and Private Sectors/i)).toBeInTheDocument();

    const searchInput = screen.getByPlaceholderText(/Search tables/i);
    fireEvent.change(searchInput, { target: { value: '001' } });

    expect(screen.getByText(/Population and Vital Statistics/i)).toBeInTheDocument();
    expect(screen.queryByText(/Employment in Public and Private Sectors/i)).not.toBeInTheDocument();
  });

  it('filters tables by visibility tab (Visible vs Hidden)', async () => {
    renderModal();

    await screen.findByText(/Population and Vital Statistics/i);

    // Click Hidden tab
    const hiddenTab = screen.getByRole('button', { name: /^Hidden/i });
    fireEvent.click(hiddenTab);

    // Table 042 is hidden
    expect(screen.getByText(/Wholesale Price Index Inflation/i)).toBeInTheDocument();
    // Tables 001 and 017 are visible
    expect(screen.queryByText(/Population and Vital Statistics/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Employment in Public and Private Sectors/i)).not.toBeInTheDocument();
  });

  it('allows selecting tables and triggers selective monitoring run', async () => {
    const triggerSpy = vi.spyOn(monitoringApi, 'triggerRun').mockResolvedValue({
      message: 'Monitoring run completed',
      evaluated_count: 1,
      timestamp: '2026-09-30 12:00:00',
      selected_count: 1,
      successful_count: 1,
      changed_count: 0,
      failed_count: 0,
      results: [
        {
          table_id: 1,
          table_number: '001',
          table_name: 'Population and Vital Statistics',
          status: 'NO_NEW_DATA',
          change_detected: false,
          notification_sent: false,
        },
      ],
    });

    renderModal();

    await screen.findByText(/Population and Vital Statistics/i);

    // Click on Table 001 checkbox
    const checkboxes = screen.getAllByRole('checkbox');
    fireEvent.click(checkboxes[0]);

    expect(screen.getByText(/Selected:/i)).toBeInTheDocument();

    const runBtn = screen.getByRole('button', { name: /Run Monitoring \(1 Selected\)/i });
    expect(runBtn).not.toBeDisabled();
    fireEvent.click(runBtn);

    await waitFor(() => {
      expect(triggerSpy).toHaveBeenCalledWith({
        force_all: false,
        table_ids: [1],
      });
    });

    // Check summary result display
    expect(await screen.findByText(/Monitoring Run Summary/i)).toBeInTheDocument();
    expect(screen.getByRole('region', { name: /No New Data/i })).toBeInTheDocument();
  });
});
