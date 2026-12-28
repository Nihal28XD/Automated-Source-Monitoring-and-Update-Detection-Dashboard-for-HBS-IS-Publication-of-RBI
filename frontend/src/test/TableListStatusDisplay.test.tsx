import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { TableCard } from '../components/tables/TableCard';
import { StatusPill } from '../components/common/StatusPill';
import { getTableListStatusDisplay } from '../utils/formatters';
import type { TableItem } from '../types';

vi.mock('../api/tables', () => ({
  tablesApi: {
    checkTable: vi.fn(),
    toggleActive: vi.fn(),
    toggleHidden: vi.fn(),
  },
}));

const makeTable = (overrides: Partial<TableItem> = {}): TableItem => ({
  id: 63,
  table_id: 63,
  source_id: 24,
  source_name: 'Unified Portal for Agricultural Statistics',
  table_number: '063',
  table_name: 'State-wise Production of Non-Foodgrains - Oilseeds',
  organization: 'Unified Portal for Agricultural Statistics',
  website_url: 'https://upag.gov.in/area-productivity',
  source_url: 'https://upag.gov.in/area-productivity',
  monitoring_endpoint_url: 'https://upag.gov.in/area-productivity',
  publication_title: 'Total Oilseeds',
  publication_target: 'Total Oilseeds',
  publication_keywords: 'production',
  frequency: 'DAILY',
  active: true,
  is_hidden: false,
  last_check_status: 'NO_NEW_DATA',
  status: 'NO_NEW_DATA',
  current_hash: '5da7919585672ff003016147a04f9cdac8b86485706fe4f71481bdf7ee5bc54b',
  ...overrides,
} as TableItem);

const renderCard = (table: TableItem) => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <TableCard
          table={table}
          onCopy={vi.fn()}
          onViewHistory={vi.fn()}
        />
      </MemoryRouter>
    </QueryClientProvider>
  );
};

describe('HBS Tables List Status Simplification', () => {
  it('1. displays "New Data Detected" with green indicator for new data statuses', () => {
    for (const st of ['UPDATED', 'NEW_DATA_DETECTED', 'NEW_PUBLICATION', 'CONTENT_CHANGED'] as const) {
      const { unmount } = renderCard(makeTable({ last_check_status: st, status: st }));
      const pill = screen.getByTestId('table-list-status-pill');
      expect(pill).toHaveTextContent('New Data Detected');
      expect(pill).toHaveClass('updated');
      unmount();
    }
  });

  it('2. displays "No New Data" with neutral grey indicator for unchanged successful check', () => {
    for (const st of ['NO_NEW_DATA', 'NO_CHANGE'] as const) {
      const { unmount } = renderCard(makeTable({ last_check_status: st, status: st }));
      const pill = screen.getByTestId('table-list-status-pill');
      expect(pill).toHaveTextContent('No New Data');
      expect(pill).toHaveClass('no-new-data');
      unmount();
    }
  });

  it.each([
    'SOURCE_UNAVAILABLE',
    'DISCOVERY_FAILED',
    'API_FAILED',
    'TECHNICAL_FAILURE',
    'VALIDATION_FAILED',
    'ACQUISITION_FAILED',
    'HTTP_ERROR',
    'SSL_ERROR',
    'BROWSER_LAUNCH_FAILED',
    'MANUAL_DOWNLOAD_REQUIRED',
    'CONFIGURATION_ERROR',
    'ERROR',
    'FAILED',
  ])('3-6 & 9. hides technical/failure status "%s" and never displays it as No New Data', (errStatus) => {
    renderCard(makeTable({ last_check_status: errStatus, status: errStatus }));
    expect(screen.queryByTestId('table-list-status-pill')).not.toBeInTheDocument();
    expect(screen.queryByText(/No New Data/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/New Data Detected/i)).not.toBeInTheDocument();
    expect(screen.queryByText(new RegExp(errStatus.replace(/_/g, '[_ ]'), 'i'))).not.toBeInTheDocument();
  });

  it('7. successfully configured table with old discovery failure displays no error badge', () => {
    renderCard(
      makeTable({
        last_check_status: 'DISCOVERY_FAILED',
        status: 'DISCOVERY_FAILED',
        dashboard_parameters: '{"crop":"Total Oil Seeds","metric":"Production"}',
      })
    );
    expect(screen.queryByTestId('table-list-status-pill')).not.toBeInTheDocument();
    expect(screen.queryByText(/DISCOVERY/i)).not.toBeInTheDocument();
  });

  it('8. table with no successful monitoring history displays no result badge', () => {
    for (const emptyStatus of [null, undefined, '', 'PENDING']) {
      const { unmount } = renderCard(
        makeTable({
          last_check_status: emptyStatus as any,
          status: emptyStatus as any,
          current_hash: null,
        })
      );
      expect(screen.queryByTestId('table-list-status-pill')).not.toBeInTheDocument();
      unmount();
    }
  });

  it('10. internal status and diagnostic data remain available in default StatusPill and mapper', () => {
    expect(getTableListStatusDisplay('SOURCE_UNAVAILABLE')).toBeNull();
    expect(getTableListStatusDisplay('UPDATED')?.label).toBe('New Data Detected');
    expect(getTableListStatusDisplay('NO_NEW_DATA')?.label).toBe('No New Data');

    const { container } = render(<StatusPill status="SOURCE_UNAVAILABLE" />);
    expect(container.textContent).toContain('SOURCE UNAVAILABLE');
  });
});
