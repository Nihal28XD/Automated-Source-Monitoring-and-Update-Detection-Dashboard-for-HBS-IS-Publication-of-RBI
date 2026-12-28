import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { WorkbookChangesModal } from '../components/tables/WorkbookChangesModal';
import type { TableItem, ArtifactChangeSummary, WorkbookChange } from '../types';

const mockSummary: ArtifactChangeSummary = {
  table_number: '142',
  table_name: 'Consumer Price Index - Rural and Urban',
  organization: 'Reserve Bank of India',
  current_baseline: {
    publication_title: 'Consumer Price Index Monthly Report',
    file_name: 'table142_cpi_baseline.xlsx',
    file_format: 'XLSX',
    reporting_period: '2024-25',
    source_upload_date: '2026-01-15T00:00:00Z',
    first_detected_at: '2026-01-15T10:00:00Z',
    last_downloaded_at: '2026-01-15T10:05:00Z',
    sha256: 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
    baseline_status: 'ACTIVE_BASELINE',
    document_url: 'https://rbi.org.in/table142.xlsx',
    download_available: true,
  },
  latest_comparison: {
    comparison_result: 'ARTIFACT_CONTENT_CHANGED',
    last_compared_at: '2026-01-16T12:00:00Z',
    new_artifact_discovered: false,
    is_different_from_baseline: true,
    old_file_name: 'table142_cpi_baseline.xlsx',
    new_file_name: 'table142_cpi_revised.xlsx',
    old_sha256: 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
    new_sha256: 'ca978112ca1bbdcafac231b39a23dc4da786eff8147c4e72b9807785afee48bb',
    summary: 'Silent revision detected: Cell values altered without URL modification.',
  },
  previous_versions: [
    {
      id: 1,
      version_id: 'v1',
      version_number: 1,
      file_name: 'table142_cpi_baseline.xlsx',
      sha256: 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
      detected_at: '2026-01-15T10:00:00Z',
      acquisition_method: 'AUTOMATED_DISCOVERY',
      validation_result: 'VALID',
      is_current: true,
      reporting_period: '2024-25',
      download_available: true,
    },
  ],
  granular_changes_count: 1,
};

const mockChanges: WorkbookChange[] = [
  {
    id: 1,
    table_id: 142,
    hbs_table_id: 142,
    to_artifact_id: 1,
    change_type: 'DATA_VALUE_CHANGED',
    worksheet_name: 'CPI_Combined',
    cell_reference: 'C14',
    row_context: 'General Index (All Groups)',
    column_context: 'January 2026',
    old_value: '185.2',
    new_value: '186.4',
    summary: 'Revised provisional inflation rate',
    detected_at: '2026-01-16T12:00:00Z',
    created_at: '2026-01-16T12:00:00Z',
  },
];

vi.mock('../api/tables', () => ({
  tablesApi: {
    getTableArtifactSummary: vi.fn().mockImplementation(() => Promise.resolve(mockSummary)),
    getTableChanges: vi.fn().mockImplementation(() => Promise.resolve(mockChanges)),
    getArtifactDownloadUrl: vi.fn((num, ver) => `/api/tables/${num}/artifacts/${ver}/download`),
  },
}));

const mockTable: TableItem = {
  table_id: 142,
  table_number: '142',
  table_name: 'Consumer Price Index - Rural and Urban',
  organization: 'Reserve Bank of India',
  source_url: 'https://rbi.org.in/cpi',
  active: true,
  status: 'CLEAN',
} as unknown as TableItem;

describe('WorkbookChangesModal Component - Artifact Change History', () => {
  it('renders Current Baseline Artifact card with complete metadata', async () => {
    render(
      <WorkbookChangesModal
        isOpen={true}
        onClose={vi.fn()}
        table={mockTable}
      />
    );

    await waitFor(() => {
      expect(screen.getByTestId('current-baseline-card')).toBeInTheDocument();
    });

    const baselineCard = screen.getByTestId('current-baseline-card');
    expect(within(baselineCard).getByText('Current Baseline Artifact')).toBeInTheDocument();
    expect(within(baselineCard).getByText('Consumer Price Index Monthly Report')).toBeInTheDocument();
    expect(within(baselineCard).getByText('table142_cpi_baseline.xlsx')).toBeInTheDocument();
    expect(within(baselineCard).getByText('2024-25')).toBeInTheDocument();
    expect(within(baselineCard).getByText('ACTIVE_BASELINE')).toBeInTheDocument();
    expect(within(baselineCard).getByText('Download Stored Baseline')).toBeInTheDocument();
  });

  it('renders Latest Comparison Result card with comparison badge and diff details', async () => {
    render(
      <WorkbookChangesModal
        isOpen={true}
        onClose={vi.fn()}
        table={mockTable}
      />
    );

    await waitFor(() => {
      expect(screen.getByTestId('latest-comparison-card')).toBeInTheDocument();
    });

    expect(screen.getByText(/Artifact Content Changed \(Silent SHA-256 Revision\)/i)).toBeInTheDocument();
    expect(screen.getByText(/Silent revision detected: Cell values altered without URL modification/i)).toBeInTheDocument();
    expect(screen.getByText('table142_cpi_revised.xlsx')).toBeInTheDocument();
  });

  it('renders Previous Artifact Versions card', async () => {
    render(
      <WorkbookChangesModal
        isOpen={true}
        onClose={vi.fn()}
        table={mockTable}
      />
    );

    await waitFor(() => {
      expect(screen.getByTestId('previous-versions-card')).toBeInTheDocument();
    });

    expect(screen.getByText(/Previous Artifact Versions \(1\)/i)).toBeInTheDocument();
    expect(screen.getByText('v1')).toBeInTheDocument();
    expect(screen.getByText('AUTOMATED_DISCOVERY')).toBeInTheDocument();
  });

  it('toggles collapsible Granular Cell-Level Diagnostics', async () => {
    render(
      <WorkbookChangesModal
        isOpen={true}
        onClose={vi.fn()}
        table={mockTable}
      />
    );

    await waitFor(() => {
      expect(screen.getByTestId('granular-cell-diagnostics')).toBeInTheDocument();
    });

    const toggleBtn = screen.getByRole('button', { name: /View Granular Cell-Level Diagnostics/i });
    expect(screen.queryByText('Sheet: CPI_Combined')).not.toBeInTheDocument();

    fireEvent.click(toggleBtn);

    await waitFor(() => {
      expect(screen.getByText('Sheet: CPI_Combined')).toBeInTheDocument();
      expect(screen.getByText('C14')).toBeInTheDocument();
      expect(screen.getByText('185.2')).toBeInTheDocument();
      expect(screen.getByText('186.4')).toBeInTheDocument();
    });
  });
});
