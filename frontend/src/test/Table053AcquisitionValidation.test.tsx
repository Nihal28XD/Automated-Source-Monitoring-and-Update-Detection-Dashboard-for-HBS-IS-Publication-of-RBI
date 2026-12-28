import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { SourceConfigurationModal } from '../components/tables/SourceConfigurationModal';
import { onboardingApi } from '../api/onboarding';
import { tablesApi } from '../api/tables';

describe('Table 053 Acquisition, Validation State Transitions & Retry', () => {
  let queryClient: QueryClient;

  const table053: any = {
    id: 53,
    table_number: '053',
    table_name: 'State-wise Pattern of Land Use - Gross Sown Area',
    organization: 'Directorate of Economics and Statistics',
    source_url: 'https://desagri.gov.in/document-report-category/land-use-statistics-at-a-glance/',
    website_url: 'https://desagri.gov.in/document-report-category/land-use-statistics-at-a-glance/',
    publication_title: 'Land Use Statistics at a Glance',
    publication_target: 'Land Use Statistics at a Glance',
    access_method: 'AUTO',
    frequency: 'ANNUAL',
    active: true,
    latest_hash: 'a'.repeat(64),
  };

  beforeEach(() => {
    vi.restoreAllMocks();
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
  });

  it('7, 9, 10, 11: failed validation exits ACQUIRING/VALIDATING, disables Confirm Baseline, and retries exact selected candidate', async () => {
    const englishUrl = 'https://desagri.gov.in/wp-content/uploads/2026/06/LUS-2024-25.pdf';
    const validSha = 'b'.repeat(64);

    vi.spyOn(tablesApi, 'updateTable').mockResolvedValue({ success: true } as any);

    vi.spyOn(onboardingApi, 'inspectUrl').mockResolvedValue({
      status: 'SUCCESS',
      workflow_stage: 'CANDIDATES_DISCOVERED',
      candidates: [
        {
          id: 'cand-eng',
          title: 'LAND USE STATISTICS AT A GLANCE 2024-2025 (English)',
          document_url: englishUrl,
          format: 'PDF',
          reporting_period: '2024-2025',
          publication_year: 2025,
          confidence_score: 1.0,
          validation_status: 'UNVALIDATED',
          is_selected: true,
        },
        {
          id: 'cand-hin',
          title: 'LAND USE STATISTICS AT A GLANCE 2024-2025 (Hindi)',
          document_url: 'https://desagri.gov.in/wp-content/uploads/2026/06/Forwarding-letter.pdf',
          format: 'PDF',
          reporting_period: '2024-2025',
          publication_year: 2025,
          confidence_score: 0.7,
          validation_status: 'UNVALIDATED',
          is_selected: false,
        },
      ],
      selected_candidate: {
        id: 'cand-eng',
        title: 'LAND USE STATISTICS AT A GLANCE 2024-2025 (English)',
        document_url: englishUrl,
        format: 'PDF',
        reporting_period: '2024-2025',
        publication_year: 2025,
        confidence_score: 1.0,
        validation_status: 'UNVALIDATED',
        is_selected: true,
      },
      diagnostics: [],
    } as any);

    const validateSpy = vi
      .spyOn(onboardingApi, 'validateCandidate')
      .mockResolvedValueOnce({
        valid: false,
        classification: 'VALIDATION_FAILED',
        error: 'Incomplete PDF stream',
        file_size: 120,
        sha256: null,
        artifact_type: 'PDF',
      } as any)
      .mockResolvedValueOnce({
        valid: true,
        classification: 'SUCCESS',
        acquisition_state: 'VALIDATED',
        file_size: 23037667,
        sha256: validSha,
        artifact_type: 'PDF',
        reporting_period: '2024-2025',
        publication_year: 2025,
      } as any);

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <SourceConfigurationModal
            isOpen={true}
            onClose={vi.fn()}
            table={table053}
            mode="configure"
          />
        </MemoryRouter>
      </QueryClientProvider>
    );

    // Trigger Save & Run Check
    fireEvent.click(screen.getByRole('button', { name: /Save & Run Check/i }));

    // Confirm Selected Baseline is disabled until validation succeeds
    const confirmBtn = await screen.findByTestId('confirm-baseline-btn');
    expect(confirmBtn).toBeDisabled();

    // Trigger validation -> first attempt fails cleanly
    const validateBtn = await screen.findByTestId('validate-candidate-btn');
    fireEvent.click(validateBtn);

    // First validation fails cleanly: Retry Acquisition appears, not stuck in VALIDATING
    await waitFor(() => {
      expect(screen.getByTestId('validate-candidate-btn')).toHaveTextContent(/Retry Acquisition/i);
    });
    expect(screen.queryByText('VALIDATING')).not.toBeInTheDocument();
    expect(confirmBtn).toBeDisabled();

    // Retrying acquires the exact selected English candidate and enables Confirm Selected Baseline
    fireEvent.click(screen.getByTestId('validate-candidate-btn'));
    await waitFor(() => {
      expect(validateSpy).toHaveBeenLastCalledWith(englishUrl, 'Land Use Statistics at a Glance');
    });
    await waitFor(() => {
      expect(screen.getByTestId('confirm-baseline-btn')).not.toBeDisabled();
    });
    expect(screen.getByTestId('full-sha256-value')).toHaveTextContent(validSha);
  });
});
