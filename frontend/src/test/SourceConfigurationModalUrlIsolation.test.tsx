import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { SourceConfigurationModal } from '../components/tables/SourceConfigurationModal';
import { TableCard } from '../components/tables/TableCard';

vi.mock('../api/tablesApi', () => ({
  tablesApi: {
    updateTable: vi.fn().mockResolvedValue({ success: true }),
    createTable: vi.fn().mockResolvedValue({ success: true }),
    checkTable: vi.fn().mockResolvedValue({}),
  },
}));

vi.mock('../api/onboardingApi', () => ({
  onboardingApi: {
    inspectUrl: vi.fn(),
    saveTable: vi.fn(),
    closeInteractiveBrowserSession: vi.fn(),
  },
}));

const RBI_URL = 'https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages';
const PMGSY_URL = 'https://pmgsy.dord.gov.in/dbweb';
const T109_URL = 'https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Table109';

const makeTable = (overrides: Record<string, any> = {}) => ({
  id: 110,
  table_id: 110,
  table_number: '110',
  table_name: 'Consumer Price Index',
  organization: 'RBI',
  website_url: RBI_URL,
  monitoring_endpoint_url: RBI_URL,
  // Simulate legacy/shared parent source_url being PMGSY
  source_url: PMGSY_URL,
  publication_target: 'Consumer Price Index - Rural, Urban, Combined',
  publication_keywords: '',
  frequency: 'MONTHLY',
  access_method: 'AUTO',
  publication_type: 'AUTO',
  active: true,
  ...overrides,
});

function renderWithQuery(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={qc}>{ui}</QueryClientProvider>
    </MemoryRouter>,
  );
}

describe('SourceConfigurationModal URL Isolation (Table 110)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('displays Table 110 website_url on both TableCard and Configure Source even if shared source_url differs', () => {
    const t110 = makeTable();
    renderWithQuery(
      <>
        <TableCard table={t110 as any} onViewHistory={vi.fn()} onConfigureSource={vi.fn()} onCopy={vi.fn()} />
        <SourceConfigurationModal
          isOpen={true}
          onClose={vi.fn()}
          mode="configure"
          table={t110 as any}
          briefTables={[]}
          onSuccess={vi.fn()}
        />
      </>,
    );

    const urlInput = screen.getByLabelText(/Website or Publication URL/i) as HTMLInputElement;
    expect(urlInput.value).toBe(RBI_URL);
    expect(urlInput.value).not.toBe(PMGSY_URL);
  });

  it('resets form state when switching from Table 109 to Table 110', () => {
    const t109 = makeTable({
      id: 109,
      table_id: 109,
      table_number: '109',
      table_name: 'Wholesale Price Index',
      website_url: T109_URL,
      monitoring_endpoint_url: T109_URL,
      source_url: PMGSY_URL,
    });
    const t110 = makeTable();

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { rerender } = render(
      <QueryClientProvider client={qc}>
        <SourceConfigurationModal
          isOpen={true}
          onClose={vi.fn()}
          mode="configure"
          table={t109 as any}
          briefTables={[]}
          onSuccess={vi.fn()}
        />
      </QueryClientProvider>,
    );

    const urlInput = screen.getByLabelText(/Website or Publication URL/i) as HTMLInputElement;
    expect(urlInput.value).toBe(T109_URL);

    rerender(
      <QueryClientProvider client={qc}>
        <SourceConfigurationModal
          isOpen={true}
          onClose={vi.fn()}
          mode="configure"
          table={t110 as any}
          briefTables={[]}
          onSuccess={vi.fn()}
        />
      </QueryClientProvider>,
    );

    expect(urlInput.value).toBe(RBI_URL);
  });
});
