import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { OnboardUrlModal } from '../components/tables/OnboardUrlModal';
import { onboardingApi, UrlInspectResponse } from '../api/onboarding';

// Mock the onboarding API while preserving pure helper utilities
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

describe('OnboardUrlModal Component - Target-Specific Matching and Edition Selection', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders input form with Discover All and Monitor Specific publication options', () => {
    render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

    expect(screen.getByText(/Universal Publication Onboarding/i)).toBeInTheDocument();
    expect(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i)).toBeInTheDocument();
    expect(screen.getByText(/Discover all available reports/i)).toBeInTheDocument();
    expect(screen.getByText(/Monitor a specific publication/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Inspect and Discover/i })).toBeInTheDocument();
  });

  it('shows target publication input when Monitor Specific Publication is selected and requires it', async () => {
    render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

    // Select monitor_specific
    fireEvent.click(screen.getByText(/Monitor a specific publication/i));

    // Target publication input should appear
    expect(screen.getByPlaceholderText(/e.g. Gross Enrolment Ratio/i)).toBeInTheDocument();

    // Type URL but leave target publication blank
    const urlInput = screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i);
    fireEvent.change(urlInput, { target: { value: 'https://censusindia.gov.in/census.website/data/SRS' } });

    // Submit form
    fireEvent.click(screen.getByRole('button', { name: /Inspect and Discover/i }));

    // Should display error requiring target publication
    await waitFor(() => {
      expect(screen.getByText(/Target publication title or keyword is required/i)).toBeInTheDocument();
    });
  });

  it('renders preview with target publication banner, latest edition badge, and match reasons', async () => {
    const mockInspectResponse: UrlInspectResponse = {
      status: 'SUCCESS',
      url_type: 'PUBLICATION_LISTING',
      canonical_url: 'https://censusindia.gov.in/census.website/data/SRS',
      site_title: 'Census India SRS Portal',
      organization: 'Office of the Registrar General & Census Commissioner, India',
      website_accessible: true,
      publications_discovered: true,
      target_matched: true,
      document_downloaded: true,
      document_validated: true,
      configuration_generated: true,
      candidates_found: 2,
      requested_target_publication: 'SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN',
      pages_inspected: 1,
      candidates_discovered: 5,
      exact_matches_count: 1,
      semantic_matches_count: 1,
      rejected_candidates_count: 3,
      rejection_reasons: ["'Basic Population Figures 2011': Rejected (Unrelated)"],
      extracted_publication_years: [2024, 2023],
      latest_edition_selected: 'Sample Registration System (SRS)-Bulletin 2024 Volume 59-I',
      matching_explanation: 'Matched 2 valid editions. Automatically selected newest edition.',
      candidates: [
        {
          id: 'cand_1',
          title: 'Sample Registration System (SRS)-Bulletin 2024 Volume 59-I',
          document_url: 'https://censusindia.gov.in/docs/SRS_2024.pdf',
          source_page_url: 'https://censusindia.gov.in/census.website/data/SRS',
          format: 'PDF',
          publication_year: 2024,
          publication_period: '2024 Vol 59-I',
          validation_status: 'VALID',
          confidence_score: 1.0,
          is_selected: true,
          is_latest: true,
          is_historical: false,
          match_reason: 'Exact publication family edition match 2024.',
          discovery_method: 'ADAPTER_API',
        },
        {
          id: 'cand_2',
          title: 'Sample Registration System (SRS)-Bulletin 2023 Volume 58-I',
          document_url: 'https://censusindia.gov.in/docs/SRS_2023.pdf',
          source_page_url: 'https://censusindia.gov.in/census.website/data/SRS',
          format: 'PDF',
          publication_year: 2023,
          publication_period: '2023 Vol 58-I',
          validation_status: 'VALID',
          confidence_score: 0.95,
          is_selected: false,
          is_latest: false,
          is_historical: true,
          match_reason: 'Matched publication family edition 2023.',
          discovery_method: 'ADAPTER_API',
        },
      ],
      selected_candidate: {
        id: 'cand_1',
        title: 'Sample Registration System (SRS)-Bulletin 2024 Volume 59-I',
        document_url: 'https://censusindia.gov.in/docs/SRS_2024.pdf',
        source_page_url: 'https://censusindia.gov.in/census.website/data/SRS',
        format: 'PDF',
        publication_year: 2024,
        publication_period: '2024 Vol 59-I',
        validation_status: 'VALID',
        confidence_score: 1.0,
        is_selected: true,
        is_latest: true,
        is_historical: false,
        match_reason: 'Exact publication family edition match 2024.',
        discovery_method: 'ADAPTER_API',
      },
      proposed_configuration: {
        table_number: 'PUB-1001',
        table_name: 'Sample Registration System (SRS)-Bulletin 2024 Volume 59-I',
        organization: 'Office of the Registrar General & Census Commissioner, India',
        source_url: 'https://censusindia.gov.in/census.website/data/SRS',
        monitoring_endpoint_url: 'https://censusindia.gov.in/docs/SRS_2024.pdf',
        publication_target: 'SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN',
        access_method: 'AUTO',
        publication_type: 'PDF',
        frequency: 'ANNUAL',
        active: true,
        confidence_score: 1.0,
      },
      diagnostics: [
        {
          stage: 'TARGET_MATCHING',
          status: 'SUCCESS',
          duration_ms: 15,
          category: 'SUCCESS',
          remarks: 'Matched 2 editions of publication family.',
        },
      ],
    };

    vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce(mockInspectResponse);

    render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

    // Switch to monitor_specific
    fireEvent.click(screen.getByText(/Monitor a specific publication/i));

    // Fill inputs
    fireEvent.change(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i), {
      target: { value: 'https://censusindia.gov.in/census.website/data/SRS' },
    });
    fireEvent.change(screen.getByPlaceholderText(/e.g. Gross Enrolment Ratio/i), {
      target: { value: 'SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN' },
    });

    fireEvent.click(screen.getByRole('button', { name: /Inspect and Discover/i }));

    // Wait for preview screen
    await waitFor(() => {
      // Check target publication banner
      expect(screen.getByText(/Target Publication:/i)).toBeInTheDocument();
      expect(screen.getByText('SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN')).toBeInTheDocument();
    });

    // Check edition badges
    expect(screen.getByText('Latest Edition')).toBeInTheDocument();
    expect(screen.getByText('Historical')).toBeInTheDocument();

    // Check match reasons
    expect(screen.getByText(/Exact publication family edition match 2024/i)).toBeInTheDocument();
    expect(screen.getByText(/100% match/i)).toBeInTheDocument();

    // Check Save button is enabled
    const saveBtn = screen.getByRole('button', { name: /Save and Enable Monitoring/i });
    expect(saveBtn).not.toBeDisabled();
  });

  it('renders explicit warning banner and disables Save button when TARGET_PUBLICATION_NOT_FOUND', async () => {
    const mockNotFoundResponse: UrlInspectResponse = {
      status: 'TARGET_PUBLICATION_NOT_FOUND',
      url_type: 'PUBLICATION_LISTING',
      canonical_url: 'https://censusindia.gov.in/census.website/data/vital-stats',
      site_title: 'Census India Vital Stats',
      organization: 'Office of the Registrar General & Census Commissioner, India',
      website_accessible: true,
      publications_discovered: false,
      target_matched: false,
      document_downloaded: false,
      document_validated: false,
      configuration_generated: false,
      candidates_found: 0,
      candidates: [],
      requested_target_publication: 'SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN',
      pages_inspected: 1,
      candidates_discovered: 2,
      exact_matches_count: 0,
      semantic_matches_count: 0,
      rejected_candidates_count: 2,
      rejection_reasons: [
        "'Basic Population Figures of India and States, 2011': Rejected (Unrelated)",
        "'Basic Population Figures of India, States and Districts, 2011': Rejected (Unrelated)",
      ],
      matching_explanation: 'Target publication not found among discovered items.',
      diagnostics: [
        {
          stage: 'TARGET_MATCHING',
          status: 'FAILED',
          duration_ms: 10,
          category: 'PAGE_OR_API_ACCESSED_NO_TARGET',
          remarks: 'Target not found in inspected catalog.',
        },
      ],
    };

    vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce(mockNotFoundResponse);

    render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

    // Switch to monitor_specific
    fireEvent.click(screen.getByText(/Monitor a specific publication/i));

    // Fill inputs
    fireEvent.change(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i), {
      target: { value: 'https://censusindia.gov.in/census.website/data/vital-stats' },
    });
    fireEvent.change(screen.getByPlaceholderText(/e.g. Gross Enrolment Ratio/i), {
      target: { value: 'SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN' },
    });

    fireEvent.click(screen.getByRole('button', { name: /Inspect and Discover/i }));

    // Wait for preview screen
    await waitFor(() => {
      expect(screen.getByText('TARGET PUBLICATION NOT FOUND')).toBeInTheDocument();
      expect(screen.getByText(/Could not find any publication editions matching target/i)).toBeInTheDocument();
    });

    // Check rejection reasons displayed
    expect(screen.getByText(/Evaluated & Rejected Non-Matching Items/i)).toBeInTheDocument();
    expect(screen.getByText(/Basic Population Figures of India and States, 2011/i)).toBeInTheDocument();

    // Save button must be disabled
    const saveBtn = screen.getByRole('button', { name: /Save and Enable Monitoring/i });
    expect(saveBtn).toBeDisabled();
  });

  describe('Validation Status Alert Mapping', () => {
    it('1. Valid public URL: displays green success alert with check-circle icon when validation succeeds', async () => {
      const mockSuccessResponse: UrlInspectResponse = {
        status: 'SUCCESS',
        url_type: 'DOCUMENT_DIRECT',
        canonical_url: 'https://example.gov.in/reports/annual-report.pdf',
        site_title: 'example.gov.in',
        organization: 'Government Portal',
        website_accessible: true,
        publications_discovered: true,
        target_matched: true,
        document_downloaded: true,
        document_validated: true,
        configuration_generated: true,
        candidates_found: 1,
        candidates: [
          {
            id: 'cand_1',
            title: 'Annual Report 2024',
            document_url: 'https://example.gov.in/reports/annual-report.pdf',
            source_page_url: 'https://example.gov.in/reports/annual-report.pdf',
            format: 'PDF',
            publication_year: 2024,
            validation_status: 'VALID',
            confidence_score: 1.0,
            is_selected: true,
            is_latest: true,
            is_historical: false,
            discovery_method: 'DIRECT_DOCUMENT',
          },
        ],
        proposed_configuration: {
          table_number: 'PUB-2001',
          table_name: 'Annual Report 2024',
          organization: 'Government Portal',
          source_url: 'https://example.gov.in/reports/annual-report.pdf',
          monitoring_endpoint_url: 'https://example.gov.in/reports/annual-report.pdf',
          access_method: 'AUTO',
          publication_type: 'PDF',
          frequency: 'ANNUAL',
          active: true,
          confidence_score: 1.0,
        },
        diagnostics: [
          {
            stage: 'SSRF_VALIDATION',
            status: 'SUCCESS',
            duration_ms: 5,
            category: 'SUCCESS',
            remarks: 'URL syntax and SSRF security validation passed.',
          },
          {
            stage: 'DIRECT_DOCUMENT_CHECK',
            status: 'SUCCESS',
            duration_ms: 20,
            category: 'SUCCESS',
            remarks: 'Direct document detected and validated: PDF (1.2 MB).',
          },
        ],
      };

      vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce(mockSuccessResponse);

      render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

      fireEvent.change(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i), {
        target: { value: 'https://example.gov.in/reports/annual-report.pdf' },
      });

      fireEvent.click(screen.getByRole('button', { name: /Inspect and Discover/i }));

      await waitFor(() => {
        const alert = screen.getByTestId('validation-alert');
        expect(alert).toBeInTheDocument();
        expect(alert).toHaveClass('bg-green-50');
        expect(alert).toHaveClass('text-green-800');
        expect(alert).not.toHaveClass('bg-red-50');
      });

      // Verify check-circle icon
      expect(screen.getByTestId('check-circle-icon')).toBeInTheDocument();
      expect(screen.queryByTestId('error-icon')).not.toBeInTheDocument();

      // Verify the success validation message is present
      expect(screen.getByText('URL syntax and SSRF security validation passed.')).toBeInTheDocument();
    });

    it('2. Invalid URL syntax: displays red error alert with error icon when syntax check fails', async () => {
      const mockInvalidSyntaxResponse: UrlInspectResponse = {
        status: 'FAILED',
        url_type: 'UNKNOWN',
        canonical_url: 'ftp://example.gov.in/file.csv',
        site_title: '',
        organization: '',
        website_accessible: false,
        publications_discovered: false,
        target_matched: false,
        document_downloaded: false,
        document_validated: false,
        configuration_generated: false,
        candidates_found: 0,
        candidates: [],
        diagnostics: [
          {
            stage: 'SSRF_VALIDATION',
            status: 'FAILED',
            duration_ms: 1,
            category: 'SOURCE_UNAVAILABLE',
            remarks: "Security check rejected URL: Unsupported scheme 'ftp'. Only HTTP and HTTPS are permitted.",
          },
        ],
      };

      vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce(mockInvalidSyntaxResponse);

      render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

      fireEvent.change(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i), {
        target: { value: 'ftp://example.gov.in/file.csv' },
      });

      fireEvent.click(screen.getByRole('button', { name: /Inspect and Discover/i }));

      await waitFor(() => {
        const alert = screen.getByTestId('validation-alert');
        expect(alert).toBeInTheDocument();
        expect(alert).toHaveClass('bg-red-50');
        expect(alert).toHaveClass('text-red-800');
        expect(alert).not.toHaveClass('bg-green-50');
      });

      // Verify error icon
      expect(screen.getByTestId('error-icon')).toBeInTheDocument();
      expect(screen.queryByTestId('check-circle-icon')).not.toBeInTheDocument();

      // Verify security rejection message
      expect(
        screen.getByText(/Security check rejected URL: Unsupported scheme 'ftp'/i)
      ).toBeInTheDocument();
    });

    it('3. Blocked private-network URL: displays red error alert with error icon for blocked internal IPs', async () => {
      const mockSsrfBlockedResponse: UrlInspectResponse = {
        status: 'FAILED',
        url_type: 'UNKNOWN',
        canonical_url: 'http://127.0.0.1:8000/internal-data',
        site_title: '',
        organization: '',
        website_accessible: false,
        publications_discovered: false,
        target_matched: false,
        document_downloaded: false,
        document_validated: false,
        configuration_generated: false,
        candidates_found: 0,
        candidates: [],
        diagnostics: [
          {
            stage: 'SSRF_VALIDATION',
            status: 'FAILED',
            duration_ms: 2,
            category: 'SOURCE_UNAVAILABLE',
            remarks: "Security check rejected URL: Access to private/internal IP address '127.0.0.1' is blocked.",
          },
        ],
      };

      vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce(mockSsrfBlockedResponse);

      render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

      fireEvent.change(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i), {
        target: { value: 'http://127.0.0.1:8000/internal-data' },
      });

      fireEvent.click(screen.getByRole('button', { name: /Inspect and Discover/i }));

      await waitFor(() => {
        const alert = screen.getByTestId('validation-alert');
        expect(alert).toBeInTheDocument();
        expect(alert).toHaveClass('bg-red-50');
        expect(alert).toHaveClass('text-red-800');
      });

      // Verify error icon
      expect(screen.getByTestId('error-icon')).toBeInTheDocument();
      expect(screen.queryByTestId('check-circle-icon')).not.toBeInTheDocument();

      // Verify rejection remarks
      expect(
        screen.getByText(/Security check rejected URL: Access to private\/internal IP address '127.0.0.1' is blocked/i)
      ).toBeInTheDocument();
    });

    it('4. Passed SSRF check with subsequent HTTP failure: shows HTTP failure as error without mislabeling SSRF success', async () => {
      const mockHttpFailResponse: UrlInspectResponse = {
        status: 'FAILED',
        url_type: 'UNKNOWN',
        canonical_url: 'https://example.gov.in/missing-endpoint',
        site_title: 'example.gov.in',
        organization: 'Government Portal',
        website_accessible: false,
        publications_discovered: false,
        target_matched: false,
        document_downloaded: false,
        document_validated: false,
        configuration_generated: false,
        candidates_found: 0,
        candidates: [],
        diagnostics: [
          {
            stage: 'SSRF_VALIDATION',
            status: 'SUCCESS',
            duration_ms: 4,
            category: 'SUCCESS',
            remarks: 'URL syntax and SSRF security validation passed.',
          },
          {
            stage: 'HTTP_ACCESS',
            status: 'FAILED',
            duration_ms: 150,
            category: 'SOURCE_UNAVAILABLE',
            remarks: 'HTTP request to https://example.gov.in/missing-endpoint failed: 404 Not Found',
          },
        ],
      };

      vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce(mockHttpFailResponse);

      render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

      fireEvent.change(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i), {
        target: { value: 'https://example.gov.in/missing-endpoint' },
      });

      fireEvent.click(screen.getByRole('button', { name: /Inspect and Discover/i }));

      await waitFor(() => {
        const alert = screen.getByTestId('validation-alert');
        expect(alert).toBeInTheDocument();
        expect(alert).toHaveClass('bg-red-50');
      });

      // The primary error message displayed must be the HTTP failure, NOT the passed SSRF check!
      expect(
        screen.getByText(/HTTP request to https:\/\/example\.gov\.in\/missing-endpoint failed: 404 Not Found/i)
      ).toBeInTheDocument();

      // The SSRF success remarks may be shown as informative context details, but NOT as an error headline
      expect(screen.getByTestId('error-icon')).toBeInTheDocument();
    });

    it('5. Validation warning: displays yellow/amber warning alert with warning icon on AMBIGUOUS match', async () => {
      const mockAmbiguousResponse: UrlInspectResponse = {
        status: 'AMBIGUOUS',
        url_type: 'PUBLICATION_LISTING',
        canonical_url: 'https://example.gov.in/stats',
        site_title: 'Stats Portal',
        organization: 'Stats Org',
        website_accessible: true,
        publications_discovered: true,
        target_matched: false,
        document_downloaded: false,
        document_validated: false,
        configuration_generated: false,
        candidates_found: 2,
        candidates: [
          {
            id: 'cand_1',
            title: 'Statistical Report Part 1',
            document_url: 'https://example.gov.in/stats/part1.pdf',
            source_page_url: 'https://example.gov.in/stats',
            format: 'PDF',
            validation_status: 'UNVALIDATED',
            confidence_score: 0.65,
            is_selected: true,
            discovery_method: 'HTML_PARSING',
          },
        ],
        matching_explanation: 'Validation warning: Multiple candidate editions discovered with ambiguous confidence.',
        diagnostics: [
          {
            stage: 'SSRF_VALIDATION',
            status: 'SUCCESS',
            duration_ms: 3,
            category: 'SUCCESS',
            remarks: 'URL syntax and SSRF security validation passed.',
          },
        ],
      };

      vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce(mockAmbiguousResponse);

      render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

      fireEvent.change(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i), {
        target: { value: 'https://example.gov.in/stats' },
      });

      fireEvent.click(screen.getByRole('button', { name: /Inspect and Discover/i }));

      await waitFor(() => {
        const alert = screen.getByTestId('validation-alert');
        expect(alert).toBeInTheDocument();
        expect(alert).toHaveClass('bg-amber-50');
        expect(alert).toHaveClass('text-amber-800');
      });

      expect(screen.getByTestId('warning-icon')).toBeInTheDocument();
      expect(
        screen.getByText(/Validation warning: Multiple candidate editions discovered with ambiguous confidence/i)
      ).toBeInTheDocument();
    });

    it('6. Loading state: displays loading alert with spinner during inspection', async () => {
      let resolvePromise: (value: UrlInspectResponse) => void = () => {};
      const pendingPromise = new Promise<UrlInspectResponse>((resolve) => {
        resolvePromise = resolve;
      });

      vi.mocked(onboardingApi.inspectUrl).mockReturnValueOnce(pendingPromise);

      render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

      fireEvent.change(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i), {
        target: { value: 'https://example.gov.in/pending' },
      });

      fireEvent.click(screen.getByRole('button', { name: /Inspect and Discover/i }));

      // Immediately check for loading alert and spinner
      await waitFor(() => {
        const alert = screen.getByTestId('validation-alert');
        expect(alert).toBeInTheDocument();
        expect(alert).toHaveClass('bg-blue-50');
        expect(screen.getByTestId('loading-icon')).toBeInTheDocument();
        expect(screen.getByText(/Validating URL syntax, checking SSRF security policies/i)).toBeInTheDocument();
      });

      // Now resolve the promise to let inspection complete
      resolvePromise({
        status: 'SUCCESS',
        url_type: 'UNKNOWN',
        canonical_url: 'https://example.gov.in/pending',
        site_title: 'example.gov.in',
        organization: 'Example Org',
        website_accessible: true,
        publications_discovered: false,
        target_matched: false,
        document_downloaded: false,
        document_validated: false,
        configuration_generated: false,
        candidates_found: 0,
        candidates: [],
        diagnostics: [
          {
            stage: 'SSRF_VALIDATION',
            status: 'SUCCESS',
            duration_ms: 2,
            category: 'SUCCESS',
            remarks: 'URL syntax and SSRF security validation passed.',
          },
        ],
      });

      await waitFor(() => {
        expect(screen.getByTestId('check-circle-icon')).toBeInTheDocument();
      });
    });

    it('7. ACCESS_DENIED handling: renders pipeline diagnostics, access denied card, and alternative URL input', async () => {
      const mockAccessDeniedResponse: UrlInspectResponse = {
        status: 'ACCESS_DENIED',
        url_type: 'UNKNOWN',
        canonical_url: 'https://www.niti.gov.in/divisions/division/sustainable-development-goal',
        site_title: 'Access Denied',
        organization: 'NITI Aayog',
        website_accessible: false,
        publications_discovered: false,
        target_matched: false,
        document_downloaded: false,
        document_validated: false,
        configuration_generated: false,
        candidates_found: 0,
        candidates: [],
        matching_explanation:
          'The destination website denied automated access (HTTP 403 Forbidden) via both standard HTTP and browser automation. Please provide an alternative official publication URL or direct document link.',
        diagnostics: [
          {
            stage: 'SSRF_VALIDATION',
            status: 'SUCCESS',
            duration_ms: 2,
            category: 'SUCCESS',
            remarks: 'URL syntax and SSRF security validation passed.',
          },
          {
            stage: 'HTTP_ACCESS',
            status: 'FAILED',
            duration_ms: 120,
            category: 'ACCESS_DENIED',
            remarks: 'HTTP request returned 403 Forbidden. Transitioning to browser automation fallback.',
            details: { http_status: 403 },
          },
          {
            stage: 'PLAYWRIGHT_BROWSER_FALLBACK',
            status: 'FAILED',
            duration_ms: 1800,
            category: 'BROWSER_ACCESS_DENIED',
            remarks: 'Browser navigation was denied (HTTP 403 Forbidden). Automated access blocked by destination access controls.',
            details: { http_status: 403 },
          },
        ],
      };

      vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce(mockAccessDeniedResponse);

      render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

      fireEvent.change(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i), {
        target: { value: 'https://www.niti.gov.in/divisions/division/sustainable-development-goal' },
      });

      fireEvent.click(screen.getByRole('button', { name: /Inspect and Discover/i }));

      // Wait for ACCESS_DENIED panel and pipeline
      await waitFor(() => {
        expect(screen.getByTestId('access-denied-panel')).toBeInTheDocument();
      });

      // Check alert headline
      expect(screen.getByTestId('error-icon')).toBeInTheDocument();
      expect(screen.getByText(/denied automated access \(HTTP 403 Forbidden\)/i)).toBeInTheDocument();

      // Check discovery pipeline
      expect(screen.getByTestId('discovery-pipeline')).toBeInTheDocument();
      expect(screen.getByTestId('pipeline-ssrf-success')).toBeInTheDocument();
      expect(screen.getByTestId('pipeline-http-failure')).toBeInTheDocument();
      expect(screen.getByTestId('pipeline-browser-failure')).toBeInTheDocument();
      expect(screen.getByText(/Browser Denied \(HTTP 403\)/i)).toBeInTheDocument();

      // Check alternative URL input
      const altInput = screen.getByTestId('alternative-url-input');
      expect(altInput).toBeInTheDocument();
      const useAltBtn = screen.getByTestId('use-alternative-url-btn');
      expect(useAltBtn).toBeDisabled();

      // Type alternative direct PDF link
      fireEvent.change(altInput, { target: { value: 'https://example.gov.in/docs/niti_mpi_2023.pdf' } });
      expect(useAltBtn).not.toBeDisabled();

      // Click use alternative URL
      fireEvent.click(useAltBtn);

      // Should return to input screen with the new alternative URL populated
      expect(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i)).toHaveValue(
        'https://example.gov.in/docs/niti_mpi_2023.pdf'
      );
    });
  });

  describe('Automatic Acquisition Pipeline Workflow', () => {
    it('1. Renders Automatic Acquisition Pipeline informational section with 3 stages', () => {
      render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

      expect(screen.getByTestId('automatic-acquisition-pipeline-card')).toBeInTheDocument();
      expect(screen.getByText('Automatic Acquisition Pipeline')).toBeInTheDocument();
      expect(
        screen.getByText(/The system automatically attempts standard discovery methods first/i)
      ).toBeInTheDocument();
      expect(screen.getAllByText(/Automated Discovery/i).length).toBeGreaterThanOrEqual(1);
      expect(screen.getAllByText(/Interactive Browser/i).length).toBeGreaterThanOrEqual(1);
      expect(screen.getAllByText(/Artifact Validation/i).length).toBeGreaterThanOrEqual(1);
    });

    it('2. User does not select acquisition method - action button is always Inspect and Discover', () => {
      render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

      expect(screen.getByTestId('inspect-discover-button')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: /Inspect and Discover/i })).toBeInTheDocument();
      // Verify no radio buttons for manual acquisition method
      expect(screen.queryByRole('radio', { name: /INTERACTIVE BROWSER/i })).not.toBeInTheDocument();
    });

    it('3. Automatic fallback to Interactive Browser: displays interactive browser badge, breakdown, and control panel', async () => {
      vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce({
        status: 'SUCCESS',
        stage_status: 'INTERACTIVE_DISCOVERY_SUCCESS',
        successful_acquisition_method: 'INTERACTIVE_BROWSER',
        automated_discovery_status: 'FAILED',
        automated_discovery_reason: 'Automated HTTP access denied (HTTP 403 Forbidden).',
        interactive_browser_status: 'SUCCESS',
        interactive_browser_reason: 'Successfully acquired via visible interactive browser.',
        artifact_validation_status: 'SUCCESS',
        interactive_session_id: 'sess-12345',
        url_type: 'INTERACTIVE_BROWSER',
        canonical_url: 'https://example.gov.in/portal',
        site_title: 'National Publication Portal',
        organization: 'National Portal',
        website_accessible: true,
        publications_discovered: true,
        target_matched: true,
        document_downloaded: true,
        document_validated: true,
        configuration_generated: true,
        candidates_found: 1,
        candidates: [
          {
            id: 'cand-1',
            title: 'National Multidimensional Poverty Index 2023',
            document_url: 'https://example.gov.in/docs/mpi_2023.pdf',
            source_page_url: 'https://example.gov.in/portal',
            format: 'PDF',
            publication_year: 2023,
            publication_period: '2023',
            file_size: 22713906,
            sha256: 'abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890',
            validation_status: 'VALID',
            confidence_score: 0.95,
            is_selected: true,
            is_latest: true,
            discovery_method: 'INTERACTIVE_BROWSER',
          },
        ],
        selected_candidate: {
          id: 'cand-1',
          title: 'National Multidimensional Poverty Index 2023',
          document_url: 'https://example.gov.in/docs/mpi_2023.pdf',
          source_page_url: 'https://example.gov.in/portal',
          format: 'PDF',
          publication_year: 2023,
          publication_period: '2023',
          file_size: 22713906,
          sha256: 'abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890',
          validation_status: 'VALID',
          confidence_score: 0.95,
          is_selected: true,
          is_latest: true,
          discovery_method: 'INTERACTIVE_BROWSER',
        },
        proposed_configuration: {
          table_number: 'PUB-5001',
          table_name: 'National Multidimensional Poverty Index 2023',
          organization: 'National Portal',
          source_url: 'https://example.gov.in/portal',
          monitoring_endpoint_url: 'https://example.gov.in/docs/mpi_2023.pdf',
          access_method: 'INTERACTIVE_BROWSER',
          publication_type: 'PDF',
          frequency: 'ANNUAL',
          confidence_score: 0.95,
        },
        diagnostics: [
          {
            stage: 'SSRF_VALIDATION',
            status: 'SUCCESS',
            duration_ms: 1,
            category: 'SUCCESS',
            remarks: 'Security validation passed.',
          },
          {
            stage: 'HTTP_ACCESS',
            status: 'FAILED',
            duration_ms: 10,
            category: 'ACCESS_DENIED',
            remarks: 'Denied HTTP 403.',
          },
          {
            stage: 'PLAYWRIGHT_HEADED_BROWSER',
            status: 'SUCCESS',
            duration_ms: 50,
            category: 'SUCCESS',
            remarks: 'Interactive browser acquired publication.',
          },
        ],
      });

      render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

      // Enter URL
      fireEvent.change(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i), {
        target: { value: 'https://example.gov.in/portal' },
      });

      // Click Inspect and Discover
      fireEvent.click(screen.getByRole('button', { name: /Inspect and Discover/i }));

      // Wait for preview
      await waitFor(() => {
        expect(screen.getByTestId('successful-acquisition-card')).toBeInTheDocument();
      });

      expect(onboardingApi.inspectUrl).toHaveBeenCalledWith(
        'https://example.gov.in/portal',
        '',
        'discover_all',
        expect.any(Object)
      );
      expect(screen.getByTestId('acquisition-method-badge')).toHaveTextContent('INTERACTIVE BROWSER');
      expect(screen.getByTestId('pipeline-breakdown-card')).toBeInTheDocument();
      expect(screen.getByTestId('interactive-browser-panel')).toBeInTheDocument();
      expect(screen.getByTestId('inspect-current-page-btn')).toBeInTheDocument();
      expect(screen.getByTestId('close-browser-session-btn')).toBeInTheDocument();
    });

    it('4. Automated Discovery Success: displays AUTOMATED DISCOVERY badge and does not show interactive panel', async () => {
      vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce({
        status: 'SUCCESS',
        stage_status: 'AUTOMATED_ACQUISITION_SUCCESS',
        successful_acquisition_method: 'AUTOMATED_DISCOVERY',
        automated_discovery_status: 'SUCCESS',
        automated_discovery_reason: 'Automated discovery successfully identified and validated artifact.',
        interactive_browser_status: 'NOT_REQUIRED',
        interactive_browser_reason: 'Automated discovery succeeded; visible browser not required.',
        artifact_validation_status: 'SUCCESS',
        url_type: 'API_ENDPOINT',
        canonical_url: 'https://api.gov.in/reports',
        site_title: 'Official Data API',
        organization: 'National Data Portal',
        website_accessible: true,
        publications_discovered: true,
        target_matched: true,
        document_downloaded: true,
        document_validated: true,
        configuration_generated: true,
        candidates_found: 1,
        candidates: [
          {
            id: 'cand-auto-1',
            title: 'National Accounts Statistics 2024',
            document_url: 'https://api.gov.in/docs/nas_2024.xlsx',
            source_page_url: 'https://api.gov.in/reports',
            format: 'XLSX',
            publication_year: 2024,
            publication_period: '2023-24',
            file_size: 1048576,
            sha256: 'fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210',
            validation_status: 'VALID',
            confidence_score: 0.98,
            is_selected: true,
            is_latest: true,
            discovery_method: 'API',
          },
        ],
        selected_candidate: {
          id: 'cand-auto-1',
          title: 'National Accounts Statistics 2024',
          document_url: 'https://api.gov.in/docs/nas_2024.xlsx',
          source_page_url: 'https://api.gov.in/reports',
          format: 'XLSX',
          publication_year: 2024,
          publication_period: '2023-24',
          file_size: 1048576,
          sha256: 'fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210',
          validation_status: 'VALID',
          confidence_score: 0.98,
          is_selected: true,
          is_latest: true,
          discovery_method: 'API',
        },
        proposed_configuration: {
          table_number: 'PUB-1001',
          table_name: 'National Accounts Statistics 2024',
          organization: 'National Data Portal',
          source_url: 'https://api.gov.in/reports',
          monitoring_endpoint_url: 'https://api.gov.in/docs/nas_2024.xlsx',
          access_method: 'API',
          publication_type: 'EXCEL',
          frequency: 'ANNUAL',
          confidence_score: 0.98,
        },
        diagnostics: [],
      });

      render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

      fireEvent.change(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i), {
        target: { value: 'https://api.gov.in/reports' },
      });

      fireEvent.click(screen.getByRole('button', { name: /Inspect and Discover/i }));

      await waitFor(() => {
        expect(screen.getByTestId('successful-acquisition-card')).toBeInTheDocument();
      });

      expect(screen.getByText('AUTOMATED DISCOVERY')).toBeInTheDocument();
      expect(screen.getAllByText(/NOT REQUIRED/i).length).toBeGreaterThanOrEqual(1);
      expect(screen.queryByTestId('interactive-browser-panel')).not.toBeInTheDocument();
    });

    it('5. Both methods fail: renders BOTH METHODS FAILED card and failure diagnostics', async () => {
      vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce({
        status: 'FAILED',
        stage_status: 'BOTH_FAILED',
        successful_acquisition_method: undefined,
        automated_discovery_status: 'FAILED',
        automated_discovery_reason: 'Automated HTTP access timed out.',
        interactive_browser_status: 'FAILED',
        interactive_browser_reason: 'Interactive visible browser could not find downloadable publications.',
        artifact_validation_status: 'NOT_PERFORMED',
        url_type: 'HTML_PORTAL',
        canonical_url: 'https://portal.gov.in/failed',
        site_title: 'Portal',
        organization: 'Unknown',
        website_accessible: false,
        publications_discovered: false,
        target_matched: false,
        document_downloaded: false,
        document_validated: false,
        configuration_generated: false,
        candidates_found: 0,
        candidates: [],
        diagnostics: [],
        matching_explanation: 'Automatic acquisition pipeline failed: 1) Automated Discovery failed; 2) Interactive Browser fallback failed.',
      });

      render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

      fireEvent.change(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i), {
        target: { value: 'https://portal.gov.in/failed' },
      });

      fireEvent.click(screen.getByRole('button', { name: /Inspect and Discover/i }));

      await waitFor(() => {
        expect(screen.getByTestId('successful-acquisition-card')).toBeInTheDocument();
      });

      expect(screen.getByTestId('acquisition-method-badge')).toHaveTextContent('BOTH METHODS FAILED');
      expect(screen.getAllByText('FAILED').length).toBeGreaterThanOrEqual(1);
    });

    it('6. Manual Inspect Current Page works in open browser session, validates candidate and saves', async () => {
      vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce({
        status: 'SUCCESS',
        stage_status: 'INTERACTIVE_DISCOVERY_SUCCESS',
        successful_acquisition_method: 'INTERACTIVE_BROWSER',
        automated_discovery_status: 'FAILED',
        automated_discovery_reason: 'Automated HTTP access denied (HTTP 403 Forbidden).',
        interactive_browser_status: 'SUCCESS',
        interactive_browser_reason: 'Interactive browser opened.',
        artifact_validation_status: 'SUCCESS',
        interactive_session_id: 'sess-manual',
        url_type: 'INTERACTIVE_BROWSER',
        canonical_url: 'https://example.gov.in/portal',
        site_title: 'National Publication Portal',
        organization: 'National Portal',
        website_accessible: true,
        publications_discovered: true,
        target_matched: true,
        document_downloaded: true,
        document_validated: true,
        configuration_generated: true,
        candidates_found: 1,
        candidates: [
          {
            id: 'cand-1',
            title: 'National Multidimensional Poverty Index 2023',
            document_url: 'https://example.gov.in/docs/mpi_2023.pdf',
            source_page_url: 'https://example.gov.in/portal/reports',
            format: 'PDF',
            validation_status: 'UNVALIDATED',
            confidence_score: 0.95,
            is_selected: true,
            discovery_method: 'INTERACTIVE_BROWSER',
          },
        ],
        selected_candidate: {
          id: 'cand-1',
          title: 'National Multidimensional Poverty Index 2023',
          document_url: 'https://example.gov.in/docs/mpi_2023.pdf',
          source_page_url: 'https://example.gov.in/portal/reports',
          format: 'PDF',
          validation_status: 'UNVALIDATED',
          confidence_score: 0.95,
          is_selected: true,
          discovery_method: 'INTERACTIVE_BROWSER',
        },
        proposed_configuration: {
          table_number: 'PUB-5001',
          table_name: 'National Multidimensional Poverty Index 2023',
          organization: 'National Portal',
          source_url: 'https://example.gov.in/portal/reports',
          monitoring_endpoint_url: 'https://example.gov.in/docs/mpi_2023.pdf',
          access_method: 'INTERACTIVE_BROWSER',
          publication_type: 'PDF',
          frequency: 'ANNUAL',
          confidence_score: 0.95,
        },
        diagnostics: [],
      });

      vi.mocked(onboardingApi.inspectInteractiveBrowserPage).mockResolvedValueOnce({
        session_id: 'sess-manual',
        status: 'INSPECTED',
        current_url: 'https://example.gov.in/portal/reports',
        page_title: 'National Multidimensional Poverty Index',
        candidates_found: 1,
        candidates: [
          {
            id: 'cand-1',
            title: 'National Multidimensional Poverty Index 2023',
            document_url: 'https://example.gov.in/docs/mpi_2023.pdf',
            source_page_url: 'https://example.gov.in/portal/reports',
            format: 'PDF',
            validation_status: 'UNVALIDATED',
            confidence_score: 0.95,
            is_selected: true,
            discovery_method: 'INTERACTIVE_BROWSER',
          },
        ],
        proposed_configuration: {
          table_number: 'PUB-5001',
          table_name: 'National Multidimensional Poverty Index 2023',
          organization: 'National Portal',
          source_url: 'https://example.gov.in/portal/reports',
          monitoring_endpoint_url: 'https://example.gov.in/docs/mpi_2023.pdf',
          access_method: 'INTERACTIVE_BROWSER',
          publication_type: 'PDF',
          frequency: 'ANNUAL',
          active: true,
          confidence_score: 0.95,
        },
        diagnostics: [],
      });

      vi.mocked(onboardingApi.validateInteractiveCandidate).mockResolvedValueOnce({
        valid: true,
        candidate_id: 'cand-1',
        file_size: 22713906,
        sha256: 'abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890',
        artifact_type: 'PDF',
        content_type: 'application/pdf',
      });

      vi.mocked(onboardingApi.saveOnboardedTable).mockResolvedValueOnce({
        success: true,
        message: 'Table saved',
        data: { table_number: 'PUB-5001' },
      });

      vi.mocked(onboardingApi.closeInteractiveBrowserSession).mockResolvedValueOnce({
        session_id: 'sess-manual',
        success: true,
        message: 'Session closed',
      });

      render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

      fireEvent.change(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i), {
        target: { value: 'https://example.gov.in/portal' },
      });
      fireEvent.click(screen.getByRole('button', { name: /Inspect and Discover/i }));

      await waitFor(() => {
        expect(screen.getByTestId('inspect-current-page-btn')).toBeInTheDocument();
      });

      fireEvent.click(screen.getByTestId('inspect-current-page-btn'));

      await waitFor(() => {
        expect(screen.getByTestId('validate-candidate-btn')).toBeInTheDocument();
      });

      // Save button should be disabled prior to validation in interactive mode
      const saveBtn = screen.getByRole('button', { name: /Save and Enable Monitoring/i });
      expect(saveBtn).toBeDisabled();

      // Click Validate Candidate
      fireEvent.click(screen.getByTestId('validate-candidate-btn'));

      await waitFor(() => {
        expect(screen.getByTestId('candidate-validated-banner')).toBeInTheDocument();
      });

      expect(screen.getByText(/Candidate Document Successfully Validated/i)).toBeInTheDocument();
      expect(saveBtn).not.toBeDisabled();

      // Click Save
      fireEvent.click(saveBtn);

      await waitFor(() => {
        expect(onboardingApi.saveOnboardedTable).toHaveBeenCalledWith(
          expect.objectContaining({
            access_method: 'INTERACTIVE_BROWSER',
            table_name: 'National Multidimensional Poverty Index 2023',
          }),
          expect.objectContaining({
            document_url: 'https://example.gov.in/docs/mpi_2023.pdf',
            validation_status: 'VALID',
          })
        );
      });
    });

    it('stops reusing CLOSED session IDs, shows backend error, and preserves title/URL on Start New Browser Session', async () => {
      vi.mocked(onboardingApi.inspectUrl).mockResolvedValueOnce({
        status: 'WAITING_FOR_USER',
        url_type: 'INTERACTIVE_BROWSER',
        canonical_url: 'https://tourism.gov.in/',
        site_title: 'Ministry of Tourism',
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
        interactive_session_id: 'sess-old-1',
        interactive_session_status: 'ACTIVE',
        interactive_browser_status: 'ACTIVE',
        urls_403: ['https://tourism.gov.in/'],
        final_classification: 'ACCESS_RESTRICTED',
      });

      const closedErr: any = new Error('Interactive session sess-old-1 is CLOSED and cannot be inspected. Start a new browser session to continue.');
      closedErr.status = 410;
      closedErr.data = { detail: closedErr.message };
      vi.mocked(onboardingApi.inspectInteractiveBrowserPage).mockRejectedValueOnce(closedErr);

      vi.mocked(onboardingApi.startInteractiveBrowser).mockResolvedValueOnce({
        session_id: 'sess-new-2',
        status: 'ACTIVE',
        initial_url: 'https://tourism.gov.in/',
        current_url: 'https://tourism.gov.in/documents/publications',
        page_title: 'Publications | Ministry of Tourism',
        http_status: 200,
      });

      render(<OnboardUrlModal isOpen={true} onClose={vi.fn()} onSuccess={vi.fn()} />);

      fireEvent.change(screen.getByPlaceholderText(/https:\/\/example.gov.in\/reports/i), {
        target: { value: 'https://tourism.gov.in/' },
      });
      fireEvent.click(screen.getByText(/Monitor a specific publication/i));
      fireEvent.change(screen.getByPlaceholderText(/e\.g\. Gross Enrolment Ratio/i), {
        target: { value: 'India Tourism Statistics' },
      });
      fireEvent.click(screen.getByRole('button', { name: /Inspect and Discover/i }));

      await waitFor(() => {
        expect(screen.getByTestId('inspect-current-page-btn')).toBeInTheDocument();
      });

      fireEvent.click(screen.getByTestId('inspect-current-page-btn'));

      await waitFor(() => {
        expect(screen.getByTestId('browser-session-error')).toBeInTheDocument();
      });

      // Displays exact backend error & disables inspect button on CLOSED session
      expect(screen.getByTestId('browser-session-error')).toHaveTextContent(
        'Interactive session sess-old-1 is CLOSED'
      );
      expect(screen.getByTestId('inspect-current-page-btn')).toBeDisabled();

      // Restart preserves original URL and target publication title
      fireEvent.click(screen.getByTestId('start-new-browser-session-btn'));

      await waitFor(() => {
        expect(onboardingApi.startInteractiveBrowser).toHaveBeenCalledWith(
          'https://tourism.gov.in/',
          'India Tourism Statistics',
          'monitor_specific',
          undefined,
          true
        );
      });

      expect(screen.getByTestId('inspect-current-page-btn')).not.toBeDisabled();
    });
  });
});
