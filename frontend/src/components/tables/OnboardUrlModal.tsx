import React, { useState, useEffect } from 'react';
import { Modal } from '../common/Modal';
import {
  ValidationAlertBanner,
  type ValidationAlert,
} from './onboarding/ValidationAlertBanner';
import { AcquisitionPipelineInfo } from './onboarding/AcquisitionPipelineInfo';
import {
  onboardingApi,
  UrlInspectResponse,
  DiscoveredCandidate,
  OnboardingTestRunResponse,
} from '../../api/onboarding';
import {
  isTerminalBrowserStatus,
  extractOnboardingErrorMessage,
  detectTerminalStatusFromHttpError,
  readFileAsBase64,
} from '../../utils/onboardingSession';
import type { TableItem } from '../../types';
import {
  Globe,
  Sparkles,
  CheckCircle2,
  XCircle,
  AlertCircle,
  AlertTriangle,
  Play,
  FileText,
  ChevronDown,
  ChevronUp,
  ExternalLink,
  Loader2,
  Monitor,
  RefreshCw,
  Upload,
} from 'lucide-react';

interface OnboardUrlModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSuccess: () => void;
  existingTable?: TableItem;
}

export const OnboardUrlModal: React.FC<OnboardUrlModalProps> = ({
  isOpen,
  onClose,
  onSuccess,
  existingTable,
}) => {
  // Wizard step: 'input' -> 'preview' -> 'success'
  const [step, setStep] = useState<'input' | 'preview' | 'success'>('input');

  // Input state
  const [url, setUrl] = useState('');
  const [mode, setMode] = useState<'discover_all' | 'monitor_specific'>('discover_all');
  const [targetPublication, setTargetPublication] = useState('');
  const [alternativeUrl, setAlternativeUrl] = useState('');

  // Prefill when existingTable is provided (Reconfiguration mode)
  useEffect(() => {
    if (existingTable && isOpen) {
      const initialEndpoint = existingTable.monitoring_endpoint_url || existingTable.source_url || '';
      setUrl(initialEndpoint);
      const target = existingTable.publication_target || existingTable.publication_name || '';
      setTargetPublication(target);
      if (target) {
        setMode('monitor_specific');
      }
      setConfigForm({
        table_number: existingTable.table_number,
        table_name: existingTable.table_name,
        organization: existingTable.organization || '',
        source_url: existingTable.source_url || '',
        monitoring_endpoint_url: initialEndpoint,
        publication_target: existingTable.publication_target || '',
        publication_section: existingTable.publication_section || '',
        frequency: (existingTable.frequency as string) || 'MONTHLY',
        publication_type: (existingTable.publication_type as string) || 'AUTO',
        access_method: (existingTable.access_method as string) || 'AUTO',
      });
    }
  }, [existingTable, isOpen]);

  // Inspection state
  const [isInspecting, setIsInspecting] = useState(false);
  const [validationAlert, setValidationAlert] = useState<ValidationAlert | null>(null);
  const [inspectData, setInspectData] = useState<UrlInspectResponse | null>(null);

  // Interactive browser session state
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

  // Selected candidate & config state
  const [selectedCandidate, setSelectedCandidate] = useState<DiscoveredCandidate | null>(null);
  const [isValidatingCandidate, setIsValidatingCandidate] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [showDiagnostics, setShowDiagnostics] = useState(false);
  const [workflowStage, setWorkflowStage] = useState<string>('IDLE');

  // Editable configuration fields
  const [configForm, setConfigForm] = useState({
    table_number: '',
    table_name: '',
    organization: '',
    source_url: '',
    monitoring_endpoint_url: '',
    publication_target: '',
    publication_section: '',
    frequency: 'MONTHLY',
    publication_type: 'AUTO',
    access_method: 'AUTO',
  });

  // Post-save test run state
  const [savedTableNumber, setSavedTableNumber] = useState<string | null>(null);
  const [isTesting, setIsTesting] = useState(false);
  const [testResult, setTestResult] = useState<OnboardingTestRunResponse | null>(null);

  // Reset state on close
  const handleClose = async () => {
    if (interactiveSessionId && !isTerminalBrowserStatus(interactiveStatus)) {
      try {
        await onboardingApi.closeInteractiveBrowserSession(interactiveSessionId);
      } catch (e) {
        // ignore
      }
    }
    setInteractiveSessionId(null);
    setInteractiveStatus(null);
    setInteractiveCurrentUrl('');
    setInteractivePageTitle('');
    setInteractiveLastActivity(null);
    setInteractiveError(null);
    setUrl('');
    setTargetPublication('');
    setAlternativeUrl('');
    setManualPeriod('');
    setValidationAlert(null);
    setInspectData(null);
    setSelectedCandidate(null);
    setSavedTableNumber(null);
    setTestResult(null);
    setStep('input');
    onClose();
  };

  // Start URL inspection (automatically executes Stage 1 Automated Discovery and Stage 2 Interactive Browser fallback)
  const handleInspect = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!url.trim()) {
      setValidationAlert({
        type: 'error',
        message: 'Please provide a valid website or publication URL.',
      });
      return;
    }
    if (mode === 'monitor_specific' && !targetPublication.trim()) {
      setValidationAlert({
        type: 'error',
        message: 'Target publication title or keyword is required when monitoring a specific publication.',
      });
      return;
    }

    setIsInspecting(true);
    setValidationAlert({
      type: 'loading',
      message: 'Validating URL syntax, checking SSRF security policies, and running automatic acquisition pipeline...',
    });

    try {
      const data = await onboardingApi.inspectUrl(url.trim(), targetPublication.trim(), mode, {
        table_name: configForm.table_name?.trim() || undefined,
        organization: configForm.organization?.trim() || undefined,
        publication_keywords:
          (configForm as any).publication_keywords?.trim() ||
          existingTable?.publication_keywords?.trim() ||
          undefined,
      });
      setInspectData(data);
      const initialCands = data.candidates || [];
      const initialTopCand = data.selected_candidate || (initialCands.length > 0 ? initialCands[0] : null);
      setSelectedCandidate(initialTopCand);
      setInteractiveError(null);

      const resolvedSessStatus =
        data.interactive_session_status ||
        data.interactive_browser_status ||
        (data.status === 'WAITING_FOR_USER' ? 'WAITING_FOR_USER' : null);

      if (data.interactive_session_id && !isTerminalBrowserStatus(resolvedSessStatus)) {
        setInteractiveSessionId(data.interactive_session_id);
        setInteractiveStatus(resolvedSessStatus || 'ACTIVE');
        setInteractiveCurrentUrl(data.canonical_url || url.trim());
        setInteractivePageTitle(data.site_title || '');
        setInteractiveLastActivity(data.last_session_activity || data.acquisition_diagnostics?.last_session_activity || null);
      } else {
        setInteractiveSessionId(null);
        setInteractiveStatus(
          isTerminalBrowserStatus(resolvedSessStatus) ? resolvedSessStatus : null
        );
        setInteractiveLastActivity(data.last_session_activity || data.acquisition_diagnostics?.last_session_activity || null);
      }

      const ssrfDiag = data.diagnostics?.find((d) => d.stage === 'SSRF_VALIDATION');
      const failedDiag = data.diagnostics?.find((d) => d.status === 'FAILED' || d.status === 'ERROR');

      if (data.status === 'WAITING_FOR_USER') {
        const isAccessBarrier = data.final_classification === 'ACCESS_RESTRICTED' || (data.urls_403 && data.urls_403.length > 0);
        setValidationAlert({
          type: 'warning',
          message: isAccessBarrier
            ? 'Verification or access check presented in visible browser window.'
            : 'Visible browser recovery is active.',
          details:
            data.acquisition_diagnostics?.user_summary ||
            'Navigate to the publication page in the opened browser window. Automatic inspection will detect and validate the document.',
        });
        setStep('preview');
        setIsInspecting(false);
        return;
      }

      if (data.status === 'FAILED') {
        const errorMessage =
          data.acquisition_diagnostics?.user_summary ||
          failedDiag?.remarks ||
          (ssrfDiag?.status === 'FAILED'
            ? ssrfDiag.remarks
            : 'Unable to acquire this publication using the available methods. Please retry or use the manual document option.');

        const errorDetails =
          data.acquisition_diagnostics?.user_summary
            ? 'See Acquisition Diagnostics below for per-method details.'
            : (data.automated_discovery_reason && data.interactive_browser_reason
              ? `1. Automated Discovery: ${data.automated_discovery_reason}; 2. Interactive Browser: ${data.interactive_browser_reason}`
              : (ssrfDiag?.status === 'SUCCESS' && failedDiag && failedDiag.stage !== 'SSRF_VALIDATION'
                ? ssrfDiag.remarks
                : undefined));

        setValidationAlert({
          type: 'error',
          message: errorMessage,
          details: errorDetails,
        });
        if (ssrfDiag?.status !== 'FAILED') {
          setStep('preview');
        }
        setIsInspecting(false);
        return;
      }

      if (data.status === 'ACCESS_DENIED') {
        const httpDiag = data.diagnostics?.find((d) => d.stage === 'HTTP_ACCESS');
        const browserDiag = data.diagnostics?.find((d) => d.stage === 'PLAYWRIGHT_BROWSER_FALLBACK');

        const errorMsg =
          data.matching_explanation ||
          'Destination website denied automated access (HTTP 403 Forbidden).';
        const errorDetails =
          ssrfDiag?.status === 'SUCCESS'
            ? `${ssrfDiag.remarks} (Direct HTTP: ${httpDiag?.category === 'ACCESS_DENIED' ? 'Denied 403' : httpDiag?.remarks || 'Failed'}; Browser Fallback: ${browserDiag?.category === 'BROWSER_ACCESS_DENIED' ? 'Denied 403' : browserDiag?.remarks || 'Denied'}).`
            : undefined;

        setValidationAlert({
          type: 'error',
          message: errorMsg,
          details: errorDetails,
        });
        setStep('preview');
        setIsInspecting(false);
        return;
      }

      if (
        data.status === 'AMBIGUOUS' ||
        data.status === 'TARGET_PUBLICATION_NOT_FOUND' ||
        data.status === 'NO_PUBLICATIONS_FOUND'
      ) {
        const warningMessage =
          data.status === 'TARGET_PUBLICATION_NOT_FOUND'
            ? data.matching_explanation ||
              `Target publication "${data.requested_target_publication || targetPublication}" was not found on the page.`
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
          data.candidates.length > 0
            ? `${data.candidates.length} candidate publication(s) discovered and validated.`
            : undefined;

        setValidationAlert({
          type: 'success',
          message: successMessage,
          details: successDetails,
        });
      }

      // Initialize selected candidate and config form
      const topCand = data.selected_candidate || (data.candidates.length > 0 ? data.candidates[0] : null);
      setSelectedCandidate(topCand);

      if (data.proposed_configuration) {
        setConfigForm({
          table_number: data.proposed_configuration.table_number,
          table_name: data.proposed_configuration.table_name,
          organization: data.proposed_configuration.organization,
          source_url: data.proposed_configuration.source_url,
          monitoring_endpoint_url: data.proposed_configuration.monitoring_endpoint_url,
          publication_target: data.proposed_configuration.publication_target || '',
          publication_section: data.proposed_configuration.publication_section || '',
          frequency: data.proposed_configuration.frequency || 'MONTHLY',
          publication_type: data.proposed_configuration.publication_type || 'AUTO',
          access_method: data.successful_acquisition_method || 'AUTO',
        });
      }

      setStep('preview');
    } catch (err: any) {
      setValidationAlert({
        type: 'error',
        message: extractOnboardingErrorMessage(err, 'Inspection failed unexpectedly.'),
      });
    } finally {
      setIsInspecting(false);
    }
  };

  // Start or restart a user-controlled visible browser session preserving original URL and title
  const handleStartNewBrowserSession = async () => {
    const targetSite = url.trim() || configForm.source_url || inspectData?.canonical_url || '';
    if (!targetSite) {
      setValidationAlert({
        type: 'error',
        message: 'Website URL is required to start a visible browser session.',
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
        targetPublication.trim() || undefined,
        mode,
        undefined,
        true
      );
      setInteractiveSessionId(isTerminalBrowserStatus(startRes.status) ? null : startRes.session_id);
      setInteractiveStatus(startRes.status);
      setInteractiveCurrentUrl(startRes.current_url || targetSite);
      setInteractivePageTitle(startRes.page_title || '');
      setInteractiveLastActivity(startRes.last_activity_at || new Date().toISOString());

      if (isTerminalBrowserStatus(startRes.status) || startRes.error) {
        const errMsg = startRes.error || startRes.message || `Browser session entered ${startRes.status}.`;
        setInteractiveError(errMsg);
        setValidationAlert({
          type: 'error',
          message: errMsg,
        });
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
      setValidationAlert({
        type: 'error',
        message: errMsg,
      });
    } finally {
      setIsStartingBrowser(false);
    }
  };

  // Inspect current page inside visible browser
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
        target_publication: targetPublication.trim() || undefined,
        table_name: configForm.table_name?.trim() || undefined,
      });
      setInteractiveCurrentUrl(data.current_url);
      setInteractivePageTitle(data.page_title);
      setInteractiveStatus(data.status || 'ACTIVE');
      if (data.last_activity_at) {
        setInteractiveLastActivity(data.last_activity_at);
      }

      const convertedInspect: UrlInspectResponse = {
        ...(inspectData || {}),
        status: data.status,
        url_type: 'INTERACTIVE_BROWSER',
        canonical_url: data.current_url,
        site_title: data.page_title,
        organization: data.proposed_configuration?.organization || data.page_title || '',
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
        requested_target_publication: targetPublication || undefined,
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
      };

      setInspectData(convertedInspect);

      const topCand = data.selected_candidate || (data.candidates.length > 0 ? data.candidates[0] : null);
      setSelectedCandidate(topCand);

      if (data.proposed_configuration) {
        setConfigForm({
          table_number: data.proposed_configuration.table_number,
          table_name: data.proposed_configuration.table_name,
          organization: data.proposed_configuration.organization,
          source_url: data.proposed_configuration.source_url,
          monitoring_endpoint_url: data.proposed_configuration.monitoring_endpoint_url,
          publication_target: data.proposed_configuration.publication_target || '',
          publication_section: data.proposed_configuration.publication_section || '',
          frequency: data.proposed_configuration.frequency || 'MONTHLY',
          publication_type: data.proposed_configuration.publication_type || 'AUTO',
          access_method: 'INTERACTIVE_BROWSER',
        });
      }

      if (data.candidates.length === 0) {
        setValidationAlert({
          type: 'warning',
          message: 'No downloadable publication documents (PDF, Excel, CSV) were detected on the current page.',
          details: 'Try navigating to a report table or download section in the visible browser and clicking Inspect Current Page again.',
        });
      } else {
        setValidationAlert({
          type: 'success',
          message: `Discovered ${data.candidates.length} candidate publication(s) on current page.`,
          details: topCand ? `Selected: ${topCand.title}` : undefined,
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

  // Refresh live status and current URL of interactive browser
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

  // Validate a user-entered alternative / direct document URL without overwriting DB
  const handleValidateManualDocumentUrl = async (docUrl: string) => {
    const trimmed = docUrl.trim();
    if (!trimmed) return;
    setIsValidatingCandidate(true);
    setValidationAlert({ type: 'loading', message: 'Validating direct publication URL and calculating SHA-256...' });
    try {
      const valRes = await onboardingApi.validateCandidate(trimmed, targetPublication.trim() || undefined);
      if (valRes.valid) {
        const cand: DiscoveredCandidate = valRes.candidate || {
          id: `manual-${(valRes.sha256 || '').slice(0, 10) || 'doc'}`,
          title: targetPublication.trim() || trimmed.split('/').pop() || 'Manual Document',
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
        setConfigForm((prev) => ({
          ...prev,
          table_name: prev.table_name || cand.title,
          organization: prev.organization || inspectData?.organization || 'Government Portal',
          source_url: prev.source_url || url.trim() || trimmed,
          monitoring_endpoint_url: trimmed,
          publication_target: prev.publication_target || cand.title,
          publication_type: cand.format || 'PDF',
          access_method: 'MANUAL_URL',
        }));
        setValidationAlert({
          type: 'success',
          message: `Direct document URL validated (${valRes.artifact_type}, ${(valRes.file_size / 1024).toFixed(1)} KB). Review and confirm below to save.`,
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
        message: extractOnboardingErrorMessage(err, 'Failed to validate document URL.'),
      });
    } finally {
      setIsValidatingCandidate(false);
    }
  };

  // Validate a user-uploaded document file and compute SHA-256 baseline preview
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
        publication_title: targetPublication.trim() || undefined,
        website_url: url.trim() || undefined,
        reporting_period: manualPeriod.trim() || undefined,
      });
      if (res.valid && res.candidate) {
        const cand = res.candidate;
        setSelectedCandidate(cand);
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
        setConfigForm((prev) => ({
          ...prev,
          table_number: prev.table_number || `PUB-${(res.sha256 || '').slice(0, 6).toUpperCase() || 'MANUAL'}`,
          table_name: prev.table_name || cand.title,
          organization: prev.organization || inspectData?.organization || 'Government Portal',
          source_url: prev.source_url || url.trim() || cand.document_url,
          monitoring_endpoint_url: cand.document_url,
          publication_target: prev.publication_target || cand.title,
          publication_type: cand.format || 'PDF',
          access_method: 'MANUAL_FILE_UPLOAD',
        }));
        setValidationAlert({
          type: 'success',
          message: `Uploaded artifact '${file.name}' verified! Review details and confirm save when ready.`,
          details: `Type: ${res.artifact_type} • Period: ${res.reporting_period || 'N/A'} • SHA-256: ${res.sha256}`,
        });
      } else {
        setValidationAlert({
          type: 'error',
          message: res.error || 'Uploaded document failed artifact validation.',
        });
      }
    } catch (err: any) {
      setValidationAlert({
        type: 'error',
        message: extractOnboardingErrorMessage(err, 'Manual file upload validation failed.'),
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

  // Validate a candidate artifact
  const handleValidateCandidate = async (cand: DiscoveredCandidate) => {
    setIsValidatingCandidate(true);
    try {
      let valRes: any;
      if (interactiveSessionId && !isTerminalBrowserStatus(interactiveStatus)) {
        valRes = await onboardingApi.validateInteractiveCandidate(interactiveSessionId, cand.document_url, cand.title);
      } else {
        valRes = await onboardingApi.validateCandidate(cand.document_url, cand.title);
      }

      const updated = {
        ...cand,
        file_size: valRes.file_size,
        sha256: valRes.sha256,
        validation_status: valRes.valid ? 'VALID' : 'INVALID',
        validation_message: valRes.error || `Validated ${valRes.artifact_type} artifact`,
      };
      setSelectedCandidate(updated);
      setInspectData((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          candidates: prev.candidates.map((c) => (c.id === cand.id ? updated : c)),
        };
      });

      if (valRes.valid) {
        setWorkflowStage('WAITING_FOR_CONFIRMATION');
        setValidationAlert({
          type: 'success',
          message: `Candidate document '${cand.title}' successfully validated!`,
          details: `Format: ${valRes.artifact_type} • File Size: ${(valRes.file_size / (1024 * 1024)).toFixed(2)} MB • SHA-256: ${valRes.sha256 || 'Verified'}`,
        });
      } else {
        setWorkflowStage('FAILED');
        setValidationAlert({
          type: 'error',
          message: valRes.error || 'Document validation failed.',
        });
      }
    } catch (err: any) {
      setSelectedCandidate({
        ...cand,
        validation_status: 'ERROR',
        validation_message: err.message,
      });
      setWorkflowStage('FAILED');
    } finally {
      setIsValidatingCandidate(false);
    }
  };

  // Automatic page-load / navigation watcher for live visible browser session
  useEffect(() => {
    if (!isOpen || !interactiveSessionId || isTerminalBrowserStatus(interactiveStatus)) {
      return;
    }

    let cancelled = false;
    const pollSession = async () => {
      if (cancelled || isInspectingPage || isValidatingCandidate || isSaving) return;
      if (typeof onboardingApi.getInteractiveBrowserStatus !== 'function') return;
      try {
        const st = await onboardingApi.getInteractiveBrowserStatus(interactiveSessionId);
        if (cancelled || !st) return;

        setInteractiveStatus(st.status);
        if (st.current_url) setInteractiveCurrentUrl(st.current_url);
        if (st.page_title) setInteractivePageTitle(st.page_title);
        if (st.last_activity_at) setInteractiveLastActivity(st.last_activity_at);
        if (st.workflow_stage) setWorkflowStage(st.workflow_stage);

        if (isTerminalBrowserStatus(st.status)) {
          setInteractiveSessionId(null);
          if (st.error) setInteractiveError(st.error);
          return;
        }

        const liveCands = st.candidates || [];
        if (liveCands.length > 0) {
          const top = st.selected_candidate || (!st.requires_user_selection ? liveCands[0] : null);
          const hasValidated = Boolean(top && top.validation_status === 'VALID' && top.sha256);

          if (top) {
            setSelectedCandidate((prev) => {
              if (!prev) return top;
              const matchedLive = liveCands.find((c) => c.id === prev.id || c.document_url === prev.document_url);
              if (matchedLive && ((!prev.sha256 && matchedLive.sha256) || matchedLive.validation_status === 'VALID')) {
                return matchedLive;
              }
              return prev;
            });
          }
          setInspectData((prev) => ({
            ...(prev || {
              status: hasValidated ? 'SUCCESS' : 'WAITING_FOR_USER',
              url_type: 'INTERACTIVE_BROWSER',
              canonical_url: st.current_url || url,
              site_title: st.page_title || '',
              organization: '',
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
            status: hasValidated ? 'SUCCESS' : (prev?.status || 'WAITING_FOR_USER'),
            canonical_url: st.current_url || prev?.canonical_url || url,
            site_title: st.page_title || prev?.site_title || '',
            publications_discovered: true,
            target_matched: true,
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
          }));

          if (hasValidated && top) {
            setValidationAlert({
              type: 'success',
              message: `Automatically discovered and validated '${top.title}' (SHA-256 generated).`,
              details: `SHA-256: ${top.sha256}`,
            });
          } else if (st.requires_user_selection) {
            setValidationAlert({
              type: 'warning',
              message: `Multiple plausible matching publications discovered (${liveCands.length}). Please select the desired publication below.`,
            });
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
  }, [isOpen, interactiveSessionId, interactiveStatus, isInspectingPage, isValidatingCandidate, isSaving]);

  // Switch selected candidate
  const handleSelectCandidate = async (cand: DiscoveredCandidate) => {
    setSelectedCandidate(cand);
    setConfigForm((prev) => ({
      ...prev,
      table_name: cand.title,
      publication_target: cand.title,
      publication_section: cand.section || prev.publication_section,
      publication_type: cand.format,
    }));

    // If candidate is unvalidated, validate artifact on demand
    if (cand.validation_status === 'UNVALIDATED') {
      await handleValidateCandidate(cand);
    }
  };

  // Save confirmed configuration
  const handleSave = async () => {
    if (isSaving) return;
    setIsSaving(true);
    setValidationAlert(null);

    try {
      const candRawMeta = (selectedCandidate as any)?.raw_metadata || {};
      const payload: Record<string, any> = {
        ...configForm,
        reporting_period: selectedCandidate?.reporting_period || selectedCandidate?.publication_period || undefined,
        dashboard_parameters: candRawMeta.effective_filters || undefined,
        access_method:
          selectedCandidate?.acquisition_method === 'MANUAL_FILE_UPLOAD' ||
          selectedCandidate?.acquisition_method === 'MANUAL_URL'
            ? selectedCandidate.acquisition_method
            : interactiveSessionId && !isTerminalBrowserStatus(interactiveStatus)
            ? 'INTERACTIVE_BROWSER'
            : configForm.access_method || 'AUTO',
      };
      if (existingTable) {
        payload.table_id = existingTable.table_id || existingTable.id;
        payload.is_reconfiguration = true;
      }
      const res = await onboardingApi.saveOnboardedTable(payload, selectedCandidate || undefined);
      if (res.success && res.data) {
        if (interactiveSessionId && !isTerminalBrowserStatus(interactiveStatus)) {
          try {
            await onboardingApi.closeInteractiveBrowserSession(interactiveSessionId);
          } catch (e) {
            // ignore
          }
          setInteractiveSessionId(null);
          setInteractiveStatus('COMPLETED');
        }
        setSavedTableNumber(res.data.table_number);
        setValidationAlert(null);
        setStep('success');
        onSuccess();
      } else {
        setValidationAlert({
          type: 'error',
          message: res.message || 'Failed to save configuration.',
        });
      }
    } catch (err: any) {
      setValidationAlert({
        type: 'error',
        message: extractOnboardingErrorMessage(err, 'Failed to save configuration.'),
      });
    } finally {
      setIsSaving(false);
    }
  };

  // Run immediate test monitoring check
  const handleTestRun = async () => {
    if (!savedTableNumber) return;
    setIsTesting(true);
    setTestResult(null);

    try {
      const res = await onboardingApi.runTestMonitoring(savedTableNumber);
      setTestResult(res);
    } catch (err: any) {
      setTestResult({
        success: false,
        table_number: savedTableNumber,
        error: err?.response?.data?.detail || err.message || 'Test check failed.',
      });
    } finally {
      setIsTesting(false);
    }
  };

  return (
    <Modal
      isOpen={isOpen}
      onClose={handleClose}
      title={existingTable ? `Reconfigure Table ${existingTable.table_number}` : "Universal Publication Onboarding"}
      maxWidth="4xl"
    >
      <div className="space-y-6">
        {/* Reconfiguration Mode Banner */}
        {existingTable && (
          <div className="bg-indigo-50 border border-indigo-200 rounded-lg p-3.5 text-sm text-indigo-900 flex items-center justify-between">
            <div>
              <div className="font-semibold text-indigo-950 flex items-center space-x-2">
                <span>Reconfiguring Existing Table:</span>
                <span className="font-mono bg-indigo-100 text-indigo-800 px-1.5 py-0.5 rounded text-xs">{existingTable.table_number}</span>
                <span>{existingTable.table_name}</span>
              </div>
              <div className="text-xs text-indigo-700 mt-1">
                Organization: {existingTable.organization} • Current Target: {existingTable.publication_target || 'None'} • Access Method: {existingTable.access_method}
              </div>
            </div>
            <span className="px-2.5 py-1 text-xs font-semibold bg-indigo-600 text-white rounded-md shadow-sm">
              Table Reconfiguration
            </span>
          </div>
        )}

        {/* Validation Status Alert */}
        {validationAlert && <ValidationAlertBanner alert={validationAlert} />}

        {/* STEP 1: URL Input Form */}
        {step === 'input' && (
          <form onSubmit={handleInspect} className="space-y-5">
            <div className="bg-blue-50 border border-blue-200 p-4 rounded-lg flex items-start space-x-3">
              <Sparkles className="w-5 h-5 text-blue-600 flex-shrink-0 mt-0.5" />
              <div className="text-sm text-blue-900 leading-relaxed">
                Enter any government portal, reporting website, or direct publication link. The Universal Discovery
                Engine will inspect the page, identify available reports, extract metadata, and prepare automated monitoring.
              </div>
            </div>

            {/* Target URL */}
            <div>
              <label className="block text-sm font-semibold text-gray-800 mb-1">
                Website or Publication URL <span className="text-red-500">*</span>
              </label>
              <div className="relative">
                <Globe className="w-5 h-5 text-gray-400 absolute left-3 top-2.5" />
                <input
                  type="url"
                  required
                  placeholder="https://example.gov.in/reports or direct PDF/Excel link"
                  value={url}
                  onChange={(e) => setUrl(e.target.value)}
                  className="w-full pl-10 pr-4 py-2 border border-gray-300 rounded-lg focus:ring-2 focus:ring-blue-500 focus:border-blue-500 text-sm"
                />
              </div>
            </div>

            {/* Mode Selector */}
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div
                onClick={() => setMode('discover_all')}
                className={`p-4 border rounded-lg cursor-pointer transition-all ${
                  mode === 'discover_all'
                    ? 'border-blue-500 bg-blue-50/50 ring-2 ring-blue-500/20'
                    : 'border-gray-200 hover:border-gray-300'
                }`}
              >
                <div className="flex items-center space-x-2 mb-1">
                  <input
                    type="radio"
                    name="onboard_mode"
                    checked={mode === 'discover_all'}
                    onChange={() => setMode('discover_all')}
                    className="text-blue-600"
                  />
                  <span className="font-medium text-sm text-gray-900">Discover all available reports</span>
                </div>
                <p className="text-xs text-gray-500 pl-5">
                  Crawl and discover publication series, tables, and downloadable datasets available on the site.
                </p>
              </div>

              <div
                onClick={() => setMode('monitor_specific')}
                className={`p-4 border rounded-lg cursor-pointer transition-all ${
                  mode === 'monitor_specific'
                    ? 'border-blue-500 bg-blue-50/50 ring-2 ring-blue-500/20'
                    : 'border-gray-200 hover:border-gray-300'
                }`}
              >
                <div className="flex items-center space-x-2 mb-1">
                  <input
                    type="radio"
                    name="onboard_mode"
                    checked={mode === 'monitor_specific'}
                    onChange={() => setMode('monitor_specific')}
                    className="text-blue-600"
                  />
                  <span className="font-medium text-sm text-gray-900">Monitor a specific publication</span>
                </div>
                <p className="text-xs text-gray-500 pl-5">
                  Target a specific report title, table name, or keyword on the destination page.
                </p>
              </div>
            </div>

            {/* Target Publication Title / Keyword (Optional / Specific) */}
            {mode === 'monitor_specific' && (
              <div>
                <label className="block text-sm font-semibold text-gray-800 mb-1">
                  Target Publication Title or Keyword
                </label>
                <input
                  type="text"
                  placeholder="e.g. Gross Enrolment Ratio, Annual Financial Statistics, Table 6.1"
                  value={targetPublication}
                  onChange={(e) => setTargetPublication(e.target.value)}
                  className="w-full px-4 py-2 border border-gray-300 rounded-lg focus:ring-2 focus:ring-blue-500 focus:border-blue-500 text-sm"
                />
              </div>
            )}

            {/* Automatic Acquisition Pipeline Informational Section */}
            <AcquisitionPipelineInfo variant="detailed" />

            <div className="flex justify-end space-x-3 pt-3">
              <button
                type="button"
                onClick={handleClose}
                className="px-4 py-2 text-sm text-gray-700 bg-gray-100 hover:bg-gray-200 rounded-lg font-medium"
              >
                Cancel
              </button>
              <button
                type="submit"
                data-testid="inspect-discover-button"
                disabled={isInspecting || !url.trim()}
                className="px-5 py-2 text-sm text-white bg-blue-600 hover:bg-blue-700 disabled:opacity-50 rounded-lg font-medium flex items-center space-x-2 shadow-sm"
              >
                {isInspecting ? (
                  <>
                    <Loader2 className="w-4 h-4 animate-spin" />
                    <span>Inspecting Portal...</span>
                  </>
                ) : (
                  <>
                    <Sparkles className="w-4 h-4" />
                    <span>Inspect and Discover</span>
                  </>
                )}
              </button>
            </div>
          </form>
        )}

        {/* STEP 2: Preview & Confirmation */}
        {step === 'preview' && inspectData && (
          <div className="space-y-6">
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
                    <span className="font-mono text-indigo-900 truncate" title={interactiveCurrentUrl || url}>
                      {interactiveCurrentUrl || url}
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

            {/* Successful Acquisition Method Card */}
            <div data-testid="successful-acquisition-card" className="p-4 bg-white border border-slate-200 rounded-lg shadow-sm space-y-2">
              <div className="flex items-center justify-between">
                <span className="text-xs font-bold text-gray-500 uppercase tracking-wider">
                  Successful Acquisition Method
                </span>
                {inspectData.successful_acquisition_method && inspectData.successful_acquisition_method !== 'INTERACTIVE_BROWSER' && (
                  <span data-testid="acquisition-method-badge" className="inline-flex items-center space-x-1.5 px-3 py-1 rounded-full text-xs font-bold bg-emerald-100 text-emerald-800 border border-emerald-300">
                    <CheckCircle2 className="w-3.5 h-3.5 text-emerald-600" />
                    <span>{inspectData.successful_acquisition_method === 'AUTOMATED_DISCOVERY' ? 'AUTOMATED DISCOVERY' : inspectData.successful_acquisition_method}</span>
                  </span>
                )}
                {inspectData.successful_acquisition_method === 'INTERACTIVE_BROWSER' && (
                  <span data-testid="acquisition-method-badge" className="inline-flex items-center space-x-1.5 px-3 py-1 rounded-full text-xs font-bold bg-purple-100 text-purple-800 border border-purple-300">
                    <Monitor className="w-3.5 h-3.5 text-purple-600" />
                    <span>INTERACTIVE BROWSER</span>
                  </span>
                )}
                {!inspectData.successful_acquisition_method && (
                  <span data-testid="acquisition-method-badge" className="inline-flex items-center space-x-1.5 px-3 py-1 rounded-full text-xs font-bold bg-red-100 text-red-800 border border-red-300">
                    <AlertCircle className="w-3.5 h-3.5 text-red-600" />
                    <span>{inspectData.final_classification || 'BOTH METHODS FAILED'}</span>
                  </span>
                )}
              </div>
              <p className="text-xs text-gray-600">
                {inspectData.successful_acquisition_method === 'MANUAL_FILE_UPLOAD'
                  ? 'Document verified from user-uploaded artifact with computed SHA-256 baseline.'
                  : inspectData.successful_acquisition_method === 'MANUAL_URL'
                  ? 'Document verified directly from user-supplied official publication URL.'
                  : inspectData.successful_acquisition_method && inspectData.successful_acquisition_method !== 'INTERACTIVE_BROWSER'
                  ? 'Standard automated discovery successfully acquired and verified the publication without visible browser fallback.'
                  : inspectData.successful_acquisition_method === 'INTERACTIVE_BROWSER'
                  ? 'Standard discovery could not retrieve or validate the publication; acquired and validated via visible interactive browser.'
                  : 'Automated discovery and interactive browser fallback have not yet verified a candidate. Use Visible Browser, Direct Document URL, or Manual File Upload below.'}
              </p>
            </div>

            {/* Attempted Pipeline Breakdown Card */}
            <div data-testid="pipeline-breakdown-card" className="p-4 bg-slate-50 border border-slate-200 rounded-lg space-y-3">
              <div className="font-semibold text-gray-700 uppercase tracking-wider text-[11px] flex items-center justify-between">
                <span>Attempted Pipeline Breakdown</span>
                <span className="font-mono text-gray-500 normal-case font-normal truncate max-w-[280px]">
                  {inspectData.canonical_url}
                </span>
              </div>
              <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                {/* 1. Automated Discovery */}
                <div className="p-3 bg-white border border-slate-200 rounded-md space-y-1">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-gray-800">1. Automated Discovery</span>
                    {inspectData.automated_discovery_status === 'SUCCESS' ? (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-green-100 text-green-800 border border-green-200">
                        SUCCESS
                      </span>
                    ) : (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-red-100 text-red-800 border border-red-200">
                        FAILED
                      </span>
                    )}
                  </div>
                  <p className="text-[11px] text-gray-500 leading-snug">
                    {inspectData.automated_discovery_reason || (inspectData.automated_discovery_status === 'SUCCESS' ? 'Standard discovery succeeded.' : 'Access denied or no matching documents.')}
                  </p>
                </div>

                {/* 2. Interactive Browser */}
                <div className="p-3 bg-white border border-slate-200 rounded-md space-y-1">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-gray-800">2. Interactive Browser</span>
                    {inspectData.interactive_browser_status === 'SUCCESS' ? (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-purple-100 text-purple-800 border border-purple-200">
                        SUCCESS
                      </span>
                    ) : inspectData.interactive_browser_status === 'WAITING_FOR_USER' ? (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-amber-100 text-amber-800 border border-amber-200">
                        WAITING
                      </span>
                    ) : inspectData.interactive_browser_status === 'NOT_REQUIRED' ? (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-gray-100 text-gray-600 border border-gray-200">
                        NOT REQUIRED
                      </span>
                    ) : (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-red-100 text-red-800 border border-red-200">
                        FAILED
                      </span>
                    )}
                  </div>
                  <p className="text-[11px] text-gray-500 leading-snug">
                    {inspectData.interactive_browser_reason || (inspectData.interactive_browser_status === 'NOT_REQUIRED' ? 'Not needed; stage 1 succeeded.' : 'Visible browser fallback attempted.')}
                  </p>
                </div>

                {/* 3. Artifact Validation */}
                <div className="p-3 bg-white border border-slate-200 rounded-md space-y-1">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-gray-800">3. Artifact Validation</span>
                    {inspectData.artifact_validation_status === 'SUCCESS' || inspectData.document_validated ? (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-green-100 text-green-800 border border-green-200">
                        VALIDATED
                      </span>
                    ) : inspectData.artifact_validation_status === 'FAILED' ? (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-red-100 text-red-800 border border-red-200">
                        FAILED
                      </span>
                    ) : (
                      <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-gray-100 text-gray-600 border border-gray-200">
                        NOT PERFORMED
                      </span>
                    )}
                  </div>
                  <p className="text-[11px] text-gray-500 leading-snug">
                    {selectedCandidate?.sha256
                      ? `Format: ${selectedCandidate.format || 'Doc'} • SHA: ${selectedCandidate.sha256.slice(0, 10)}...`
                      : 'File integrity and format validation.'}
                  </p>
                </div>
              </div>
            </div>

            {/* Discovery Method Execution Pipeline */}
            <div data-testid="discovery-pipeline" className="p-3 bg-gray-50 border border-gray-200 rounded-lg text-xs space-y-2">
              <div className="font-semibold text-gray-700 uppercase tracking-wider text-[11px] flex items-center justify-between">
                <span>Attempted Discovery Methods</span>
                <span className="font-mono text-gray-500 normal-case font-normal truncate max-w-[280px]">{inspectData.canonical_url}</span>
              </div>
              <div className="grid grid-cols-1 md:grid-cols-3 lg:grid-cols-4 gap-2">
                {/* 1. SSRF Security Check */}
                {(() => {
                  const ssrf = inspectData.diagnostics?.find((d) => d.stage === 'SSRF_VALIDATION');
                  const isOk = ssrf?.status === 'SUCCESS';
                  return (
                    <div data-testid="pipeline-ssrf" className="p-2.5 bg-white border rounded flex items-center justify-between">
                      <div>
                        <div className="font-medium text-gray-800">1. SSRF Security Check</div>
                        <div className="text-[11px] text-gray-500 truncate max-w-[180px]">
                          {isOk ? 'Validation Passed' : ssrf?.remarks || 'Not Run'}
                        </div>
                      </div>
                      {isOk ? (
                        <CheckCircle2 className="w-4 h-4 text-green-600 flex-shrink-0" data-testid="pipeline-ssrf-success" />
                      ) : ssrf ? (
                        <AlertCircle className="w-4 h-4 text-red-600 flex-shrink-0" data-testid="pipeline-ssrf-failure" />
                      ) : (
                        <span className="text-gray-400">—</span>
                      )}
                    </div>
                  );
                })()}

                {/* 2. Direct HTTP Access */}
                {(() => {
                  const http = inspectData.diagnostics?.find((d) => d.stage === 'HTTP_ACCESS');
                  const isOk = http?.status === 'SUCCESS';
                  const is403 = http?.category === 'ACCESS_DENIED' || http?.details?.http_status === 403;
                  const is429 = http?.category === 'RATE_LIMITED' || http?.details?.http_status === 429;
                  return (
                    <div data-testid="pipeline-http" className="p-2.5 bg-white border rounded flex items-center justify-between">
                      <div>
                        <div className="font-medium text-gray-800">2. HTTP Access</div>
                        <div className="text-[11px] text-gray-500 truncate max-w-[180px]">
                          {isOk
                            ? '200 OK'
                            : is403
                            ? 'Denied (HTTP 403)'
                            : is429
                            ? 'Rate Limited (HTTP 429)'
                            : http?.status === 'FAILED'
                            ? 'HTTP Request Failed'
                            : 'Skipped'}
                        </div>
                      </div>
                      {isOk ? (
                        <CheckCircle2 className="w-4 h-4 text-green-600 flex-shrink-0" data-testid="pipeline-http-success" />
                      ) : is403 || is429 || http?.status === 'FAILED' ? (
                        <AlertCircle className="w-4 h-4 text-red-600 flex-shrink-0" data-testid="pipeline-http-failure" />
                      ) : (
                        <span className="text-gray-400">—</span>
                      )}
                    </div>
                  );
                })()}

                {/* 3. Browser Fallback (Playwright) */}
                {(() => {
                  const pw = inspectData.diagnostics?.find((d) => d.stage === 'PLAYWRIGHT_BROWSER_FALLBACK');
                  const isOk = pw?.status === 'SUCCESS';
                  const is403 = pw?.category === 'BROWSER_ACCESS_DENIED';
                  const isLaunchFail = pw?.category === 'BROWSER_LAUNCH_FAILURE';
                  return (
                    <div data-testid="pipeline-browser" className="p-2.5 bg-white border rounded flex items-center justify-between">
                      <div>
                        <div className="font-medium text-gray-800">3. Browser Fallback</div>
                        <div className="text-[11px] text-gray-500 truncate max-w-[180px]">
                          {isOk
                            ? 'Navigation Succeeded'
                            : is403
                            ? 'Browser Denied (HTTP 403)'
                            : isLaunchFail
                            ? 'Launch Failed'
                            : pw?.status === 'UNRESOLVED'
                            ? 'Loaded (No Docs Found)'
                            : pw
                            ? 'Fallback Failed'
                            : 'Not Attempted'}
                        </div>
                      </div>
                      {isOk ? (
                        <CheckCircle2 className="w-4 h-4 text-green-600 flex-shrink-0" data-testid="pipeline-browser-success" />
                      ) : is403 || isLaunchFail || pw?.status === 'FAILED' ? (
                        <AlertCircle className="w-4 h-4 text-red-600 flex-shrink-0" data-testid="pipeline-browser-failure" />
                      ) : pw?.status === 'UNRESOLVED' ? (
                        <AlertTriangle className="w-4 h-4 text-amber-600 flex-shrink-0" data-testid="pipeline-browser-warning" />
                      ) : (
                        <span className="text-gray-400">—</span>
                      )}
                    </div>
                  );
                })()}

                {/* 4. Alternate Official Channels (Sitemap / RSS Feed / Adapter) */}
                {(() => {
                  const sm = inspectData.diagnostics?.find((d) => d.stage === 'SITEMAP_DISCOVERY' || d.stage === 'SITEMAP');
                  const rss = inspectData.diagnostics?.find((d) => d.stage === 'RSS_ATOM_FEED_DISCOVERY' || d.stage === 'RSS_ATOM_FEED');
                  const ad = inspectData.diagnostics?.find((d) => d.stage === 'DISCOVERY_ADAPTER');
                  const attempted = sm || rss || ad;
                  const isOk = sm?.status === 'SUCCESS' || rss?.status === 'SUCCESS' || ad?.status === 'SUCCESS';
                  const label = sm?.status === 'SUCCESS' ? 'Sitemap Rescued' : rss?.status === 'SUCCESS' ? 'Feed Rescued' : ad?.status === 'SUCCESS' ? 'Adapter Found' : (sm ? 'Sitemap Checked' : rss ? 'Feed Checked' : ad ? 'Adapter Checked' : 'Not Needed');
                  return (
                    <div data-testid="pipeline-alt-channel" className="p-2.5 bg-white border rounded flex items-center justify-between">
                      <div>
                        <div className="font-medium text-gray-800">4. Official Sources</div>
                        <div className="text-[11px] text-gray-500 truncate max-w-[180px]">
                          {label}
                        </div>
                      </div>
                      {isOk ? (
                        <CheckCircle2 className="w-4 h-4 text-green-600 flex-shrink-0" data-testid="pipeline-alt-success" />
                      ) : attempted?.status === 'UNRESOLVED' ? (
                        <AlertTriangle className="w-4 h-4 text-amber-600 flex-shrink-0" />
                      ) : (
                        <span className="text-gray-400">—</span>
                      )}
                    </div>
                  );
                })()}
              </div>
            </div>

            {/* Automated Access Restricted / User Recovery Panel (only shown when no active browser recovery session) */}
            {!interactiveSessionId &&
              inspectData.workflow_stage !== 'BROWSER_ACTIVE' &&
              inspectData.acquisition_status !== 'VISIBLE_BROWSER_ACTIVE' &&
              (inspectData.status === 'ACCESS_DENIED' ||
                inspectData.final_classification === 'ACCESS_RESTRICTED' ||
                (inspectData.status === 'FAILED' && !selectedCandidate)) && (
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
                        Choose a user-controlled path below: open a visible browser to navigate the official site yourself, enter a direct document URL, or upload the downloaded official publication file ({inspectData.acquisition_status || 'MANUAL_DOWNLOAD_REQUIRED'}).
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

                {/* Alternative / Direct Document URL Input */}
                <div className="pt-2 border-t border-red-200/80 space-y-2">
                  <label className="block text-xs font-semibold text-gray-800">
                    Alternative Publication URL or Direct Document Link:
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
                          setUrl(alternativeUrl.trim());
                          setStep('input');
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

            {/* Target Publication Banner (Mode B) */}
            {mode === 'monitor_specific' && (
              <div className="p-3.5 bg-blue-50/80 border border-blue-200 rounded-lg flex items-center justify-between text-xs">
                <div className="flex items-center space-x-2 text-blue-900">
                  <span className="font-semibold uppercase tracking-wider text-blue-700">Target Publication:</span>
                  <span className="font-bold text-sm text-blue-950 font-mono">
                    {inspectData.requested_target_publication || targetPublication}
                  </span>
                </div>
                {inspectData.candidates.length > 0 && (
                  <div className="text-blue-700 font-medium">
                    <span className="font-bold">{inspectData.candidates.length}</span> matching edition(s) discovered
                  </div>
                )}
              </div>
            )}

            {/* Target Not Found Alert Banner */}
            {inspectData.status === 'TARGET_PUBLICATION_NOT_FOUND' && (
              <div className="p-4 bg-amber-50 border border-amber-300 rounded-lg space-y-3">
                <div className="flex items-start space-x-3 text-amber-900">
                  <AlertTriangle className="w-5 h-5 flex-shrink-0 mt-0.5 text-amber-600" />
                  <div>
                    <div className="font-bold text-sm">
                      TARGET PUBLICATION NOT FOUND
                    </div>
                    <p className="text-xs text-amber-800 mt-1">
                      Could not find any publication editions matching target{' '}
                      <strong>"{inspectData.requested_target_publication || targetPublication}"</strong> at{' '}
                      <span className="font-mono">{inspectData.canonical_url}</span>.
                    </p>
                    {inspectData.matching_explanation && (
                      <p className="text-xs text-amber-700 mt-1 italic">
                        {inspectData.matching_explanation}
                      </p>
                    )}
                  </div>
                </div>

                {inspectData.rejection_reasons && inspectData.rejection_reasons.length > 0 && (
                  <div className="mt-2 text-xs bg-white/80 p-3 rounded border border-amber-200 space-y-1">
                    <div className="font-semibold text-gray-800">
                      Evaluated & Rejected Non-Matching Items ({inspectData.rejected_candidates_count || inspectData.rejection_reasons.length}):
                    </div>
                    <ul className="list-disc pl-5 text-gray-600 space-y-0.5 max-h-36 overflow-y-auto">
                      {inspectData.rejection_reasons.map((rej, idx) => (
                        <li key={idx}>{rej}</li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>
            )}

            {/* Classification & Confidence Banner */}
            <div className="flex items-center justify-between p-4 bg-gray-50 border border-gray-200 rounded-lg">
              <div>
                <div className="text-xs uppercase tracking-wider text-gray-500 font-semibold mb-1">
                  Website Structure Detected
                </div>
                <div className="flex items-center space-x-3">
                  <span className="font-semibold text-base text-gray-900">{inspectData.site_title || inspectData.canonical_url}</span>
                  <span className="px-2.5 py-0.5 rounded-full text-xs font-semibold bg-blue-100 text-blue-800">
                    {inspectData.url_type.replace('_', ' ')}
                  </span>
                </div>
              </div>
              <div className="text-right">
                <div className="text-xs uppercase tracking-wider text-gray-500 font-semibold mb-1">
                  {mode === 'monitor_specific' ? 'Matching Editions' : 'Publications Discovered'}
                </div>
                <span className="text-lg font-bold text-gray-900">{inspectData.candidates.length}</span>
              </div>
            </div>

            {/* Candidates Table / Selection */}
            <div>
              <div className="flex items-center justify-between mb-2">
                <h3 className="text-sm font-semibold text-gray-800">
                  {mode === 'monitor_specific' ? 'Matching Publication Editions' : 'Discovered Candidate Publications'} ({inspectData.candidates.length})
                </h3>
                <span className="text-xs text-gray-500">
                  {mode === 'monitor_specific'
                    ? 'Latest edition preselected automatically'
                    : 'Select candidate to configure for automated monitoring'}
                </span>
              </div>

              <div className="max-h-60 overflow-y-auto border border-gray-200 rounded-lg divide-y divide-gray-100">
                {inspectData.candidates.length === 0 ? (
                  <div className="p-4 text-center text-sm text-gray-500">
                    {inspectData.status === 'TARGET_PUBLICATION_NOT_FOUND'
                      ? 'No matching editions found for the requested target publication.'
                      : 'No downloadable publications detected on this page.'}
                  </div>
                ) : (
                  inspectData.candidates.map((cand) => (
                    <div
                      key={cand.id}
                      onClick={() => handleSelectCandidate(cand)}
                      className={`p-3.5 flex items-center justify-between cursor-pointer transition-colors ${
                        selectedCandidate?.id === cand.id
                          ? 'bg-blue-50/70 border-l-4 border-blue-600'
                          : 'hover:bg-gray-50'
                      }`}
                    >
                      <div className="flex items-center space-x-3 flex-1 min-w-0 pr-4">
                        <input
                          type="radio"
                          name="selected_cand"
                          checked={selectedCandidate?.id === cand.id}
                          onChange={() => handleSelectCandidate(cand)}
                          className="text-blue-600"
                        />
                        <div className="min-w-0 flex-1">
                          <div className="flex items-center space-x-2">
                            <span className="text-sm font-medium text-gray-900 truncate">
                              {cand.title}
                            </span>
                            {cand.is_latest && (
                              <span className="inline-flex items-center text-[10px] font-bold text-emerald-800 bg-emerald-100 px-2 py-0.5 rounded border border-emerald-300 uppercase tracking-wider">
                                Latest Edition
                              </span>
                            )}
                            {cand.is_historical && (
                              <span className="inline-flex items-center text-[10px] font-medium text-gray-600 bg-gray-100 px-1.5 py-0.5 rounded border border-gray-200">
                                Historical
                              </span>
                            )}
                          </div>
                          {cand.match_reason && (
                            <div className="text-xs text-indigo-700 font-medium mt-0.5">
                              {cand.match_reason}
                            </div>
                          )}
                          <div className="text-xs text-gray-500 flex flex-wrap items-center gap-x-2 gap-y-1 mt-1">
                            <span className="font-mono text-gray-700 bg-gray-100 px-1.5 py-0.5 rounded font-medium">{cand.format}</span>
                            {(cand.reporting_period || cand.publication_period) && (
                              <span className="font-medium text-purple-700 bg-purple-50 px-1.5 py-0.5 rounded border border-purple-200">
                                Period: {cand.reporting_period || cand.publication_period}
                              </span>
                            )}
                            <span className="text-gray-600 bg-slate-50 px-1.5 py-0.5 rounded border border-slate-200">
                              Upload: {cand.source_last_updated_at ? new Date(cand.source_last_updated_at).toLocaleDateString('en-GB', { day: '2-digit', month: 'short', year: 'numeric' }) : (cand.publication_date || 'Upload date unavailable')}
                            </span>
                            {cand.file_size ? <span>• {(cand.file_size / (1024 * 1024)).toFixed(2)} MB</span> : null}
                          </div>
                        </div>
                      </div>

                      <div className="flex items-center space-x-3 flex-shrink-0">
                        {/* Validation status badge */}
                        {cand.validation_status === 'VALID' ? (
                          <span className="inline-flex items-center text-xs font-medium text-green-700 bg-green-50 px-2 py-0.5 rounded border border-green-200">
                            <CheckCircle2 className="w-3.5 h-3.5 mr-1" /> Validated
                          </span>
                        ) : cand.validation_status === 'INVALID' ? (
                          <span className="inline-flex items-center text-xs font-medium text-red-700 bg-red-50 px-2 py-0.5 rounded border border-red-200">
                            <XCircle className="w-3.5 h-3.5 mr-1" /> Invalid
                          </span>
                        ) : (
                          <span className="text-xs text-gray-400">Ready</span>
                        )}

                        <span className="text-xs font-mono text-gray-500 font-semibold">
                          {(cand.confidence_score * 100).toFixed(0)}% match
                        </span>

                        <a
                          href={cand.document_url}
                          target="_blank"
                          rel="noreferrer"
                          onClick={(e) => e.stopPropagation()}
                          className="text-gray-400 hover:text-blue-600 p-1"
                          title="Open document in new tab"
                        >
                          <ExternalLink className="w-3.5 h-3.5" />
                        </a>
                      </div>
                    </div>
                  ))
                )}
              </div>
            </div>

            {/* Selected Candidate Artifact Info */}
            {selectedCandidate && (
              <div className="space-y-3">
                <div className="p-3 bg-gray-50 rounded-lg border border-gray-200 text-xs flex items-center justify-between">
                  <div className="flex items-center space-x-2 text-gray-700 truncate mr-3">
                    <FileText className="w-4 h-4 text-blue-600 flex-shrink-0" />
                    <span className="font-semibold flex-shrink-0">Selected Target:</span>
                    <span className="font-mono text-gray-800 truncate">{selectedCandidate.title}</span>
                    {selectedCandidate.sha256 && (
                      <span className="text-gray-500 font-mono flex-shrink-0">(SHA: {selectedCandidate.sha256.slice(0, 12)}...)</span>
                    )}
                  </div>
                  <div className="flex items-center space-x-2 flex-shrink-0">
                    {isValidatingCandidate ? (
                      <div className="flex items-center space-x-1 text-blue-600 font-medium">
                        <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        <span>Validating artifact...</span>
                      </div>
                    ) : selectedCandidate.validation_status === 'VALID' ? (
                      <span className="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-green-100 text-green-800 border border-green-200">
                        <CheckCircle2 className="w-3.5 h-3.5 mr-1" /> Validated
                      </span>
                    ) : (
                      <button
                        type="button"
                        data-testid="validate-candidate-btn"
                        onClick={() => handleValidateCandidate(selectedCandidate)}
                        className="px-2.5 py-1 text-xs font-semibold text-blue-700 bg-blue-50 border border-blue-200 hover:bg-blue-100 rounded transition"
                      >
                        Validate Candidate
                      </button>
                    )}
                  </div>
                </div>

                {/* Validated Candidate Baseline Banner */}
                {selectedCandidate.validation_status === 'VALID' && (
                  <div data-testid="candidate-validated-banner" className="p-3.5 bg-green-50 border border-green-200 rounded-lg space-y-2 text-xs text-green-900">
                    <div className="flex items-center justify-between">
                      <div className="flex items-center space-x-2">
                        <CheckCircle2 className="w-5 h-5 text-green-600 flex-shrink-0" />
                        <div>
                          <div className="font-semibold text-green-800">Candidate Document Successfully Validated</div>
                          <div className="text-green-700 mt-0.5">
                            Verified {selectedCandidate.format} document artifact
                            {selectedCandidate.file_size ? ` • ${(selectedCandidate.file_size / 1024).toFixed(1)} KB` : ''}
                            {selectedCandidate.reporting_period ? ` • Period: ${selectedCandidate.reporting_period}` : ''}.
                          </div>
                        </div>
                      </div>
                      <span className="px-2.5 py-1 rounded text-xs font-semibold bg-green-200 text-green-900 border border-green-300">
                        Baseline Ready
                      </span>
                    </div>
                    <div className="bg-white/80 p-2 rounded border border-green-200 font-mono text-[11px] text-green-950 break-all space-y-0.5">
                      <div>Document URL: {selectedCandidate.document_url}</div>
                      <div data-testid="onboard-full-sha256">
                        SHA-256: {selectedCandidate.sha256 || 'Verified'}
                      </div>
                      {workflowStage !== 'IDLE' && (
                        <div>Stage: {workflowStage}</div>
                      )}
                    </div>
                  </div>
                )}
              </div>
            )}

            {/* Proposed Monitoring Configuration Form */}
            {inspectData.status !== 'TARGET_PUBLICATION_NOT_FOUND' && inspectData.candidates.length > 0 && (
              <div className="border-t border-gray-200 pt-4">
                <h3 className="text-sm font-semibold text-gray-900 mb-3">
                  Proposed Monitoring Configuration (Auto-Generated)
                </h3>

                <div className="grid grid-cols-1 md:grid-cols-2 gap-4 text-sm">
                  <div>
                    <label className="block text-xs font-semibold text-gray-700 mb-1">
                      Table / Publication Name
                    </label>
                    <input
                      type="text"
                      value={configForm.table_name}
                      onChange={(e) => setConfigForm({ ...configForm, table_name: e.target.value })}
                      className="w-full px-3 py-1.5 border border-gray-300 rounded text-sm focus:ring-1 focus:ring-blue-500"
                    />
                  </div>

                  <div>
                    <label className="block text-xs font-semibold text-gray-700 mb-1">
                      Organization / Source Name
                    </label>
                    <input
                      type="text"
                      value={configForm.organization}
                      onChange={(e) => setConfigForm({ ...configForm, organization: e.target.value })}
                      className="w-full px-3 py-1.5 border border-gray-300 rounded text-sm focus:ring-1 focus:ring-blue-500"
                    />
                  </div>

                  <div>
                    <label className="block text-xs font-semibold text-gray-700 mb-1">
                      Monitoring Endpoint URL
                    </label>
                    <input
                      type="text"
                      value={configForm.monitoring_endpoint_url}
                      onChange={(e) => setConfigForm({ ...configForm, monitoring_endpoint_url: e.target.value })}
                      className="w-full px-3 py-1.5 border border-gray-300 rounded text-sm focus:ring-1 focus:ring-blue-500 font-mono text-xs"
                    />
                  </div>

                  <div>
                    <label className="block text-xs font-semibold text-gray-700 mb-1">
                      Assigned Identifier (Table Code)
                    </label>
                    <input
                      type="text"
                      value={configForm.table_number}
                      onChange={(e) => setConfigForm({ ...configForm, table_number: e.target.value })}
                      className="w-full px-3 py-1.5 border border-gray-300 rounded text-sm focus:ring-1 focus:ring-blue-500 font-mono text-xs"
                    />
                  </div>

                  <div>
                    <label className="block text-xs font-semibold text-gray-700 mb-1">
                      Schedule Frequency
                    </label>
                    <select
                      value={configForm.frequency}
                      onChange={(e) => setConfigForm({ ...configForm, frequency: e.target.value })}
                      className="w-full px-3 py-1.5 border border-gray-300 rounded text-sm focus:ring-1 focus:ring-blue-500"
                    >
                      <option value="DAILY">DAILY</option>
                      <option value="WEEKLY">WEEKLY</option>
                      <option value="MONTHLY">MONTHLY</option>
                      <option value="QUARTERLY">QUARTERLY</option>
                      <option value="ANNUAL">ANNUAL</option>
                    </select>
                  </div>

                  <div>
                    <label className="block text-xs font-semibold text-gray-700 mb-1">
                      Acquisition Mode
                    </label>
                    <input
                      type="text"
                      disabled
                      value="AUTO (Dynamic Multi-Method Fallback)"
                      className="w-full px-3 py-1.5 border border-gray-200 bg-gray-50 rounded text-sm text-gray-500 font-mono text-xs"
                    />
                  </div>
                </div>
              </div>
            )}

            {/* Diagnostics Accordion */}
            <div className="border border-gray-200 rounded-lg overflow-hidden">
              <button
                type="button"
                onClick={() => setShowDiagnostics(!showDiagnostics)}
                className="w-full px-4 py-2.5 bg-gray-50 text-left text-xs font-semibold text-gray-700 flex items-center justify-between hover:bg-gray-100"
              >
                <span>Discovery Execution Diagnostics ({inspectData.diagnostics.length} Stages)</span>
                {showDiagnostics ? <ChevronUp className="w-4 h-4" /> : <ChevronDown className="w-4 h-4" />}
              </button>

              {showDiagnostics && (
                <div className="p-3 bg-white divide-y divide-gray-100 text-xs">
                  {/* Summary Diagnostics Grid */}
                  <div className="grid grid-cols-2 md:grid-cols-6 gap-2 pb-3 mb-2 border-b border-gray-200 text-gray-600">
                    <div>
                      <span className="font-semibold block text-gray-800">Website URL:</span>
                      <span className="truncate block font-mono" title={inspectData.acquisition_diagnostics?.website_url || inspectData.canonical_url}>
                        {inspectData.acquisition_diagnostics?.website_url || inspectData.canonical_url}
                      </span>
                    </div>
                    <div>
                      <span className="font-semibold block text-gray-800">Classification:</span>
                      <span className="font-mono font-semibold text-slate-900" data-testid="final-classification-value">
                        {inspectData.final_classification || inspectData.acquisition_diagnostics?.final_classification || inspectData.status}
                      </span>
                    </div>
                    <div>
                      <span className="font-semibold block text-gray-800">Browser Session:</span>
                      <span className="font-mono block truncate">
                        {(inspectData.acquisition_diagnostics?.browser_session_status || interactiveStatus || inspectData.interactive_session_status || 'NONE')}{' '}
                        {(inspectData.acquisition_diagnostics?.browser_session_id || interactiveSessionId)
                          ? `(${(inspectData.acquisition_diagnostics?.browser_session_id || interactiveSessionId || '').slice(0, 8)})`
                          : ''}
                      </span>
                    </div>
                    <div>
                      <span className="font-semibold block text-gray-800">Acquisition Method:</span>
                      <span className="font-mono text-blue-700 font-medium">
                        {inspectData.acquisition_diagnostics?.successful_acquisition_method || inspectData.successful_acquisition_method || inspectData.acquisition_method || 'NONE'}
                      </span>
                      {(inspectData.acquisition_status || inspectData.acquisition_diagnostics?.acquisition_status) && (
                        <span
                          data-testid="acquisition-status-badge"
                          className="ml-1.5 inline-block px-1.5 py-0.5 rounded bg-indigo-50 text-indigo-800 border border-indigo-200 font-mono text-[10px]"
                        >
                          {inspectData.acquisition_status || inspectData.acquisition_diagnostics?.acquisition_status}
                        </span>
                      )}
                    </div>
                    <div>
                      <span className="font-semibold block text-gray-800">HTTP Status:</span>
                      <span className="font-mono">{inspectData.http_status ?? 200}</span>
                    </div>
                    <div>
                      <span className="font-semibold block text-gray-800">Manual Intervention:</span>
                      <span className={inspectData.manual_intervention_required ? 'text-amber-700 font-semibold' : 'text-emerald-700'}>
                        {inspectData.manual_intervention_required ? 'Required' : 'No'}
                      </span>
                    </div>
                  </div>

                  {(inspectData.certificate_error || inspectData.acquisition_diagnostics?.certificate_error) && (
                    <div className="py-2 bg-amber-50 px-2.5 rounded border border-amber-200 mb-2 space-y-1">
                      <span className="font-semibold text-amber-900 block">SSL/TLS Certificate Detail:</span>
                      <span className="font-mono text-[11px] text-amber-800 break-all block">
                        {inspectData.certificate_error || inspectData.acquisition_diagnostics?.certificate_error}
                      </span>
                    </div>
                  )}

                  {((inspectData.urls_403 && inspectData.urls_403.length > 0) ||
                    (inspectData.acquisition_diagnostics?.urls_403 && inspectData.acquisition_diagnostics.urls_403.length > 0)) && (
                    <div className="py-2 bg-red-50/70 px-2.5 rounded border border-red-200 mb-2 space-y-1">
                      <span className="font-semibold text-red-800 block">URLs Returning HTTP 403 (ACCESS_RESTRICTED):</span>
                      <ul className="list-disc pl-4 font-mono text-[11px] text-red-700">
                        {(inspectData.acquisition_diagnostics?.urls_403 || inspectData.urls_403 || []).map((u403, idx) => (
                          <li key={idx} className="truncate">{u403}</li>
                        ))}
                      </ul>
                    </div>
                  )}

                  {inspectData.diagnostics.map((d, i) => (
                    <div key={i} className="py-2 flex items-start justify-between">
                      <div>
                        <span className="font-mono font-semibold text-gray-800">{d.stage}</span>: {d.remarks}
                      </div>
                      <div className="flex items-center space-x-2 pl-4 flex-shrink-0">
                        <span
                          className={`font-semibold ${
                            d.status === 'SUCCESS'
                              ? 'text-green-600'
                              : d.status === 'FAILED'
                              ? 'text-red-600'
                              : 'text-gray-500'
                          }`}
                        >
                          {d.status}
                        </span>
                        <span className="text-gray-400 font-mono">{d.duration_ms}ms</span>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>

            {/* Actions */}
            <div className="flex justify-between items-center pt-3 border-t border-gray-200">
              <button
                type="button"
                onClick={() => setStep('input')}
                className="px-4 py-2 text-sm text-gray-700 hover:text-gray-900 font-medium"
              >
                ← Back to URL Input
              </button>

              <div className="flex space-x-3">
                <button
                  type="button"
                  onClick={handleClose}
                  className="px-4 py-2 text-sm text-gray-700 bg-gray-100 hover:bg-gray-200 rounded-lg font-medium"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={handleSave}
                  disabled={
                    isSaving ||
                    inspectData.status === 'ACCESS_DENIED' ||
                    inspectData.status === 'TARGET_PUBLICATION_NOT_FOUND' ||
                    inspectData.candidates.length === 0 ||
                    !selectedCandidate ||
                    (interactiveSessionId ? selectedCandidate.validation_status !== 'VALID' : false) ||
                    !configForm.table_name.trim()
                  }
                  className="px-5 py-2 text-sm text-white bg-blue-600 hover:bg-blue-700 disabled:opacity-50 disabled:cursor-not-allowed rounded-lg font-medium shadow-sm flex items-center space-x-2"
                >
                  {isSaving ? (
                    <>
                      <Loader2 className="w-4 h-4 animate-spin" />
                      <span>Saving & Enabling...</span>
                    </>
                  ) : (
                    <>
                      <CheckCircle2 className="w-4 h-4" />
                      <span>Save and Enable Monitoring</span>
                    </>
                  )}
                </button>
              </div>
            </div>
          </div>
        )}

        {/* STEP 3: Success Confirmation & Test Run */}
        {step === 'success' && (
          <div className="space-y-6 text-center py-4">
            <div className="w-12 h-12 bg-green-100 text-green-600 rounded-full flex items-center justify-center mx-auto">
              <CheckCircle2 className="w-7 h-7" />
            </div>

            <div>
              <h3 className="text-lg font-bold text-gray-900 mb-1">
                Publication Successfully Onboarded!
              </h3>
              <p className="text-sm text-gray-600">
                Table <span className="font-mono font-semibold">{savedTableNumber}</span> has been saved and configured
                for automated monitoring under access mode <span className="font-semibold text-blue-600">AUTO</span>.
              </p>
            </div>

            {/* Test Run Action Card */}
            <div className="p-5 bg-blue-50/70 border border-blue-200 rounded-xl text-left space-y-4">
              <div className="flex items-center justify-between">
                <div>
                  <h4 className="font-semibold text-sm text-blue-900">Run Immediate Test Monitoring</h4>
                  <p className="text-xs text-blue-700 mt-0.5">
                    Trigger an immediate verification check using the production monitoring engine.
                  </p>
                </div>
                <button
                  type="button"
                  onClick={handleTestRun}
                  disabled={isTesting}
                  className="px-4 py-2 bg-blue-600 hover:bg-blue-700 text-white text-xs font-semibold rounded-lg shadow-sm flex items-center space-x-1.5 disabled:opacity-50"
                >
                  {isTesting ? (
                    <>
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                      <span>Checking...</span>
                    </>
                  ) : (
                    <>
                      <Play className="w-3.5 h-3.5" />
                      <span>Run Test Check Now</span>
                    </>
                  )}
                </button>
              </div>

              {/* Test Run Output */}
              {testResult && (
                <div className="p-3 bg-white rounded-lg border border-blue-100 text-xs space-y-2">
                  <div className="flex items-center justify-between font-semibold">
                    <span className="flex items-center space-x-1 text-gray-900">
                      {testResult.success ? (
                        <CheckCircle2 className="w-4 h-4 text-green-600" />
                      ) : (
                        <AlertTriangle className="w-4 h-4 text-amber-600" />
                      )}
                      <span>Status: {testResult.status || 'DONE'}</span>
                    </span>
                    <span className="font-mono text-gray-500">{testResult.response_time_ms}ms</span>
                  </div>

                  {testResult.publication_title && (
                    <div className="text-gray-700">
                      <span className="font-semibold">Publication:</span> {testResult.publication_title}
                    </div>
                  )}

                  {testResult.hash_value && (
                    <div className="font-mono text-gray-500 truncate">
                      <span className="font-semibold">Baseline SHA-256:</span> {testResult.hash_value}
                    </div>
                  )}

                  {testResult.access_method_used && (
                    <div className="text-gray-600">
                      <span className="font-semibold">Acquisition Method:</span> {testResult.access_method_used}
                    </div>
                  )}

                  {testResult.remarks && (
                    <div className="text-gray-500 italic">
                      {testResult.remarks}
                    </div>
                  )}
                </div>
              )}
            </div>

            <div className="flex justify-center pt-2">
              <button
                type="button"
                onClick={handleClose}
                className="px-6 py-2 bg-gray-900 text-white rounded-lg text-sm font-medium hover:bg-black shadow-sm"
              >
                Done
              </button>
            </div>
          </div>
        )}
      </div>
    </Modal>
  );
};
