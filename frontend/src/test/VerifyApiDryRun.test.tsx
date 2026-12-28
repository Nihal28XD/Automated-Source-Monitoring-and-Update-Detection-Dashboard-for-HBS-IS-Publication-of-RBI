import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { EditTableModal } from '../components/tables/EditTableModal';
import { tablesApi } from '../api/tables';
import { ApiError } from '../api/client';
import type { TableBrief, TableItem, ApiVerificationResult } from '../types';

vi.mock('../api/tables', () => ({
  tablesApi: {
    getAllBrief: vi.fn().mockResolvedValue([]),
    getTableCopyConfig: vi.fn().mockResolvedValue({}),
    updateTable: vi.fn().mockResolvedValue({ success: true }),
    verifyApiEndpoint: vi.fn(),
  },
}));

const mockTable: TableItem = {
  table_id: 42,
  id: 42,
  table_number: '42',
  table_name: 'Macroeconomic Indicators',
  organization: 'Office of the Registrar General & Census Commissioner',
  source_id: 5,
  source_name: 'Census Portal',
  source_url: 'https://censusindia.gov.in/source42',
  base_source_url: 'https://censusindia.gov.in/source42',
  monitoring_endpoint_url: 'https://censusindia.gov.in/endpoint42',
  publication_target: 'SRS-BULLETIN',
  publication_section: 'Vital Statistics',
  publication_variant: 'Bulletin 2024',
  publication_keywords: 'birth rate, death rate',
  publication_exclude_keywords: 'provisional',
  publication_heading: 'SRS Bulletin Vital Statistics',
  publication_name: 'SRS Bulletin Vital Statistics',
  publication_target_configured: true,
  configuration_incomplete: false,
  access_method: 'API',
  api_url: 'https://censusindia.gov.in/nada/index.php/api/catalog/search/',
  api_parameters: 'sk=SRSB&include_resources=true',
  api_status: 'AVAILABLE',
  publication_type: 'JSON',
  frequency: 'ANNUAL',
  expected_release: 'Annual',
  active: true,
  current_hash: 'hash42abc',
  current_hash_short: 'hash42ab',
  status: 'CLEAN',
  latest_publication: 'SRS Bulletin 2024',
  latest_publication_date: '2026-09-01',
  last_checked: '2026-09-09 10:00:00',
  next_check: '2026-09-10 10:00:00',
  last_acquisition: '2026-09-09 10:00:00',
  is_due: false,
};

const mockBriefs: TableBrief[] = [];

describe('Verify Official API Endpoint (Dry Run Test) UI Lifecycle', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('1. Renders verification expander and fields inside EditTableModal', () => {
    render(
      <EditTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={mockTable}
        briefTables={mockBriefs}
      />
    );

    const expanderBtn = screen.getByText(/Verify Official API Endpoint \(Dry Run Test\)/i);
    expect(expanderBtn).toBeInTheDocument();

    // Open verification section
    fireEvent.click(expanderBtn);

    expect(screen.getByText(/Perform an immediate read-only test of the official API endpoint/i)).toBeInTheDocument();
    expect(screen.getByPlaceholderText('https://...')).toBeInTheDocument();
    expect(screen.getByPlaceholderText('sk=SRSB&include_resources=true')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Run API Verification/i })).toBeInTheDocument();
  });

  it('2. URL input updates state cleanly', () => {
    render(
      <EditTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={mockTable}
        briefTables={mockBriefs}
      />
    );

    fireEvent.click(screen.getByText(/Verify Official API Endpoint \(Dry Run Test\)/i));
    const urlInput = screen.getByPlaceholderText('https://...');
    fireEvent.change(urlInput, { target: { value: 'https://censusindia.gov.in/api/v2/test' } });

    expect((urlInput as HTMLInputElement).value).toBe('https://censusindia.gov.in/api/v2/test');
  });

  it('3. Parameters input updates state cleanly', () => {
    render(
      <EditTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={mockTable}
        briefTables={mockBriefs}
      />
    );

    fireEvent.click(screen.getByText(/Verify Official API Endpoint \(Dry Run Test\)/i));
    const paramsInput = screen.getByPlaceholderText('sk=SRSB&include_resources=true');
    fireEvent.change(paramsInput, { target: { value: 'format=json&limit=10' } });

    expect((paramsInput as HTMLInputElement).value).toBe('format=json&limit=10');
  });

  it('4 & 5. Calls tablesApi.verifyApiEndpoint with correct FastAPI URL and payload', async () => {
    const mockSuccess: ApiVerificationResult = {
      success: true,
      http_status: 200,
      content_type: 'application/json',
      response_time_ms: 145,
      records_found: 10,
      accepted_candidates_count: 2,
      rejected_candidates_count: 8,
      publication_title: 'SRS Bulletin 2024 (SRS)',
      document_url: 'https://censusindia.gov.in/downloads/srs2024.pdf',
      file_hash: 'a1b2c3d4e5f67890abcdef1234567890',
      status: 'VERIFIED',
    };
    (tablesApi.verifyApiEndpoint as any).mockResolvedValueOnce(mockSuccess);

    render(
      <EditTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={mockTable}
        briefTables={mockBriefs}
      />
    );

    fireEvent.click(screen.getByText(/Verify Official API Endpoint \(Dry Run Test\)/i));
    const runBtn = screen.getByRole('button', { name: /Run API Verification/i });
    fireEvent.click(runBtn);

    await waitFor(() => {
      expect(tablesApi.verifyApiEndpoint).toHaveBeenCalledWith(
        expect.objectContaining({
          api_url: 'https://censusindia.gov.in/nada/index.php/api/catalog/search/',
          publication_target: 'SRS-BULLETIN',
          publication_section: 'Vital Statistics',
          publication_variant: 'Bulletin 2024',
          publication_keywords: 'birth rate, death rate',
          publication_exclude_keywords: 'provisional',
          table_name: 'Macroeconomic Indicators',
          organization: 'Office of the Registrar General & Census Commissioner',
          api_parameters: 'sk=SRSB&include_resources=true',
        })
      );
    });
  });

  it('6, 7, 8, 9, 10, 11. Renders loading state and successful outcome with HTTP status, latency, records, and accepted count', async () => {
    let resolveVerification: (val: any) => void;
    const pendingPromise = new Promise((resolve) => {
      resolveVerification = resolve;
    });
    (tablesApi.verifyApiEndpoint as any).mockReturnValueOnce(pendingPromise);

    render(
      <EditTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={mockTable}
        briefTables={mockBriefs}
      />
    );

    fireEvent.click(screen.getByText(/Verify Official API Endpoint \(Dry Run Test\)/i));
    const runBtn = screen.getByRole('button', { name: /Run API Verification/i });
    fireEvent.click(runBtn);

    // 6. Loading state
    expect(screen.getByText(/Verifying API Endpoint\.\.\./i)).toBeInTheDocument();
    expect(runBtn).toBeDisabled();

    // Resolve with success payload
    const mockSuccess: ApiVerificationResult = {
      success: true,
      http_status: 200,
      content_type: 'application/json',
      response_time_ms: 185,
      records_found: 25,
      accepted_candidates_count: 5,
      rejected_candidates_count: 20,
      publication_title: 'SRS Bulletin 2024 Final',
      document_url: 'https://censusindia.gov.in/downloads/bulletin.pdf',
      file_hash: '9f8e7d6c5b4a31209f8e7d6c5b4a3120',
      status: 'VERIFIED',
    };
    resolveVerification!(mockSuccess);

    // 7. Success rendered
    await waitFor(() => {
      expect(screen.getByText(/API Connection: SUCCESS \| Validation: SUCCESS \(Status: VERIFIED\)/i)).toBeInTheDocument();
    });

    // 8. HTTP status
    expect(screen.getByText(/HTTP Status:/i)).toBeInTheDocument();
    expect(screen.getByText('200')).toBeInTheDocument();

    // 9. Latency
    expect(screen.getByText(/185 ms/i)).toBeInTheDocument();

    // 10. Records found
    expect(screen.getByText('25')).toBeInTheDocument();

    // 11. Accepted count
    expect(screen.getByText('5')).toBeInTheDocument();

    // Document and publication title
    expect(screen.getByText(/SRS Bulletin 2024 Final/i)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'https://censusindia.gov.in/downloads/bulletin.pdf' })).toBeInTheDocument();
  });

  it('12. Displays backend 400 validation error correctly without crashing', async () => {
    (tablesApi.verifyApiEndpoint as any).mockRejectedValueOnce(
      new ApiError("Access to loopback address '127.0.0.1' is forbidden for API verification", 400)
    );

    render(
      <EditTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={mockTable}
        briefTables={mockBriefs}
      />
    );

    fireEvent.click(screen.getByText(/Verify Official API Endpoint \(Dry Run Test\)/i));
    const runBtn = screen.getByRole('button', { name: /Run API Verification/i });
    fireEvent.click(runBtn);

    await waitFor(() => {
      expect(
        screen.getByText(/API Verification Failed: Access to loopback address '127.0.0.1' is forbidden/i)
      ).toBeInTheDocument();
    });

    // Renders actual HTTP 400 status
    expect(screen.getByText('400')).toBeInTheDocument();
  });

  it('13. Displays backend 401/403 authorization error correctly', async () => {
    (tablesApi.verifyApiEndpoint as any).mockRejectedValueOnce(
      new ApiError('API Key Required or Invalid', 403)
    );

    render(
      <EditTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={mockTable}
        briefTables={mockBriefs}
      />
    );

    fireEvent.click(screen.getByText(/Verify Official API Endpoint \(Dry Run Test\)/i));
    const runBtn = screen.getByRole('button', { name: /Run API Verification/i });
    fireEvent.click(runBtn);

    await waitFor(() => {
      expect(
        screen.getByText(/Authentication error \(403\): API Key Required or Invalid/i)
      ).toBeInTheDocument();
    });
    expect(screen.getByText('403')).toBeInTheDocument();
  });

  it('14. Displays backend 500 error correctly', async () => {
    (tablesApi.verifyApiEndpoint as any).mockRejectedValueOnce(
      new ApiError('Internal Server Error: Database timeout', 500)
    );

    render(
      <EditTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={mockTable}
        briefTables={mockBriefs}
      />
    );

    fireEvent.click(screen.getByText(/Verify Official API Endpoint \(Dry Run Test\)/i));
    const runBtn = screen.getByRole('button', { name: /Run API Verification/i });
    fireEvent.click(runBtn);

    await waitFor(() => {
      expect(
        screen.getByText(/Backend server error \(500\): Internal Server Error: Database timeout/i)
      ).toBeInTheDocument();
    });
    expect(screen.getByText('500')).toBeInTheDocument();
  });

  it('15. Displays descriptive message for network failure instead of generic unhandled crash', async () => {
    (tablesApi.verifyApiEndpoint as any).mockRejectedValueOnce(
      new ApiError('Unable to connect to monitoring backend', 0)
    );

    render(
      <EditTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={mockTable}
        briefTables={mockBriefs}
      />
    );

    fireEvent.click(screen.getByText(/Verify Official API Endpoint \(Dry Run Test\)/i));
    const runBtn = screen.getByRole('button', { name: /Run API Verification/i });
    fireEvent.click(runBtn);

    await waitFor(() => {
      expect(
        screen.getByText(/Unable to connect to monitoring backend \(network error or server unreachable\)/i)
      ).toBeInTheDocument();
    });

    // Displays N/A when status is 0
    expect(screen.getByText('N/A')).toBeInTheDocument();
  });

  it('16. Prevents double-submission when verification request is in flight', async () => {
    let resolveVerification: (val: any) => void;
    const pendingPromise = new Promise((resolve) => {
      resolveVerification = resolve;
    });
    (tablesApi.verifyApiEndpoint as any).mockReturnValueOnce(pendingPromise);

    render(
      <EditTableModal
        isOpen={true}
        onClose={vi.fn()}
        onSuccess={vi.fn()}
        table={mockTable}
        briefTables={mockBriefs}
      />
    );

    fireEvent.click(screen.getByText(/Verify Official API Endpoint \(Dry Run Test\)/i));
    const runBtn = screen.getByRole('button', { name: /Run API Verification/i });

    // First click
    fireEvent.click(runBtn);
    expect(runBtn).toBeDisabled();

    // Attempt second click while disabled
    fireEvent.click(runBtn);
    expect(tablesApi.verifyApiEndpoint).toHaveBeenCalledTimes(1);

    // Resolve
    resolveVerification!({
      success: true,
      http_status: 200,
      status: 'VERIFIED',
    });

    await waitFor(() => {
      expect(runBtn).not.toBeDisabled();
    });
  });
});
