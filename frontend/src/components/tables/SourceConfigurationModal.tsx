import React, { useState, useEffect, useRef } from 'react';
import { Modal } from '../common/Modal';
import {
  ValidationAlertBanner,
  type ValidationAlert,
} from './onboarding/ValidationAlertBanner';
import { AcquisitionPipelineInfo } from './onboarding/AcquisitionPipelineInfo';
import { tablesApi } from '../../api/tables';
import {
  onboardingApi,
  UrlInspectResponse,
  DiscoveredCandidate,
} from '../../api/onboarding';
import {
  isTerminalBrowserStatus,
  extractOnboardingErrorMessage,
  detectTerminalStatusFromHttpError,
  readFileAsBase64,
} from '../../utils/onboardingSession';
import type { TableItem, TableBrief } from '../../types';
import {
  Save,
  Zap,
  AlertCircle,
  CheckCircle2,
  XCircle,
  Copy,
  Check,
  RefreshCw,
  Sparkles,
  ExternalLink,
  Loader2,
  Monitor,
  FileText,
  Upload,
} from 'lucide-react';

export type SourceConfigMode = 'add' | 'configure' | 'check';

export interface SourceConfigurationModalProps {
  isOpen: boolean;
  onClose: () => void;
  mode: SourceConfigMode;
  table?: TableItem | null;
  briefTables?: TableBrief[];
  onSuccess?: (addedNext?: boolean, message?: string) => void;
  initialInspectData?: UrlInspectResponse | null;
}

export type CheckProgressStep =
  | 'idle'
  | 'saving'
  | 'automated_discovery'
  | 'interactive_fallback'
  | 'discovering_editions'
  | 'validating_artifacts'
  | 'preparing_selection';

export const SourceConfigurationModal: React.FC<SourceConfigurationModalProps> = ({
  isOpen,
  onClose,
  mode,
  table,
  briefTables = [],
  onSuccess,
  initialInspectData,
}) => {
  // 6 Required Form fields
  const [tableNumber, setTableNumber] = useState('');
  const [tableName, setTableName] = useState('');
  const [organization, setOrganization] = useState('');
  const [sourceUrl, setSourceUrl] = useState('');
  const [publicationTitle, setPublicationTitle] = useState('');
  const [publicationKeywords, setPublicationKeywords] = useState('');

  // Form errors & loading states
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [isSaving, setIsSaving] = useState(false);
  const [isChecking, setIsChecking] = useState(false);
  const [isDoneSaving, setIsDoneSaving] = useState(false);
  const [saveSuccessMessage, setSaveSuccessMessage] = useState<string | null>(null);
  const [checkProgressStep, setCheckProgressStep] = useState<CheckProgressStep>('idle');
  const [activeExecutionId, setActiveExecutionId] = useState<string | null>(null);
  const [serverError, setServerError] = useState<string | null>(null);
  const [copiedHash, setCopiedHash] = useState(false);

  // Candidate Discovery & Inspection state
  const [validationAlert, setValidationAlert] = useState<ValidationAlert | null>(null);
  const [inspectData, setInspectData] = useState<UrlInspectResponse | null>(null);
  const [candidates, setCandidates] = useState<DiscoveredCandidate[]>([]);
  const [selectedCandidate, setSelectedCandidate] = useState<DiscoveredCandidate | null>(null);
  const [isValidatingCandidate, setIsValidatingCandidate] = useState(false);
  const [isConfirmingBaseline, setIsConfirmingBaseline] = useState(false);
  const [baselineConfirmedMessage, setBaselineConfirmedMessage] = useState<string | null>(null);

  // Interactive browser fallback session state
  const [interactiveSessionId, setInteractiveSessionId] = useState<string | null>(null);
  const [interactiveStatus, setInteractiveStatus] = useState<string | null>(null);
  const [interactiveCurrentUrl, setInteractiveCurrentUrl] = useState('');
  const [interactivePageTitle, setInteractivePageTitle] = useState('');
  const [interactiveLastActivity, setInteractiveLastActivity] = useState<string | null>(null);
  const [interactiveError, setInteractiveError] = useState<string | null>(null);
  const [isStartingBrowser, setIsStartingBrowser] = useState(false);
  const [isInspectingPage, setIsInspectingPage] = useState(false);
  const [isClosingBrowser, setIsClosingBrowser] = useState(false);
  const [isUploadingManualFile, setIsUploadingManualFile] = useState(false);
  const [manualPeriod, setManualPeriod] = useState('');
  const [workflowStage, setWorkflowStage] = useState<string>('IDLE');
  const [requiresUserSelection, setRequiresUserSelection] = useState(false);
  const [createdTableInfo, setCreatedTableInfo] = useState<{ id?: number; table_number: string } | null>(null);
  const autoValidatedUrlRef = useRef<string | null>(null);
  const userSelectedCandidateRef = useRef<DiscoveredCandidate | null>(null);

  // Alternative URL state for HTTP 403 access denied fallback
  const [alternativeUrl, setAlternativeUrl] = useState('');

  // Refs for sequential Enter-key field navigation (Issue 4)
  const tableNumberInputRef = useRef<HTMLInputElement>(null);
  const tableNameInputRef = useRef<HTMLInputElement>(null);
  const organizationInputRef = useRef<HTMLInputElement>(null);
  const sourceUrlInputRef = useRef<HTMLInputElement>(null);
  const publicationTitleInputRef = useRef<HTMLInputElement>(null);
  const publicationKeywordsInputRef = useRef<HTMLInputElement>(null);
  const saveButtonRef = useRef<HTMLButtonElement>(null);

  const formNavigationRefs = [
    tableNumberInputRef,
    tableNameInputRef,
    organizationInputRef,
    sourceUrlInputRef,
    publicationTitleInputRef,
    publicationKeywordsInputRef,
    saveButtonRef,
  ];

  const handleFormKeyDown = (
    e: React.KeyboardEvent<HTMLInputElement>,
    currentIndex: number
  ) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey) {
      e.preventDefault();
      // Move keyboard focus to next non-disabled element in sequence
      for (let i = currentIndex + 1; i < formNavigationRefs.length; i++) {
        const target = formNavigationRefs[i]?.current;
        if (target && !target.disabled) {
          target.focus();
          return;
        }
      }
    }
  };

  // Initialize or reset form on open / table change
  useEffect(() => {
    if (!isOpen) {
      setErrors({});
      setServerError(null);
      setIsChecking(false);
      userSelectedCandidateRef.current = null;
      setCheckProgressStep('idle');
      setActiveExecutionId(null);
      setIsSaving(false);
      setIsDoneSaving(false);
      setSaveSuccessMessage(null);
      setValidationAlert(null);
      setInspectData(null);
      setCandidates([]);
      setSelectedCandidate(null);
      setIsConfirmingBaseline(false);
      setBaselineConfirmedMessage(null);
      setInteractiveSessionId(null);
      setInteractiveStatus(null);
      setInteractiveCurrentUrl('');
      setInteractivePageTitle('');
      setInteractiveLastActivity(null);
      setInteractiveError(null);
      setAlternativeUrl('');
      setManualPeriod('');
      setWorkflowStage('IDLE');
      setRequiresUserSelection(false);
      setCreatedTableInfo(null);
      autoValidatedUrlRef.current = null;
      return;
    }

    if (mode === 'add') {
      setTableNumber('');
      setTableName('');
      setOrganization('Reserve Bank of India');
      setSourceUrl('');
      setPublicationTitle('');
      setPublicationKeywords('');
      setErrors({});
      setServerError(null);
      setInspectData(null);
      setCandidates([]);
      setSelectedCandidate(null);
      setCheckProgressStep('idle');
      setActiveExecutionId(null);
      setIsDoneSaving(false);
      setSaveSuccessMessage(null);
      setBaselineConfirmedMessage(null);

      // Auto-focus the first field in Add Table mode
      const timer = setTimeout(() => {
        tableNumberInputRef.current?.focus();
      }, 60);
      return () => clearTimeout(timer);
    } else if (table) {
      setTableNumber(table.table_number || '');
      setTableName(table.table_name || '');
      setOrganization(table.organization || 'Reserve Bank of India');
      setSourceUrl(table.website_url || table.monitoring_endpoint_url || table.source_url || '');
      setPublicationTitle(table.publication_target || table.publication_heading || table.latest_publication || '');
      setPublicationKeywords(table.publication_keywords || '');
      setErrors({});
      setServerError(null);
      setValidationAlert(null);
      setCheckProgressStep('idle');
      setActiveExecutionId(null);
      setIsDoneSaving(false);
      setSaveSuccessMessage(null);
      setBaselineConfirmedMessage(null);
      setAlternativeUrl('');
      setManualPeriod('');
      setWorkflowStage('IDLE');
      setRequiresUserSelection(false);

      if (initialInspectData) {
        setInspectData(initialInspectData);
        setCandidates(initialInspectData.candidates || []);
        const top =
          initialInspectData.selected_candidate ||
          (initialInspectData.candidates?.length > 0 ? initialInspectData.candidates[0] : null);
        setSelectedCandidate(top);
      } else {
        setInspectData(null);
        setCandidates([]);
        setSelectedCandidate(null);
      }
    }
  }, [isOpen, mode, table, initialInspectData]);

  // Clean up interactive session on close
  const handleClose = async () => {
    if (isDoneSaving) return;
    if (interactiveSessionId) {
      try {
        await onboardingApi.closeInteractiveBrowserSession(interactiveSessionId);
      } catch (e) {
        // ignore
      }
    }
    setInteractiveSessionId(null);
    setInteractiveStatus(null);
    onClose();
  };

  const validate = (): boolean => {
    const newErrors: Record<string, string> = {};

    // 1. Table Number
    const trimmedNum = tableNumber.trim();
    if (!trimmedNum) {
      newErrors.table_number = 'Table Number / Identifier is required.';
    } else if (mode === 'add') {
      const isDuplicate = briefTables.some(
        (t) => (t.table_number || '').trim().toLowerCase() === trimmedNum.toLowerCase()
      );
      if (isDuplicate) {
        newErrors.table_number = `Table Number "${trimmedNum}" already exists. Please choose a unique identifier.`;
      }
    }

    // 2. Table Name
    if (!tableName.trim()) {
      newErrors.table_name = 'Table Name is required.';
    }

    // 3. Organization
    if (!organization.trim()) {
      newErrors.organization = 'Organization / Source Name is required.';
    }

    // 4. Source URL
    const trimmedUrl = sourceUrl.trim();
    if (!trimmedUrl) {
      newErrors.source_url = 'Website or Publication URL is required.';
    } else if (!/^https?:\/\/.+/i.test(trimmedUrl)) {
      newErrors.source_url = 'URL must start with http:// or https://';
    }

    // 5. Publication Title
    if (!publicationTitle.trim()) {
      newErrors.publication_title = 'Publication Title is required.';
    }

    // 6. Publication Keywords (Optional)

    setErrors(newErrors);
    return Object.keys(newErrors).length === 0;
  };

  const handleCopyHash = (text: string) => {
    if (!text) return;
    navigator.clipboard.writeText(text);
    setCopiedHash(true);
    setTimeout(() => setCopiedHash(false), 2000);
  };

  // Start or restart a user-controlled visible browser session preserving original URL and title
  const handleStartNewBrowserSession = async () => {
    const targetSite = sourceUrl.trim() || inspectData?.canonical_url || '';
    if (!targetSite) {
      setValidationAlert({
        type: 'error',
        message: 'Website URL is required to launch a visible browser session.',
      });
      return;
    }
    setIsStartingBrowser(true);
    setInteractiveError(null);
    setValidationAlert({
      type: 'loading',
      message: 'Starting visible interactive browser session...',
    });

    try {
      const startRes = await onboardingApi.startInteractiveBrowser(
        targetSite,
        publicationTitle.trim() || tableName.trim() || undefined,
        publicationTitle.trim() ? 'monitor_specific' : 'discover_all',
        undefined,
        true,
        {
          table_id: table?.id || createdTableInfo?.id,
          table_number: tableNumber.trim() || createdTableInfo?.table_number || undefined,
          table_name: tableName.trim() || undefined,
          organization: organization.trim() || undefined,
          monitoring_endpoint_url: selectedCandidate?.document_url || targetSite,
          publication_keywords: publicationKeywords.trim() || undefined,
          reporting_period: manualPeriod.trim() || undefined,
          execution_id: activeExecutionId || undefined,
          auto_inspect_initial: true,
        }
      );
      setInteractiveSessionId(isTerminalBrowserStatus(startRes.status) ? null : startRes.session_id);
      setInteractiveStatus(startRes.status);
      setInteractiveCurrentUrl(startRes.current_url || targetSite);
      setInteractivePageTitle(startRes.page_title || '');
      setInteractiveLastActivity(startRes.last_activity_at || new Date().toISOString());

      if (isTerminalBrowserStatus(startRes.status) || startRes.error) {
        const errMsg = startRes.error || startRes.message || `Browser session entered ${startRes.status}.`;
        setInteractiveError(errMsg);
        setValidationAlert({ type: 'error', message: errMsg });
      } else {
        setValidationAlert({
          type: 'success',
          message: 'Visible browser session started. Navigate to the publication page and click Inspect Current Page.',
        });
      }
    } catch (err: any) {
      const errMsg = extractOnboardingErrorMessage(err, 'Failed to launch visible browser session.');
      setInteractiveSessionId(null);
      setInteractiveStatus('FAILED');
      setInteractiveError(errMsg);
      setValidationAlert({ type: 'error', message: errMsg });
    } finally {
      setIsStartingBrowser(false);
    }
  };

  // Inspect current page inside visible browser session
  const handleInspectCurrentPage = async () => {
    if (!interactiveSessionId || isTerminalBrowserStatus(interactiveStatus)) {
      const msg = interactiveStatus
        ? `Browser session is ${interactiveStatus}. Click "Start New Browser Session" to continue.`
        : 'No active browser session. Click "Start New Browser Session" to open a visible browser.';
      setInteractiveError(msg);
      setValidationAlert({ type: 'error', message: msg });
      return;
    }
    setIsInspectingPage(true);
    setInteractiveError(null);
    setInteractiveStatus('INSPECTING');
    setValidationAlert({
      type: 'loading',
      message: 'Inspecting current DOM, links, network responses, and download events in visible browser...',
    });

    try {
      const data = await onboardingApi.inspectInteractiveBrowserPage(interactiveSessionId, {
        target_publication: publicationTitle.trim() || undefined,
        publication_keywords: publicationKeywords.trim() || undefined,
        table_name: tableName.trim() || undefined,
      });
      setInteractiveCurrentUrl(data.current_url);
      setInteractivePageTitle(data.page_title);
      setInteractiveStatus(data.status || 'ACTIVE');
      if (data.last_activity_at) setInteractiveLastActivity(data.last_activity_at);
      setCandidates(data.candidates);

      const convertedInspect: UrlInspectResponse = {
        ...(inspectData || {}),
        status: data.status,
        url_type: 'INTERACTIVE_BROWSER',
        canonical_url: data.current_url,
        site_title: data.page_title,
        organization: data.proposed_configuration?.organization || organization || '',
        website_accessible: true,
        publications_discovered: data.candidates.length > 0,
        target_matched: data.candidates.length > 0,
        document_downloaded: false,
        document_validated: data.candidates.some((c) => c.validation_status === 'VALID'),
        configuration_generated: !!data.proposed_configuration,
        candidates_found: data.candidates_found,
        candidates: data.candidates,
        selected_candidate: data.selected_candidate,
        proposed_configuration: data.proposed_configuration,
        diagnostics: data.diagnostics,
        requested_target_publication: publicationTitle || undefined,
        matching_explanation: data.matching_explanation,
        rejection_reasons: data.rejection_reasons,
        successful_acquisition_method: data.candidates.length > 0 ? 'INTERACTIVE_BROWSER' : inspectData?.successful_acquisition_method,
        stage_status: data.candidates.length > 0 ? 'INTERACTIVE_DISCOVERY_SUCCESS' : inspectData?.stage_status,
        automated_discovery_status: inspectData?.automated_discovery_status || 'FAILED',
        automated_discovery_reason:
          inspectData?.automated_discovery_reason ||
          'Automated discovery bypassed or failed; inspected via visible interactive browser.',
        interactive_browser_status: data.status || 'ACTIVE',
        interactive_browser_reason: 'User inspected page in visible interactive browser session.',
        artifact_validation_status: data.candidates.some((c) => c.validation_status === 'VALID') ? 'SUCCESS' : 'PENDING',
        interactive_session_id: interactiveSessionId,
        interactive_session_status: data.status || 'ACTIVE',
        last_session_activity: data.last_activity_at || new Date().toISOString(),
        final_classification: data.candidates.length > 0 ? 'SUCCESS' : (inspectData?.final_classification || 'DISCOVERY_FAILED'),
        urls_403: inspectData?.urls_403 || [],
        execution_id: activeExecutionId || undefined,
        completion_timestamp: new Date().toISOString(),
      };

      setInspectData(convertedInspect);

      const topCand = data.selected_candidate || (data.candidates.length > 0 ? data.candidates[0] : null);
      setSelectedCandidate(topCand);
      setRequiresUserSelection(Boolean((data as any).requires_user_selection));

      if (data.candidates.length === 0) {
        setValidationAlert({
          type: 'warning',
          message: 'No downloadable publication documents (PDF, Excel, CSV) were detected on the current page.',
          details: 'Try navigating to a report table or download section in the visible browser and clicking Inspect Current Page again.',
        });
      } else if (topCand && topCand.validation_status === 'VALID' && topCand.sha256) {
        setWorkflowStage('RESULT_RETURNED');
        setValidationAlert({
          type: 'success',
          message: `Automatically discovered and validated '${topCand.title}' (SHA-256 ready). Click Done to confirm and save.`,
          details: `SHA-256: ${topCand.sha256}`,
        });
      } else if (!(data as any).requires_user_selection && topCand) {
        autoValidatedUrlRef.current = topCand.document_url;
        await handleValidateWithFallback(topCand, data.candidates);
      } else {
        setWorkflowStage('CANDIDATES_RANKED');
        setValidationAlert({
          type: 'warning',
          message: `Discovered ${data.candidates.length} candidate publication(s) on current page. Please select the desired publication below.`,
          details: topCand ? `Top ranked: ${topCand.title}` : undefined,
        });
      }
    } catch (err: any) {
      const errMsg = extractOnboardingErrorMessage(err, 'Page inspection failed.');
      const terminalStatus = detectTerminalStatusFromHttpError(err);
      if (terminalStatus) {
        setInteractiveStatus(terminalStatus);
        setInteractiveSessionId(null);
      } else {
        setInteractiveStatus('ACTIVE');
      }
      setInteractiveError(errMsg);
      setValidationAlert({
        type: 'error',
        message: errMsg,
      });
    } finally {
      setIsInspectingPage(false);
    }
  };

  // Refresh interactive browser status
  const handleRefreshInteractiveStatus = async () => {
    if (!interactiveSessionId) return;
    try {
      const st = await onboardingApi.getInteractiveBrowserStatus(interactiveSessionId);
      setInteractiveStatus(st.status);
      if (st.current_url) setInteractiveCurrentUrl(st.current_url);
      if (st.page_title) setInteractivePageTitle(st.page_title);
      if (st.last_activity_at) setInteractiveLastActivity(st.last_activity_at);
      if (st.error) setInteractiveError(st.error);
      if (isTerminalBrowserStatus(st.status)) {
        setInteractiveSessionId(null);
      }
    } catch (err: any) {
      const terminalStatus = detectTerminalStatusFromHttpError(err);
      if (terminalStatus) {
        setInteractiveStatus(terminalStatus);
        setInteractiveSessionId(null);
      }
      setInteractiveError(extractOnboardingErrorMessage(err, 'Unable to refresh browser session status.'));
    }
  };

  // Validate a user-entered direct document URL
  const handleValidateManualDocumentUrl = async (docUrl: string) => {
    const trimmed = docUrl.trim();
    if (!trimmed) return;
    setIsValidatingCandidate(true);
    setValidationAlert({ type: 'loading', message: 'Validating direct publication URL and calculating SHA-256...' });
    try {
      const valRes = await onboardingApi.validateCandidate(trimmed, publicationTitle.trim() || tableName.trim() || undefined);
      if (valRes.valid) {
        const cand: DiscoveredCandidate = valRes.candidate || {
          id: `manual-${(valRes.sha256 || '').slice(0, 10) || 'doc'}`,
          title: publicationTitle.trim() || tableName.trim() || trimmed.split('/').pop() || 'Manual Document',
          document_url: trimmed,
          source_page_url: trimmed,
          format: valRes.artifact_type || 'PDF',
          file_size: valRes.file_size,
          sha256: valRes.sha256,
          reporting_period: valRes.reporting_period,
          publication_year: valRes.publication_year,
          validation_status: 'VALID',
          validation_message: `Validated ${valRes.artifact_type} artifact`,
          confidence_score: 0.95,
          is_selected: true,
          discovery_method: 'MANUAL_URL',
          acquisition_method: 'MANUAL_URL',
        };
        setSelectedCandidate(cand);
        setCandidates((prev) => [cand, ...prev.filter((c) => c.document_url !== cand.document_url)]);
        setInspectData((prev) =>
          prev
            ? {
                ...prev,
                status: 'SUCCESS',
                final_classification: 'SUCCESS',
                successful_acquisition_method: 'MANUAL_URL',
                document_validated: true,
                document_downloaded: true,
                candidates: [cand, ...prev.candidates.filter((c) => c.document_url !== cand.document_url)],
                selected_candidate: cand,
                manual_intervention_required: false,
              }
            : prev
        );
        setValidationAlert({
          type: 'success',
          message: `Direct document URL validated (${valRes.artifact_type}, ${(valRes.file_size / 1024).toFixed(1)} KB). Click Done to confirm baseline.`,
          details: `SHA-256: ${valRes.sha256}`,
        });
      } else {
        setValidationAlert({
          type: 'error',
          message: valRes.error || 'Direct document URL validation failed.',
        });
      }
    } catch (err: any) {
      setValidationAlert({
        type: 'error',
        message: extractOnboardingErrorMessage(err, 'Failed to validate direct document URL.'),
      });
    } finally {
      setIsValidatingCandidate(false);
    }
  };

  // Validate a user-uploaded document file
  const handleManualFileUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    setIsUploadingManualFile(true);
    setValidationAlert({ type: 'loading', message: `Validating uploaded file '${file.name}' and computing SHA-256...` });
    try {
      const contentBase64 = await readFileAsBase64(file);
      const res = await onboardingApi.uploadManualDocument({
        filename: file.name,
        content_base64: contentBase64,
        content_type: file.type || undefined,
        publication_title: publicationTitle.trim() || tableName.trim() || undefined,
        website_url: sourceUrl.trim() || undefined,
        reporting_period: manualPeriod.trim() || undefined,
      });
      if (res.valid && res.candidate) {
        const cand = res.candidate;
        setSelectedCandidate(cand);
        setCandidates((prev) => [cand, ...prev]);
        setInspectData((prev) =>
          prev
            ? {
                ...prev,
                status: 'SUCCESS',
                final_classification: 'SUCCESS',
                successful_acquisition_method: 'MANUAL_FILE_UPLOAD',
                document_validated: true,
                document_downloaded: true,
                candidates: [cand, ...prev.candidates],
                selected_candidate: cand,
                manual_intervention_required: false,
              }
            : prev
        );
        setValidationAlert({
          type: 'success',
          message: `Uploaded artifact '${file.name}' verified! Click Done to confirm and persist baseline.`,
          details: `Type: ${res.artifact_type} • Period: ${res.reporting_period || 'N/A'} • SHA-256: ${res.sha256}`,
        });
      } else {
        setValidationAlert({
          type: 'error',
          message: res.error || 'Uploaded document failed validation.',
        });
      }
    } catch (err: any) {
      setValidationAlert({
        type: 'error',
        message: extractOnboardingErrorMessage(err, 'Manual file upload failed.'),
      });
    } finally {
      setIsUploadingManualFile(false);
      e.target.value = '';
    }
  };

  // Close interactive browser session
  const handleCloseInteractiveSession = async () => {
    if (!interactiveSessionId) return;
    setIsClosingBrowser(true);
    try {
      await onboardingApi.closeInteractiveBrowserSession(interactiveSessionId);
      setInteractiveStatus('CLOSED');
      setInteractiveSessionId(null);
      setValidationAlert({
        type: 'warning',
        message: 'Interactive browser session closed cleanly. You can start a new session anytime.',
      });
    } catch (err: any) {
      setInteractiveStatus('CLOSED');
      setInteractiveSessionId(null);
      setInteractiveError(extractOnboardingErrorMessage(err, 'Interactive browser session closed.'));
    } finally {
      setIsClosingBrowser(false);
    }
  };

  // Validate candidate artifact on demand and return updated candidate with real SHA-256
  const handleValidateCandidate = async (cand: DiscoveredCandidate): Promise<DiscoveredCandidate | null> => {
    setIsValidatingCandidate(true);
    setWorkflowStage('ACQUIRING');
    try {
      let valRes: any;
      const expectedTargetTitle = publicationTitle.trim() || tableName.trim() || cand.title;
      if (interactiveSessionId && !isTerminalBrowserStatus(interactiveStatus)) {
        valRes = await onboardingApi.validateInteractiveCandidate(interactiveSessionId, cand.document_url, cand.title);
      } else {
        valRes = await onboardingApi.validateCandidate(cand.document_url, expectedTargetTitle);
      }
      setWorkflowStage('VALIDATING');

      const isValidatedOk = Boolean(valRes.valid && valRes.sha256 && /^[a-f0-9]{64}$/i.test(valRes.sha256));
      const updated: DiscoveredCandidate = {
        ...cand,
        id: cand.id || valRes.candidate?.id || valRes.candidate_id || cand.id,
        format: valRes.artifact_type && valRes.artifact_type !== 'UNKNOWN' ? valRes.artifact_type : cand.format,
        file_size: valRes.file_size,
        sha256: isValidatedOk ? valRes.sha256 : undefined,
        reporting_period: valRes.reporting_period || cand.reporting_period,
        publication_year: valRes.publication_year || cand.publication_year,
        acquisition_method: isValidatedOk ? (valRes.successful_method || cand.acquisition_method) : cand.acquisition_method,
        acquisition_state: valRes.acquisition_state || (isValidatedOk ? 'VALIDATED' : 'FAILED'),
        validation_status: isValidatedOk
          ? 'VALID'
          : (valRes.classification === 'SSL_CERTIFICATE_FAILURE'
            ? 'SSL_CERTIFICATE_FAILURE'
            : (valRes.classification === 'ACCESS_RESTRICTED' ? 'ACCESS_RESTRICTED' : 'INVALID')),
        validation_message: isValidatedOk
          ? (valRes.error || `Validated ${valRes.artifact_type} artifact`)
          : (valRes.error || valRes.technical_error || 'Document acquisition/validation failed.'),
        raw_metadata: {
          ...((cand as any).raw_metadata || {}),
          ...((valRes.candidate as any)?.raw_metadata || {}),
        },
      };
      if (
        userSelectedCandidateRef.current &&
        (userSelectedCandidateRef.current.id === cand.id ||
          userSelectedCandidateRef.current.document_url === cand.document_url)
      ) {
        userSelectedCandidateRef.current = updated;
      }
      setSelectedCandidate((prev) => (!prev || prev.id === cand.id || prev.document_url === cand.document_url ? updated : prev));
      setCandidates((prev) => prev.map((c) => (c.id === cand.id || c.document_url === cand.document_url ? updated : c)));
      setInspectData((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          document_downloaded: isValidatedOk,
          document_validated: isValidatedOk,
          artifact_validation_status: isValidatedOk ? 'SUCCESS' : 'FAILED',
          candidates: prev.candidates.map((c) => (c.id === cand.id || c.document_url === cand.document_url ? updated : c)),
          selected_candidate: updated,
        };
      });

      if (isValidatedOk) {
        setWorkflowStage('READY_FOR_BASELINE');
        setServerError(null);
        setValidationAlert({
          type: 'success',
          message: `Candidate document '${cand.title}' validated and SHA-256 generated!`,
          details: `Format: ${valRes.artifact_type} • Size: ${(valRes.file_size / (1024 * 1024)).toFixed(2)} MB • SHA-256: ${valRes.sha256}`,
        });
      } else {
        setWorkflowStage(valRes.classification === 'VALIDATION_FAILED' ? 'INVALID_ARTIFACT' : 'FAILED');
        setValidationAlert({
          type: 'error',
          message:
            valRes.error ||
            'Unable to acquire this publication using the available methods. Please retry or use the manual document option.',
        });
      }
      return updated;
    } catch (err: any) {
      const errUpdated: DiscoveredCandidate = {
        ...cand,
        sha256: undefined,
        validation_status: 'ERROR',
        validation_message: err?.message || 'Validation failed',
      };
      setSelectedCandidate((prev) => (!prev || prev.id === cand.id || prev.document_url === cand.document_url ? errUpdated : prev));
      setCandidates((prev) => prev.map((c) => (c.id === cand.id || c.document_url === cand.document_url ? errUpdated : c)));
      setWorkflowStage('FAILED');
      return errUpdated;
    } finally {
      setIsValidatingCandidate(false);
    }
  };

  // Validate candidate with automatic fallback to next ranked candidates (up to 3 total)
  const handleValidateWithFallback = async (
    primaryCand: DiscoveredCandidate,
    candidatePool?: DiscoveredCandidate[]
  ): Promise<DiscoveredCandidate | null> => {
    const pool = (candidatePool && candidatePool.length > 0 ? candidatePool : candidates) || [];
    const ordered: DiscoveredCandidate[] = [
      primaryCand,
      ...pool.filter(
        (c) =>
          c.document_url !== primaryCand.document_url &&
          (c.format || '').toUpperCase() !== 'DETAIL_PAGE'
      ),
    ].slice(0, 3);

    for (let idx = 0; idx < ordered.length; idx++) {
      const attemptCand = ordered[idx];
      setSelectedCandidate(attemptCand);
      const resCand = await handleValidateCandidate(attemptCand);
      if (resCand && resCand.validation_status === 'VALID' && resCand.sha256) {
        setWorkflowStage('RESULT_RETURNED');
        return resCand;
      }
    }
    return null;
  };

  // Switch selected baseline target candidate
  const handleSelectCandidate = async (cand: DiscoveredCandidate) => {
    userSelectedCandidateRef.current = cand;
    setSelectedCandidate(cand);
    setRequiresUserSelection(false);
    setBaselineConfirmedMessage(null);
    setServerError(null);
    setWorkflowStage('CANDIDATE_SELECTED');
    setInspectData((prev) => (prev ? { ...prev, selected_candidate: cand } : prev));
    if (cand.validation_status !== 'VALID' || !cand.sha256) {
      await handleValidateCandidate(cand);
    } else {
      setWorkflowStage('RESULT_RETURNED');
    }
  };

  // Automatic page-load / post-navigation inspection watcher when visible browser session is live
  useEffect(() => {
    if (!isOpen || !interactiveSessionId || isTerminalBrowserStatus(interactiveStatus)) {
      return;
    }

    let cancelled = false;
    const pollSession = async () => {
      if (cancelled || isInspectingPage || isValidatingCandidate || isDoneSaving) return;
      if (typeof onboardingApi.getInteractiveBrowserStatus !== 'function') return;
      try {
        const st = await onboardingApi.getInteractiveBrowserStatus(interactiveSessionId);
        if (cancelled || !st) return;

        setInteractiveStatus(st.status);
        if (st.current_url) setInteractiveCurrentUrl(st.current_url);
        if (st.page_title) setInteractivePageTitle(st.page_title);
        if (st.last_activity_at) setInteractiveLastActivity(st.last_activity_at);
        if (st.workflow_stage) {
          setWorkflowStage((prevStage) =>
            ['FAILED', 'INVALID_ARTIFACT', 'VALIDATED', 'READY_FOR_BASELINE', 'COMPLETED'].includes(prevStage || '')
              ? prevStage
              : st.workflow_stage!
          );
        }
        if (st.status === 'WAITING_FOR_USER' && (st as any).waiting_instruction) {
          setInteractiveError((st as any).waiting_instruction);
        } else if (st.status !== 'WAITING_FOR_USER' && !st.error) {
          setInteractiveError(null);
        }

        if (isTerminalBrowserStatus(st.status)) {
          setInteractiveSessionId(null);
          if (st.error) setInteractiveError(st.error);
          return;
        }

        const liveCands = st.candidates || [];
        if (liveCands.length > 0) {
          setCandidates((prevCands) => {
            const prevByUrl = new Map(prevCands.map((c) => [c.document_url, c]));
            return liveCands.map((live) => {
              const old = prevByUrl.get(live.document_url);
              if (old && old.sha256 && !live.sha256) {
                return old;
              }
              return live;
            });
          });
          const manualChoice = userSelectedCandidateRef.current;
          if (!manualChoice) {
            setRequiresUserSelection(Boolean(st.requires_user_selection));
          }
          const top = manualChoice || st.selected_candidate || (!st.requires_user_selection ? liveCands[0] : null);
          setSelectedCandidate((prev) => {
            const active = manualChoice || prev;
            if (!active) return top || null;
            const matchedLive = liveCands.find((c) => c.id === active.id || c.document_url === active.document_url);
            if (matchedLive && ((!active.sha256 && matchedLive.sha256) || matchedLive.validation_status === 'VALID')) {
              if (manualChoice) userSelectedCandidateRef.current = matchedLive;
              return matchedLive;
            }
            return active;
          });

          const hasValidated = Boolean(top && top.validation_status === 'VALID' && top.sha256);
          setInspectData((prev) => ({
            ...(prev || {
              status: hasValidated ? 'SUCCESS' : (st.status === 'WAITING_FOR_USER' ? 'WAITING_FOR_USER' : 'PARTIAL'),
              url_type: 'INTERACTIVE_BROWSER',
              canonical_url: st.current_url || sourceUrl,
              site_title: st.page_title || '',
              organization: organization || '',
              website_accessible: true,
              publications_discovered: true,
              target_matched: true,
              document_downloaded: hasValidated,
              document_validated: hasValidated,
              configuration_generated: Boolean(st.proposed_configuration),
              candidates_found: liveCands.length,
              candidates: liveCands,
              diagnostics: [],
            }),
            status: hasValidated ? 'SUCCESS' : (st.status === 'WAITING_FOR_USER' ? 'WAITING_FOR_USER' : 'PARTIAL'),
            canonical_url: st.current_url || prev?.canonical_url || sourceUrl,
            site_title: st.page_title || prev?.site_title || '',
            publications_discovered: true,
            target_matched: liveCands.length > 0,
            document_downloaded: hasValidated,
            document_validated: hasValidated,
            candidates_found: liveCands.length,
            candidates: liveCands,
            selected_candidate: top || undefined,
            proposed_configuration: st.proposed_configuration || prev?.proposed_configuration,
            successful_acquisition_method: hasValidated ? 'INTERACTIVE_BROWSER' : prev?.successful_acquisition_method,
            interactive_browser_status: hasValidated ? 'SUCCESS' : st.status,
            artifact_validation_status: hasValidated ? 'SUCCESS' : 'PENDING',
            final_classification: hasValidated ? 'SUCCESS' : (prev?.final_classification || 'DISCOVERY_FAILED'),
            workflow_stage: st.workflow_stage,
            requires_user_selection: manualChoice ? false : st.requires_user_selection,
            matching_explanation: st.matching_explanation || prev?.matching_explanation,
            rejection_reasons: st.rejection_reasons || prev?.rejection_reasons,
          }));

          if (hasValidated && top) {
            setValidationAlert({
              type: 'success',
              message: `Automatically discovered and validated '${top.title}' (SHA-256 ready). Click Done to confirm and save.`,
              details: `SHA-256: ${top.sha256}`,
            });
          } else if (st.requires_user_selection && !manualChoice) {
            setValidationAlert({
              type: 'warning',
              message: `Multiple plausible matching publications discovered (${liveCands.length}). Please select the desired publication below.`,
            });
          } else if (
            top &&
            (top.validation_status !== 'VALID' || !top.sha256) &&
            autoValidatedUrlRef.current !== top.document_url
          ) {
            autoValidatedUrlRef.current = top.document_url;
            handleValidateWithFallback(top, liveCands);
          }
        } else if ((st.inspection_count || 0) > 0 && (st.auto_inspected || st.inspection_diagnostic)) {
          const inspTime = st.last_inspection_at ? new Date(st.last_inspection_at).toLocaleTimeString() : new Date().toLocaleTimeString();
          const diagMsg =
            st.matching_explanation ||
            (st.inspection_diagnostic === 'VIEWER_DETECTED_ARTIFACT_UNAVAILABLE'
              ? 'Document viewer detected, but no downloadable artifact has been exported yet. Click Export/Download in the visible browser.'
              : st.inspection_diagnostic === 'CANDIDATE_MISMATCH'
              ? 'Page inspected, but discovered documents did not match the configured publication.'
              : 'Page inspected, but no downloadable publication links or dataset responses were detected.');
          setValidationAlert({
            type: 'warning',
            message: `Inspected ${st.current_url || 'current page'} (at ${inspTime})`,
            details: diagMsg,
          });
        }
      } catch (err: any) {
        const terminalStatus = detectTerminalStatusFromHttpError(err);
        if (terminalStatus) {
          setInteractiveStatus(terminalStatus);
          setInteractiveSessionId(null);
          setInteractiveError(extractOnboardingErrorMessage(err, 'Browser session ended.'));
        }
      }
    };

    const intervalId = setInterval(pollSession, 1500);
    return () => {
      cancelled = true;
      clearInterval(intervalId);
    };
  }, [isOpen, interactiveSessionId, interactiveStatus, isInspectingPage, isValidatingCandidate, isDoneSaving]);

  // Confirm selected baseline candidate (Issue 4D)
  const handleConfirmBaseline = async () => {
    if (!selectedCandidate) return;
    setIsConfirmingBaseline(true);
    setServerError(null);

    const payload = {
      table_number: tableNumber.trim(),
      table_name: tableName.trim(),
      organization: organization.trim(),
      source_url: sourceUrl.trim(),
      website_url: sourceUrl.trim(),
      publication_title: publicationTitle.trim(),
      monitoring_endpoint_url: selectedCandidate.document_url || sourceUrl.trim(),
      publication_target: publicationTitle.trim(),
      publication_heading: publicationTitle.trim(),
      publication_keywords: publicationKeywords.trim(),
      frequency: table?.frequency || 'MONTHLY',
      active: table ? table.active : true,
      table_id: table?.table_id || table?.id,
      is_reconfiguration: mode !== 'add',
    };

    try {
      await onboardingApi.saveOnboardedTable(payload, selectedCandidate);
      setBaselineConfirmedMessage(
        `Baseline target '${selectedCandidate.title}' confirmed and established successfully.`
      );
      onSuccess?.(false);
    } catch (err: any) {
      setServerError(err?.message || 'Failed to confirm baseline candidate.');
    } finally {
      setIsConfirmingBaseline(false);
    }
  };

  // Handle Done button: Validate & hash if needed, save to backend, commit DB, refresh, and close on success
  const handleDone = async () => {
    console.info('[SourceConfigurationModal] DONE_CLICKED', {
      isDoneSaving,
      isSaving,
      isChecking,
      workflowStage,
      hasSelectedCandidate: Boolean(selectedCandidate),
      tableId: table?.id || (table as any)?.table_id,
      tableNumber: tableNumber.trim(),
    });
    if (isDoneSaving || isSaving || isChecking || isValidatingCandidate) return;
    setServerError(null);

    // 1. Validate that a publication has been selected (respecting explicit manual selection first)
    const resolvedCandidate =
      userSelectedCandidateRef.current ||
      selectedCandidate ||
      (!requiresUserSelection
        ? inspectData?.selected_candidate ||
          (inspectData?.candidates?.length === 1 ? inspectData.candidates[0] : null)
        : null);
    if (!resolvedCandidate) {
      console.warn('[SourceConfigurationModal] DONE_ABORTED: No selectedCandidate');
      setServerError('Please select a publication candidate before completing configuration.');
      return;
    }
    if (!selectedCandidate) {
      setSelectedCandidate(resolvedCandidate);
    }
    console.info('[SourceConfigurationModal] SELECTED_CANDIDATE_RESOLVED', {
      id: resolvedCandidate.id,
      title: resolvedCandidate.title,
      validation_status: resolvedCandidate.validation_status,
    });

    if (!validate()) {
      console.warn('[SourceConfigurationModal] DONE_ABORTED: Form validate() returned false');
      return;
    }

    setIsDoneSaving(true);
    setServerError(null);
    setValidationAlert(null);

    try {
      // 2. Ensure document has actually been acquired, validated, and SHA-256 computed
      let candidateToSave = resolvedCandidate;
      if (candidateToSave.validation_status !== 'VALID' || !candidateToSave.sha256) {
        const validated = await handleValidateCandidate(candidateToSave);
        if (!validated || validated.validation_status !== 'VALID' || !validated.sha256) {
          throw new Error(
            validated?.validation_message ||
              'HASH_GENERATION_FAILED: Document must be acquired and validated with a real 64-character SHA-256 hash before saving.'
          );
        }
        candidateToSave = validated;
        setSelectedCandidate(validated);
      }

      console.info('[SourceConfigurationModal] ARTIFACT_METADATA_RESOLVED', {
        document_url: candidateToSave.document_url,
        format: candidateToSave.format,
        reporting_period: candidateToSave.reporting_period || candidateToSave.publication_period,
        acquisition_method: candidateToSave.acquisition_method || candidateToSave.discovery_method,
        execution_id: activeExecutionId,
      });
      console.info('[SourceConfigurationModal] CHECKSUM_VERIFIED', {
        sha256: candidateToSave.sha256,
        length: candidateToSave.sha256?.length,
      });

      setWorkflowStage('CANDIDATE_SELECTED');
      setWorkflowStage('BASELINE_SAVE_STARTED');

      const candRawMeta = (candidateToSave as any)?.raw_metadata || {};
      const payload = {
        table_id: table ? (table.id || (table as any).table_id) : undefined,
        table_number: tableNumber.trim(),
        table_name: tableName.trim(),
        organization: organization.trim(),
        source_url: sourceUrl.trim(),
        website_url: sourceUrl.trim(),
        publication_title: publicationTitle.trim() || candidateToSave.title || tableName.trim(),
        monitoring_endpoint_url: candidateToSave.document_url || sourceUrl.trim(),
        publication_target: publicationTitle.trim() || candidateToSave.title || tableName.trim(),
        publication_keywords: publicationKeywords.trim(),
        publication_type: candidateToSave.format || 'AUTO',
        access_method: candidateToSave.acquisition_method || candidateToSave.discovery_method || 'AUTO',
        frequency: table?.frequency || 'MONTHLY',
        active: table ? table.active : true,
        reporting_period: candidateToSave.reporting_period || candidateToSave.publication_period || undefined,
        dashboard_parameters: candRawMeta.effective_filters || undefined,
        execution_id: activeExecutionId || undefined,
        is_reconfiguration: mode !== 'add' || Boolean(table),
      };
      console.info('[SourceConfigurationModal] SAVE_PAYLOAD_CREATED', payload);

      console.info('[SourceConfigurationModal] SAVE_API_REQUEST_STARTED');
      const res = await onboardingApi.saveOnboardedTable(payload, candidateToSave);
      console.info('[SourceConfigurationModal] SAVE_API_RESPONSE_RECEIVED', res);
      if (!res.success) {
        throw new Error(res.message || 'SAVE_REQUEST_FAILED: Failed to save publication configuration.');
      }

      setWorkflowStage('BASELINE_SAVED');
      console.info('[SourceConfigurationModal] DATABASE_COMMIT_CONFIRMED', res.data);
      setWorkflowStage('COMPLETED');
      const successMsg = res.message || 'Configuration saved successfully.';
      setSaveSuccessMessage(successMsg);
      setBaselineConfirmedMessage(
        `Baseline target '${candidateToSave.title}' confirmed and committed (SHA-256: ${candidateToSave.sha256?.slice(0, 12)}...).`
      );

      // Trigger table + dashboard refresh and success banner in parent
      onSuccess?.(false, successMsg);

      // Clean up interactive session if still open
      if (interactiveSessionId && !isTerminalBrowserStatus(interactiveStatus)) {
        try {
          await onboardingApi.closeInteractiveBrowserSession(interactiveSessionId);
        } catch {
          // ignore
        }
        setInteractiveSessionId(null);
      }

      console.info('[SourceConfigurationModal] DONE_COMPLETED');
      // Close modal ONLY after confirmed database persistence
      onClose();
    } catch (err: any) {
      console.error('[SourceConfigurationModal] DONE_FAILED', err);
      // Preserve validated candidate at WAITING_FOR_CONFIRMATION so the user can retry Done
      if (selectedCandidate?.validation_status === 'VALID' && selectedCandidate?.sha256) {
        setWorkflowStage('WAITING_FOR_CONFIRMATION');
      } else {
        setWorkflowStage('FAILED');
      }
      // Keep modal open and show only one consolidated error alert (prevent stacked duplicates)
      const errorMsg = extractOnboardingErrorMessage(err, 'Failed to save publication configuration.');
      setValidationAlert(null);
      setServerError(errorMsg);
    } finally {
      setIsDoneSaving(false);
    }
  };

  // Save table configuration ONLY (Section 3: does not trigger discovery or alter baseline)
  const handleSaveOnly = async () => {
    if (!validate()) return;
    setIsSaving(true);
    setServerError(null);

    const originalNumber = table?.table_number || tableNumber.trim();
    const payload = {
      table_number: tableNumber.trim(),
      table_name: tableName.trim(),
      organization: organization.trim(),
      source_url: sourceUrl.trim(),
      website_url: sourceUrl.trim(),
      publication_title: publicationTitle.trim(),
      monitoring_endpoint_url: selectedCandidate?.document_url || sourceUrl.trim(),
      publication_target: publicationTitle.trim(),
      publication_heading: publicationTitle.trim(),
      publication_keywords: publicationKeywords.trim(),
      access_method: table?.access_method || 'AUTO',
      acquisition_strategy: table?.access_method || 'AUTO',
      frequency: table?.frequency || 'MONTHLY',
      active: table ? table.active : true,
    };

    try {
      if (mode === 'add' && !createdTableInfo) {
        const created: any = await tablesApi.createTable(payload);
        setCreatedTableInfo({ id: created?.table_id, table_number: created?.table_number || payload.table_number });
      } else {
        await tablesApi.updateTable(createdTableInfo?.table_number || originalNumber, payload);
      }

      if (interactiveSessionId) {
        try {
          await onboardingApi.closeInteractiveBrowserSession(interactiveSessionId);
        } catch (e) {
          // ignore
        }
        setInteractiveSessionId(null);
      }

      onSuccess?.(false);
      onClose();
    } catch (err: any) {
      setServerError(err?.message || 'Failed to save table configuration.');
    } finally {
      setIsSaving(false);
    }
  };

  // Save & Run Check for Configure / Check mode
  const handleSaveAndCheck = async () => {
    if (isChecking || isSaving) return;
    if (!validate()) return;

    const runId = 'exec_' + Date.now() + '_' + Math.random().toString(36).slice(2, 8);
    setActiveExecutionId(runId);
    setIsChecking(true);
    setServerError(null);
    setBaselineConfirmedMessage(null);
    userSelectedCandidateRef.current = null;

    const originalNumber = table?.table_number || tableNumber.trim();
    const payload = {
      table_number: tableNumber.trim(),
      table_name: tableName.trim(),
      organization: organization.trim(),
      source_url: sourceUrl.trim(),
      website_url: sourceUrl.trim(),
      publication_title: publicationTitle.trim(),
      monitoring_endpoint_url: selectedCandidate?.document_url || sourceUrl.trim(),
      publication_target: publicationTitle.trim(),
      publication_heading: publicationTitle.trim(),
      publication_keywords: publicationKeywords.trim(),
      access_method: table?.access_method || 'AUTO',
      acquisition_strategy: table?.access_method || 'AUTO',
      frequency: table?.frequency || 'MONTHLY',
      active: table ? table.active : true,
    };

    try {
      // Step 1: Saving table configuration...
      setCheckProgressStep('saving');
      let effectiveTableId = table?.id || createdTableInfo?.id;
      let effectiveTableNumber = tableNumber.trim();
      if (mode === 'add' && !createdTableInfo) {
        const created: any = await tablesApi.createTable(payload);
        effectiveTableId = created?.table_id ?? effectiveTableId;
        effectiveTableNumber = created?.table_number || effectiveTableNumber;
        setCreatedTableInfo({ id: effectiveTableId, table_number: effectiveTableNumber });
      } else {
        await tablesApi.updateTable(createdTableInfo?.table_number || originalNumber, payload);
      }

      // Step 2: Running automated discovery...
      setCheckProgressStep('automated_discovery');
      setWorkflowStage('PRIMARY_ACQUISITION');
      const trimmedUrl = sourceUrl.trim();
      const targetTitle = publicationTitle.trim();

      const data = await onboardingApi.inspectUrl(
        trimmedUrl,
        targetTitle || undefined,
        targetTitle ? 'monitor_specific' : 'discover_all',
        {
          table_id: effectiveTableId,
          table_number: effectiveTableNumber || undefined,
          table_name: tableName.trim() || undefined,
          organization: organization.trim() || undefined,
          monitoring_endpoint_url: payload.monitoring_endpoint_url,
          publication_keywords: publicationKeywords.trim() || undefined,
          reporting_period: manualPeriod.trim() || undefined,
          access_method: payload.access_method,
          execution_id: runId,
        }
      );

      // Step 3: Interactive browser fallback (only store active non-terminal session)
      setInteractiveError(null);
      if (data.workflow_stage) setWorkflowStage(data.workflow_stage);
      setRequiresUserSelection(Boolean(data.requires_user_selection));
      const resolvedSessStatus =
        data.interactive_session_status ||
        data.interactive_browser_status ||
        (data.status === 'WAITING_FOR_USER' ? 'WAITING_FOR_USER' : null);

      if (data.interactive_session_id && !isTerminalBrowserStatus(resolvedSessStatus)) {
        setCheckProgressStep('interactive_fallback');
        setInteractiveSessionId(data.interactive_session_id);
        setInteractiveStatus(resolvedSessStatus || 'ACTIVE');
        setInteractiveCurrentUrl(data.canonical_url || trimmedUrl);
        setInteractivePageTitle(data.site_title || '');
        setInteractiveLastActivity(data.last_session_activity || data.acquisition_diagnostics?.last_session_activity || null);
      } else {
        setInteractiveSessionId(null);
        setInteractiveStatus(
          isTerminalBrowserStatus(resolvedSessStatus) ? resolvedSessStatus : null
        );
        setInteractiveLastActivity(data.last_session_activity || data.acquisition_diagnostics?.last_session_activity || null);
      }

      // Step 4: Discovering publication editions...
      setCheckProgressStep('discovering_editions');
      const cands = data.candidates || [];

      // Step 5: Validating candidate artifacts...
      setCheckProgressStep('validating_artifacts');
      const topCand = data.selected_candidate || (cands.length > 0 ? cands[0] : null);

      // Step 6: Preparing candidate selection...
      setCheckProgressStep('preparing_selection');
      const completionTime = data.completion_timestamp || new Date().toISOString();
      const finalInspect: UrlInspectResponse = {
        ...data,
        execution_id: data.execution_id || runId,
        completion_timestamp: completionTime,
      };

      setInspectData(finalInspect);
      setCandidates(cands);
      setSelectedCandidate(topCand);

      // Display validation alert based on discovery results
      const ssrfDiag = data.diagnostics?.find((d) => d.stage === 'SSRF_VALIDATION');
      const failedDiag = data.diagnostics?.find((d) => d.status === 'FAILED' || d.status === 'ERROR');

      if (
        data.status === 'WAITING_FOR_USER' ||
        (data.interactive_session_id && !isTerminalBrowserStatus(resolvedSessStatus))
      ) {
        const hasBotChallenge = data.diagnostics?.some(
          (d) => d.stage === 'BOT_CHALLENGE_DETECTION' || d.category === 'WAITING_FOR_USER'
        );
        setValidationAlert({
          type: 'warning',
          message: hasBotChallenge
            ? 'Anti-bot verification challenge presented in visible browser window.'
            : 'Visible browser recovery is active.',
          details: hasBotChallenge
            ? 'Complete the verification challenge in the opened browser window; inspection will resume automatically (or click Inspect Current Page).'
            : (data.acquisition_diagnostics?.user_summary ||
              'Navigate to the publication page in the opened browser window. Automatic inspection will detect and validate the document.'),
        });
      } else if (data.status === 'FAILED') {
        const errorMessage =
          data.acquisition_diagnostics?.user_summary ||
          failedDiag?.remarks ||
          (ssrfDiag?.status === 'FAILED'
            ? ssrfDiag.remarks
            : 'Unable to acquire this publication using the available methods. Please retry or use the manual document option.');

        setValidationAlert({
          type: 'error',
          message: errorMessage,
          details:
            data.acquisition_diagnostics?.user_summary
              ? 'See Acquisition Diagnostics below for per-method details.'
              : (data.automated_discovery_reason && data.interactive_browser_reason
                ? `1. Automated Discovery: ${data.automated_discovery_reason}; 2. Interactive Browser: ${data.interactive_browser_reason}`
                : (ssrfDiag?.status === 'SUCCESS' && failedDiag && failedDiag.stage !== 'SSRF_VALIDATION'
                  ? ssrfDiag.remarks
                  : undefined)),
        });
      } else if (data.status === 'ACCESS_DENIED') {
        const httpDiag = data.diagnostics?.find((d) => d.stage === 'HTTP_ACCESS');
        const browserDiag = data.diagnostics?.find((d) => d.stage === 'PLAYWRIGHT_BROWSER_FALLBACK');

        const errorMsg =
          data.matching_explanation || 'Destination website denied automated access (HTTP 403 Forbidden).';
        const errorDetails =
          ssrfDiag?.status === 'SUCCESS'
            ? `${ssrfDiag.remarks} (Direct HTTP: ${httpDiag?.category === 'ACCESS_DENIED' ? 'Denied 403' : httpDiag?.remarks || 'Failed'}; Browser Fallback: ${browserDiag?.category === 'BROWSER_ACCESS_DENIED' ? 'Denied 403' : browserDiag?.remarks || 'Denied'}).`
            : undefined;

        setValidationAlert({
          type: 'error',
          message: errorMsg,
          details: errorDetails,
        });
      } else if (
        data.status === 'AMBIGUOUS' ||
        data.status === 'TARGET_PUBLICATION_NOT_FOUND' ||
        data.status === 'NO_PUBLICATIONS_FOUND'
      ) {
        const warningMessage =
          data.status === 'TARGET_PUBLICATION_NOT_FOUND'
            ? data.matching_explanation ||
              `Target publication "${data.requested_target_publication || publicationTitle}" was not found on the page.`
            : data.status === 'NO_PUBLICATIONS_FOUND'
            ? data.diagnostics?.find((d) => d.status === 'UNRESOLVED')?.remarks ||
              'Website is accessible, but no downloadable publications or dataset tables were detected.'
            : data.matching_explanation ||
              'Validation warning: Ambiguous or multiple candidate editions discovered. Please review before proceeding.';

        setValidationAlert({
          type: 'warning',
          message: warningMessage,
          details: ssrfDiag?.status === 'SUCCESS' ? ssrfDiag.remarks : undefined,
        });
      } else {
        const successMessage =
          ssrfDiag?.remarks || 'URL syntax and SSRF security validation passed.';
        const successDetails =
          cands.length > 0
            ? `${cands.length} candidate publication(s) discovered and validated.`
            : undefined;

        setValidationAlert({
          type: 'success',
          message: successMessage,
          details: successDetails,
        });
      }

      onSuccess?.(false);
    } catch (err: any) {
      setServerError(extractOnboardingErrorMessage(err, 'Save and acquisition check failed.'));
    } finally {
      setIsChecking(false);
      setCheckProgressStep('idle');
    }
  };

  // Derive Authoritative Execution Status
  const getAuthoritativeStatus = () => {
    if (!inspectData) return null;

    if (inspectData.status === 'WAITING_FOR_USER' || inspectData.stage_status === 'WAITING_FOR_USER') {
      return {
        overallStatus: 'WAITING_FOR_USER' as const,
        badgeColor: 'bg-amber-100 text-amber-800 border-amber-300',
        automatedDiscoveryStatus: 'FAILED',
        interactiveBrowserStatus: 'WAITING_FOR_USER',
        successfulAcquisitionMethod: 'NONE',
        artifactValidationStatus: 'NOT_PERFORMED',
        apiStatus: 'NOT_APPLICABLE',
      };
    }

    const isInteractiveSuccess =
      inspectData.successful_acquisition_method === 'INTERACTIVE_BROWSER' ||
      inspectData.interactive_browser_status === 'SUCCESS' ||
      inspectData.stage_status === 'INTERACTIVE_DISCOVERY_SUCCESS';

    if (
      isInteractiveSuccess &&
      (inspectData.document_validated ||
        selectedCandidate?.validation_status === 'VALID' ||
        inspectData.artifact_validation_status === 'SUCCESS')
    ) {
      return {
        overallStatus: 'INTERACTIVE_BROWSER_SUCCESS' as const,
        badgeColor: 'bg-purple-100 text-purple-800 border-purple-300',
        automatedDiscoveryStatus: 'FAILED',
        interactiveBrowserStatus: 'SUCCESS',
        successfulAcquisitionMethod: 'INTERACTIVE_BROWSER',
        artifactValidationStatus: 'SUCCESS',
        apiStatus: inspectData.diagnostics?.some(
          (d) => (d.stage === 'DISCOVERY_ADAPTER' || d.stage === 'API') && d.status !== 'SUCCESS'
        )
          ? 'FAILED'
          : 'NOT_APPLICABLE',
      };
    }

    const apiDiag = inspectData.diagnostics?.find(
      (d) => d.stage === 'DISCOVERY_ADAPTER' || d.stage === 'API'
    );
    const apiSucceeded = apiDiag
      ? apiDiag.status === 'SUCCESS'
      : inspectData.successful_acquisition_method === 'API';
    const apiFailed = apiDiag ? apiDiag.status === 'FAILED' || apiDiag.status === 'UNRESOLVED' : false;

    const isAutomatedSuccess =
      (inspectData.automated_discovery_status === 'SUCCESS' ||
        inspectData.stage_status === 'AUTOMATED_ACQUISITION_SUCCESS' ||
        inspectData.status === 'SUCCESS') &&
      (inspectData.document_validated ||
        selectedCandidate?.validation_status === 'VALID' ||
        inspectData.artifact_validation_status === 'SUCCESS') &&
      inspectData.status !== 'FAILED' &&
      inspectData.status !== 'ACCESS_DENIED' &&
      inspectData.stage_status !== 'BOTH_FAILED';

    if (isAutomatedSuccess) {
      if (apiSucceeded || inspectData.successful_acquisition_method === 'API') {
        return {
          overallStatus: 'AUTOMATED_SUCCESS' as const,
          badgeColor: 'bg-emerald-100 text-emerald-800 border-emerald-300',
          automatedDiscoveryStatus: 'SUCCESS',
          interactiveBrowserStatus: 'NOT_REQUIRED',
          successfulAcquisitionMethod: 'API',
          artifactValidationStatus: 'SUCCESS',
          apiStatus: 'SUCCESS',
        };
      } else {
        const autoMethod =
          inspectData.successful_acquisition_method &&
          !['AUTOMATED_DISCOVERY', 'NONE'].includes(inspectData.successful_acquisition_method)
            ? inspectData.successful_acquisition_method
            : 'HTTP';
        return {
          overallStatus: 'AUTOMATED_SUCCESS' as const,
          badgeColor: 'bg-emerald-100 text-emerald-800 border-emerald-300',
          automatedDiscoveryStatus: 'SUCCESS',
          interactiveBrowserStatus: 'NOT_REQUIRED',
          successfulAcquisitionMethod: autoMethod,
          artifactValidationStatus: 'SUCCESS',
          apiStatus: apiFailed ? 'FAILED' : 'NOT_APPLICABLE',
        };
      }
    }

    return {
      overallStatus: 'BOTH_FAILED' as const,
      badgeColor: 'bg-red-100 text-red-800 border-red-300',
      automatedDiscoveryStatus: 'FAILED',
      interactiveBrowserStatus: 'FAILED',
      successfulAcquisitionMethod: 'NONE',
      artifactValidationStatus: 'FAILED',
      apiStatus: apiFailed ? 'FAILED' : 'NOT_APPLICABLE',
    };
  };

  const authoritativeStatus = getAuthoritativeStatus();

  // Match Percentage Indicator Badges
  const renderMatchBadge = (score: number) => {
    const pct = Math.round(score * 100);
    if (pct >= 95) {
      return (
        <span className="inline-flex items-center text-[10px] font-bold text-emerald-800 bg-emerald-100 border border-emerald-300 px-2 py-0.5 rounded">
          Exact Family Match ({pct}%)
        </span>
      );
    }
    if (pct >= 80) {
      return (
        <span className="inline-flex items-center text-[10px] font-bold text-blue-800 bg-blue-100 border border-blue-300 px-2 py-0.5 rounded">
          Strong Semantic Match ({pct}%)
        </span>
      );
    }
    if (pct >= 60) {
      return (
        <span className="inline-flex items-center text-[10px] font-bold text-amber-800 bg-amber-100 border border-amber-300 px-2 py-0.5 rounded">
          Partial Match ({pct}%)
        </span>
      );
    }
    return (
      <span className="inline-flex items-center text-[10px] font-bold text-slate-700 bg-slate-100 border border-slate-300 px-2 py-0.5 rounded">
        Related Publication ({pct}%)
      </span>
    );
  };

  const modalTitle =
    mode === 'add'
      ? 'Add New HBS-IS Table'
      : mode === 'check'
      ? `Check Table Configuration — Table ${table?.table_number || ''}`
      : `Configure Source — Table ${table?.table_number || ''}`;

  return (
    <Modal isOpen={isOpen} onClose={handleClose} title={modalTitle} maxWidth="4xl">
      <div className="space-y-5 text-slate-800">
        {/* Header explanation only in configure/check mode (Issue 1: completely removed in Add mode) */}
        {mode !== 'add' && (
          <div className="bg-slate-50 border border-slate-200 rounded-lg p-3 text-xs flex items-center justify-between">
            <div>
              <span className="font-semibold text-slate-900 block">
                {mode === 'check'
                  ? 'Check Table Configuration & Run Automated Acquisition'
                  : 'Modify Source & Publication Configuration'}
              </span>
              <span className="text-slate-500 mt-0.5 block">
                Review settings before initiating automated discovery, candidate selection, and artifact validation.
              </span>
            </div>
          </div>
        )}

        {/* Server error alert */}
        {serverError && (
          <div data-testid="server-error-alert" className="p-3 bg-red-50 border border-red-200 rounded-lg text-xs text-red-800 flex items-center space-x-2">
            <AlertCircle className="w-4 h-4 flex-shrink-0 text-red-600" />
            <span>{serverError}</span>
          </div>
        )}

        {/* Validation Status Alert (suppressed when an error serverError alert is already displayed) */}
        {validationAlert && !(serverError && validationAlert.type === 'error') && (
          <ValidationAlertBanner alert={validationAlert} />
        )}

        {/* 6 Required Configuration Fields with Enter-Key Sequential Navigation (Issues 2 & 4) */}
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {/* 1. Table Number */}
          <div>
            <label htmlFor="field-table-number" className="block text-xs font-semibold text-slate-700 mb-1">
              Table Number / Identifier <span className="text-red-500">*</span>
            </label>
            <input
              id="field-table-number"
              ref={tableNumberInputRef}
              type="text"
              value={tableNumber}
              disabled={mode !== 'add'}
              onKeyDown={(e) => handleFormKeyDown(e, 0)}
              onChange={(e) => {
                setTableNumber(e.target.value);
                if (errors.table_number) setErrors((prev) => ({ ...prev, table_number: '' }));
              }}
              placeholder="e.g. 142 or 001"
              className={`w-full px-3 py-2 text-xs border rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 ${
                errors.table_number ? 'border-red-500 bg-red-50/50' : 'border-slate-300 bg-white'
              } ${mode !== 'add' ? 'bg-slate-100 text-slate-500 cursor-not-allowed' : ''}`}
            />
            {errors.table_number && (
              <p className="text-[11px] text-red-600 mt-1">{errors.table_number}</p>
            )}
          </div>

          {/* 2. Table Name */}
          <div>
            <label htmlFor="field-table-name" className="block text-xs font-semibold text-slate-700 mb-1">
              Table Name <span className="text-red-500">*</span>
            </label>
            <input
              id="field-table-name"
              ref={tableNameInputRef}
              type="text"
              value={tableName}
              onKeyDown={(e) => handleFormKeyDown(e, 1)}
              onChange={(e) => {
                setTableName(e.target.value);
                if (errors.table_name) setErrors((prev) => ({ ...prev, table_name: '' }));
              }}
              placeholder="e.g. Consumer Price Index - Rural and Urban"
              className={`w-full px-3 py-2 text-xs border rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 ${
                errors.table_name ? 'border-red-500 bg-red-50/50' : 'border-slate-300 bg-white'
              }`}
            />
            {errors.table_name && (
              <p className="text-[11px] text-red-600 mt-1">{errors.table_name}</p>
            )}
          </div>

          {/* 3. Organization */}
          <div>
            <label htmlFor="field-organization" className="block text-xs font-semibold text-slate-700 mb-1">
              Organization / Source Name <span className="text-red-500">*</span>
            </label>
            <input
              id="field-organization"
              ref={organizationInputRef}
              type="text"
              value={organization}
              onKeyDown={(e) => handleFormKeyDown(e, 2)}
              onChange={(e) => {
                setOrganization(e.target.value);
                if (errors.organization) setErrors((prev) => ({ ...prev, organization: '' }));
              }}
              placeholder="e.g. Reserve Bank of India"
              className={`w-full px-3 py-2 text-xs border rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 ${
                errors.organization ? 'border-red-500 bg-red-50/50' : 'border-slate-300 bg-white'
              }`}
            />
            {errors.organization && (
              <p className="text-[11px] text-red-600 mt-1">{errors.organization}</p>
            )}
          </div>

          {/* 4. Website or Publication URL */}
          <div>
            <label htmlFor="field-source-url" className="block text-xs font-semibold text-slate-700 mb-1">
              Website or Publication URL <span className="text-red-500">*</span>
            </label>
            <input
              id="field-source-url"
              ref={sourceUrlInputRef}
              type="url"
              value={sourceUrl}
              onKeyDown={(e) => handleFormKeyDown(e, 3)}
              onChange={(e) => {
                setSourceUrl(e.target.value);
                if (errors.source_url) setErrors((prev) => ({ ...prev, source_url: '' }));
              }}
              placeholder="https://www.rbi.org.in/Scripts/..."
              className={`w-full px-3 py-2 text-xs border rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 ${
                errors.source_url ? 'border-red-500 bg-red-50/50' : 'border-slate-300 bg-white'
              }`}
            />
            {errors.source_url && (
              <p className="text-[11px] text-red-600 mt-1">{errors.source_url}</p>
            )}
          </div>

          {/* 5. Publication Title */}
          <div>
            <label htmlFor="field-pub-title" className="block text-xs font-semibold text-slate-700 mb-1">
              Publication Title <span className="text-red-500">*</span>
            </label>
            <input
              id="field-pub-title"
              ref={publicationTitleInputRef}
              type="text"
              value={publicationTitle}
              onKeyDown={(e) => handleFormKeyDown(e, 4)}
              onChange={(e) => {
                setPublicationTitle(e.target.value);
                if (errors.publication_title) setErrors((prev) => ({ ...prev, publication_title: '' }));
              }}
              placeholder="e.g. Handbook of Statistics on Indian Economy"
              className={`w-full px-3 py-2 text-xs border rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 ${
                errors.publication_title ? 'border-red-500 bg-red-50/50' : 'border-slate-300 bg-white'
              }`}
            />
            {errors.publication_title && (
              <p className="text-[11px] text-red-600 mt-1">{errors.publication_title}</p>
            )}
          </div>

          {/* 6. Publication Keywords (Optional) */}
          <div>
            <label htmlFor="field-pub-keywords" className="block text-xs font-semibold text-slate-700 mb-1">
              Publication Keywords (Optional)
            </label>
            <input
              id="field-pub-keywords"
              ref={publicationKeywordsInputRef}
              type="text"
              value={publicationKeywords}
              onKeyDown={(e) => handleFormKeyDown(e, 5)}
              onChange={(e) => {
                setPublicationKeywords(e.target.value);
                if (errors.publication_keywords) setErrors((prev) => ({ ...prev, publication_keywords: '' }));
              }}
              placeholder="Comma-separated keywords (e.g. CPI, inflation, table 142)"
              className={`w-full px-3 py-2 text-xs border rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 ${
                errors.publication_keywords ? 'border-red-500 bg-red-50/50' : 'border-slate-300 bg-white'
              }`}
            />
            {errors.publication_keywords && (
              <p className="text-[11px] text-red-600 mt-1">{errors.publication_keywords}</p>
            )}
          </div>
        </div>

        {/* Automatic Acquisition Pipeline Informational Section (Issue 5) */}
        <AcquisitionPipelineInfo variant="compact" />

        {/* Live Running Check Progress (for Configure & Check mode) */}
        {isChecking && (
          <div
            data-testid="live-progress-tracker"
            className="p-4 bg-blue-50/80 border border-blue-200 rounded-xl space-y-3"
          >
            <div className="flex items-center justify-between">
              <div className="flex items-center space-x-2 text-blue-950 font-semibold text-xs">
                <Loader2 className="w-4 h-4 animate-spin text-blue-600" />
                <span>Executing Acquisition Check & Discovery Pipeline</span>
              </div>
              {activeExecutionId && (
                <span
                  className="font-mono text-[11px] text-blue-600 bg-blue-100/70 px-2 py-0.5 rounded border border-blue-200"
                  data-testid="active-execution-id"
                >
                  {activeExecutionId}
                </span>
              )}
            </div>

            {/* 6 Step Progress Indicators */}
            <div className="grid grid-cols-2 md:grid-cols-3 gap-2 text-[11px]">
              <div
                className={`p-2 rounded border flex items-center space-x-2 ${
                  checkProgressStep === 'saving'
                    ? 'bg-blue-100 border-blue-300 text-blue-900 font-semibold ring-1 ring-blue-400'
                    : [
                        'automated_discovery',
                        'interactive_fallback',
                        'discovering_editions',
                        'validating_artifacts',
                        'preparing_selection',
                      ].includes(checkProgressStep)
                    ? 'bg-white border-green-200 text-green-800'
                    : 'bg-white border-slate-200 text-slate-500'
                }`}
              >
                <span className="w-4 h-4 rounded-full flex items-center justify-center text-[10px] font-bold bg-blue-200 text-blue-800">
                  1
                </span>
                <span>Saving configuration...</span>
              </div>

              <div
                className={`p-2 rounded border flex items-center space-x-2 ${
                  checkProgressStep === 'automated_discovery'
                    ? 'bg-blue-100 border-blue-300 text-blue-900 font-semibold ring-1 ring-blue-400'
                    : [
                        'interactive_fallback',
                        'discovering_editions',
                        'validating_artifacts',
                        'preparing_selection',
                      ].includes(checkProgressStep)
                    ? 'bg-white border-green-200 text-green-800'
                    : 'bg-white border-slate-200 text-slate-500'
                }`}
              >
                <span className="w-4 h-4 rounded-full flex items-center justify-center text-[10px] font-bold bg-blue-200 text-blue-800">
                  2
                </span>
                <span>Automated discovery...</span>
              </div>

              <div
                className={`p-2 rounded border flex items-center space-x-2 ${
                  checkProgressStep === 'interactive_fallback'
                    ? 'bg-purple-100 border-purple-300 text-purple-900 font-semibold ring-1 ring-purple-400'
                    : [
                        'discovering_editions',
                        'validating_artifacts',
                        'preparing_selection',
                      ].includes(checkProgressStep)
                    ? 'bg-white border-slate-200 text-slate-600'
                    : 'bg-white border-slate-200 text-slate-400'
                }`}
              >
                <span className="w-4 h-4 rounded-full flex items-center justify-center text-[10px] font-bold bg-purple-200 text-purple-800">
                  3
                </span>
                <span>Interactive fallback...</span>
              </div>

              <div
                className={`p-2 rounded border flex items-center space-x-2 ${
                  checkProgressStep === 'discovering_editions'
                    ? 'bg-blue-100 border-blue-300 text-blue-900 font-semibold ring-1 ring-blue-400'
                    : ['validating_artifacts', 'preparing_selection'].includes(checkProgressStep)
                    ? 'bg-white border-green-200 text-green-800'
                    : 'bg-white border-slate-200 text-slate-500'
                }`}
              >
                <span className="w-4 h-4 rounded-full flex items-center justify-center text-[10px] font-bold bg-blue-200 text-blue-800">
                  4
                </span>
                <span>Discovering editions...</span>
              </div>

              <div
                className={`p-2 rounded border flex items-center space-x-2 ${
                  checkProgressStep === 'validating_artifacts'
                    ? 'bg-blue-100 border-blue-300 text-blue-900 font-semibold ring-1 ring-blue-400'
                    : ['preparing_selection'].includes(checkProgressStep)
                    ? 'bg-white border-green-200 text-green-800'
                    : 'bg-white border-slate-200 text-slate-500'
                }`}
              >
                <span className="w-4 h-4 rounded-full flex items-center justify-center text-[10px] font-bold bg-blue-200 text-blue-800">
                  5
                </span>
                <span>Validating artifacts...</span>
              </div>

              <div
                className={`p-2 rounded border flex items-center space-x-2 ${
                  checkProgressStep === 'preparing_selection'
                    ? 'bg-blue-100 border-blue-300 text-blue-900 font-semibold ring-1 ring-blue-400'
                    : 'bg-white border-slate-200 text-slate-500'
                }`}
              >
                <span className="w-4 h-4 rounded-full flex items-center justify-center text-[10px] font-bold bg-blue-200 text-blue-800">
                  6
                </span>
                <span>Candidate selection...</span>
              </div>
            </div>
          </div>
        )}

        {/* Interactive Browser Control Panel */}
        {(interactiveSessionId || isTerminalBrowserStatus(interactiveStatus)) && (
          <div data-testid="interactive-browser-panel" className="p-4 bg-slate-50 border border-slate-300 rounded-lg space-y-3">
            <div className="flex items-center justify-between">
              <div className="flex items-center space-x-2">
                <Monitor className="w-5 h-5 text-indigo-600" />
                <span className="font-bold text-sm text-gray-900 uppercase tracking-wide">
                  Interactive Visible Browser Session
                </span>
              </div>
              <div className="flex items-center space-x-2">
                {interactiveStatus === 'CREATED' && (
                  <span data-testid="browser-status-badge" className="px-2.5 py-0.5 rounded-full text-xs font-semibold bg-blue-100 text-blue-800 border border-blue-300">
                    Browser Starting (CREATED)
                  </span>
                )}
                {interactiveStatus === 'ACTIVE' && (
                  <span data-testid="browser-status-badge" className="px-2.5 py-0.5 rounded-full text-xs font-semibold bg-emerald-100 text-emerald-800 border border-emerald-300 flex items-center space-x-1">
                    <span className="w-2 h-2 rounded-full bg-emerald-500 animate-pulse"></span>
                    <span>Visible Browser Active</span>
                  </span>
                )}
                {interactiveStatus === 'INSPECTING' && (
                  <span data-testid="browser-status-badge" className="px-2.5 py-0.5 rounded-full text-xs font-semibold bg-indigo-100 text-indigo-800 border border-indigo-300">
                    Inspecting Page...
                  </span>
                )}
                {interactiveStatus === 'WAITING_FOR_USER' && (
                  <span data-testid="browser-status-badge" className="px-2.5 py-0.5 rounded-full text-xs font-semibold bg-amber-100 text-amber-800 border border-amber-300">
                    Waiting For User Navigation
                  </span>
                )}
                {interactiveStatus === 'COMPLETED' && (
                  <span data-testid="browser-status-badge" className="px-2.5 py-0.5 rounded-full text-xs font-semibold bg-emerald-100 text-emerald-800 border border-emerald-300">
                    Session Completed
                  </span>
                )}
                {(interactiveStatus === 'FAILED' || interactiveStatus === 'ACCESS_DENIED') && (
                  <span data-testid="browser-status-badge" className="px-2.5 py-0.5 rounded-full text-xs font-semibold bg-red-100 text-red-800 border border-red-300">
                    {interactiveStatus === 'ACCESS_DENIED' ? 'Access Denied (HTTP 403)' : 'Browser Session Failed'}
                  </span>
                )}
                {interactiveStatus === 'EXPIRED' && (
                  <span data-testid="browser-status-badge" className="px-2.5 py-0.5 rounded-full text-xs font-semibold bg-amber-100 text-amber-800 border border-amber-300">
                    Browser Session Expired
                  </span>
                )}
                {interactiveStatus === 'CLOSED' && (
                  <span data-testid="browser-status-badge" className="px-2.5 py-0.5 rounded-full text-xs font-semibold bg-gray-200 text-gray-700">
                    Browser Window Closed
                  </span>
                )}
                {interactiveStatus === 'INSPECTED' && (
                  <span data-testid="browser-status-badge" className="px-2.5 py-0.5 rounded-full text-xs font-semibold bg-blue-100 text-blue-800 border border-blue-300">
                    Page Inspected
                  </span>
                )}
              </div>
            </div>

            {/* Navigated URL & Refresh */}
            <div className="flex items-center justify-between p-2.5 bg-white border border-slate-200 rounded text-xs">
              <div className="flex items-center space-x-2 min-w-0 flex-1 mr-3">
                <span className="font-semibold text-gray-600 flex-shrink-0">Current Navigated URL:</span>
                <span className="font-mono text-indigo-900 truncate" title={interactiveCurrentUrl || sourceUrl}>
                  {interactiveCurrentUrl || sourceUrl}
                </span>
                {interactivePageTitle && (
                  <span className="text-gray-500 truncate max-w-[220px]" title={interactivePageTitle}>
                    ({interactivePageTitle})
                  </span>
                )}
                {interactiveLastActivity && (
                  <span className="text-gray-400 font-mono text-[10px] flex-shrink-0" title={interactiveLastActivity}>
                    • Last activity: {new Date(interactiveLastActivity).toLocaleTimeString()}
                  </span>
                )}
              </div>
              <button
                type="button"
                onClick={handleRefreshInteractiveStatus}
                disabled={!interactiveSessionId || isTerminalBrowserStatus(interactiveStatus)}
                className="flex items-center space-x-1 text-gray-600 hover:text-indigo-600 disabled:opacity-40 flex-shrink-0 font-medium"
                title="Check current page URL and status from browser window"
              >
                <RefreshCw className="w-3.5 h-3.5" />
                <span>Refresh Status</span>
              </button>
            </div>

            {(isTerminalBrowserStatus(interactiveStatus) || interactiveError) && (
              <div data-testid="browser-session-error" className="p-2.5 bg-red-50 border border-red-200 rounded text-xs text-red-800 space-y-1">
                <div className="font-semibold">
                  {interactiveStatus === 'EXPIRED'
                    ? 'This browser session expired due to inactivity. Start a new session to continue.'
                    : interactiveStatus === 'CLOSED'
                    ? 'This browser session is CLOSED and cannot be reused. Start a new session to continue.'
                    : 'Browser session issue:'}
                </div>
                {interactiveError && <div>{interactiveError}</div>}
              </div>
            )}

            <div className="text-xs text-gray-600 leading-relaxed bg-indigo-50/60 p-2.5 rounded border border-indigo-100 space-y-1">
              <div>
                Navigate directly to the official publication document in the visible browser window, then click <strong>Inspect Current Page</strong>.
              </div>
              <div className="text-[11px] text-indigo-800">
                Architecture note: Visible browser windows open on the machine running the backend service. If accessed from a remote host, use a manual document URL or file upload below.
              </div>
            </div>

            {/* Interactive Control Buttons */}
            <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
              <div className="flex items-center space-x-2">
                <button
                  type="button"
                  data-testid="inspect-current-page-btn"
                  onClick={handleInspectCurrentPage}
                  disabled={!interactiveSessionId || isInspectingPage || isTerminalBrowserStatus(interactiveStatus)}
                  className="px-4 py-2 bg-indigo-600 hover:bg-indigo-700 disabled:opacity-50 text-white text-xs font-semibold rounded-lg shadow-sm flex items-center space-x-1.5"
                >
                  {isInspectingPage ? (
                    <>
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                      <span>Inspecting Current Page...</span>
                    </>
                  ) : (
                    <>
                      <Sparkles className="w-3.5 h-3.5" />
                      <span>Inspect Current Page</span>
                    </>
                  )}
                </button>

                <button
                  type="button"
                  data-testid="start-new-browser-session-btn"
                  onClick={handleStartNewBrowserSession}
                  disabled={isStartingBrowser}
                  className="px-3.5 py-2 bg-white hover:bg-indigo-50 text-indigo-700 border border-indigo-300 text-xs font-semibold rounded-lg shadow-sm flex items-center space-x-1.5"
                >
                  {isStartingBrowser ? (
                    <>
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                      <span>Starting Session...</span>
                    </>
                  ) : (
                    <>
                      <Monitor className="w-3.5 h-3.5" />
                      <span>Start New Browser Session</span>
                    </>
                  )}
                </button>
              </div>

              <button
                type="button"
                data-testid="close-browser-session-btn"
                onClick={handleCloseInteractiveSession}
                disabled={!interactiveSessionId || isClosingBrowser || isTerminalBrowserStatus(interactiveStatus)}
                className="px-3 py-1.5 bg-gray-100 hover:bg-gray-200 disabled:opacity-50 text-gray-700 text-xs font-medium rounded-lg border border-gray-300"
              >
                Close Browser Session
              </button>
            </div>
          </div>
        )}

        {/* Destination Access Restricted / User Recovery Panel (only shown when no active browser recovery session) */}
        {!interactiveSessionId &&
          inspectData?.workflow_stage !== 'BROWSER_ACTIVE' &&
          inspectData?.acquisition_status !== 'VISIBLE_BROWSER_ACTIVE' &&
          !(selectedCandidate?.validation_status === 'VALID' && selectedCandidate?.sha256) &&
          (inspectData?.status === 'ACCESS_DENIED' ||
            inspectData?.final_classification === 'ACCESS_RESTRICTED' ||
            (inspectData?.status === 'FAILED' && !selectedCandidate)) && (
          <div data-testid="access-denied-panel" className="p-4 bg-red-50 border border-red-200 rounded-lg space-y-3">
            <div className="flex items-start justify-between gap-3">
              <div className="flex items-start space-x-3 text-red-900">
                <AlertCircle className="w-5 h-5 flex-shrink-0 mt-0.5 text-red-600" />
                <div>
                  <div className="font-bold text-sm">
                    {inspectData.final_classification === 'SSL_CERTIFICATE_FAILURE'
                      ? 'SSL CERTIFICATE VERIFICATION FAILURE (SSL_CERTIFICATE_FAILURE)'
                      : inspectData.final_classification === 'ACCESS_RESTRICTED' || inspectData.status === 'ACCESS_DENIED'
                      ? 'DESTINATION ACCESS RESTRICTED (HTTP 403)'
                      : `DISCOVERY RECOVERY REQUIRED (${inspectData.acquisition_status || inspectData.final_classification || inspectData.status})`}
                  </div>
                  <p className="text-xs text-red-800 mt-1">
                    {inspectData.acquisition_diagnostics?.user_summary ||
                      `Automated discovery for ${inspectData.canonical_url} could not automatically validate an artifact. Website access controls and TLS verification remain enabled without insecure bypasses.`}
                  </p>
                  {(inspectData.certificate_error || inspectData.acquisition_diagnostics?.certificate_error) && (
                    <p className="text-xs font-mono text-red-900 bg-red-100/80 px-2 py-1 rounded mt-1.5 break-all" data-testid="ssl-certificate-error-detail">
                      Certificate Error: {inspectData.certificate_error || inspectData.acquisition_diagnostics?.certificate_error}
                    </p>
                  )}
                  <p className="text-xs text-red-700 mt-1">
                    Choose a user-controlled recovery path below: open a visible browser to navigate the official site yourself, enter a direct document URL, or upload the downloaded official publication file ({inspectData.acquisition_status || 'MANUAL_DOWNLOAD_REQUIRED'}).
                  </p>
                </div>
              </div>

              {!interactiveSessionId && (
                <button
                  type="button"
                  data-testid="open-visible-browser-btn"
                  onClick={handleStartNewBrowserSession}
                  disabled={isStartingBrowser}
                  className="flex-shrink-0 px-3 py-1.5 text-xs text-white bg-indigo-600 hover:bg-indigo-700 disabled:opacity-50 rounded-md font-semibold flex items-center space-x-1.5"
                >
                  <Monitor className="w-3.5 h-3.5" />
                  <span>{isStartingBrowser ? 'Opening...' : 'Open Visible Browser'}</span>
                </button>
              )}
            </div>

            {/* Alternative URL / Direct Document Input */}
            <div className="pt-2 border-t border-red-200/80 space-y-2">
              <label className="block text-xs font-semibold text-gray-800">
                Alternative Publication Page or Direct Document URL (PDF/Excel/CSV):
              </label>
              <div className="flex flex-wrap items-center gap-2">
                <input
                  type="url"
                  data-testid="alternative-url-input"
                  placeholder="https://.../alternative-publication-link or direct PDF"
                  value={alternativeUrl}
                  onChange={(e) => setAlternativeUrl(e.target.value)}
                  className="flex-1 min-w-[220px] px-3 py-1.5 text-xs border border-gray-300 rounded-md focus:ring-2 focus:ring-blue-500 focus:border-blue-500 font-mono bg-white"
                />
                <button
                  type="button"
                  data-testid="use-alternative-url-btn"
                  onClick={() => {
                    if (alternativeUrl.trim()) {
                      setSourceUrl(alternativeUrl.trim());
                      handleSaveAndCheck();
                    }
                  }}
                  disabled={!alternativeUrl.trim()}
                  className="px-3 py-1.5 text-xs text-white bg-blue-600 hover:bg-blue-700 disabled:opacity-50 rounded-md font-medium"
                >
                  Use Alternative URL
                </button>
                <button
                  type="button"
                  data-testid="validate-manual-url-btn"
                  onClick={() => handleValidateManualDocumentUrl(alternativeUrl)}
                  disabled={!alternativeUrl.trim() || isValidatingCandidate}
                  className="px-3 py-1.5 text-xs text-blue-700 bg-white border border-blue-300 hover:bg-blue-50 disabled:opacity-50 rounded-md font-medium"
                >
                  Validate Direct Document URL
                </button>
              </div>
            </div>

            {/* Manual File Upload Fallback */}
            <div className="pt-2 border-t border-red-200/80 space-y-2">
              <label className="block text-xs font-semibold text-gray-800">
                Or Upload Official Downloaded Document (Validates Artifact, Reporting Period & SHA-256):
              </label>
              <div className="flex flex-wrap items-center gap-2">
                <input
                  type="text"
                  placeholder="Optional reporting period (e.g. 2024-25)"
                  value={manualPeriod}
                  onChange={(e) => setManualPeriod(e.target.value)}
                  className="px-2.5 py-1.5 text-xs border border-gray-300 rounded-md bg-white w-56"
                />
                <label className="inline-flex items-center space-x-1.5 px-3 py-1.5 text-xs font-semibold text-gray-800 bg-white border border-gray-300 hover:bg-gray-50 rounded-md cursor-pointer">
                  <Upload className="w-3.5 h-3.5 text-blue-600" />
                  <span>{isUploadingManualFile ? 'Validating Upload...' : 'Upload Document File'}</span>
                  <input
                    type="file"
                    data-testid="manual-file-upload-input"
                    accept=".pdf,.xlsx,.xls,.csv,.zip"
                    disabled={isUploadingManualFile}
                    onChange={handleManualFileUpload}
                    className="hidden"
                  />
                </label>
              </div>
            </div>
          </div>
        )}

        {/* SECTION A: DISCOVERY DIAGNOSTICS CARD */}
        {inspectData && authoritativeStatus && (
          <div data-testid="discovery-diagnostics-card" className="border border-slate-200 bg-white rounded-xl p-4 space-y-3 text-xs shadow-sm">
            {/* Authoritative Overall Status Banner */}
            <div className="flex items-center justify-between border-b border-slate-200 pb-2.5">
              <div className="flex items-center space-x-2">
                <CheckCircle2 className="w-4 h-4 text-blue-600" />
                <span className="font-bold text-slate-900 text-sm">
                  Discovery Diagnostics — Table {tableNumber}
                </span>
              </div>
              <div className="flex items-center space-x-2">
                {inspectData.execution_id && (
                  <span className="font-mono text-[10px] bg-slate-100 text-slate-600 px-2 py-0.5 rounded border border-slate-200" data-testid="diagnostic-execution-id">
                    ID: {inspectData.execution_id}
                  </span>
                )}
                <span
                  data-testid="overall-status-badge"
                  className={`px-3 py-1 text-xs font-bold rounded-full uppercase border ${authoritativeStatus.badgeColor}`}
                >
                  {authoritativeStatus.overallStatus}
                </span>
              </div>
            </div>

            {/* Diagnostics Summary Grid */}
            <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-4 gap-2.5 text-[11px]">
              <div className="bg-slate-50 p-2.5 rounded border border-slate-200">
                <span className="text-slate-500 block uppercase text-[10px] font-semibold">Source & Org</span>
                <strong className="text-slate-900 block truncate" title={`${organization} (${sourceUrl})`}>
                  {organization}
                </strong>
                <span className="text-slate-500 font-mono text-[10px] truncate block" title={sourceUrl}>
                  {sourceUrl}
                </span>
              </div>

              <div className="bg-slate-50 p-2.5 rounded border border-slate-200">
                <span className="text-slate-500 block uppercase text-[10px] font-semibold">Target Publication</span>
                <strong className="text-slate-900 block truncate" title={publicationTitle}>
                  {publicationTitle}
                </strong>
                <span className="text-blue-700 font-semibold block text-[10px]" data-testid="discovered-count-metric">
                  {candidates.length} edition(s) discovered
                </span>
              </div>

              <div className="bg-slate-50 p-2.5 rounded border border-slate-200">
                <span className="text-slate-500 block uppercase text-[10px] font-semibold">Acquisition Pipeline</span>
                <div className="flex items-center justify-between text-[11px] mt-0.5">
                  <span className="text-slate-600">Automated:</span>
                  <strong className={authoritativeStatus.automatedDiscoveryStatus === 'SUCCESS' ? 'text-emerald-700 font-bold' : 'text-red-700 font-bold'}>
                    {authoritativeStatus.automatedDiscoveryStatus}
                  </strong>
                </div>
                <div className="flex items-center justify-between text-[11px] mt-0.5">
                  <span className="text-slate-600">Interactive:</span>
                  <strong className={authoritativeStatus.interactiveBrowserStatus === 'SUCCESS' ? 'text-purple-700 font-bold' : authoritativeStatus.interactiveBrowserStatus === 'NOT_REQUIRED' ? 'text-slate-600' : 'text-red-700 font-bold'}>
                    {authoritativeStatus.interactiveBrowserStatus}
                  </strong>
                </div>
              </div>

              <div className="bg-slate-50 p-2.5 rounded border border-slate-200">
                <span className="text-slate-500 block uppercase text-[10px] font-semibold">Successful Method & Classification</span>
                <strong className="text-blue-900 block text-xs" data-testid="successful-acquisition-method">
                  {inspectData.successful_acquisition_method || authoritativeStatus.successfulAcquisitionMethod}
                </strong>
                <span className="text-slate-600 font-mono text-[10px] block mt-0.5" data-testid="final-classification-value">
                  {inspectData.final_classification || inspectData.acquisition_diagnostics?.final_classification || authoritativeStatus.overallStatus}
                </span>
                {(inspectData.acquisition_diagnostics?.browser_session_id || interactiveSessionId) && (
                  <span className="text-slate-500 text-[10px] block">
                    Session: {(inspectData.acquisition_diagnostics?.browser_session_status || interactiveStatus || 'ACTIVE')}
                  </span>
                )}
              </div>
            </div>

            {((inspectData.urls_403 && inspectData.urls_403.length > 0) ||
              (inspectData.acquisition_diagnostics?.urls_403 && inspectData.acquisition_diagnostics.urls_403.length > 0)) && (
              <div className="p-2.5 bg-red-50/70 border border-red-200 rounded text-[11px] space-y-1">
                <span className="font-semibold text-red-800 block">URLs Returning HTTP 403 (ACCESS_RESTRICTED):</span>
                <ul className="list-disc pl-4 font-mono text-red-700">
                  {(inspectData.acquisition_diagnostics?.urls_403 || inspectData.urls_403 || []).map((u403, idx) => (
                    <li key={idx} className="truncate">{u403}</li>
                  ))}
                </ul>
              </div>
            )}

            {/* Attempted Pipeline Breakdown */}
            <div data-testid="pipeline-breakdown-card" className="p-3 bg-slate-50 border border-slate-200 rounded-lg space-y-2">
              <div className="font-semibold text-slate-700 uppercase tracking-wider text-[10px] flex items-center justify-between">
                <span>Attempted Acquisition Pipeline Stages</span>
                <span className="font-mono text-slate-500 normal-case font-normal truncate max-w-[280px]">
                  {inspectData.canonical_url}
                </span>
              </div>

              <div className="grid grid-cols-1 md:grid-cols-3 gap-2">
                {/* 1. Automated Discovery */}
                <div className="p-2.5 bg-white border border-slate-200 rounded space-y-1">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-slate-800">1. Automated Discovery</span>
                    {authoritativeStatus.automatedDiscoveryStatus === 'SUCCESS' ? (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-green-100 text-green-800 border border-green-200">
                        SUCCESS
                      </span>
                    ) : (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-red-100 text-red-800 border border-red-200">
                        FAILED
                      </span>
                    )}
                  </div>
                  <p className="text-[11px] text-slate-500 leading-snug">
                    {inspectData.automated_discovery_reason ||
                      (authoritativeStatus.automatedDiscoveryStatus === 'SUCCESS'
                        ? 'Standard discovery succeeded.'
                        : 'Access denied or no matching documents.')}
                  </p>
                </div>

                {/* 2. Interactive Browser Fallback */}
                <div className="p-2.5 bg-white border border-slate-200 rounded space-y-1">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-slate-800">2. Interactive Browser</span>
                    {authoritativeStatus.interactiveBrowserStatus === 'SUCCESS' ? (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-purple-100 text-purple-800 border border-purple-200">
                        SUCCESS
                      </span>
                    ) : authoritativeStatus.interactiveBrowserStatus === 'WAITING_FOR_USER' ? (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-amber-100 text-amber-800 border border-amber-200">
                        WAITING
                      </span>
                    ) : authoritativeStatus.interactiveBrowserStatus === 'NOT_REQUIRED' ? (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-gray-100 text-gray-600 border border-gray-200">
                        NOT REQUIRED
                      </span>
                    ) : (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-red-100 text-red-800 border border-red-200">
                        FAILED
                      </span>
                    )}
                  </div>
                  <p className="text-[11px] text-slate-500 leading-snug">
                    {inspectData.interactive_browser_reason ||
                      (authoritativeStatus.interactiveBrowserStatus === 'NOT_REQUIRED'
                        ? 'Not needed; stage 1 succeeded.'
                        : 'Visible browser fallback attempted.')}
                  </p>
                </div>

                {/* 3. Artifact Validation */}
                <div className="p-2.5 bg-white border border-slate-200 rounded space-y-1">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-slate-800">3. Artifact Validation</span>
                    {authoritativeStatus.artifactValidationStatus === 'SUCCESS' ? (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-green-100 text-green-800 border border-green-200">
                        VALIDATED
                      </span>
                    ) : authoritativeStatus.artifactValidationStatus === 'FAILED' ? (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-red-100 text-red-800 border border-red-200">
                        FAILED
                      </span>
                    ) : (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-gray-100 text-gray-600 border border-gray-200">
                        NOT PERFORMED
                      </span>
                    )}
                  </div>
                  <p className="text-[11px] text-slate-500 leading-snug">
                    {selectedCandidate?.sha256
                      ? `Format: ${selectedCandidate.format || 'Doc'} • SHA: ${selectedCandidate.sha256.slice(0, 10)}...`
                      : 'File integrity and format validation.'}
                  </p>
                </div>
              </div>
            </div>
          </div>
        )}

        {/* SECTION B & C: ALL MATCHING PUBLICATION EDITIONS & MATCH PERCENTAGES */}
        {(candidates.length > 0 || inspectData) && (
          <div className="space-y-3" data-testid="candidate-discovery-section">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold text-slate-900 flex items-center gap-1.5">
                <FileText className="w-4 h-4 text-blue-600" />
                <span>Matching Publication Editions ({candidates.length})</span>
              </h3>
              <span className="text-xs text-slate-500">
                Latest verified edition preselected automatically • Click edition to select baseline target
              </span>
            </div>

            {/* Scrollable Discovered Candidates List */}
            <div className="max-h-64 overflow-y-auto border border-slate-200 rounded-lg divide-y divide-slate-100 bg-white shadow-sm">
              {candidates.length === 0 ? (
                <div className="p-4 text-center text-xs text-slate-500">
                  {inspectData?.status === 'TARGET_PUBLICATION_NOT_FOUND'
                    ? 'No matching editions found for the requested target publication.'
                    : 'No downloadable publications detected on this page.'}
                </div>
              ) : (
                candidates.map((cand) => (
                  <div
                    key={cand.id}
                    data-testid={`candidate-item-${cand.id}`}
                    onClick={() => handleSelectCandidate(cand)}
                    className={`p-3.5 flex items-center justify-between cursor-pointer transition-colors ${
                      selectedCandidate?.id === cand.id
                        ? 'bg-blue-50/70 border-l-4 border-blue-600'
                        : 'hover:bg-slate-50'
                    }`}
                  >
                    <div className="flex items-center space-x-3 flex-1 min-w-0 pr-4">
                      <input
                        type="radio"
                        name="selected_cand"
                        checked={selectedCandidate?.id === cand.id}
                        onChange={() => handleSelectCandidate(cand)}
                        className="text-blue-600 focus:ring-blue-500"
                      />
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center space-x-2">
                          <span className="text-xs font-semibold text-slate-900 truncate">
                            {cand.title}
                          </span>
                          {cand.is_latest && (
                            <span className="inline-flex items-center text-[10px] font-bold text-emerald-800 bg-emerald-100 px-2 py-0.5 rounded border border-emerald-300 uppercase tracking-wider">
                              Latest Edition
                            </span>
                          )}
                          {cand.is_historical && (
                            <span className="inline-flex items-center text-[10px] font-medium text-slate-600 bg-slate-100 px-1.5 py-0.5 rounded border border-slate-200">
                              Historical
                            </span>
                          )}
                          {renderMatchBadge(cand.confidence_score)}
                        </div>
                        {cand.match_reason && (
                          <div className="text-[11px] text-indigo-700 font-medium mt-0.5">
                            {cand.match_reason}
                          </div>
                        )}
                        <div className="text-[11px] text-slate-500 flex flex-wrap items-center gap-x-2 gap-y-1 mt-1">
                          <span className="font-mono text-slate-700 bg-slate-100 px-1.5 py-0.5 rounded font-medium">{cand.format}</span>
                          {(cand.reporting_period || cand.publication_period) && (
                            <span className="font-medium text-purple-700 bg-purple-50 px-1.5 py-0.5 rounded border border-purple-200">
                              Period: {cand.reporting_period || cand.publication_period}
                            </span>
                          )}
                          <span className="text-slate-600 bg-slate-50 px-1.5 py-0.5 rounded border border-slate-200">
                            Upload: {cand.source_last_updated_at ? new Date(cand.source_last_updated_at).toLocaleDateString('en-GB', { day: '2-digit', month: 'short', year: 'numeric' }) : (cand.publication_date || 'Upload date unavailable')}
                          </span>
                          {cand.file_size ? <span>• {(cand.file_size / (1024 * 1024)).toFixed(2)} MB</span> : null}
                        </div>
                      </div>
                    </div>

                    <div className="flex items-center space-x-3 flex-shrink-0">
                      {/* Validation status badge */}
                      {cand.validation_status === 'VALID' ? (
                        <span className="inline-flex items-center text-xs font-medium text-emerald-700 bg-emerald-50 px-2 py-0.5 rounded border border-emerald-200">
                          <CheckCircle2 className="w-3.5 h-3.5 mr-1" /> Validated
                        </span>
                      ) : ['INVALID', 'ERROR', 'ACCESS_RESTRICTED', 'SSL_CERTIFICATE_FAILURE'].includes(cand.validation_status) ? (
                        <span
                          title={cand.validation_message || cand.validation_status}
                          className="inline-flex items-center text-xs font-medium text-red-700 bg-red-50 px-2 py-0.5 rounded border border-red-200"
                        >
                          <XCircle className="w-3.5 h-3.5 mr-1" /> {cand.validation_status === 'SSL_CERTIFICATE_FAILURE' ? 'SSL Error' : 'Invalid'}
                        </span>
                      ) : (
                        <span className="text-xs text-slate-400">Ready</span>
                      )}

                      <span className="text-xs font-mono text-slate-600 font-semibold">
                        {(cand.confidence_score * 100).toFixed(0)}% match
                      </span>

                      <a
                        href={cand.document_url}
                        target="_blank"
                        rel="noreferrer"
                        onClick={(e) => e.stopPropagation()}
                        className="text-slate-400 hover:text-blue-600 p-1 transition"
                        title="Open document in new tab"
                      >
                        <ExternalLink className="w-3.5 h-3.5" />
                      </a>
                    </div>
                  </div>
                ))
              )}
            </div>

            {/* SECTION D: BASELINE TARGET SELECTION */}
            {selectedCandidate && (
              <div className="space-y-2.5 pt-1" data-testid="selected-baseline-section">
                {/* Baseline Target Header & Actions */}
                <div className="p-3 bg-slate-50 rounded-lg border border-slate-200 text-xs flex items-center justify-between">
                  <div className="flex items-center space-x-2 text-slate-700 truncate mr-3">
                    <FileText className="w-4 h-4 text-blue-600 flex-shrink-0" />
                    <span className="font-semibold flex-shrink-0 text-slate-900">Selected Baseline Target:</span>
                    <span className="font-mono text-slate-800 truncate" title={selectedCandidate.title}>
                      {selectedCandidate.title}
                    </span>
                    {selectedCandidate.sha256 && (
                      <span className="text-slate-500 font-mono flex-shrink-0" data-testid="selected-candidate-sha">
                        (SHA: {selectedCandidate.sha256.slice(0, 16)}...)
                      </span>
                    )}
                    {((selectedCandidate as any).raw_metadata?.shared_acquisition || selectedCandidate.discovery_method === 'SHARED_ACQUISITION_REUSE') && (
                      <span className="inline-flex items-center px-2 py-0.5 rounded text-[10px] font-medium bg-blue-100 text-blue-800 border border-blue-200 ml-1.5 flex-shrink-0">
                        <Sparkles className="w-3 h-3 mr-0.5 text-blue-600" />
                        Reused from Table {(selectedCandidate as any).raw_metadata?.reused_from_table || 'Reference Table'} (Shared Acquisition)
                      </span>
                    )}
                  </div>
                  <div className="flex items-center space-x-2 flex-shrink-0">
                    {isValidatingCandidate ? (
                      <div className="flex items-center space-x-1 text-blue-600 font-medium">
                        <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        <span>Validating artifact...</span>
                      </div>
                    ) : selectedCandidate.validation_status === 'VALID' && selectedCandidate.sha256 ? (
                      <span className="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-emerald-100 text-emerald-800 border border-emerald-200">
                        <CheckCircle2 className="w-3.5 h-3.5 mr-1" /> Validated
                      </span>
                    ) : (
                      <button
                        type="button"
                        data-testid="validate-candidate-btn"
                        onClick={() => handleValidateCandidate(selectedCandidate)}
                        className="px-2.5 py-1 text-xs font-semibold text-blue-700 bg-blue-50 border border-blue-200 hover:bg-blue-100 rounded transition"
                      >
                        {['INVALID', 'ERROR', 'ACCESS_RESTRICTED', 'SSL_CERTIFICATE_FAILURE'].includes(
                          selectedCandidate.validation_status || ''
                        )
                          ? 'Retry Acquisition'
                          : 'Validate Candidate'}
                      </button>
                    )}
                    <button
                      type="button"
                      data-testid="confirm-baseline-btn"
                      onClick={handleConfirmBaseline}
                      disabled={isConfirmingBaseline || isValidatingCandidate || selectedCandidate.validation_status !== 'VALID' || !selectedCandidate.sha256}
                      className="inline-flex items-center gap-1 px-3 py-1 text-xs font-semibold text-white bg-emerald-600 hover:bg-emerald-700 rounded shadow-sm transition disabled:opacity-50"
                      title={
                        selectedCandidate.validation_status !== 'VALID' || !selectedCandidate.sha256
                          ? 'Validation must succeed with a valid SHA-256 before establishing baseline'
                          : undefined
                      }
                    >
                      <Check className="w-3.5 h-3.5" />
                      <span>{isConfirmingBaseline ? 'Confirming...' : 'Confirm Selected Baseline'}</span>
                    </button>
                  </div>
                </div>

                {/* Selected candidate metadata grid */}
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-[11px] bg-slate-50 p-2.5 rounded border border-slate-200">
                  <div>
                    <span className="text-slate-400 block font-medium uppercase text-[10px]">Reporting Period</span>
                    <strong className="text-purple-800">
                      {selectedCandidate.reporting_period || selectedCandidate.publication_period || '—'}
                    </strong>
                  </div>
                  <div>
                    <span className="text-slate-400 block font-medium uppercase text-[10px]">Upload Date</span>
                    <span className="text-slate-800">
                      {selectedCandidate.source_last_updated_at ? new Date(selectedCandidate.source_last_updated_at).toLocaleDateString('en-GB') : (selectedCandidate.publication_date || 'Upload date unavailable')}
                    </span>
                  </div>
                  <div>
                    <span className="text-slate-400 block font-medium uppercase text-[10px]">Artifact Status</span>
                    <span
                      className={
                        isValidatingCandidate
                          ? 'text-blue-600 font-semibold animate-pulse'
                          : selectedCandidate.validation_status === 'VALID' && selectedCandidate.sha256
                          ? 'text-emerald-700 font-semibold'
                          : ['INVALID', 'ERROR', 'ACCESS_RESTRICTED', 'SSL_CERTIFICATE_FAILURE'].includes(selectedCandidate.validation_status)
                          ? 'text-red-700 font-semibold'
                          : 'text-slate-700'
                      }
                    >
                      {isValidatingCandidate
                        ? 'VALIDATING'
                        : selectedCandidate.validation_status === 'VALID' && selectedCandidate.sha256
                        ? 'VALIDATED'
                        : selectedCandidate.validation_status === 'VALID'
                        ? 'PENDING VALIDATION'
                        : selectedCandidate.validation_status || 'UNVALIDATED'}
                    </span>
                  </div>
                  <div>
                    <span className="text-slate-400 block font-medium uppercase text-[10px]">Document File & SHA-256 Checksum</span>
                    <div className="flex items-center justify-between gap-1">
                      <code
                        data-testid="full-sha256-value"
                        className={`font-mono block truncate text-[10px] ${
                          selectedCandidate.sha256
                            ? 'text-slate-800'
                            : ['INVALID', 'ERROR', 'ACCESS_RESTRICTED', 'SSL_CERTIFICATE_FAILURE'].includes(selectedCandidate.validation_status)
                            ? 'text-red-700'
                            : 'text-slate-600'
                        }`}
                        title={
                          selectedCandidate.sha256 ||
                          selectedCandidate.validation_message ||
                          (['INVALID', 'ERROR', 'ACCESS_RESTRICTED', 'SSL_CERTIFICATE_FAILURE'].includes(selectedCandidate.validation_status)
                            ? 'Validation failed — no checksum generated'
                            : 'Pending validation')
                        }
                      >
                        {selectedCandidate.sha256
                          ? selectedCandidate.sha256
                          : ['INVALID', 'ERROR', 'ACCESS_RESTRICTED', 'SSL_CERTIFICATE_FAILURE'].includes(selectedCandidate.validation_status)
                          ? 'Validation failed — no checksum'
                          : 'Pending validation'}
                      </code>
                      {selectedCandidate.sha256 && (
                        <button
                          type="button"
                          onClick={() => handleCopyHash(selectedCandidate.sha256 || '')}
                          className="p-0.5 hover:bg-slate-200 rounded text-slate-600 transition ml-1"
                          title="Copy full 64-character SHA-256"
                        >
                          {copiedHash ? <Check className="w-3 h-3 text-emerald-600" /> : <Copy className="w-3 h-3" />}
                        </button>
                      )}
                    </div>
                  </div>
                </div>

                {/* Full Verified Artifact Metadata Summary */}
                {selectedCandidate.sha256 && (
                  <div className="p-2.5 bg-white border border-slate-200 rounded text-[11px] space-y-1">
                    {((selectedCandidate as any).raw_metadata?.shared_acquisition || selectedCandidate.discovery_method === 'SHARED_ACQUISITION_REUSE') && (
                      <div className="text-blue-700 bg-blue-50 px-2 py-1 rounded text-[10px] font-medium flex items-center gap-1.5 mb-1 border border-blue-200">
                        <Sparkles className="w-3.5 h-3.5 flex-shrink-0" />
                        <span>Reused verified artifact and SHA-256 checksum from Table {(selectedCandidate as any).raw_metadata?.reused_from_table || 'Reference Table'} (Shared Publication Acquisition Group). No repeated network download required.</span>
                      </div>
                    )}
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span>
                        <strong className="text-slate-700">Document URL:</strong>{' '}
                        <span className="font-mono text-blue-700 break-all">{selectedCandidate.document_url}</span>
                      </span>
                      <span>
                        <strong className="text-slate-700">Type/Size:</strong>{' '}
                        {selectedCandidate.format || 'PDF'}{' '}
                        {selectedCandidate.file_size ? `(${(selectedCandidate.file_size / 1024).toFixed(1)} KB)` : ''}
                      </span>
                    </div>
                    <div className="font-mono text-[10px] text-slate-700 break-all">
                      <strong>SHA-256:</strong> {selectedCandidate.sha256}
                    </div>
                  </div>
                )}

                {requiresUserSelection && candidates.length > 1 && (
                  <div className="p-2.5 bg-amber-50 border border-amber-200 rounded text-xs text-amber-800">
                    Multiple plausible matching publications were found. Confirm or select the exact publication above before clicking Done.
                  </div>
                )}

                {workflowStage !== 'IDLE' && (
                  <div data-testid="workflow-stage-banner" className="px-2.5 py-1.5 bg-slate-100 border border-slate-200 rounded text-[11px] text-slate-700 flex flex-wrap items-center justify-between gap-2">
                    <span>
                      <span className="font-semibold">Workflow Stage:</span>{' '}
                      <span className="font-mono font-bold text-indigo-800">{workflowStage}</span>
                    </span>
                    {(inspectData?.acquisition_status || inspectData?.acquisition_diagnostics?.acquisition_status) && (
                      <span data-testid="acquisition-status-badge" className="font-mono font-semibold text-emerald-800 bg-emerald-100 px-1.5 py-0.5 rounded border border-emerald-200">
                        {inspectData?.acquisition_status || inspectData?.acquisition_diagnostics?.acquisition_status}
                      </span>
                    )}
                  </div>
                )}

                {/* Target Baseline Confirmation Banner */}
                <div data-testid="candidate-validated-banner" className="p-3 bg-emerald-50 border border-emerald-200 rounded-lg flex items-center justify-between text-xs text-emerald-900">
                  <div className="flex items-center space-x-2">
                    <CheckCircle2 className="w-4 h-4 text-emerald-600 flex-shrink-0" />
                    <div>
                      <span className="font-semibold text-emerald-800">Target Selected for Baseline: </span>
                      <span className="text-emerald-700">
                        "{selectedCandidate.title}" will establish the monitoring baseline upon confirmation.
                      </span>
                    </div>
                  </div>
                  <span className="px-2 py-0.5 rounded text-[11px] font-semibold bg-emerald-200 text-emerald-900 border border-emerald-300">
                    Selected Baseline Target
                  </span>
                </div>

                {/* Baseline Confirmed Feedback Alert */}
                {(baselineConfirmedMessage || saveSuccessMessage) && (
                  <div data-testid="save-success-alert" className="p-3 bg-green-100 border border-green-300 rounded-lg text-xs text-green-900 flex items-center space-x-2">
                    <CheckCircle2 className="w-4 h-4 text-green-700 flex-shrink-0" />
                    <span className="font-medium">{saveSuccessMessage || baselineConfirmedMessage}</span>
                  </div>
                )}
              </div>
            )}
          </div>
        )}

        {/* Modal Action Buttons (Issue 3: In Add mode, keep ONLY Cancel and Save Table) */}
        <div className="flex items-center justify-end border-t border-slate-200 pt-4 space-x-3">
          <button
            type="button"
            onClick={handleClose}
            disabled={isSaving || isChecking || isDoneSaving}
            className="px-4 py-2 text-xs font-semibold text-slate-700 bg-white border border-slate-300 rounded-lg hover:bg-slate-50 disabled:opacity-50 transition"
          >
            Cancel
          </button>

          {mode === 'add' ? (
            <button
              type="button"
              ref={saveButtonRef}
              data-testid="save-table-btn"
              onClick={handleSaveOnly}
              disabled={isSaving || isDoneSaving}
              className="inline-flex items-center gap-1.5 px-4 py-2 text-xs font-semibold text-white bg-blue-600 rounded-lg hover:bg-blue-700 active:bg-blue-800 disabled:opacity-50 shadow-sm transition focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2"
            >
              <Save className="w-3.5 h-3.5" />
              {isSaving ? 'Saving Table...' : 'Save Table'}
            </button>
          ) : mode === 'configure' ? (
            <>
              <button
                type="button"
                ref={saveButtonRef}
                onClick={handleSaveOnly}
                disabled={isSaving || isChecking || isDoneSaving}
                className="inline-flex items-center gap-1.5 px-4 py-2 text-xs font-semibold text-slate-700 bg-white border border-slate-300 rounded-lg hover:bg-slate-50 disabled:opacity-50 shadow-sm transition focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2"
              >
                <Save className="w-3.5 h-3.5 text-slate-500" />
                {isSaving ? 'Saving...' : 'Save Configuration'}
              </button>
              <button
                type="button"
                onClick={handleSaveAndCheck}
                disabled={isSaving || isChecking || isDoneSaving}
                className="inline-flex items-center gap-1.5 px-4 py-2 text-xs font-semibold text-white bg-blue-600 rounded-lg hover:bg-blue-700 active:bg-blue-800 disabled:opacity-50 shadow-sm transition"
              >
                <Zap className={`w-3.5 h-3.5 ${isChecking ? 'animate-spin' : ''}`} />
                {isChecking ? 'Checking...' : 'Save & Run Check'}
              </button>
            </>
          ) : (
            <button
              type="button"
              ref={saveButtonRef}
              onClick={handleSaveAndCheck}
              disabled={isSaving || isChecking || isDoneSaving}
              className="inline-flex items-center gap-1.5 px-4 py-2 text-xs font-semibold text-white bg-blue-600 rounded-lg hover:bg-blue-700 active:bg-blue-800 disabled:opacity-50 shadow-sm transition focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2"
            >
              <Zap className={`w-3.5 h-3.5 ${isChecking ? 'animate-spin' : ''}`} />
              {isChecking ? 'Executing Check...' : 'Save & Run Check'}
            </button>
          )}

          {inspectData && (
            <button
              type="button"
              data-testid="done-button"
              onClick={handleDone}
              disabled={isDoneSaving || isSaving || isChecking || isValidatingCandidate}
              className="inline-flex items-center gap-1.5 px-4 py-2 text-xs font-semibold text-white bg-emerald-600 rounded-lg hover:bg-emerald-700 active:bg-emerald-800 disabled:opacity-50 disabled:cursor-not-allowed shadow-sm transition focus:outline-none focus:ring-2 focus:ring-emerald-500 focus:ring-offset-2"
            >
              {isDoneSaving && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
              {isDoneSaving ? 'Saving configuration...' : 'Done'}
            </button>
          )}
        </div>
      </div>
    </Modal>
  );
};
