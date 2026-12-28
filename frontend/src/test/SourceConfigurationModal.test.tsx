import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { SourceConfigurationModal } from '../components/tables/SourceConfigurationModal';
import { tablesApi } from '../api/tables';
import { onboardingApi, UrlInspectResponse } from '../api/onboarding';
import type { TableBrief, TableItem } from '../types';

vi.mock('../api/tables', () => ({
  tablesApi: {
    createTable: vi.fn().mockResolvedValue({ success: true, table_number: '145' }),
    updateTable: vi.fn().mockResolvedValue({ success: true }),
    checkTableNow: vi.fn().mockResolvedValue({
      table_number: '142',
      table_name: 'Consumer Price Index',
      status: 'CLEAN',
      change_detected: false,
      detected_acquisition_method: 'AUTOMATED_DISCOVERY',
      latest_publication_title: 'CPI Press Release Jan 2026',
      reporting_period: 'January 2026',
      source_upload_date: '2026-01-15T10:00:00Z',
      sha256: 'abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890',
      notification_sent: false,
      notification_status: 'NOT_REQUIRED',
    }),
  },
}));

vi.mock('../api/onboarding', async () => {
  const actual = await vi.importActual<typeof import('../api/onboarding')>('../api/onboarding');
  return {
    ...actual,
    onboardingApi: {
      inspectUrl: vi.fn(),
      validateCandidate: vi.fn(),
      saveOnboardedTable: vi.fn(),
      runTestMonitoring: vi.fn(),
      startInteractiveBrowser: vi.fn(),
      getInteractiveBrowserStatus: vi.fn(),
      inspectInteractiveBrowserPage: vi.fn(),
      validateInteractiveCandidate: vi.fn(),
      closeInteractiveBrowserSession: vi.fn(),
      uploadManualDocument: vi.fn(),
    },
  };
});

const mockBriefTables: TableBrief[] = [
  {
    id: 1,
    table_number: '142',
    table_name: 'Consumer Price Index',
    organization: 'Reserve Bank of India',
    frequency: 'MONTHLY',
    access_method: 'API',
    active: true,
  },
];

const mockExistingTable: TableItem = {
  table_id: 142,
  id: 142,
  table_number: '142',
  table_name: 'Consumer Price Index - Rural and Urban',
  organization: 'Reserve Bank of India',
  source_id: 1,
  source_name: 'MOSPI Portal',
  source_url: 'https://mospi.gov.in/cpi',
  monitoring_endpoint_url: 'https://mospi.gov.in/cpi',
  publication_target: 'CPI Monthly Press Release',
  publication_keywords: 'CPI, inflation, price index',
  active: true,
  status: 'CLEAN',
} as unknown as TableItem;

const mockMultiCandidateInspectResponse: UrlInspectResponse = {
  status: 'SUCCESS',
  url_type: 'PUBLICATION_LISTING',
  canonical_url: 'https://mospi.gov.in/cpi',
  site_title: 'MOSPI Consumer Price Index Portal',
  organization: 'Ministry of Statistics and Programme Implementation',
  website_accessible: true,
  publications_discovered: true,
  target_matched: true,
  document_downloaded: true,
  document_validated: true,
  configuration_generated: true,
  candidates_found: 3,
  requested_target_publication: 'CPI Monthly Press Release',
  successful_acquisition_method: 'API',
  stage_status: 'AUTOMATED_ACQUISITION_SUCCESS',
  automated_discovery_status: 'SUCCESS',
  automated_discovery_reason: 'Acquired official API dataset feed without browser fallback.',
  interactive_browser_status: 'NOT_REQUIRED',
  interactive_browser_reason: 'Automated discovery succeeded; browser fallback was not required.',
  artifact_validation_status: 'SUCCESS',
  execution_id: 'exec_test_12345',
  completion_timestamp: '2026-01-15T12:00:00Z',
  candidates: [
    {
      id: 'cand_latest',
      title: 'Consumer Price Index Press Release January 2026',
      document_url: 'https://mospi.gov.in/cpi/cpi_jan_2026.pdf',
      source_page_url: 'https://mospi.gov.in/cpi',
      format: 'PDF',
      file_size: 2097152,
      sha256: '1111222233334444555566667777888899990000aaaabbbbccccddddeeeeffff',
      publication_year: 2026,
      reporting_period: 'January 2026',
      publication_date: '2026-01-15',
      source_last_updated_at: '2026-01-15T12:00:00Z',
      validation_status: 'VALID',
      confidence_score: 0.98,
      is_selected: true,
      is_latest: true,
      is_historical: false,
      match_reason: 'Exact publication-family match for January 2026 edition.',
      discovery_method: 'API',
    },
    {
      id: 'cand_historical',
      title: 'Consumer Price Index Press Release December 2025',
      document_url: 'https://mospi.gov.in/cpi/cpi_dec_2025.pdf',
      source_page_url: 'https://mospi.gov.in/cpi',
      format: 'PDF',
      file_size: 1980000,
      sha256: '9999888877776666555544443333222211110000ffffeeeeddddccccbbbbaaaa',
      publication_year: 2025,
      reporting_period: 'December 2025',
      publication_date: '2025-12-15',
      source_last_updated_at: '2025-12-15T12:00:00Z',
      validation_status: 'VALID',
      confidence_score: 0.92,
      is_selected: false,
      is_latest: false,
      is_historical: true,
      match_reason: 'Historical edition in matching publication family.',
      discovery_method: 'API',
    },
    {
      id: 'cand_semantic',
      title: 'Consumer Price Index Annual Analysis and Weights 2025',
      document_url: 'https://mospi.gov.in/cpi/cpi_weights_2025.xlsx',
      source_page_url: 'https://mospi.gov.in/cpi',
      format: 'XLSX',
      file_size: 3450000,
      sha256: '5555666677778888999900001111222233334444aaaabbbbccccddddeeeeffff',
      publication_year: 2025,
      reporting_period: '2025 Annual',
      publication_date: '2025-11-20',
      source_last_updated_at: '2025-11-20T08:00:00Z',
      validation_status: 'VALID',
      confidence_score: 0.85,
      is_selected: false,
      is_latest: false,
      is_historical: true,
      match_reason: 'Semantic match on CPI indices and price basket.',
      discovery_method: 'API',
    },
  ],
  selected_candidate: {
    id: 'cand_latest',
    title: 'Consumer Price Index Press Release January 2026',
    document_url: 'https://mospi.gov.in/cpi/cpi_jan_2026.pdf',
    source_page_url: 'https://mospi.gov.in/cpi',
    format: 'PDF',
    file_size: 2097152,
    sha256: '1111222233334444555566667777888899990000aaaabbbbccccddddeeeeffff',
    publication_year: 2026,
    reporting_period: 'January 2026',
    publication_date: '2026-01-15',
    source_last_updated_at: '2026-01-15T12:00:00Z',
    validation_status: 'VALID',
    confidence_score: 0.98,
    is_selected: true,
    is_latest: true,
    is_historical: false,
    match_reason: 'Exact publication-family match for January 2026 edition.',
    discovery_method: 'API',
  },
  diagnostics: [
    {
      stage: 'SSRF_VALIDATION',
      status: 'SUCCESS',
      duration_ms: 2,
      category: 'SUCCESS',
      remarks: 'URL syntax and SSRF security validation passed.',
    },
    {
      stage: 'DISCOVERY_ADAPTER',
      status: 'SUCCESS',
      duration_ms: 150,
      category: 'SUCCESS',
      remarks: 'API adapter discovered 3 candidates.',
    },
  ],
};

describe('SourceConfigurationModal Component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders all 6 required fields and confirms Inspect and Discover button is removed (Issue 1)', () => {
    render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={vi.fn()}
        mode="configure"
        table={mockExistingTable}
        briefTables={mockBriefTables}
      />
    );

    // 6 required inputs
    expect(screen.getByDisplayValue('142')).toBeInTheDocument();
    expect(screen.getByDisplayValue('Consumer Price Index - Rural and Urban')).toBeInTheDocument();
    expect(screen.getByDisplayValue('Reserve Bank of India')).toBeInTheDocument();
    expect(screen.getByDisplayValue('https://mospi.gov.in/cpi')).toBeInTheDocument();
    expect(screen.getByDisplayValue('CPI Monthly Press Release')).toBeInTheDocument();
    expect(screen.getByDisplayValue('CPI, inflation, price index')).toBeInTheDocument();

    // Automatic Acquisition Pipeline explanation card
    expect(screen.getByTestId('automatic-acquisition-pipeline-card')).toBeInTheDocument();

    // ISSUE 1: Inspect and Discover button MUST NOT exist
    expect(screen.queryByTestId('inspect-discover-button')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /inspect and discover/i })).not.toBeInTheDocument();

    // Save Configuration and Save & Run Check exist
    expect(screen.getByRole('button', { name: /save configuration/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /save & run check/i })).toBeInTheDocument();
  });

  it('Save Configuration saves table configuration without starting discovery or altering baseline (Issue 5)', async () => {
    const mockOnSuccess = vi.fn();
    const mockOnClose = vi.fn();

    render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={mockOnClose}
        mode="configure"
        table={mockExistingTable}
        briefTables={mockBriefTables}
        onSuccess={mockOnSuccess}
      />
    );

    const saveBtn = screen.getByRole('button', { name: /save configuration/i });
    fireEvent.click(saveBtn);

    await waitFor(() => {
      // Updates table configuration
      expect(tablesApi.updateTable).toHaveBeenCalledWith(
        '142',
        expect.objectContaining({
          table_number: '142',
          table_name: 'Consumer Price Index - Rural and Urban',
          organization: 'Reserve Bank of India',
          source_url: 'https://mospi.gov.in/cpi',
          publication_target: 'CPI Monthly Press Release',
        })
      );
    });

    // Does NOT trigger discovery inspection
    expect(onboardingApi.inspectUrl).not.toHaveBeenCalled();
    // Does NOT call saveOnboardedTable
    expect(onboardingApi.saveOnboardedTable).not.toHaveBeenCalled();
    // Closes modal
    expect(mockOnSuccess).toHaveBeenCalledWith(false);
    expect(mockOnClose).toHaveBeenCalled();
  });

  it('Save & Run Check automatically initiates discovery pipeline, shows live progress steps, and renders full candidate discovery results (Issues 1, 4, 5, 6)', async () => {
    vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce(mockMultiCandidateInspectResponse);

    render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={vi.fn()}
        mode="configure"
        table={mockExistingTable}
        briefTables={mockBriefTables}
      />
    );

    const runBtn = screen.getByRole('button', { name: /save & run check/i });
    fireEvent.click(runBtn);

    // Live progress tracker should appear during execution
    await waitFor(() => {
      expect(screen.getByTestId('live-progress-tracker')).toBeInTheDocument();
    });

    // Verify inspectUrl called automatically with parameters
    await waitFor(() => {
      expect(tablesApi.updateTable).toHaveBeenCalled();
      expect(onboardingApi.inspectUrl).toHaveBeenCalledWith(
        'https://mospi.gov.in/cpi',
        'CPI Monthly Press Release',
        'monitor_specific',
        expect.objectContaining({
          table_name: 'Consumer Price Index - Rural and Urban',
          organization: 'Reserve Bank of India',
          publication_keywords: 'CPI, inflation, price index',
        })
      );
    });

    // Discovery Diagnostics card renders (Issue 4A)
    await waitFor(() => {
      expect(screen.getByTestId('discovery-diagnostics-card')).toBeInTheDocument();
      expect(screen.getByTestId('overall-status-badge')).toHaveTextContent('AUTOMATED_SUCCESS');
      expect(screen.getByTestId('successful-acquisition-method')).toHaveTextContent('API');
      expect(screen.getByTestId('discovered-count-metric')).toHaveTextContent('3 edition(s) discovered');
    });

    // Matching Publication Editions section renders (Issue 4B)
    expect(screen.getByTestId('candidate-discovery-section')).toBeInTheDocument();
    expect(screen.getByText(/Matching Publication Editions \(3\)/i)).toBeInTheDocument();
    expect(screen.getAllByText('Consumer Price Index Press Release January 2026').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText('Consumer Price Index Press Release December 2025')).toBeInTheDocument();
    expect(screen.getByText('Consumer Price Index Annual Analysis and Weights 2025')).toBeInTheDocument();

    // Match percentage badges and scores (Issue 4C)
    expect(screen.getByText(/Exact Family Match \(98%\)/i)).toBeInTheDocument();
    expect(screen.getByText(/Strong Semantic Match \(92%\)/i)).toBeInTheDocument();
    expect(screen.getByText(/Strong Semantic Match \(85%\)/i)).toBeInTheDocument();
    expect(screen.getByText('98% match')).toBeInTheDocument();
    expect(screen.getByText('92% match')).toBeInTheDocument();
    expect(screen.getByText('85% match')).toBeInTheDocument();

    // Baseline target selection preselects latest verified edition (Issue 4D)
    expect(screen.getByTestId('selected-baseline-section')).toBeInTheDocument();
    expect(screen.getByTestId('selected-candidate-sha')).toHaveTextContent(/1111222233334444/i);
    expect(screen.getByTestId('confirm-baseline-btn')).toBeInTheDocument();
  });

  it('allows user to manually pick a different candidate and confirms only selected baseline target (Issue 4D)', async () => {
    vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce(mockMultiCandidateInspectResponse);
    vi.mocked(onboardingApi.saveOnboardedTable).mockResolvedValueOnce({ success: true, message: 'Saved' });

    render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={vi.fn()}
        mode="configure"
        table={mockExistingTable}
        briefTables={mockBriefTables}
      />
    );

    // Save & Run Check
    fireEvent.click(screen.getByRole('button', { name: /save & run check/i }));

    await waitFor(() => {
      expect(screen.getByTestId('candidate-discovery-section')).toBeInTheDocument();
    });

    // Default preselected is cand_latest
    expect(screen.getByTestId('selected-candidate-sha')).toHaveTextContent(/1111222233334444/i);

    // User selects cand_historical (December 2025)
    const historicalCandidate = screen.getByTestId('candidate-item-cand_historical');
    fireEvent.click(historicalCandidate);

    await waitFor(() => {
      expect(historicalCandidate.querySelector('input[type="radio"]')).toBeChecked();
      expect(screen.getByTestId('selected-candidate-sha')).toHaveTextContent(/9999888877776666/i);
    });

    // User confirms selected baseline
    const confirmBtn = screen.getByTestId('confirm-baseline-btn');
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(onboardingApi.saveOnboardedTable).toHaveBeenCalledWith(
        expect.objectContaining({
          table_number: '142',
          publication_target: 'CPI Monthly Press Release',
        }),
        expect.objectContaining({
          id: 'cand_historical',
          title: 'Consumer Price Index Press Release December 2025',
          sha256: '9999888877776666555544443333222211110000ffffeeeeddddccccbbbbaaaa',
        })
      );
    });

    // cand_latest was NOT passed as the confirmed baseline
    expect(onboardingApi.saveOnboardedTable).not.toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ id: 'cand_latest' })
    );
  });

  it('handles Case B: API failed but HTTP automated discovery succeeded without contradiction (Issue 2)', async () => {
    const mockCaseBInspect: UrlInspectResponse = {
      status: 'SUCCESS',
      url_type: 'PUBLICATION_LISTING',
      canonical_url: 'https://example.gov.in/cpi',
      site_title: 'Direct Portal',
      organization: 'Example Ministry',
      website_accessible: true,
      publications_discovered: true,
      target_matched: true,
      document_downloaded: true,
      document_validated: true,
      configuration_generated: true,
      candidates_found: 1,
      successful_acquisition_method: 'HTTP',
      stage_status: 'AUTOMATED_ACQUISITION_SUCCESS',
      automated_discovery_status: 'SUCCESS',
      automated_discovery_reason: 'Official API unavailable; retrieved via direct HTTP request.',
      interactive_browser_status: 'NOT_REQUIRED',
      interactive_browser_reason: 'Automated HTTP discovery succeeded.',
      artifact_validation_status: 'SUCCESS',
      execution_id: 'exec_case_b',
      candidates: [
        {
          id: 'cand_http_1',
          title: 'Direct HTTP Edition 2026',
          document_url: 'https://example.gov.in/docs/2026.pdf',
          source_page_url: 'https://example.gov.in/cpi',
          format: 'PDF',
          file_size: 1800000,
          sha256: '2222333344445555666677778888999900001111222233334444555566667777',
          reporting_period: 'Q1 2026',
          validation_status: 'VALID',
          confidence_score: 0.95,
          is_selected: true,
          is_latest: true,
          discovery_method: 'HTTP',
        },
      ],
      selected_candidate: {
        id: 'cand_http_1',
        title: 'Direct HTTP Edition 2026',
        document_url: 'https://example.gov.in/docs/2026.pdf',
        source_page_url: 'https://example.gov.in/cpi',
        format: 'PDF',
        file_size: 1800000,
        sha256: '2222333344445555666677778888999900001111222233334444555566667777',
        reporting_period: 'Q1 2026',
        validation_status: 'VALID',
        confidence_score: 0.95,
        is_selected: true,
        is_latest: true,
        discovery_method: 'HTTP',
      },
      diagnostics: [
        {
          stage: 'DISCOVERY_ADAPTER',
          status: 'FAILED',
          duration_ms: 100,
          category: 'TECHNICAL_FAILURE',
          remarks: 'Official API request returned 500. Falling back to HTTP.',
        },
        {
          stage: 'HTTP_ACCESS',
          status: 'SUCCESS',
          duration_ms: 80,
          category: 'HTTP_OK',
          remarks: '200 OK via HTTP',
        },
      ],
    };

    vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce(mockCaseBInspect);

    render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={vi.fn()}
        mode="configure"
        table={mockExistingTable}
        briefTables={mockBriefTables}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /save & run check/i }));

    await waitFor(() => {
      expect(screen.getByTestId('discovery-diagnostics-card')).toBeInTheDocument();
      // Case B: Overall status is AUTOMATED_SUCCESS and successful method is HTTP
      expect(screen.getByTestId('overall-status-badge')).toHaveTextContent('AUTOMATED_SUCCESS');
      expect(screen.getByTestId('successful-acquisition-method')).toHaveTextContent('HTTP');
    });
  });

  it('handles Case C: Automated discovery failed but Interactive browser succeeded (Issue 2)', async () => {
    const mockCaseCInspect: UrlInspectResponse = {
      status: 'SUCCESS',
      url_type: 'INTERACTIVE_BROWSER',
      canonical_url: 'https://example.gov.in/portal',
      site_title: 'Dynamic Portal',
      organization: 'Example Ministry',
      website_accessible: true,
      publications_discovered: true,
      target_matched: true,
      document_downloaded: true,
      document_validated: true,
      configuration_generated: true,
      candidates_found: 1,
      successful_acquisition_method: 'INTERACTIVE_BROWSER',
      stage_status: 'INTERACTIVE_DISCOVERY_SUCCESS',
      automated_discovery_status: 'FAILED',
      automated_discovery_reason: 'Automated HTTP discovery returned HTTP 403 Forbidden.',
      interactive_browser_status: 'SUCCESS',
      interactive_browser_reason: 'Visible interactive browser navigated and retrieved report artifact.',
      artifact_validation_status: 'SUCCESS',
      interactive_session_id: 'session-12345',
      candidates: [
        {
          id: 'cand_ib_1',
          title: 'Interactive Edition 2026',
          document_url: 'https://example.gov.in/docs/2026.pdf',
          source_page_url: 'https://example.gov.in/portal',
          format: 'PDF',
          file_size: 1500000,
          sha256: 'abcdefabcdefabcdefabcdefabcdefabcdefabcdefabcdefabcdefabcdefabcd',
          reporting_period: '2026 Q1',
          validation_status: 'VALID',
          confidence_score: 0.95,
          is_selected: true,
          is_latest: true,
          discovery_method: 'INTERACTIVE_BROWSER',
        },
      ],
      selected_candidate: {
        id: 'cand_ib_1',
        title: 'Interactive Edition 2026',
        document_url: 'https://example.gov.in/docs/2026.pdf',
        source_page_url: 'https://example.gov.in/portal',
        format: 'PDF',
        file_size: 1500000,
        sha256: 'abcdefabcdefabcdefabcdefabcdefabcdefabcdefabcdefabcdefabcdefabcd',
        reporting_period: '2026 Q1',
        validation_status: 'VALID',
        confidence_score: 0.95,
        is_selected: true,
        is_latest: true,
        discovery_method: 'INTERACTIVE_BROWSER',
      },
      diagnostics: [
        {
          stage: 'HTTP_ACCESS',
          status: 'FAILED',
          duration_ms: 50,
          category: 'ACCESS_DENIED',
          remarks: 'HTTP 403 Forbidden',
        },
      ],
    };

    vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce(mockCaseCInspect);

    render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={vi.fn()}
        mode="configure"
        table={mockExistingTable}
        briefTables={mockBriefTables}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /save & run check/i }));

    await waitFor(() => {
      expect(screen.getByTestId('interactive-browser-panel')).toBeInTheDocument();
      // Case C: Overall status is INTERACTIVE_BROWSER_SUCCESS
      expect(screen.getByTestId('overall-status-badge')).toHaveTextContent('INTERACTIVE_BROWSER_SUCCESS');
      expect(screen.getByTestId('successful-acquisition-method')).toHaveTextContent('INTERACTIVE_BROWSER');
    });

    expect(screen.getByTestId('inspect-current-page-btn')).toBeInTheDocument();
    expect(screen.getByTestId('close-browser-session-btn')).toBeInTheDocument();
  });

  it('handles Case D: Both methods failed (Issue 2)', async () => {
    const mockCaseDInspect: UrlInspectResponse = {
      status: 'FAILED',
      url_type: 'UNKNOWN',
      canonical_url: 'https://broken.portal.gov.in',
      site_title: 'Unreachable',
      organization: 'Unknown',
      website_accessible: false,
      publications_discovered: false,
      target_matched: false,
      document_downloaded: false,
      document_validated: false,
      configuration_generated: false,
      candidates_found: 0,
      successful_acquisition_method: undefined,
      stage_status: 'BOTH_FAILED',
      automated_discovery_status: 'FAILED',
      automated_discovery_reason: 'Connection timed out.',
      interactive_browser_status: 'FAILED',
      interactive_browser_reason: 'Page failed to load in visible browser window.',
      artifact_validation_status: 'FAILED',
      candidates: [],
      diagnostics: [
        {
          stage: 'HTTP_ACCESS',
          status: 'FAILED',
          duration_ms: 1000,
          category: 'SOURCE_UNAVAILABLE',
          remarks: 'Connection timed out.',
        },
      ],
    };

    vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce(mockCaseDInspect);

    render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={vi.fn()}
        mode="configure"
        table={mockExistingTable}
        briefTables={mockBriefTables}
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /save & run check/i }));

    await waitFor(() => {
      expect(screen.getByTestId('discovery-diagnostics-card')).toBeInTheDocument();
      // Case D: Overall status is BOTH_FAILED and method is NONE
      expect(screen.getByTestId('overall-status-badge')).toHaveTextContent('BOTH_FAILED');
      expect(screen.getByTestId('successful-acquisition-method')).toHaveTextContent('NONE');
    });
  });

  it('renders Publication Keywords as optional without asterisk and saves successfully when blank', async () => {
    const mockOnSuccess = vi.fn();
    const mockOnClose = vi.fn();

    render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={mockOnClose}
        mode="add"
        briefTables={mockBriefTables}
        onSuccess={mockOnSuccess}
      />
    );

    // Verify label is "Publication Keywords (Optional)"
    const label = screen.getByText(/Publication Keywords \(Optional\)/i);
    expect(label).toBeInTheDocument();
    // Verify no asterisk in the label element
    expect(label.querySelector('.text-red-500')).toBeNull();

    // Fill in required fields, leaving Publication Keywords completely blank
    fireEvent.change(screen.getByPlaceholderText(/e\.g\. 142 or 001/i), { target: { value: '999' } });
    fireEvent.change(screen.getByPlaceholderText(/e\.g\. Consumer Price Index/i), { target: { value: 'Test Table 999' } });
    fireEvent.change(screen.getByPlaceholderText(/e\.g\. Reserve Bank of India/i), { target: { value: 'RBI' } });
    fireEvent.change(screen.getByPlaceholderText(/https:\/\/www\.rbi\.org\.in/i), { target: { value: 'https://rbi.org.in/test' } });
    fireEvent.change(screen.getByPlaceholderText(/e\.g\. Handbook of Statistics/i), { target: { value: 'Test Publication' } });

    // Click Save Table / Save Configuration
    const saveBtn = screen.getByRole('button', { name: /save table/i });
    fireEvent.click(saveBtn);

    await waitFor(() => {
      expect(tablesApi.createTable).toHaveBeenCalledWith(
        expect.objectContaining({
          table_number: '999',
          table_name: 'Test Table 999',
          publication_keywords: '',
        })
      );
    });

    expect(mockOnSuccess).toHaveBeenCalledWith(false);
    expect(mockOnClose).toHaveBeenCalled();
  });

  it('preserves existing keywords when configured, and allows reconfiguring with blank keywords', async () => {
    const mockOnSuccess = vi.fn();
    const mockOnClose = vi.fn();

    render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={mockOnClose}
        mode="configure"
        table={mockExistingTable} // Has publication_keywords: 'CPI, inflation, price index'
        briefTables={mockBriefTables}
        onSuccess={mockOnSuccess}
      />
    );

    // Initial value is preserved
    const keywordsInput = screen.getByDisplayValue('CPI, inflation, price index');
    expect(keywordsInput).toBeInTheDocument();

    // Clear keywords completely
    fireEvent.change(keywordsInput, { target: { value: '' } });

    // Save configuration
    const saveBtn = screen.getByRole('button', { name: /save configuration/i });
    fireEvent.click(saveBtn);

    await waitFor(() => {
      expect(tablesApi.updateTable).toHaveBeenCalledWith(
        '142',
        expect.objectContaining({
          publication_keywords: '',
        })
      );
    });

    expect(mockOnSuccess).toHaveBeenCalledWith(false);
    expect(mockOnClose).toHaveBeenCalled();
  });

  // ============================================================================
  // Done Button Workflow & Persistence Tests
  // ============================================================================

  it('Done button successfully saves selected publication candidate to backend, notifies, and closes modal (Req 1, 3, 5)', async () => {
    const mockOnSuccess = vi.fn();
    const mockOnClose = vi.fn();
    vi.mocked(onboardingApi.saveOnboardedTable).mockResolvedValueOnce({
      success: true,
      message: "Table '142' configuration saved successfully.",
    });

    render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={mockOnClose}
        mode="configure"
        table={mockExistingTable}
        briefTables={mockBriefTables}
        initialInspectData={mockMultiCandidateInspectResponse}
        onSuccess={mockOnSuccess}
      />
    );

    // Initial inspection data renders candidate list and preselects latest
    expect(screen.getByTestId('candidate-discovery-section')).toBeInTheDocument();
    expect(screen.getByTestId('done-button')).toBeInTheDocument();

    // Select historical candidate
    const historicalCandidate = screen.getByTestId('candidate-item-cand_historical');
    fireEvent.click(historicalCandidate);

    await waitFor(() => {
      expect(historicalCandidate.querySelector('input[type="radio"]')).toBeChecked();
    });

    // Click Done button
    const doneBtn = screen.getByTestId('done-button');
    fireEvent.click(doneBtn);

    await waitFor(() => {
      expect(onboardingApi.saveOnboardedTable).toHaveBeenCalledWith(
        expect.objectContaining({
          table_id: 142,
          table_number: '142',
          table_name: 'Consumer Price Index - Rural and Urban',
          monitoring_endpoint_url: 'https://mospi.gov.in/cpi/cpi_dec_2025.pdf',
          publication_target: 'CPI Monthly Press Release',
          publication_keywords: 'CPI, inflation, price index',
        }),
        expect.objectContaining({
          id: 'cand_historical',
          title: 'Consumer Price Index Press Release December 2025',
          document_url: 'https://mospi.gov.in/cpi/cpi_dec_2025.pdf',
        })
      );
    });

    // Verify success notification and modal closure
    expect(mockOnSuccess).toHaveBeenCalledWith(false, "Table '142' configuration saved successfully.");
    expect(mockOnClose).toHaveBeenCalled();
  });

  it('Done button shows loading state and prevents repeated clicks while request is in progress (Req 3.3, 3.4)', async () => {
    let resolveSave: (value: any) => void;
    const savePromise = new Promise((resolve) => {
      resolveSave = resolve;
    });
    vi.mocked(onboardingApi.saveOnboardedTable).mockReturnValueOnce(savePromise as any);

    render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={vi.fn()}
        mode="configure"
        table={mockExistingTable}
        briefTables={mockBriefTables}
        initialInspectData={mockMultiCandidateInspectResponse}
      />
    );

    const doneBtn = screen.getByTestId('done-button');
    expect(doneBtn).toBeEnabled();

    // Click Done
    fireEvent.click(doneBtn);

    // While saving is in progress, Done button should be disabled and show loading state
    expect(doneBtn).toBeDisabled();
    expect(doneBtn).toHaveTextContent(/saving/i);

    // Repeated clicks while in progress do NOT trigger extra API calls
    fireEvent.click(doneBtn);
    expect(onboardingApi.saveOnboardedTable).toHaveBeenCalledTimes(1);

    // Resolve save
    resolveSave!({ success: true, message: 'Saved successfully.' });
  });

  it('Done button validates that a publication candidate is selected before saving (Req 3.1, 5.5)', async () => {
    const mockOnClose = vi.fn();
    const emptyInspectResponse: UrlInspectResponse = {
      ...mockMultiCandidateInspectResponse,
      candidates: [],
      selected_candidate: undefined,
    };

    render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={mockOnClose}
        mode="configure"
        table={mockExistingTable}
        briefTables={mockBriefTables}
        initialInspectData={emptyInspectResponse}
      />
    );

    const doneBtn = screen.getByTestId('done-button');
    fireEvent.click(doneBtn);

    // Save should NOT be called
    expect(onboardingApi.saveOnboardedTable).not.toHaveBeenCalled();

    // Validation error should be displayed
    await waitFor(() => {
      expect(screen.getByTestId('server-error-alert')).toHaveTextContent(
        /Please select a publication candidate before completing configuration/i
      );
    });

    // Modal remains open
    expect(mockOnClose).not.toHaveBeenCalled();
  });

  it('Failed save keeps modal open and displays actual backend error message (Req 3.10, 5.6, 5.7)', async () => {
    const mockOnClose = vi.fn();
    const mockOnSuccess = vi.fn();
    vi.mocked(onboardingApi.saveOnboardedTable).mockRejectedValueOnce(
      new Error('Database transaction rolled back: connection timeout.')
    );

    render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={mockOnClose}
        mode="configure"
        table={mockExistingTable}
        briefTables={mockBriefTables}
        initialInspectData={mockMultiCandidateInspectResponse}
        onSuccess={mockOnSuccess}
      />
    );

    const doneBtn = screen.getByTestId('done-button');
    fireEvent.click(doneBtn);

    // Backend error should be rendered in server-error-alert
    await waitFor(() => {
      expect(screen.getByTestId('server-error-alert')).toHaveTextContent(
        /Database transaction rolled back: connection timeout/i
      );
    });

    // Modal must NOT be closed and onSuccess not called
    expect(mockOnClose).not.toHaveBeenCalled();
    expect(mockOnSuccess).not.toHaveBeenCalled();
    // Done button re-enabled after failure
    expect(doneBtn).toBeEnabled();
  });

  it('automatically polls and validates navigated page in visible browser without manual Inspect click, then Done saves SHA-256', async () => {
    vi.useFakeTimers();
    const realHash = 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855';
    vi.mocked(onboardingApi.getInteractiveBrowserStatus).mockResolvedValueOnce({
      session_id: 'sess-auto-1',
      status: 'ACTIVE',
      current_url: 'https://tourism.gov.in/documents/publications',
      page_title: 'Publications | Ministry of Tourism',
      candidates_count: 1,
      downloads_count: 0,
      last_activity_at: new Date().toISOString(),
      workflow_stage: 'WAITING_FOR_CONFIRMATION',
      auto_inspected: true,
      requires_user_selection: false,
      inspection_count: 2,
      candidates: [
        {
          id: 'cand-its-2025',
          title: 'India Tourism Statistics 2025',
          document_url: 'https://master-tourism.digifootprint.gov.in/static/uploads/its_2025.pdf',
          source_page_url: 'https://tourism.gov.in/documents/publications',
          format: 'PDF',
          file_size: 4520100,
          sha256: realHash,
          reporting_period: '2025',
          validation_status: 'VALID',
          confidence_score: 0.98,
          is_selected: true,
          discovery_method: 'INTERACTIVE_BROWSER',
          acquisition_method: 'INTERACTIVE_BROWSER',
        },
      ],
      selected_candidate: {
        id: 'cand-its-2025',
        title: 'India Tourism Statistics 2025',
        document_url: 'https://master-tourism.digifootprint.gov.in/static/uploads/its_2025.pdf',
        source_page_url: 'https://tourism.gov.in/documents/publications',
        format: 'PDF',
        file_size: 4520100,
        sha256: realHash,
        reporting_period: '2025',
        validation_status: 'VALID',
        confidence_score: 0.98,
        is_selected: true,
        discovery_method: 'INTERACTIVE_BROWSER',
        acquisition_method: 'INTERACTIVE_BROWSER',
      },
    });

    vi.mocked(onboardingApi.saveOnboardedTable).mockResolvedValueOnce({
      success: true,
      message: 'Saved with real SHA-256',
      data: { table_id: 99, table_number: '142', current_hash: realHash },
    });

    const initialWithActiveSession: UrlInspectResponse = {
      status: 'FAILED',
      url_type: 'INTERACTIVE_BROWSER',
      canonical_url: 'https://tourism.gov.in/',
      site_title: 'Home | Ministry of Tourism',
      organization: 'Ministry of Tourism',
      website_accessible: true,
      publications_discovered: false,
      target_matched: false,
      document_downloaded: false,
      document_validated: false,
      configuration_generated: false,
      candidates_found: 0,
      candidates: [],
      diagnostics: [],
      interactive_session_id: 'sess-auto-1',
      interactive_session_status: 'WAITING_FOR_USER',
      interactive_browser_status: 'WAITING_FOR_USER',
    };

    const { rerender } = render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={vi.fn()}
        mode="configure"
        table={mockExistingTable}
        briefTables={mockBriefTables}
        initialInspectData={{ ...mockMultiCandidateInspectResponse }}
        onSuccess={vi.fn()}
      />
    );
    // Start active session polling by passing session response via inspectUrl flow or mock re-check
    vi.mocked(tablesApi.updateTable).mockResolvedValueOnce({ success: true, message: 'Updated' });
    vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce(initialWithActiveSession);

    fireEvent.click(screen.getByRole('button', { name: /Save & Run Check/i }));
    await vi.advanceTimersByTimeAsync(100);
    await vi.advanceTimersByTimeAsync(1600);

    expect(onboardingApi.getInteractiveBrowserStatus).toHaveBeenCalledWith('sess-auto-1');
    expect(screen.getByTestId('full-sha256-value')).toHaveTextContent(realHash);

    fireEvent.click(screen.getByTestId('done-button'));
    await vi.advanceTimersByTimeAsync(100);

    expect(onboardingApi.saveOnboardedTable).toHaveBeenCalledWith(
      expect.objectContaining({
        table_number: '142',
        access_method: 'INTERACTIVE_BROWSER',
      }),
      expect.objectContaining({
        sha256: realHash,
        validation_status: 'VALID',
      })
    );
    vi.useRealTimers();
    void rerender;
  });

  it('Suppresses stacked duplicate HTTP 500 error alerts when candidate validation fails on Done', async () => {
    const conciseMsg =
      'Unable to acquire this publication using the available methods. Please retry or use the manual document option.';
    vi.mocked(onboardingApi.validateCandidate).mockResolvedValueOnce({
      valid: false,
      error: conciseMsg,
      technical_error: 'HTTP status 500 received from https://hmis.mohfw.gov.in/downloadfile?fileid=69.',
      http_status: 500,
      acquisition_state: 'FAILED',
      file_size: 0,
      artifact_type: 'UNKNOWN',
    });

    render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={vi.fn()}
        mode="configure"
        table={mockExistingTable}
        briefTables={mockBriefTables}
        initialInspectData={{
          ...mockMultiCandidateInspectResponse,
          candidates: [
            {
              id: 'cand-hmis-500',
              title: 'HDI 2024-25',
              document_url: 'https://hmis.mohfw.gov.in/downloadfile?fileid=69',
              source_page_url: 'https://hmis.mohfw.gov.in/#!/',
              format: 'PDF',
              validation_status: 'UNVALIDATED',
              confidence_score: 0.9,
              is_selected: true,
              discovery_method: 'AUTO_SCRAPER',
            },
          ],
          selected_candidate: {
            id: 'cand-hmis-500',
            title: 'HDI 2024-25',
            document_url: 'https://hmis.mohfw.gov.in/downloadfile?fileid=69',
            source_page_url: 'https://hmis.mohfw.gov.in/#!/',
            format: 'PDF',
            validation_status: 'UNVALIDATED',
            confidence_score: 0.9,
            is_selected: true,
            discovery_method: 'AUTO_SCRAPER',
          },
        }}
        onSuccess={vi.fn()}
      />
    );

    fireEvent.click(screen.getByTestId('done-button'));

    await waitFor(() => {
      expect(screen.getByTestId('server-error-alert')).toHaveTextContent(conciseMsg);
    });
    expect(screen.queryByTestId('validation-alert')).not.toBeInTheDocument();
  });

  it('Manual selection of Candidate 2 or Candidate 3 is respected on Done and prevents double-click duplicate saves', async () => {
    const sha2 = '2'.repeat(64);
    const sha3 = '3'.repeat(64);
    const cand1 = {
      id: 'cand-1',
      title: 'Table 2.1 March 2024',
      document_url: 'https://data.rbi.org.in/t2_1_2024.xlsx',
      source_page_url: 'https://data.rbi.org.in/DBIE/',
      format: 'XLSX',
      reporting_period: 'March 2024',
      validation_status: 'VALID' as const,
      sha256: '1'.repeat(64),
      confidence_score: 0.95,
      is_selected: false,
      discovery_method: 'INTERACTIVE_BROWSER',
    };
    const cand2 = {
      id: 'cand-2',
      title: 'Table 2.1 March 2025',
      document_url: 'https://data.rbi.org.in/t2_1_2025.xlsx',
      source_page_url: 'https://data.rbi.org.in/DBIE/',
      format: 'XLSX',
      reporting_period: 'March 2025',
      validation_status: 'VALID' as const,
      sha256: sha2,
      confidence_score: 0.9,
      is_selected: false,
      discovery_method: 'INTERACTIVE_BROWSER',
    };
    const cand3 = {
      id: 'cand-3',
      title: 'Table 2.1 March 2026',
      document_url: 'https://data.rbi.org.in/t2_1_2026.xlsx',
      source_page_url: 'https://data.rbi.org.in/DBIE/',
      format: 'XLSX',
      reporting_period: 'March 2026',
      validation_status: 'VALID' as const,
      sha256: sha3,
      confidence_score: 0.88,
      is_selected: false,
      discovery_method: 'INTERACTIVE_BROWSER',
    };

    const multiInspect = {
      ...mockMultiCandidateInspectResponse,
      requires_user_selection: true,
      selected_candidate: undefined,
      candidates_found: 3,
      candidates: [cand1, cand2, cand3],
    };

    let resolveSave!: (v: any) => void;
    vi.mocked(onboardingApi.saveOnboardedTable).mockImplementationOnce(
      () =>
        new Promise((res) => {
          resolveSave = res;
        })
    );

    const onClose = vi.fn();
    const { unmount } = render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={onClose}
        mode="configure"
        table={mockExistingTable}
        briefTables={mockBriefTables}
        initialInspectData={multiInspect as any}
        onSuccess={vi.fn()}
      />
    );

    // Manually select Candidate 2
    fireEvent.click(screen.getByTestId('candidate-item-cand-2'));
    // Double-click Done rapidly
    const doneBtn = screen.getByTestId('done-button');
    fireEvent.click(doneBtn);
    fireEvent.click(doneBtn);

    expect(onboardingApi.saveOnboardedTable).toHaveBeenCalledTimes(1);
    const [payload2, savedCand2] = vi.mocked(onboardingApi.saveOnboardedTable).mock.calls[0];
    expect(savedCand2?.id).toBe('cand-2');
    expect(savedCand2?.sha256).toBe(sha2);
    expect(payload2.reporting_period).toBe('March 2025');

    resolveSave({ success: true, message: 'Saved', data: { table_number: '142' } });
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    unmount();

    // Now test Candidate 3 in a fresh modal render
    vi.mocked(onboardingApi.saveOnboardedTable).mockClear();
    vi.mocked(onboardingApi.saveOnboardedTable).mockResolvedValueOnce({
      success: true,
      message: 'Saved',
      data: { table_number: '142' },
    } as any);

    render(
      <SourceConfigurationModal
        isOpen={true}
        onClose={vi.fn()}
        mode="configure"
        table={mockExistingTable}
        briefTables={mockBriefTables}
        initialInspectData={multiInspect as any}
        onSuccess={vi.fn()}
      />
    );

    fireEvent.click(screen.getByTestId('candidate-item-cand-3'));
    fireEvent.click(screen.getByTestId('done-button'));

    await waitFor(() => expect(onboardingApi.saveOnboardedTable).toHaveBeenCalledTimes(1));
    const [payload3, savedCand3] = vi.mocked(onboardingApi.saveOnboardedTable).mock.calls[0];
    expect(savedCand3?.id).toBe('cand-3');
    expect(savedCand3?.sha256).toBe(sha3);
    expect(payload3.reporting_period).toBe('March 2026');
  });
});
