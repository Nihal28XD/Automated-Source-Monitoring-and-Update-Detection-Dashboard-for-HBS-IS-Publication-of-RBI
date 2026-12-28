import type { CanonicalPublicationType } from '../utils/publicationType';
export type { CanonicalPublicationType };
export { normalizePublicationType, PUBLICATION_TYPE_OPTIONS } from '../utils/publicationType';

export type AccessMethod = 'AUTO' | 'API' | 'HTML' | 'PDF' | 'Excel' | 'CSV' | 'JSON' | 'BROWSER' | 'DASHBOARD' | 'PUBLICATION_LISTING';
export type TargetType = 'AUTO' | 'DOCUMENT' | 'API' | 'DASHBOARD' | 'PUBLICATION_LISTING';
export type UpdateFrequency = 'DAILY' | 'WEEKLY' | 'MONTHLY' | 'IRREGULAR';
export type MonitoringStatus =
  | 'UPDATED'
  | 'SUCCESS'
  | 'NEW_PUBLICATION'
  | 'CONTENT_CHANGED'
  | 'NO_NEW_DATA'
  | 'NO_CHANGE'
  | 'PUBLICATION_DELAYED'
  | 'SECTION_NOT_FOUND'
  | 'DISCOVERY_FAILED'
  | 'API_FAILED'
  | 'DOWNLOAD_FAILED'
  | 'INVALID_ARTIFACT'
  | 'METADATA_VALIDATION_FAILED'
  | 'VALIDATION_FAILED'
  | 'SOURCE_UNAVAILABLE'
  | 'ERROR'
  | 'TECHNICAL_FAILURE'
  | 'FAILED';
export type DeliveryStatus = 'SENT' | 'FAILED' | 'PENDING';
export type APIStatus = 'UNKNOWN' | 'AVAILABLE' | 'UNAVAILABLE' | 'FAILED' | 'VERIFIED';

export interface HealthData {
  status: string;
  database: string;
  database_type: string;
  database_url_masked: string;
  tables_total: number;
  active_tables: number;
  configured_15_tables: number;
  timestamp: string;
}

export interface DashboardStats {
  total_tables: number;
  active_tables: number;
  inactive_tables: number;
  checked_today: number;
  pending_today: number;
  updated_today: number;
  no_new_data_today: number;
  unavailable_today: number;
  errors_today: number;
  emails_sent_today: number;
  emails_failed_today: number;
  last_monitoring_run: string;
  due_tables: number;
  status_distribution: Record<string, number>;
}

export interface TrendItem {
  date: string;
  checked: number;
  updated: number;
}

export interface OrgStatItem {
  organization: string;
  count: number;
}

export interface PublicationSnapshot {
  id?: number;
  table_id?: number;
  label?: string;
  period?: string;
  publication_label?: string;
  publication_period?: string;
  reporting_period?: string;
  publication_month?: number;
  publication_year?: number;
  uploaded_date?: string;
  document_url?: string;
  document_type?: string;
  artifact_type?: string;
  file_size?: number;
  sha256?: string;
  discovered_at?: string;
  is_current?: boolean;
  acquisition_method?: string;
  category?: string;
  source_published_at?: string;
  source_last_updated_at?: string;
  source_date_type?: string;
  source_date_confidence?: number;
  source_date_evidence?: string;
  first_detected_at?: string;
  last_content_change_at?: string;
}

export interface WorkbookChange {
  id: number;
  hbs_table_id: number;
  table_id: number;
  from_artifact_id?: number | null;
  to_artifact_id: number;
  change_type: string;
  worksheet_name?: string | null;
  cell_reference?: string | null;
  row_context?: string | null;
  column_context?: string | null;
  old_value?: string | null;
  new_value?: string | null;
  summary?: string | null;
  detected_at?: string | null;
  created_at?: string | null;
}

export interface ArtifactVersion {
  id: number;
  hbs_table_id?: number;
  table_id?: number;
  version_id?: string;
  version_number: number;
  file_name?: string;
  sha256: string;
  file_size?: number | null;
  document_url?: string | null;
  content_type?: string | null;
  storage_path?: string | null;
  reporting_period?: string | null;
  source_published_at?: string | null;
  source_last_updated_at?: string | null;
  detected_at?: string | null;
  acquisition_method?: string | null;
  validation_result?: string;
  change_summary?: string | null;
  change_type?: string | null;
  is_current: boolean;
  download_available?: boolean;
  created_at?: string | null;
}

export interface TableItem {
  table_id: number;
  id?: number;
  table_number: string;
  table_name: string;
  organization: string;
  source_id: number;
  source_name: string;
  source_url: string;
  website_url?: string;
  base_source_url?: string;
  monitoring_endpoint_url: string;
  publication_target: string;
  publication_title?: string;
  publication_section: string;
  publication_heading?: string;
  publication_name?: string;
  publication_variant: string;
  publication_keywords?: string;
  publication_exclude_keywords?: string;
  publication_target_configured: boolean;
  configuration_incomplete: boolean;
  access_method: AccessMethod | string;
  api_url: string;
  api_endpoint?: string;
  official_api_endpoint?: string;
  api_base_url?: string;
  api_parameters?: string;
  dashboard_parameters?: string;
  publication_parameters?: string;
  target_type?: TargetType | string;
  uploaded_date?: string;
  api_status: APIStatus | string;
  publication_type: CanonicalPublicationType | string;
  frequency: UpdateFrequency | string;
  expected_release_month?: number;
  expected_release_day?: number;
  expected_release: string;
  active: boolean;
  is_hidden?: boolean;
  current_hash: string | null;
  current_content_hash?: string | null;
  current_hash_short: string | null;
  last_data_change_at?: string;
  last_check_status?: string;
  status: MonitoringStatus | string;
  latest_publication: string;
  latest_publication_date: string;
  publication_period?: string;
  reporting_period?: string;
  source_published_at?: string;
  source_last_updated_at?: string;
  source_date_type?: string;
  source_date_confidence?: number;
  source_date_evidence?: string;
  first_detected_at?: string;
  last_content_change_detected_at?: string;
  last_successful_download_at?: string;
  last_checked: string;
  last_checked_full?: string;
  next_check: string;
  next_check_full?: string;
  last_acquisition: string;
  notification_status?: string;
  is_due: boolean;
  days_delayed?: number;
  remarks?: string;
  preferred_language?: string;
  language_handling?: string;
  detected_acquisition_method?: string;
  diagnostic_reason?: string;
  publication?: PublicationSnapshot;
  current_publication?: PublicationSnapshot;
}

export interface TableBrief {
  id: number;
  table_number: string;
  table_name: string;
  organization?: string;
  source_url?: string;
  website_url?: string;
  monitoring_endpoint_url?: string;
  api_url?: string;
  api_endpoint?: string;
  official_api_endpoint?: string;
  api_base_url?: string;
  api_parameters?: string;
  dashboard_parameters?: string;
  publication_parameters?: string;
  target_type?: TargetType | string;
  access_method?: string;
  publication_heading?: string;
  publication_name?: string;
  publication_target?: string;
  publication_section?: string;
  publication_variant?: string;
  publication_keywords?: string;
  publication_exclude_keywords?: string;
  publication_type?: string;
  frequency?: string;
  expected_release_month?: number;
  expected_release_day?: number;
  preferred_language?: string;
  language_handling?: string;
  active: boolean;
  is_hidden?: boolean;
}

export interface TableCopyConfig {
  source_table_number: string;
  source_table_name: string;
  organization?: string;
  source_url?: string;
  website_url?: string;
  monitoring_endpoint_url?: string;
  access_method?: string;
  api_url?: string;
  api_parameters?: string;
  dashboard_parameters?: string;
  publication_parameters?: string;
  target_type?: TargetType | string;
  publication_heading?: string;
  publication_name?: string;
  publication_section?: string;
  publication_target?: string;
  publication_variant?: string;
  publication_keywords?: string;
  publication_exclude_keywords?: string;
  publication_type?: string;
  frequency?: string;
  preferred_language?: string;
  language_handling?: string;
  active?: boolean;
}

export interface PublicationQCStats {
  configured_count: number;
  missing_target_count: number;
  missing_endpoint_count: number;
  missing_both_count: number;
  total_tables: number;
}

export interface PaginatedTablesResponse {
  items: TableItem[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
  config_stats: PublicationQCStats;
}

export interface CheckTableResult {
  table_id?: number;
  table_number: string;
  table_name: string;
  status: string;
  change_detected: boolean;
  previous_sha256: string | null;
  current_sha256: string | null;
  current_hash?: string | null;
  notification_sent: boolean;
  notification_status: string;
  notification_error?: string | null;
  summary: string | null;
  checked_at: string;
  access_method?: string;
  detected_acquisition_method?: string | null;
  diagnostic_reason?: string | null;
  latency_ms?: number;
  latest_publication_title?: string;
  stage_status?: string | null;
  automated_discovery_status?: string | null;
  interactive_browser_status?: string | null;
  selected_publication?: string | null;
  reporting_period?: string | null;
  source_upload_date?: string | null;
  sha256?: string | null;
  file_name?: string | null;
}

export interface TableHistoryItem {
  id: number;
  status: string;
  detected_at: string;
  publication_title: string;
  publication_date: string;
  publication_period?: string;
  uploaded_date?: string;
  target_type?: string;
  file_hash?: string;
  document_url?: string;
  response_time_ms: number;
  access_method_used: string;
  remarks: string;
  hash_value?: string;
}

export interface TableNotificationItem {
  id: number;
  sent_at: string;
  delivery_status: string;
  recipient: string;
  subject: string;
  error_message: string | null;
}

export interface PublicationItem {
  title: string;
  period: string;
  reporting_period?: string;
  uploaded_date?: string;
  source_published_at?: string;
  source_last_updated_at?: string;
  source_date_type?: string;
  source_date_confidence?: number;
  source_date_evidence?: string;
  target_type?: string;
  publication_date: string;
  url: string;
  file_name: string;
  file_hash: string;
  detected_at: string;
  status: string;
  access_method_used: string;
}

export interface RejectedCandidate {
  title: string;
  url?: string;
  reason?: string;
  rejection_reason?: string;
  detected_at?: string;
}

export interface TablePublicationsData {
  table: {
    table_number: string;
    table_name: string;
    publication_target: string;
    publication_section: string;
    publication_variant: string;
    publication_keywords: string;
    publication_exclude_keywords: string;
    monitoring_endpoint_url: string;
  };
  total_publications_count: number;
  total_checks_count: number;
  latest_publication: string;
  latest_publication_date: string;
  publications?: PublicationItem[];
  accepted_publications?: PublicationItem[];
  rejected_candidates: RejectedCandidate[];
}

export interface ApiVerificationResult {
  success: boolean;
  target_type?: string;
  target_url?: string;
  http_status?: number;
  content_type?: string;
  response_time_ms?: number;
  records_found?: number;
  accepted_candidates_count?: number;
  rejected_candidates_count?: number;
  publication_title?: string;
  latest_publication?: string;
  publication_period?: string;
  normalized_period?: string;
  uploaded_date?: string;
  publication_year?: number;
  document_url?: string;
  artifact_type?: string;
  artifact_sha256?: string;
  file_hash?: string;
  status?: string;
  error?: string;
  error_detail?: string;
  remarks?: string;
  section?: string;
  section_found?: boolean;
  discovered_sections_count?: number;
  target?: string;
  file_size?: number;
  sha256?: string;
  previous_sha256?: string;
  comparison?: string;
  language_status?: string;
  detected_language?: string;
  language_diagnostics?: Record<string, unknown>;
  rejected_candidates?: Array<Record<string, unknown>>;
}

export interface SourceSummaryItem {
  source_id: number;
  source_name: string;
  organization: string;
  publication_name: string;
  access_method: string;
  frequency: string;
  active: boolean;
  source_url: string;
  api_url: string;
  api_status: string;
  failure_count: number;
  last_successful_check: string | null;
  last_failed_check: string | null;
  table_count: number;
  table_numbers: string;
}

export interface SourcesResponse {
  sources: SourceSummaryItem[];
  healthy_count: number;
  degraded_count: number;
  unavailable_count: number;
  api_verified_count: number;
  scraper_count: number;
}

export interface MonitoringHistoryRecord {
  history_id: number;
  table_number: string | null;
  table_name: string | null;
  source_id: number;
  source_name: string;
  organization: string;
  publication_name: string;
  access_method_used: string;
  status: string;
  detected_at: string;
  publication_date: string;
  publication_period?: string;
  uploaded_date?: string;
  target_type?: string;
  document_url?: string;
  response_time_ms: number;
  source_url: string;
  remarks: string;
  hash_value?: string;
  file_hash?: string;
  reporting_period?: string;
  source_published_at?: string;
  source_last_updated_at?: string;
  source_date_type?: string;
  source_date_confidence?: number;
  source_date_evidence?: string;
  change_type?: string;
  change_details?: string;
}

export interface PaginatedHistoryResponse {
  items: MonitoringHistoryRecord[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

export interface SchedulerInfo {
  scheduler_status: string;
  is_live_run: boolean;
  current_run_status: string;
  monitoring_window: string;
  last_run_time?: string;
  next_run_at?: string;
  current_table_number?: string;
  current_table_name?: string;
  current_source?: string;
  current_endpoint?: string;
  tables_total: number;
  tables_checked: number;
  tables_due: number;
  tables_scheduled_today: number;
  tables_pending: number;
  tables_updated: number;
  tables_no_new_data: number;
  tables_unavailable: number;
  tables_failed: number;
  schedule_mode: string;
  jitter: string;
  min_source_interval: string;
  max_concurrency: number;
  max_concurrent_requests_per_source: number;
  last_table_checked_str?: string;
  next_table_str?: string;
  last_run_tables_checked: number;
  last_run_tables_updated: number;
  last_run_tables_no_new_data: number;
  last_run_tables_unavailable: number;
  last_run_tables_failed: number;
  latest_run_duration?: number;
  last_error?: string;
}

export interface TodayExecutionItem {
  table_id: number;
  table_number: string;
  table_name: string;
  status: string;
  worker_id?: string;
  retry_count: number;
  executed_at?: string;
  error_message?: string;
}

export interface NotificationRecord {
  id: number;
  source_name?: string;
  table_number?: string;
  table_name?: string;
  notification_type: string;
  recipient: string;
  subject: string;
  sent_at: string;
  delivery_status: string;
  error_message?: string;
}

export interface NotificationStats {
  sent: number;
  failed: number;
  pending: number;
  total: number;
  delivery_rate: number;
}

export interface PaginatedNotificationsResponse {
  items: NotificationRecord[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

export interface SettingsData {
  app_name: string;
  app_version: string;
  database_type: string;
  database_url_masked: string;
  monitoring_window: string;
  check_interval_minutes: number;
  scheduler_timezone: string;
  smtp_host: string;
  smtp_port: number;
  smtp_user_masked: string;
  notification_recipient: string;
  log_level: string;
  cors_allowed_origins: string[];
}

export interface TableRunResultItem {
  table_id?: number;
  table_number: string;
  table_name: string;
  status: string;
  change_detected: boolean;
  summary?: string;
  notification_sent: boolean;
  error_message?: string;
  detected_acquisition_method?: string;
  diagnostic_reason?: string;
  stage_status?: string;
  automated_discovery_status?: string;
  interactive_browser_status?: string;
  candidates_discovered_count?: number;
  selected_publication?: string;
  reporting_period?: string;
  source_upload_date?: string;
  sha256?: string;
  previous_checked_at?: string | null;
  current_checked_at?: string | null;
  failure_category?: string | null;
  display_status?: string | null;
  organization?: string | null;
  current_stage?: string | null;
  last_progress_at?: string | null;
  started_at?: string | null;
  completed_at?: string | null;
  deadline_at?: string | null;
  timeout_seconds?: number | null;
  elapsed_seconds?: number | null;
  remaining_seconds?: number | null;
  estimated_remaining_seconds?: number | null;
  progress_percent?: number | null;
  safety_ceiling_seconds?: number | null;
  stall_timeout_seconds?: number | null;
  is_stalled?: boolean;
  stalled_reason?: string | null;
  last_successful_operation?: string | null;
  visited_pages?: string[] | null;
  task_id?: string | null;
  queue_stage?: string | null;
  attempt_number?: number | null;
  deferral_reason?: string | null;
  cancellation_requested?: boolean;
  cancellation_reason?: string | null;
  stage_timings_ms?: Record<string, number> | null;
  validation_evidence_id?: number | null;
}

export interface ValidationCheckItem {
  name: string;
  category: string;
  status: 'PASS' | 'FAIL' | 'UNVERIFIED' | 'NEEDS_REVIEW' | string;
  detail: string;
}

export interface ValidationEvidenceDetail {
  id: number;
  hbs_table_id?: number | null;
  table_number: string;
  monitoring_run_id?: string | null;
  final_decision: string;
  created_at?: string | null;
  website_discovery: {
    source_url: string;
    final_page_url: string;
    navigation_path: string;
    selected_section: string;
    dropdown_selections: Record<string, string>;
    pagination_info: Record<string, any>;
    discovery_duration_ms?: number | null;
  };
  acquisition: {
    selected_publication: string;
    listing_title: string;
    filename: string;
    format: string;
    file_size: number;
    download_mechanism: string;
    http_status?: number | null;
    content_type: string;
    content_disposition: string;
    acquisition_duration_ms?: number | null;
  };
  data_verification: {
    extracted_document_title: string;
    reporting_period?: string | null;
    worksheet_or_page_info: Record<string, any>;
    relevant_headers: string[];
    representative_rows: string[][];
  };
  integrity: {
    sha256?: string | null;
    independent_sha256?: string | null;
    hash_match: boolean;
    format_validation: boolean;
  };
  baseline_comparison: {
    previous_baseline_hash?: string | null;
    current_acquired_hash?: string | null;
    current_baseline_hash?: string | null;
    had_previous_baseline: boolean;
    hash_comparison_result: string;
    final_decision: string;
  };
  validation_checks: ValidationCheckItem[];
  stage_timings_ms: Record<string, number>;
  diagnostics_redacted: string;
}

export interface MonitoringRunResponse {
  evaluated_count: number;
  message: string;
  timestamp: string;
  run_id?: string | null;
  status?: string | null;
  started_at?: string | null;
  completed_at?: string | null;
  duration_seconds?: number | null;
  total_configured_tables?: number;
  successfully_checked_tables?: number;
  new_data_detected_count?: number;
  no_new_data_count?: number;
  failed_checks_count?: number;
  skipped_count?: number;
  not_run_count?: number;
  remaining_count?: number;
  normal_pending_count?: number;
  deferred_count?: number;
  elapsed_seconds?: number | null;
  current_table_number?: string | null;
  current_table_name?: string | null;
  current_organization?: string | null;
  current_stage?: string | null;
  current_queue_stage?: string | null;
  current_operation?: string | null;
  current_estimated_remaining_seconds?: number | null;
  last_heartbeat_at?: string | null;
  last_progress_at?: string | null;
  stage_started_at?: string | null;
  retry_count?: number;
  stalled_reason?: string | null;
  cancel_requested?: boolean;
  notification_delivery_status?: string;
  selected_count?: number;
  successful_count?: number;
  changed_count?: number;
  failed_count?: number;
  results?: TableRunResultItem[];
}

export interface MonitoringRunCancelResponse {
  run_id: string;
  status: string;
  cancel_requested: boolean;
  message: string;
}

export interface MonitoringRunQueueModifyResponse {
  run_id: string;
  added_count: number;
  removed_count: number;
  already_present_count: number;
  skipped_count: number;
  message: string;
  run?: MonitoringRunResponse | null;
}

export interface MonitoringRunSummaryItem {
  run_id: string;
  status: string;
  schedule_type: string;
  started_at?: string | null;
  completed_at?: string | null;
  duration_seconds?: number | null;
  tables_total: number;
  tables_checked: number;
  tables_updated: number;
  tables_no_new_data: number;
  tables_unavailable: number;
  tables_failed: number;
  emails_sent: number;
  emails_failed: number;
  notification_delivery_status: string;
}

export interface MonitoringRunListResponse {
  items: MonitoringRunSummaryItem[];
  total: number;
}

export interface BaselineArtifact {
  publication_title: string;
  file_name: string;
  file_format: string;
  reporting_period?: string | null;
  source_upload_date?: string | null;
  first_detected_at?: string | null;
  last_downloaded_at?: string | null;
  sha256: string;
  baseline_status: string;
  document_url?: string | null;
  download_available?: boolean;
}

export interface LatestComparison {
  comparison_result: string;
  last_compared_at?: string | null;
  new_artifact_discovered: boolean;
  is_different_from_baseline: boolean;
  old_file_name?: string | null;
  new_file_name?: string | null;
  old_sha256?: string | null;
  new_sha256?: string | null;
  summary?: string | null;
}

export interface ArtifactChangeSummary {
  table_number: string;
  table_name: string;
  organization: string;
  current_baseline?: BaselineArtifact | null;
  latest_comparison?: LatestComparison | null;
  previous_versions: ArtifactVersion[];
  granular_changes_count: number;
}


