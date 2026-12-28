import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { AddTableModal } from '../components/tables/AddTableModal';
import { tablesApi } from '../api/tables';
import { onboardingApi } from '../api/onboarding';
import type { TableBrief } from '../types';

vi.mock('../api/tables', () => ({
  tablesApi: {
    createTable: vi.fn().mockResolvedValue({ success: true, table_number: '148' }),
    updateTable: vi.fn().mockResolvedValue({ success: true }),
    checkTableNow: vi.fn(),
  },
}));

vi.mock('../api/onboarding', () => ({
  onboardingApi: {
    inspectUrl: vi.fn(),
    saveOnboardedTable: vi.fn(),
    validateCandidate: vi.fn(),
  },
}));

const mockBriefTables: TableBrief[] = [
  {
    id: 1,
    table_number: '1',
    table_name: 'Key Indicators',
    organization: 'Reserve Bank of India',
    frequency: 'MONTHLY',
    access_method: 'API',
    active: true,
  },
];

describe('AddTableModal Component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders simplified Add New HBS-IS Table modal without Create New Monitored Table section or source copy (Section 1)', () => {
    render(
      <AddTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        briefTables={mockBriefTables}
      />
    );

    // Title is present
    expect(screen.getByText('Add New HBS-IS Table')).toBeInTheDocument();

    // Section 1: "Create New Monitored Table" section MUST be completely removed
    expect(screen.queryByText(/Create New Monitored Table/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Copy Configuration From Existing Table/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Select Fields to Copy/i)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^copy configuration$/i })).not.toBeInTheDocument();

    // Section 2: All 6 configuration fields are present
    expect(screen.getByPlaceholderText(/e\.g\. 142 or 001/i)).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/e\.g\. Consumer Price Index/i)).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/e\.g\. Reserve Bank of India/i)).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/https:\/\/www\.rbi\.org\.in/i)).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/e\.g\. Handbook of Statistics/i)).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/Comma-separated keywords/i)).toBeInTheDocument();

    // Section 3: Bottom buttons: ONLY Cancel and Save Table (Save & Add Next and Save & Run Check REMOVED)
    expect(screen.getByRole('button', { name: /save table/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /cancel/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /save & add next/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /save & run check/i })).not.toBeInTheDocument();

    // Section 5: Automatic Acquisition Pipeline informational section preserved
    expect(screen.getByTestId('automatic-acquisition-pipeline-card')).toBeInTheDocument();
    expect(screen.getByText(/Automatic Acquisition Pipeline/i)).toBeInTheDocument();
    expect(screen.getAllByText(/Automated Discovery/i).length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText(/Interactive Browser/i).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText(/Artifact Validation/i)).toBeInTheDocument();
  });

  it('supports sequential Enter-key navigation through all 6 fields to Save Table button without submitting (Section 4)', () => {
    render(
      <AddTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        briefTables={mockBriefTables}
      />
    );

    const tableNumberInput = screen.getByPlaceholderText(/e\.g\. 142 or 001/i);
    const tableNameInput = screen.getByPlaceholderText(/e\.g\. Consumer Price Index/i);
    const organizationInput = screen.getByPlaceholderText(/e\.g\. Reserve Bank of India/i);
    const sourceUrlInput = screen.getByPlaceholderText(/https:\/\/www\.rbi\.org\.in/i);
    const pubTitleInput = screen.getByPlaceholderText(/e\.g\. Handbook of Statistics/i);
    const pubKeywordsInput = screen.getByPlaceholderText(/Comma-separated keywords/i);
    const saveTableBtn = screen.getByRole('button', { name: /save table/i });

    // Fill in field 1 (Table Number) and press Enter
    fireEvent.change(tableNumberInput, { target: { value: '148' } });
    fireEvent.keyDown(tableNumberInput, { key: 'Enter', code: 'Enter' });

    // Focus moves to field 2 (Table Name)
    expect(document.activeElement).toBe(tableNameInput);
    expect(tablesApi.createTable).not.toHaveBeenCalled();

    // Fill in field 2 and press Enter
    fireEvent.change(tableNameInput, { target: { value: 'Money Stock Measures' } });
    fireEvent.keyDown(tableNameInput, { key: 'Enter', code: 'Enter' });

    // Focus moves to field 3 (Organization)
    expect(document.activeElement).toBe(organizationInput);
    expect(tablesApi.createTable).not.toHaveBeenCalled();

    // Press Enter in field 3
    fireEvent.keyDown(organizationInput, { key: 'Enter', code: 'Enter' });

    // Focus moves to field 4 (Website or Publication URL)
    expect(document.activeElement).toBe(sourceUrlInput);
    expect(tablesApi.createTable).not.toHaveBeenCalled();

    // Fill in field 4 and press Enter
    fireEvent.change(sourceUrlInput, { target: { value: 'https://rbi.org.in/scripts/BS_ViewBulletin.aspx' } });
    fireEvent.keyDown(sourceUrlInput, { key: 'Enter', code: 'Enter' });

    // Focus moves to field 5 (Publication Title)
    expect(document.activeElement).toBe(pubTitleInput);
    expect(tablesApi.createTable).not.toHaveBeenCalled();

    // Fill in field 5 and press Enter
    fireEvent.change(pubTitleInput, { target: { value: 'RBI Monthly Bulletin' } });
    fireEvent.keyDown(pubTitleInput, { key: 'Enter', code: 'Enter' });

    // Focus moves to field 6 (Publication Keywords)
    expect(document.activeElement).toBe(pubKeywordsInput);
    expect(tablesApi.createTable).not.toHaveBeenCalled();

    // Fill in field 6 and press Enter
    fireEvent.change(pubKeywordsInput, { target: { value: 'M3, money supply, currency' } });
    fireEvent.keyDown(pubKeywordsInput, { key: 'Enter', code: 'Enter' });

    // Focus moves to field 7 (Save Table button) without automatically submitting
    expect(document.activeElement).toBe(saveTableBtn);
    expect(tablesApi.createTable).not.toHaveBeenCalled();
  });

  it('clicking or pressing Enter on focused Save Table creates configuration without discovery or baseline (Section 3)', async () => {
    const mockOnSuccess = vi.fn();
    const mockOnClose = vi.fn();

    render(
      <AddTableModal
        isOpen={true}
        onClose={mockOnClose}
        onSuccess={mockOnSuccess}
        briefTables={mockBriefTables}
      />
    );

    const tableNumberInput = screen.getByPlaceholderText(/e\.g\. 142 or 001/i);
    const tableNameInput = screen.getByPlaceholderText(/e\.g\. Consumer Price Index/i);
    const organizationInput = screen.getByPlaceholderText(/e\.g\. Reserve Bank of India/i);
    const sourceUrlInput = screen.getByPlaceholderText(/https:\/\/www\.rbi\.org\.in/i);
    const pubTitleInput = screen.getByPlaceholderText(/e\.g\. Handbook of Statistics/i);
    const pubKeywordsInput = screen.getByPlaceholderText(/Comma-separated keywords/i);
    const saveTableBtn = screen.getByRole('button', { name: /save table/i });

    // Fill all fields
    fireEvent.change(tableNumberInput, { target: { value: '148' } });
    fireEvent.change(tableNameInput, { target: { value: 'Money Stock Measures' } });
    fireEvent.change(organizationInput, { target: { value: 'Reserve Bank of India' } });
    fireEvent.change(sourceUrlInput, { target: { value: 'https://rbi.org.in/scripts/BS_ViewBulletin.aspx' } });
    fireEvent.change(pubTitleInput, { target: { value: 'RBI Monthly Bulletin' } });
    fireEvent.change(pubKeywordsInput, { target: { value: 'M3, money supply' } });

    // Click Save Table
    fireEvent.click(saveTableBtn);

    await waitFor(() => {
      expect(tablesApi.createTable).toHaveBeenCalledWith(
        expect.objectContaining({
          table_number: '148',
          table_name: 'Money Stock Measures',
          organization: 'Reserve Bank of India',
          source_url: 'https://rbi.org.in/scripts/BS_ViewBulletin.aspx',
          website_url: 'https://rbi.org.in/scripts/BS_ViewBulletin.aspx',
          publication_title: 'RBI Monthly Bulletin',
          monitoring_endpoint_url: 'https://rbi.org.in/scripts/BS_ViewBulletin.aspx',
          publication_target: 'RBI Monthly Bulletin',
          publication_heading: 'RBI Monthly Bulletin',
          publication_keywords: 'M3, money supply',
          acquisition_strategy: 'AUTO',
          frequency: 'MONTHLY',
          active: true,
        })
      );
    });

    // Does NOT trigger Automated Discovery
    expect(onboardingApi.inspectUrl).not.toHaveBeenCalled();
    // Does NOT trigger baseline saving
    expect(onboardingApi.saveOnboardedTable).not.toHaveBeenCalled();

    // Calls onSuccess and onClose
    await waitFor(() => {
      expect(mockOnSuccess).toHaveBeenCalledWith(false);
      expect(mockOnClose).toHaveBeenCalled();
    });
  });

  it('validates duplicate table number in Add Table mode (Section 2)', async () => {
    render(
      <AddTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        briefTables={mockBriefTables} // Contains table_number '1'
      />
    );

    const tableNumberInput = screen.getByPlaceholderText(/e\.g\. 142 or 001/i);
    fireEvent.change(tableNumberInput, { target: { value: '1' } });

    const saveTableBtn = screen.getByRole('button', { name: /save table/i });
    fireEvent.click(saveTableBtn);

    await waitFor(() => {
      expect(screen.getByText(/Table Number "1" already exists/i)).toBeInTheDocument();
    });

    expect(tablesApi.createTable).not.toHaveBeenCalled();
  });

  it('allows saving a new table with Publication Keywords left completely blank', async () => {
    const mockOnSuccess = vi.fn();
    const mockOnClose = vi.fn();

    render(
      <AddTableModal
        isOpen={true}
        onClose={mockOnClose}
        onSuccess={mockOnSuccess}
        briefTables={mockBriefTables}
      />
    );

    // Verify label shows (Optional) and has no asterisk
    const label = screen.getByText(/Publication Keywords \(Optional\)/i);
    expect(label).toBeInTheDocument();
    expect(label.querySelector('.text-red-500')).toBeNull();

    // Fill all required fields but leave publication keywords empty
    fireEvent.change(screen.getByPlaceholderText(/e\.g\. 142 or 001/i), { target: { value: '149' } });
    fireEvent.change(screen.getByPlaceholderText(/e\.g\. Consumer Price Index/i), { target: { value: 'Exchange Rates' } });
    fireEvent.change(screen.getByPlaceholderText(/e\.g\. Reserve Bank of India/i), { target: { value: 'Reserve Bank of India' } });
    fireEvent.change(screen.getByPlaceholderText(/https:\/\/www\.rbi\.org\.in/i), { target: { value: 'https://rbi.org.in/fx' } });
    fireEvent.change(screen.getByPlaceholderText(/e\.g\. Handbook of Statistics/i), { target: { value: 'RBI FX Bulletin' } });

    // Click Save Table
    const saveTableBtn = screen.getByRole('button', { name: /save table/i });
    fireEvent.click(saveTableBtn);

    await waitFor(() => {
      expect(tablesApi.createTable).toHaveBeenCalledWith(
        expect.objectContaining({
          table_number: '149',
          table_name: 'Exchange Rates',
          organization: 'Reserve Bank of India',
          source_url: 'https://rbi.org.in/fx',
          publication_title: 'RBI FX Bulletin',
          publication_keywords: '',
        })
      );
    });

    await waitFor(() => {
      expect(mockOnSuccess).toHaveBeenCalledWith(false);
      expect(mockOnClose).toHaveBeenCalled();
    });
  });
});
