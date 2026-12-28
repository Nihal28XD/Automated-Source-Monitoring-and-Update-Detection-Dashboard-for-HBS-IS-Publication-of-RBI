import { apiClient } from './client';

export interface DiscoveredCandidate {
  id: string;
  title: string;
  document_url: string;
  source_page_url: string;
  format: string;
  publication_date?: string;
  publication_year?: number;
  publication_period?: string;
  section?: string;
  file_size?: number;
  sha256?: string;
  validation_status: string;
  validation_message?: string;
  confidence_score: number;
  is_selected: boolean;
  is_latest?: boolean;
  is_historical?: boolean;
  match_reason?: string;
  discovery_method: string;
  acquisition_method?: string;
  acquisition_state?: string;
  reporting_period?: string;
  source_published_at?: string;
  source_last_updated_at?: string;
  source_date_type?: string;
  source_date_confidence?: number;
  source_date_evidence?: string;
  raw_metadata?: Record<string, any>;
}

export interface ProposedTableConfiguration {
  table_number: string;
  table_name: string;
  organization: string;
  source_url: string;
  monitoring_endpoint_url: string;
  publication_target?: string;
  publication_section?: string;
  access_method: string;
  publication_type: string;
  frequency: string;
  active?: boolean;
  confidence_score: number;
}

export interface DiscoveryDiagnosticItem {
  stage: string;
  status: string;
  duration_ms: number;
  category: string;
  remarks: string;
  url?: string;
  http_status?: number;
  classification?: string;
  details?: Record<string, any>;
}

export interface AcquisitionDiagnostics {
  website_url: string;
  attempted_discovery_methods: string[];
  http_status_by_method?: Record<string, number | null>;
  urls_403: string[];
  browser_session_id?: string | null;
  browser_session_status?: string | null;
  last_session_activity?: string | null;
  failure_reason?: string | null;
  successful_acquisition_method?: string | null;
  manual_intervention_required: boolean;
  final_classification: string;
  acquisition_status?: string | null;
  certificate_error?: string | null;
  user_summary?: string | null;
}

export interface UrlInspectResponse {
  status: string;
  url_type: string;
  canonical_url: string;
  site_title: string;
  organization: string;
  website_accessible: boolean;
  publications_discovered: boolean;
  target_matched: boolean;
  document_downloaded: boolean;
  document_validated: boolean;
  configuration_generated: boolean;
  candidates_found: number;
  candidates: DiscoveredCandidate[];
  selected_candidate?: DiscoveredCandidate;
  proposed_configuration?: ProposedTableConfiguration;
  diagnostics: DiscoveryDiagnosticItem[];
  requested_target_publication?: string;
  pages_inspected?: number;
  candidates_discovered?: number;
  exact_matches_count?: number;
  semantic_matches_count?: number;
  rejected_candidates_count?: number;
  rejection_reasons?: string[];
  extracted_publication_years?: number[];
  latest_edition_selected?: string;
  matching_explanation?: string;
  discovery_method?: string;
  acquisition_method?: string;
  http_status?: number;
  etag?: string;
  last_modified?: string;
  stage_status?: string;
  successful_acquisition_method?: string;
  automated_discovery_status?: string;
  automated_discovery_reason?: string;
  interactive_browser_status?: string;
  interactive_browser_reason?: string;
  artifact_validation_status?: string;
  interactive_session_id?: string;
  interactive_session_status?: string;
  last_session_activity?: string;
  manual_intervention_required?: boolean;
  final_classification?: string;
  workflow_stage?: string;
  requires_user_selection?: boolean;
  urls_403?: string[];
  acquisition_diagnostics?: AcquisitionDiagnostics;
  acquisition_status?: string;
  certificate_error?: string;
  execution_id?: string;
  completion_timestamp?: string;
}

export interface ValidateCandidateResponse {
  valid: boolean;
  error?: string;
  technical_error?: string;
  http_status?: number;
  classification?: string;
  acquisition_status?: string;
  acquisition_state?: string;
  certificate_error?: string;
  attempted_methods?: any[];
  successful_method?: string;
  file_size: number;
  sha256?: string;
  artifact_type: string;
  content_type?: string;
  reporting_period?: string;
  publication_year?: number;
  candidate?: DiscoveredCandidate;
}

export interface OnboardingSaveResponse {
  success: boolean;
  message: string;
  data?: Record<string, any>;
}

export interface OnboardingTestRunResponse {
  success: boolean;
  status?: string;
  table_number: string;
  table_name?: string;
  publication_title?: string;
  publication_period?: string;
  publication_year?: number;
  document_url?: string;
  hash_value?: string;
  configuration_mode?: string;
  access_method_used?: string;
  attempted_methods?: string;
  response_time_ms?: number;
  remarks?: string;
  error?: string;
}

export interface InteractiveBrowserStartResponse {
  session_id: string;
  status: string;
  initial_url: string;
  current_url: string;
  page_title: string;
  http_status?: number;
  message?: string;
  error?: string;
  failure_reason?: string;
  last_activity_at?: string;
  workflow_stage?: string;
}

export interface InteractiveBrowserSessionStatusResponse {
  session_id: string;
  status: string;
  current_url: string;
  page_title: string;
  candidates_count: number;
  downloads_count: number;
  last_activity_at: string;
  workflow_stage?: string;
  last_inspection_at?: string | null;
  inspection_diagnostic?: string | null;
  auto_inspected?: boolean;
  requires_user_selection?: boolean;
  inspection_count?: number;
  candidates?: DiscoveredCandidate[];
  selected_candidate?: DiscoveredCandidate;
  proposed_configuration?: ProposedTableConfiguration;
  matching_explanation?: string;
  rejection_reasons?: string[];
  diagnostics?: DiscoveryDiagnosticItem[];
  error?: string;
  failure_reason?: string;
}

export interface InteractiveBrowserInspectResponse {
  session_id: string;
  status: string;
  current_url: string;
  page_title: string;
  candidates_found: number;
  candidates: DiscoveredCandidate[];
  selected_candidate?: DiscoveredCandidate;
  requires_user_selection?: boolean;
  workflow_stage?: string;
  last_inspection_at?: string | null;
  inspection_diagnostic?: string | null;
  proposed_configuration?: ProposedTableConfiguration;
  diagnostics: DiscoveryDiagnosticItem[];
  matching_explanation?: string;
  rejection_reasons?: string[];
  last_activity_at?: string;
  inspection_count?: number;
}

export interface InteractiveBrowserValidateResponse {
  valid: boolean;
  candidate_id?: string;
  error?: string;
  acquisition_status?: string;
  acquisition_state?: string;
  certificate_error?: string;
  file_size: number;
  sha256?: string;
  artifact_type: string;
  content_type?: string;
  reporting_period?: string;
  publication_year?: number;
}

export interface InteractiveBrowserCloseResponse {
  session_id: string;
  success: boolean;
  status?: string;
  message: string;
}

export interface ManualDocumentUploadPayload {
  filename: string;
  content_base64: string;
  content_type?: string;
  publication_title?: string;
  website_url?: string;
  reporting_period?: string;
}

export const onboardingApi = {
  inspectUrl: async (
    url: string,
    targetPublication?: string,
    mode: string = 'discover_all',
    extraContext?: {
      table_id?: number;
      table_number?: string;
      table_name?: string;
      organization?: string;
      monitoring_endpoint_url?: string;
      publication_keywords?: string;
      reporting_period?: string;
      access_method?: string;
      execution_id?: string;
    }
  ): Promise<UrlInspectResponse> => {
    return apiClient<UrlInspectResponse>('/api/onboarding/inspect', {
      method: 'POST',
      body: JSON.stringify({
        url,
        target_publication: targetPublication || undefined,
        mode,
        ...extraContext,
      }),
    });
  },

  validateCandidate: async (
    candidateUrl: string,
    candidateTitle?: string
  ): Promise<ValidateCandidateResponse> => {
    return apiClient<ValidateCandidateResponse>('/api/onboarding/validate-candidate', {
      method: 'POST',
      body: JSON.stringify({
        candidate_url: candidateUrl,
        candidate_title: candidateTitle,
      }),
    });
  },

  saveOnboardedTable: async (
    config: Record<string, any>,
    selectedCandidate?: DiscoveredCandidate
  ): Promise<OnboardingSaveResponse> => {
    return apiClient<OnboardingSaveResponse>('/api/onboarding/save', {
      method: 'POST',
      body: JSON.stringify({
        ...config,
        selected_candidate: selectedCandidate,
      }),
    });
  },

  runTestMonitoring: async (tableNumber: string): Promise<OnboardingTestRunResponse> => {
    return apiClient<OnboardingTestRunResponse>('/api/onboarding/test-run', {
      method: 'POST',
      body: JSON.stringify({
        table_number: tableNumber,
      }),
    });
  },

  startInteractiveBrowser: async (
    url: string,
    targetPublication?: string,
    mode: string = 'discover_all',
    headless?: boolean,
    forceNew: boolean = false,
    extraContext?: {
      table_id?: number;
      table_number?: string;
      table_name?: string;
      organization?: string;
      monitoring_endpoint_url?: string;
      publication_keywords?: string;
      reporting_period?: string;
      execution_id?: string;
      auto_inspect_initial?: boolean;
    }
  ): Promise<InteractiveBrowserStartResponse> => {
    return apiClient<InteractiveBrowserStartResponse>('/api/onboarding/interactive-browser/start', {
      method: 'POST',
      body: JSON.stringify({
        url,
        target_publication: targetPublication || undefined,
        mode,
        headless,
        force_new: forceNew,
        ...extraContext,
      }),
    });
  },

  uploadManualDocument: async (
    payload: ManualDocumentUploadPayload
  ): Promise<ValidateCandidateResponse> => {
    return apiClient<ValidateCandidateResponse>('/api/onboarding/upload-document', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  getInteractiveBrowserStatus: async (
    sessionId: string
  ): Promise<InteractiveBrowserSessionStatusResponse> => {
    return apiClient<InteractiveBrowserSessionStatusResponse>(
      `/api/onboarding/interactive-browser/${sessionId}/status`,
      {
        method: 'GET',
      }
    );
  },

  inspectInteractiveBrowserPage: async (
    sessionId: string,
    targetConfig?: {
      target_publication?: string;
      publication_keywords?: string;
      table_name?: string;
      reporting_period?: string;
    }
  ): Promise<InteractiveBrowserInspectResponse> => {
    return apiClient<InteractiveBrowserInspectResponse>(
      `/api/onboarding/interactive-browser/${sessionId}/inspect`,
      {
        method: 'POST',
        ...(targetConfig ? { body: JSON.stringify(targetConfig) } : {}),
      }
    );
  },

  validateInteractiveCandidate: async (
    sessionId: string,
    candidateUrl: string,
    candidateTitle?: string
  ): Promise<InteractiveBrowserValidateResponse> => {
    return apiClient<InteractiveBrowserValidateResponse>(
      `/api/onboarding/interactive-browser/${sessionId}/validate-candidate`,
      {
        method: 'POST',
        body: JSON.stringify({
          candidate_url: candidateUrl,
          candidate_title: candidateTitle,
        }),
      }
    );
  },

  closeInteractiveBrowserSession: async (
    sessionId: string
  ): Promise<InteractiveBrowserCloseResponse> => {
    return apiClient<InteractiveBrowserCloseResponse>(
      `/api/onboarding/interactive-browser/${sessionId}/close`,
      {
        method: 'POST',
      }
    );
  },
};
