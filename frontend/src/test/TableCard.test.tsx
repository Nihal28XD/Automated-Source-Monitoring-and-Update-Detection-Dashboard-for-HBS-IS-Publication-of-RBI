import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { TableCard, isValidSha256 } from '../components/tables/TableCard';
import type { TableItem } from '../types';

const mockTable: TableItem = {
  table_id: 142,
  table_number: '142',
  table_name: 'Consumer Price Index - Rural and Urban',
  organization: 'Ministry of Statistics and Programme Implementation',
  source_id: 1,
  source_name: 'MOSPI Portal',
  source_url: 'https://mospi.gov.in/cpi',
  monitoring_endpoint_url: 'https://mospi.gov.in/api/v1/cpi',
  publication_target: 'CPI Monthly Press Release',
  publication_section: 'Macroeconomic Aggregates',
  publication_variant: 'Rural and Urban Combined',
  publication_target_configured: true,
  configuration_incomplete: false,
  access_method: 'API',
  api_url: 'https://mospi.gov.in/api/v1/cpi',
  api_status: 'AVAILABLE',
  publication_type: 'JSON',
  frequency: 'MONTHLY',
  expected_release: '12th of every month',
  active: true,
  current_hash: 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
  current_hash_short: 'e3b0...b855',
  status: 'CLEAN',
  latest_publication: 'CPI Release for August 2026',
  latest_publication_date: '2026-09-01',
  last_checked: '2026-09-09 10:00:00',
  next_check: '2026-09-09 12:00:00',
  last_acquisition: '2026-09-09 10:00:00',
  is_due: false,
};

const createTestQueryClient = () =>
  new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });

const renderWithProviders = (ui: React.ReactElement) => {
  const queryClient = createTestQueryClient();
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>{ui}</MemoryRouter>
    </QueryClientProvider>
  );
};

describe('TableCard Component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Object.assign(navigator, {
      clipboard: {
        writeText: vi.fn().mockImplementation(() => Promise.resolve()),
      },
    });
  });

  it('renders table details, number, and status pill', () => {
    renderWithProviders(
      <TableCard
        table={mockTable}
        onCopy={vi.fn()}
        onViewHistory={vi.fn()}
      />
    );

    expect(screen.getByText(/Table 142 — Consumer Price Index - Rural and Urban/i)).toBeInTheDocument();
    expect(screen.getByText('Ministry of Statistics and Programme Implementation')).toBeInTheDocument();
    expect(screen.queryByText('CLEAN')).not.toBeInTheDocument();
  });

  it('does NOT render separate Edit or Publications buttons in the action toolbar', () => {
    renderWithProviders(
      <TableCard
        table={mockTable}
        onCopy={vi.fn()}
        onViewHistory={vi.fn()}
      />
    );

    expect(screen.queryByRole('button', { name: /^edit$/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^publications$/i })).not.toBeInTheDocument();
  });

  it('triggers onCheck callback when Check button is clicked', () => {
    const onCheck = vi.fn();
    renderWithProviders(
      <TableCard
        table={mockTable}
        onCheck={onCheck}
        onCopy={vi.fn()}
        onViewHistory={vi.fn()}
      />
    );

    const checkBtn = screen.getByRole('button', { name: /^check$/i });
    fireEvent.click(checkBtn);
    expect(onCheck).toHaveBeenCalledWith(mockTable);
  });

  it('triggers onConfigureSource callback when Configure Source button is clicked', () => {
    const onConfigureSource = vi.fn();
    renderWithProviders(
      <TableCard
        table={mockTable}
        onConfigureSource={onConfigureSource}
        onCopy={vi.fn()}
        onViewHistory={vi.fn()}
      />
    );

    const configBtn = screen.getByRole('button', { name: /configure source/i });
    fireEvent.click(configBtn);
    expect(onConfigureSource).toHaveBeenCalledWith(mockTable);
  });

  it('triggers onCopy callback when Copy button is clicked', () => {
    const onCopy = vi.fn();
    renderWithProviders(
      <TableCard
        table={mockTable}
        onCopy={onCopy}
        onViewHistory={vi.fn()}
      />
    );

    const copyBtn = screen.getByRole('button', { name: /^copy$/i });
    fireEvent.click(copyBtn);
    expect(onCopy).toHaveBeenCalledWith(mockTable);
  });

  it('renders Delete button and triggers onDelete callback when clicked', () => {
    const onDelete = vi.fn();
    renderWithProviders(
      <TableCard
        table={mockTable}
        onCopy={vi.fn()}
        onViewHistory={vi.fn()}
        onDelete={onDelete}
      />
    );

    const deleteBtn = screen.getByRole('button', { name: /^delete$/i });
    expect(deleteBtn).toBeInTheDocument();
    fireEvent.click(deleteBtn);
    expect(onDelete).toHaveBeenCalledWith(mockTable);
  });

  // --- SHA-256 Hash Display & Persistence Regression Tests ---

  it('displays valid 64-character SHA-256 hash in truncated format and toggles to full hash on click', () => {
    renderWithProviders(
      <TableCard
        table={mockTable}
        onCopy={vi.fn()}
        onViewHistory={vi.fn()}
      />
    );

    const rawHash = mockTable.current_hash!;
    // Should display truncated format: 16 chars...8 chars
    const expectedTruncated = `${rawHash.slice(0, 16)}...${rawHash.slice(-8)}`;
    expect(screen.getByText(expectedTruncated)).toBeInTheDocument();

    // Click code snippet to toggle full hash
    const hashCodeElement = screen.getByText(expectedTruncated);
    fireEvent.click(hashCodeElement);

    // Now full 64 characters should be visible
    expect(screen.getByText(rawHash)).toBeInTheDocument();

    // Click again to toggle back to truncated format
    fireEvent.click(screen.getByText(rawHash));
    expect(screen.getByText(expectedTruncated)).toBeInTheDocument();
  });

  it('Copy Hash button copies the complete 64-character hash, not the truncated text', () => {
    renderWithProviders(
      <TableCard
        table={mockTable}
        onCopy={vi.fn()}
        onViewHistory={vi.fn()}
      />
    );

    const copyHashBtn = screen.getByRole('button', { name: /copy hash/i });
    expect(copyHashBtn).toBeInTheDocument();
    fireEvent.click(copyHashBtn);

    // Verify full 64-character hash was delivered to navigator.clipboard.writeText
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith(mockTable.current_hash!);
  });

  it('renders "Not available" when current_hash is "hash_once" and never renders "hash_once"', () => {
    const tableWithHashOnce: TableItem = {
      ...mockTable,
      table_number: '005',
      table_name: 'State-wise Maternal Mortality Ratio',
      current_hash: 'hash_once',
      current_hash_short: 'hash_once',
    };

    renderWithProviders(
      <TableCard
        table={tableWithHashOnce}
        onCopy={vi.fn()}
        onViewHistory={vi.fn()}
      />
    );

    expect(screen.getByText('Not available')).toBeInTheDocument();
    expect(screen.queryByText('hash_once')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /copy hash/i })).not.toBeInTheDocument();
  });

  it('renders "Not available" when current_hash is null, empty, or undefined', () => {
    const tableWithoutHash: TableItem = {
      ...mockTable,
      table_number: '006',
      table_name: 'Infant Mortality',
      current_hash: null as any,
      current_hash_short: null as any,
    };

    renderWithProviders(
      <TableCard
        table={tableWithoutHash}
        onCopy={vi.fn()}
        onViewHistory={vi.fn()}
      />
    );

    expect(screen.getByText('Not available')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /copy hash/i })).not.toBeInTheDocument();
  });

  it('isValidSha256 validates 64-hex strings and rejects placeholders', () => {
    const validHash = 'dbd5008ffba5122d222775fc711a3a050867f65f06d9a2afb513311dc7031d05';
    expect(isValidSha256(validHash)).toBe(true);
    expect(isValidSha256(validHash.toUpperCase())).toBe(true);

    expect(isValidSha256('hash_once')).toBe(false);
    expect(isValidSha256('pending')).toBe(false);
    expect(isValidSha256('null')).toBe(false);
    expect(isValidSha256('undefined')).toBe(false);
    expect(isValidSha256('none')).toBe(false);
    expect(isValidSha256('n/a')).toBe(false);
    expect(isValidSha256('—')).toBe(false);
    expect(isValidSha256('')).toBe(false);
    expect(isValidSha256(null)).toBe(false);
    expect(isValidSha256(undefined)).toBe(false);
    expect(isValidSha256('123456')).toBe(false);
  });
});
