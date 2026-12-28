import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { CopyConfigDropdown } from '../components/tables/CopyConfigDropdown';
import { tablesApi } from '../api/tables';
import type { TableBrief } from '../types';

vi.mock('../api/tables', () => ({
  tablesApi: {
    getTableCopyConfig: vi.fn(),
  },
}));

const mockTables: TableBrief[] = [
  {
    id: 1,
    table_number: '15',
    table_name: 'Key Indicators',
    organization: 'Reserve Bank of India',
    frequency: 'MONTHLY',
    access_method: 'API',
    active: true,
    source_url: 'https://rbi.org.in/source15',
    publication_heading: 'Handbook of Statistics',
    publication_name: 'Handbook of Statistics',
  },
  {
    id: 2,
    table_number: '17',
    table_name: 'Policy Rates',
    organization: 'Reserve Bank of India',
    frequency: 'DAILY',
    access_method: 'API',
    active: true,
    source_url: 'https://rbi.org.in/source17',
  },
];

const mockSourceConfig15 = {
  source_url: 'https://rbi.org.in/source15',
  monitoring_endpoint_url: 'https://rbi.org.in/endpoint15',
  organization: 'Reserve Bank of India',
  access_method: 'API',
  api_url: 'https://api.rbi.org.in/v1/data15',
  api_parameters: 'format=json&table=15',
  publication_heading: 'Handbook of Statistics',
  publication_name: 'Handbook of Statistics',
  publication_section: 'Section 1',
  publication_target: 'Target 15',
  publication_variant: 'Variant 15',
  publication_keywords: 'interest, repo',
  publication_exclude_keywords: 'archive',
  publication_type: 'JSON',
};

describe('CopyConfigDropdown Component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders dropdown and copy button initially disabled', () => {
    const onSelect = vi.fn();
    render(<CopyConfigDropdown tables={mockTables} onSelectTableConfig={onSelect} />);

    expect(screen.getByText('Copy Configuration From Existing Table')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /copy configuration/i })).toBeDisabled();
    expect(screen.getByRole('combobox')).toBeInTheDocument();
  });

  it('excludes currentTableNumber from candidate options', () => {
    render(
      <CopyConfigDropdown
        tables={mockTables}
        currentTableNumber="17"
        onCopyConfig={vi.fn()}
      />
    );

    expect(screen.getByText(/Table 15/i)).toBeInTheDocument();
    expect(screen.queryByText(/Table 17/i)).not.toBeInTheDocument();
  });

  it('enables copy button when a source table is selected and fetches full copy configuration', async () => {
    (tablesApi.getTableCopyConfig as any).mockResolvedValueOnce(mockSourceConfig15);

    const onCopyConfig = vi.fn();
    const onSelectTableConfig = vi.fn();

    render(
      <CopyConfigDropdown
        tables={mockTables}
        currentTableNumber="17"
        onCopyConfig={onCopyConfig}
        onSelectTableConfig={onSelectTableConfig}
      />
    );

    const select = screen.getByRole('combobox');
    fireEvent.change(select, { target: { value: '15' } });

    const copyBtn = screen.getByRole('button', { name: /copy configuration/i });
    expect(copyBtn).not.toBeDisabled();

    fireEvent.click(copyBtn);

    await waitFor(() => {
      expect(tablesApi.getTableCopyConfig).toHaveBeenCalledWith('15');
    });

    await waitFor(() => {
      expect(onCopyConfig).toHaveBeenCalledTimes(1);
      expect(onSelectTableConfig).toHaveBeenCalledTimes(1);
    });

    expect(onCopyConfig).toHaveBeenCalledWith(
      expect.objectContaining({
        table_number: '15',
        source_url: 'https://rbi.org.in/source15',
        api_url: 'https://api.rbi.org.in/v1/data15',
        publication_heading: 'Handbook of Statistics',
      }),
      expect.objectContaining({
        source_url: true,
        api_url: true,
        publication_heading: true,
      })
    );

    // Confirmation banner is shown
    expect(screen.getByText(/Configuration copied from Table 15\. Review the changes below before saving\./i)).toBeInTheDocument();
  });

  it('handles Clear All and Select All buttons for field checkboxes', async () => {
    render(<CopyConfigDropdown tables={mockTables} onCopyConfig={vi.fn()} />);

    const select = screen.getByRole('combobox');
    fireEvent.change(select, { target: { value: '15' } });

    const clearAllBtn = screen.getByRole('button', { name: /clear all/i });
    fireEvent.click(clearAllBtn);

    // Check that warning appears and copy button is disabled
    expect(screen.getByText(/please select at least one field to copy/i)).toBeInTheDocument();
    const copyBtn = screen.getByRole('button', { name: /copy configuration/i });
    expect(copyBtn).toBeDisabled();

    // Select All
    const selectAllBtn = screen.getByRole('button', { name: /select all/i });
    fireEvent.click(selectAllBtn);

    expect(copyBtn).not.toBeDisabled();
    expect(screen.queryByText(/please select at least one field to copy/i)).not.toBeInTheDocument();
  });

  it('filters tables by search query', () => {
    render(<CopyConfigDropdown tables={mockTables} onCopyConfig={vi.fn()} />);

    const searchInput = screen.getByPlaceholderText(/filter tables/i);
    fireEvent.change(searchInput, { target: { value: 'Key Indicators' } });

    expect(screen.getByText(/Table 15/i)).toBeInTheDocument();
    expect(screen.queryByText(/Table 17/i)).not.toBeInTheDocument();
  });

  it('allows toggling individual field checkboxes', async () => {
    (tablesApi.getTableCopyConfig as any).mockResolvedValueOnce(mockSourceConfig15);
    const onCopyConfig = vi.fn();

    render(
      <CopyConfigDropdown
        tables={mockTables}
        currentTableNumber="17"
        onCopyConfig={onCopyConfig}
      />
    );

    const select = screen.getByRole('combobox');
    fireEvent.change(select, { target: { value: '15' } });

    // Uncheck Official API Endpoint
    const apiFieldCheckbox = screen.getByLabelText(/official api endpoint/i);
    fireEvent.click(apiFieldCheckbox);

    const copyBtn = screen.getByRole('button', { name: /copy configuration/i });
    fireEvent.click(copyBtn);

    await waitFor(() => {
      expect(onCopyConfig).toHaveBeenCalledWith(
        expect.anything(),
        expect.objectContaining({
          api_url: false,
          source_url: true,
        })
      );
    });
  });
});
