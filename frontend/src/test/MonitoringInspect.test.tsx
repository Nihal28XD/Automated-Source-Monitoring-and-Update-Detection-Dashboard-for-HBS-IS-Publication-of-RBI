import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MonitoringRunPage } from '../pages/MonitoringRunPage';
import { monitoringApi } from '../api/monitoring';
import { tablesApi } from '../api/tables';
import type { MonitoringRunResponse, TableItem } from '../types';

const makeTable072 = (): TableItem => ({
  id: 72,
  table_id: 72,
  table_number: '072',
  table_name: 'State-wise Area of Total Fruits',
  organization: 'Ministry of Agriculture & Farmers Welfare',
  website_url: 'https://agriwelfare.gov.in/en/StatHortEst',
  monitoring_endpoint_url: 'https://agriwelfare.gov.in/Documents/Area_Total_Fruits.xlsx',
  publication_name: 'Horticultural Statistics',
  publication_target: 'Area and Production of Horticulture Crops',
  publication_keywords: 'Fruits, Horticulture',
  publication_type: 'XLSX',
  access_method: 'AUTO',
  frequency: 'ANNUAL',
  active: true,
  status: 'NO_NEW_DATA',
  current_hash: 'a'.repeat(64),
  last_checked: '2026-12-12 10:00',
  next_check: 'On-Demand',
  latest_publication_date: '2026-12-01',
} as unknown as TableItem);

const makeTable005 = (): TableItem => ({
  id: 5,
  table_id: 5,
  table_number: '005',
  table_name: 'State-wise Maternal Mortality Ratio',
  organization: 'Office of the Registrar General & Census Commissioner, India',
  website_url: 'https://censusindia.gov.in/census.website/data/srs',
  monitoring_endpoint_url: 'https://censusindia.gov.in/nada/index.php/catalog/47151/download/51395/SRS_MMR.pdf',
  publication_name: 'SRS Special Bulletin',
  publication_target: 'SAMPLE REGISTRATION SYSTEM (SRS)-SPECIAL BULLETIN ON MATERNAL MORTALITY IN INDIA',
  publication_type: 'PDF',
  access_method: 'AUTO',
  frequency: 'ANNUAL',
  active: true,
  status: 'NO_NEW_DATA',
  current_hash: 'b'.repeat(64),
  last_checked: '2026-12-12 10:00',
  next_check: 'On-Demand',
  latest_publication_date: '2026-12-01',
} as unknown as TableItem);

describe('Monitoring Run Inspect Opens Unified SourceConfigurationModal', () => {
  let queryClient: QueryClient;

  beforeEach(() => {
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    vi.restoreAllMocks();
  });

  const mockRun: MonitoringRunResponse = {
    evaluated_count: 2,
    message: 'Completed',
    timestamp: '2026-12-13T10:00:00Z',
    run_id: '2026-12-13-210000-test01',
    status: 'COMPLETED',
    total_configured_tables: 2,
    successfully_checked_tables: 2,
    new_data_detected_count: 0,
    no_new_data_count: 2,
    failed_checks_count: 0,
    results: [
      {
        table_id: 72,
        table_number: '072',
        table_name: 'State-wise Area of Total Fruits',
        organization: 'Ministry of Agriculture & Farmers Welfare',
        status: 'NO_NEW_DATA',
        display_status: 'NO NEW DATA',
        change_detected: false,
        notification_sent: false,
        selected_publication: 'Horticultural Statistics 2024',
      },
      {
        table_id: 5,
        table_number: '005',
        table_name: 'State-wise Maternal Mortality Ratio',
        organization: 'Office of the Registrar General & Census Commissioner, India',
        status: 'NO_NEW_DATA',
        display_status: 'NO NEW DATA',
        change_detected: false,
        notification_sent: false,
        selected_publication: 'SRS MMR 2022-24',
      },
    ],
  };

  const renderRunPage = () =>
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={['/monitoring/run/2026-12-13-210000-test01']}>
          <Routes>
            <Route path="/monitoring/run/:runId" element={<MonitoringRunPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );

  it('opens latest SourceConfigurationModal for Table 072, closes without saving, saves an edit, and preserves results', async () => {
    vi.spyOn(monitoringApi, 'getRunDetail').mockResolvedValue(mockRun);
    vi.spyOn(monitoringApi, 'getRuns').mockResolvedValue({ items: [], total: 0 });
    vi.spyOn(tablesApi, 'getAllBrief').mockResolvedValue([
      {
        id: 72,
        table_number: '072',
        table_name: 'State-wise Area of Total Fruits',
        organization: 'Ministry of Agriculture & Farmers Welfare',
        is_hidden: false,
        active: true,
      },
      {
        id: 5,
        table_number: '005',
        table_name: 'State-wise Maternal Mortality Ratio',
        organization: 'Office of the Registrar General & Census Commissioner, India',
        is_hidden: false,
        active: true,
      },
    ]);

    const getByIdSpy = vi.spyOn(tablesApi, 'getTableById').mockImplementation(async (id: number) => {
      if (id === 72) return makeTable072();
      return makeTable005();
    });
    const updateSpy = vi.spyOn(tablesApi, 'updateTable').mockResolvedValue({
      success: true,
      message: 'Updated',
      table_number: '072',
    });

    renderRunPage();

    // Wait for results to render
    expect(await screen.findByText(/Table 072/i)).toBeInTheDocument();
    expect(screen.getByText(/Table 005/i)).toBeInTheDocument();

    const tableDetailsButtons = screen.getAllByRole('button', { name: /Table Details/i });
    fireEvent.click(tableDetailsButtons[0]);

    // 3 & 4: Confirm latest SourceConfigurationModal opens (NOT legacy EditTableModal) and loads Table 072 settings
    await waitFor(() => {
      expect(getByIdSpy).toHaveBeenCalledWith(72);
    });
    expect(await screen.findByText(/Configure Source — Table 072/i)).toBeInTheDocument();
    expect(screen.queryByText(/Copy Configuration From Existing Table/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/^Edit Table 072$/i)).not.toBeInTheDocument();
    expect(screen.getByDisplayValue('https://agriwelfare.gov.in/en/StatHortEst')).toBeInTheDocument();
    expect(screen.getByDisplayValue('Area and Production of Horticulture Crops')).toBeInTheDocument();

    // 5: Close without saving -> updateTable NOT called, monitoring results still visible
    fireEvent.click(screen.getByRole('button', { name: /^Cancel$/i }));
    await waitFor(() => {
      expect(screen.queryByText(/Configure Source — Table 072/i)).not.toBeInTheDocument();
    });
    expect(updateSpy).not.toHaveBeenCalled();
    expect(screen.getByText(/Table 072/i)).toBeInTheDocument();
    expect(screen.getByText(/Table 005/i)).toBeInTheDocument();

    // 6 & 7: Reopen Table 072, change one setting and save
    fireEvent.click(screen.getAllByRole('button', { name: /Table Details/i })[0]);
    expect(await screen.findByText(/Configure Source — Table 072/i)).toBeInTheDocument();
    const targetInput = screen.getByDisplayValue('Area and Production of Horticulture Crops');
    fireEvent.change(targetInput, { target: { value: 'Area of Total Fruits Updated' } });
    fireEvent.click(screen.getByRole('button', { name: /^Save Configuration$/i }));

    await waitFor(() => {
      expect(updateSpy).toHaveBeenCalledWith(
        '072',
        expect.objectContaining({ publication_target: 'Area of Total Fruits Updated' })
      );
    });

    // 8: Previous monitoring results remain visible
    expect(screen.getByText(/Table 072/i)).toBeInTheDocument();
    expect(screen.getByText(/Table 005/i)).toBeInTheDocument();

    // 9: Inspect another table (Table 005) -> loads table ID 5
    fireEvent.click(screen.getAllByRole('button', { name: /Table Details/i })[1]);
    await waitFor(() => {
      expect(getByIdSpy).toHaveBeenCalledWith(5);
    });
    expect(await screen.findByText(/Configure Source — Table 005/i)).toBeInTheDocument();
    expect(screen.getByDisplayValue('https://censusindia.gov.in/census.website/data/srs')).toBeInTheDocument();
  });

  it('opens each table configured source URL in a new tab via Open Source, including Table 149, shared hosts, fragments/queries, and rejects invalid/missing URLs', async () => {
    const multiRun: MonitoringRunResponse = {
      ...mockRun,
      evaluated_count: 5,
      total_configured_tables: 5,
      successfully_checked_tables: 5,
      no_new_data_count: 5,
      results: [
        {
          table_id: 149,
          table_number: '149',
          table_name: 'State-wise Telephones per 100 Population',
          organization: 'TRAI / UPAG',
          status: 'NO_NEW_DATA',
          display_status: 'NO NEW DATA',
          change_detected: false,
          notification_sent: false,
        },
        {
          table_id: 1,
          table_number: '001',
          table_name: 'State-wise Gross Enrolment Ratio',
          organization: 'UDISE+',
          status: 'NO_NEW_DATA',
          display_status: 'NO NEW DATA',
          change_detected: false,
          notification_sent: false,
        },
        {
          table_id: 2,
          table_number: '002',
          table_name: 'State-wise Birth Rate',
          organization: 'Census India',
          status: 'NO_NEW_DATA',
          display_status: 'NO NEW DATA',
          change_detected: false,
          notification_sent: false,
        },
        {
          table_id: 5,
          table_number: '005',
          table_name: 'State-wise Maternal Mortality Ratio',
          organization: 'Census India',
          status: 'NO_NEW_DATA',
          display_status: 'NO NEW DATA',
          change_detected: false,
          notification_sent: false,
        },
        {
          table_id: 999,
          table_number: '999',
          table_name: 'Unconfigured Table',
          organization: 'Test Org',
          status: 'NO_NEW_DATA',
          display_status: 'NO NEW DATA',
          change_detected: false,
          notification_sent: false,
        },
      ],
    };

    vi.spyOn(monitoringApi, 'getRunDetail').mockResolvedValue(multiRun);
    vi.spyOn(monitoringApi, 'getRuns').mockResolvedValue({ items: [], total: 0 });
    vi.spyOn(tablesApi, 'getAllBrief').mockResolvedValue([
      {
        id: 149,
        table_number: '149',
        table_name: 'State-wise Telephones per 100 Population',
        website_url: 'https://upag.gov.in/?report=telecom#table-149',
        monitoring_endpoint_url: 'https://upag.gov.in/?report=telecom#table-149',
        source_url: 'https://upag.gov.in',
        is_hidden: false,
        active: true,
      },
      {
        id: 1,
        table_number: '001',
        table_name: 'State-wise Gross Enrolment Ratio',
        website_url: 'https://udiseplus.gov.in/#/en/page/publications?tab=ger',
        monitoring_endpoint_url: 'https://udiseplus.gov.in/#/en/page/publications?tab=ger',
        source_url: 'https://udiseplus.gov.in',
        is_hidden: false,
        active: true,
      },
      {
        id: 2,
        table_number: '002',
        table_name: 'State-wise Birth Rate',
        website_url: 'https://censusindia.gov.in/census.website/data/srs',
        monitoring_endpoint_url: 'https://censusindia.gov.in/census.website/data/srs',
        source_url: 'https://censusindia.gov.in',
        is_hidden: false,
        active: true,
      },
      {
        id: 5,
        table_number: '005',
        table_name: 'State-wise Maternal Mortality Ratio',
        website_url: 'https://censusindia.gov.in/census.website/data/SRSMMB',
        monitoring_endpoint_url: 'https://censusindia.gov.in/census.website/data/SRSMMB',
        source_url: 'https://censusindia.gov.in',
        is_hidden: false,
        active: true,
      },
      {
        id: 999,
        table_number: '999',
        table_name: 'Unconfigured Table',
        website_url: '',
        monitoring_endpoint_url: '',
        source_url: '',
        is_hidden: false,
        active: true,
      },
    ]);

    const getByIdSpy = vi.spyOn(tablesApi, 'getTableById').mockResolvedValue({
      id: 999,
      table_id: 999,
      table_number: '999',
      table_name: 'Unconfigured Table',
      website_url: 'javascript:alert(1)',
      monitoring_endpoint_url: '',
      source_url: '',
    } as unknown as TableItem);

    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null);

    renderRunPage();

    expect(await screen.findByText(/Table 149/i)).toBeInTheDocument();
    const openSourceButtons = screen.getAllByRole('button', { name: /Open Source/i });
    expect(openSourceButtons).toHaveLength(5);

    // Table 149 opens its exact configured URL with query + fragment in a new tab
    fireEvent.click(openSourceButtons[0]);
    expect(openSpy).toHaveBeenNthCalledWith(
      1,
      'https://upag.gov.in/?report=telecom#table-149',
      '_blank',
      'noopener,noreferrer'
    );

    // Table 001 preserves SPA hash fragment + query params
    fireEvent.click(openSourceButtons[1]);
    expect(openSpy).toHaveBeenNthCalledWith(
      2,
      'https://udiseplus.gov.in/#/en/page/publications?tab=ger',
      '_blank',
      'noopener,noreferrer'
    );

    // Tables 002 and 005 share censusindia.gov.in but open their own distinct URLs
    fireEvent.click(openSourceButtons[2]);
    expect(openSpy).toHaveBeenNthCalledWith(
      3,
      'https://censusindia.gov.in/census.website/data/srs',
      '_blank',
      'noopener,noreferrer'
    );

    fireEvent.click(openSourceButtons[3]);
    expect(openSpy).toHaveBeenNthCalledWith(
      4,
      'https://censusindia.gov.in/census.website/data/SRSMMB',
      '_blank',
      'noopener,noreferrer'
    );

    // Table 999 has invalid scheme (javascript:alert(1)) -> shows clear error, does NOT call window.open
    fireEvent.click(openSourceButtons[4]);
    await waitFor(() => {
      expect(getByIdSpy).toHaveBeenCalledWith(999);
    });
    expect(await screen.findByText(/must use an http:\/\/ or https:\/\/ scheme/i)).toBeInTheDocument();
    expect(openSpy).toHaveBeenCalledTimes(4);

    // Monitoring results remain visible on current tab
    expect(screen.getByText(/Table 149/i)).toBeInTheDocument();
  });

  it('opens Validation Details modal and renders sections A-E with check statuses', async () => {
    const baselineRun: MonitoringRunResponse = {
      ...mockRun,
      evaluated_count: 1,
      total_configured_tables: 1,
      successfully_checked_tables: 1,
      no_new_data_count: 1,
      results: [
        {
          table_id: 153,
          table_number: '153',
          table_name: 'Deposits of Scheduled Commercial Banks According to Bank Group',
          organization: 'RBI',
          status: 'BASELINE_ESTABLISHED',
          display_status: 'BASELINE ESTABLISHED',
          change_detected: false,
          notification_sent: false,
          selected_publication: 'Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group',
        },
      ],
    };

    vi.spyOn(monitoringApi, 'getRunDetail').mockResolvedValue(baselineRun);
    vi.spyOn(monitoringApi, 'getRuns').mockResolvedValue({ items: [], total: 0 });
    vi.spyOn(tablesApi, 'getAllBrief').mockResolvedValue([]);
    vi.spyOn(monitoringApi, 'getValidationEvidence').mockResolvedValue({
      id: 10,
      hbs_table_id: 153,
      table_number: '153',
      monitoring_run_id: '2026-12-13-210000-test01',
      final_decision: 'BASELINE_ESTABLISHED',
      website_discovery: {
        source_url: 'https://data.rbi.org.in/DBIE/#/dbie/reports/...',
        final_page_url: 'https://data.rbi.org.in/DBIE/#/dbie/reports/...',
        navigation_path: 'Section 2: Deposits > Table No. 2.2',
        selected_section: 'Section 2: Deposits',
        dropdown_selections: { period: 'Mar 2026' },
        pagination_info: {},
        discovery_duration_ms: 14200,
      },
      acquisition: {
        selected_publication: 'Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group',
        listing_title: 'Table No. 2.2',
        filename: 'Table No. 2.2.xlsx',
        format: 'XLSX',
        file_size: 6477,
        download_mechanism: 'PLAYWRIGHT_DOWNLOAD_EVENT',
        http_status: 200,
        content_type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        content_disposition: '',
        acquisition_duration_ms: 1850,
      },
      data_verification: {
        extracted_document_title: 'Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group',
        reporting_period: 'Mar 2026',
        worksheet_or_page_info: { sheets: ['Table 2.2'], sheet_count: 1 },
        relevant_headers: ['Bank Group', 'Demand Deposits', 'Total Deposits'],
        representative_rows: [['Public Sector Banks', '1200000', '13900000']],
      },
      integrity: {
        sha256: '533d8559e30fe4a6b46a57e7863383d215d96a46f2639c648b26cfe91f689646',
        independent_sha256: '533d8559e30fe4a6b46a57e7863383d215d96a46f2639c648b26cfe91f689646',
        hash_match: true,
        format_validation: true,
      },
      baseline_comparison: {
        previous_baseline_hash: null,
        current_acquired_hash: '533d8559e30fe4a6b46a57e7863383d215d96a46f2639c648b26cfe91f689646',
        current_baseline_hash: '533d8559e30fe4a6b46a57e7863383d215d96a46f2639c648b26cfe91f689646',
        had_previous_baseline: false,
        hash_comparison_result: 'INITIAL_BASELINE',
        final_decision: 'BASELINE_ESTABLISHED',
      },
      validation_checks: [
        { name: 'Format Signature', category: 'integrity', status: 'PASS', detail: 'Valid XLSX' },
        { name: 'Semantic Data Relevance', category: 'data', status: 'PASS', detail: 'Matched bank group deposits' },
      ],
      stage_timings_ms: { discovery_ms: 14200, validation_ms: 31 },
      diagnostics_redacted: 'Initial baseline established cleanly.',
    });

    renderRunPage();

    expect(await screen.findByText(/BASELINE ESTABLISHED/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Validation Details/i }));

    expect(await screen.findByText(/Validation Details — Table 153/i)).toBeInTheDocument();
    expect(screen.getByText(/A\. Website Discovery/i)).toBeInTheDocument();
    expect(screen.getByText(/B\. Acquisition/i)).toBeInTheDocument();
    expect(screen.getByText(/C\. Data Verification/i)).toBeInTheDocument();
    expect(screen.getByText(/D\. Integrity/i)).toBeInTheDocument();
    expect(screen.getByText(/E\. Baseline Comparison/i)).toBeInTheDocument();
    expect(screen.getByText(/Public Sector Banks/i)).toBeInTheDocument();
  });
});
