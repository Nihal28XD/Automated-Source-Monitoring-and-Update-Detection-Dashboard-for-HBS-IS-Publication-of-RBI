import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { EditTableModal } from '../components/tables/EditTableModal';
import { tablesApi } from '../api/tables';
import type { TableBrief, TableItem } from '../types';

vi.mock('../api/tables', () => ({
  tablesApi: {
    getAllBrief: vi.fn(),
    getTableCopyConfig: vi.fn(),
    updateTable: vi.fn(),
    verifyApiEndpoint: vi.fn(),
  },
}));

const mockTable17: TableItem = {
  table_id: 17,
  id: 17,
  table_number: '17',
  table_name: 'Policy Rates',
  organization: 'Reserve Bank of India',
  source_id: 1,
  source_name: 'RBI Portal',
  source_url: 'https://rbi.org.in/source17',
  base_source_url: 'https://rbi.org.in/source17',
  monitoring_endpoint_url: 'https://rbi.org.in/endpoint17',
  publication_target: 'Target Rates',
  publication_section: 'Section Rates',
  publication_variant: 'Variant Old',
  publication_keywords: 'repo, reverse',
  publication_exclude_keywords: 'draft',
  publication_heading: 'Existing Heading 17',
  publication_name: 'Existing Heading 17',
  publication_target_configured: true,
  configuration_incomplete: false,
  access_method: 'API',
  api_url: 'https://api.rbi.org.in/v1/rates',
  api_parameters: 'format=json&type=policy',
  api_status: 'AVAILABLE',
  publication_type: 'HTML',
  frequency: 'DAILY',
  expected_release: 'Daily',
  active: true,
  current_hash: 'hash17abc',
  current_hash_short: 'hash17ab',
  status: 'CLEAN',
  latest_publication: 'Policy Rates Sept 2026',
  latest_publication_date: '2026-09-09',
  last_checked: '2026-09-09 10:00:00',
  next_check: '2026-09-09 11:00:00',
  last_acquisition: '2026-09-09 10:00:00',
  is_due: false,
};

const mockBriefTables: TableBrief[] = [
  {
    id: 15,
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
];

const mockSourceConfig15 = {
  source_url: 'https://rbi.org.in/source15_new',
  monitoring_endpoint_url: 'https://rbi.org.in/endpoint15',
  organization: 'Reserve Bank of India',
  access_method: 'API',
  api_url: 'https://api.rbi.org.in/v1/data15',
  api_parameters: 'format=json&table=15',
  publication_heading: 'Handbook of Statistics on Indian Economy',
  publication_name: 'Handbook of Statistics on Indian Economy',
  publication_section: 'Section Real',
  publication_target: 'Target 15',
  publication_variant: 'Variant 15',
  publication_keywords: 'inflation, gdp',
  publication_exclude_keywords: 'archive',
  publication_type: 'JSON',
};

describe('EditTableModal Component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders modal with form fields and embedded CopyConfigDropdown', () => {
    render(
      <EditTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={mockTable17}
        briefTables={mockBriefTables}
      />
    );

    expect(screen.getByText(/Edit Table 17/i)).toBeInTheDocument();
    expect(screen.getByText(/Copy Configuration From Existing Table/i)).toBeInTheDocument();
    expect(screen.getByDisplayValue('Policy Rates')).toBeInTheDocument();
    expect(screen.getByDisplayValue('https://rbi.org.in/source17')).toBeInTheDocument();
    expect(screen.getByDisplayValue('https://rbi.org.in/endpoint17')).toBeInTheDocument();
    expect(screen.getByDisplayValue('Existing Heading 17')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /save changes/i })).toBeInTheDocument();
  });

  it('copies configuration into form without auto-saving to DB', async () => {
    (tablesApi.getTableCopyConfig as any).mockResolvedValueOnce(mockSourceConfig15);

    render(
      <EditTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={mockTable17}
        briefTables={mockBriefTables}
      />
    );

    const select = screen.getByDisplayValue(/Select source table to copy from/i);
    fireEvent.change(select, { target: { value: '15' } });

    const copyBtn = screen.getByRole('button', { name: /^copy configuration$/i });
    fireEvent.click(copyBtn);

    await waitFor(() => {
      expect(tablesApi.getTableCopyConfig).toHaveBeenCalledWith('15');
    });

    // Verify No Auto-Save Rule: updateTable must NOT be called on copy
    expect(tablesApi.updateTable).not.toHaveBeenCalled();

    // Verify form fields were updated with copied values
    await waitFor(() => {
      expect(screen.getByDisplayValue('https://rbi.org.in/source15_new')).toBeInTheDocument();
      expect(screen.getByDisplayValue('Handbook of Statistics on Indian Economy')).toBeInTheDocument();
      expect(screen.getByDisplayValue('https://api.rbi.org.in/v1/data15')).toBeInTheDocument();
      expect(screen.getByDisplayValue('format=json&table=15')).toBeInTheDocument();
    });

    // Verify Table identity was preserved
    expect(screen.getByDisplayValue('Policy Rates')).toBeInTheDocument();
  });

  it('enforces Blank-Value Rule: empty source fields clear destination values in form', async () => {
    const blankSourceConfig = {
      source_url: 'https://rbi.org.in/source15_new',
      monitoring_endpoint_url: '',
      organization: 'Reserve Bank of India',
      access_method: 'API',
      api_url: '',
      api_parameters: '',
      publication_heading: '',
      publication_name: '',
      publication_section: '',
      publication_target: '',
      publication_variant: '',
      publication_keywords: '',
      publication_exclude_keywords: '',
      publication_type: 'HTML',
    };

    (tablesApi.getTableCopyConfig as any).mockResolvedValueOnce(blankSourceConfig);

    render(
      <EditTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={mockTable17}
        briefTables={mockBriefTables}
      />
    );

    // Prior to copy, heading is 'Existing Heading 17'
    expect(screen.getByDisplayValue('Existing Heading 17')).toBeInTheDocument();

    const select = screen.getByDisplayValue(/Select source table to copy from/i);
    fireEvent.change(select, { target: { value: '15' } });

    const copyBtn = screen.getByRole('button', { name: /^copy configuration$/i });
    fireEvent.click(copyBtn);

    await waitFor(() => {
      expect(tablesApi.getTableCopyConfig).toHaveBeenCalledWith('15');
    });

    // The heading and api_parameters should now be cleared to empty string
    await waitFor(() => {
      expect(screen.queryByDisplayValue('Existing Heading 17')).not.toBeInTheDocument();
      expect(screen.queryByDisplayValue('format=json&type=policy')).not.toBeInTheDocument();
    });

    // No auto-save occurred
    expect(tablesApi.updateTable).not.toHaveBeenCalled();
  });

  it('persists copied changes only when user clicks Save Changes', async () => {
    (tablesApi.getTableCopyConfig as any).mockResolvedValueOnce(mockSourceConfig15);
    (tablesApi.updateTable as any).mockResolvedValueOnce({ success: true });

    const onSuccess = vi.fn();
    const onClose = vi.fn();

    render(
      <EditTableModal
        isOpen={true}
        onClose={onClose}
        onSuccess={onSuccess}
        table={mockTable17}
        briefTables={mockBriefTables}
      />
    );

    // Copy configuration
    const select = screen.getByDisplayValue(/Select source table to copy from/i);
    fireEvent.change(select, { target: { value: '15' } });

    const copyBtn = screen.getByRole('button', { name: /^copy configuration$/i });
    fireEvent.click(copyBtn);

    await waitFor(() => {
      expect(screen.getByDisplayValue('https://rbi.org.in/source15_new')).toBeInTheDocument();
    });

    // User explicitly clicks Save Changes
    const saveBtn = screen.getByRole('button', { name: /save changes/i });
    fireEvent.click(saveBtn);

    await waitFor(() => {
      expect(tablesApi.updateTable).toHaveBeenCalledTimes(1);
      expect(tablesApi.updateTable).toHaveBeenCalledWith(
        '17',
        expect.objectContaining({
          table_name: 'Policy Rates',
          source_url: 'https://rbi.org.in/source15_new',
          publication_heading: 'Handbook of Statistics on Indian Economy',
          api_url: 'https://api.rbi.org.in/v1/data15',
          api_parameters: 'format=json&table=15',
        })
      );
      expect(onSuccess).toHaveBeenCalledTimes(1);
      expect(onClose).toHaveBeenCalledTimes(1);
    });
  });
});
