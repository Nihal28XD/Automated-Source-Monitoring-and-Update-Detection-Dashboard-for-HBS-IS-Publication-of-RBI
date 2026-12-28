import React, { useEffect, useState, useRef } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { Modal } from '../common/Modal';
import { CopyConfigDropdown } from './CopyConfigDropdown';
import { editSchema, type EditFormValues } from './editTableSchema';
import { tablesApi } from '../../api/tables';
import type { ApiVerificationResult, TableBrief, TableItem } from '../../types';
import { normalizePublicationType, PUBLICATION_TYPE_OPTIONS } from '../../utils/publicationType';
import { CheckCircle2, XCircle, ChevronDown, ChevronUp, Copy, Play, Globe } from 'lucide-react';

interface EditTableModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSuccess: () => void;
  onTriggerCopy?: (table: TableItem) => void;
  onConfigureSource?: (table: TableItem) => void;
  table: TableItem | null;
  briefTables?: TableBrief[];
}

export const EditTableModal: React.FC<EditTableModalProps> = ({
  isOpen,
  onClose,
  onSuccess,
  onTriggerCopy,
  onConfigureSource,
  table,
  briefTables,
}) => {
  let queryClient: any = null;
  try {
    queryClient = useQueryClient();
  } catch (_) {
    queryClient = null;
  }
  const [serverError, setServerError] = useState<string | null>(null);
  const [availableTables, setAvailableTables] = useState<TableBrief[]>(briefTables || []);
  const [showAdvancedOverrides, setShowAdvancedOverrides] = useState<boolean>(false);
  const [publicationType, setPublicationType] = useState<string>(() =>
    normalizePublicationType(table?.publication_type) || 'AUTO'
  );

  const lastInitializedTableNumber = useRef<string | null>(null);
  const wasOpen = useRef<boolean>(false);

  useEffect(() => {
    if (briefTables && briefTables.length > 0) {
      setAvailableTables(briefTables);
    } else if (isOpen) {
      tablesApi.getAllBrief().then(setAvailableTables).catch(() => {});
    }
  }, [briefTables, isOpen]);

  // Verification state
  const [showVerify, setShowVerify] = useState(false);
  const [verifyApiUrl, setVerifyApiUrl] = useState('');
  const [verifyParams, setVerifyParams] = useState('');
  const [isVerifying, setIsVerifying] = useState(false);
  const [verifyResult, setVerifyResult] = useState<ApiVerificationResult | null>(null);

  const {
    register,
    handleSubmit,
    setValue,
    watch,
    reset,
    formState: { errors, isSubmitting },
  } = useForm<EditFormValues>({
    resolver: zodResolver(editSchema),
  });

  const selectedFrequency = watch('frequency');

  useEffect(() => {
    if (!isOpen) {
      wasOpen.current = false;
      lastInitializedTableNumber.current = null;
      return;
    }

    if (table && (!wasOpen.current || lastInitializedTableNumber.current !== table.table_number)) {
      wasOpen.current = true;
      lastInitializedTableNumber.current = table.table_number;

      let strat: 'AUTO' | 'API' | 'SCRAPER' | 'PUBLICATION_LISTING' = 'AUTO';
      const rawMethod = String(table.access_method || 'AUTO');
      if (rawMethod === 'API') strat = 'API';
      else if (rawMethod === 'PUBLICATION_LISTING') strat = 'PUBLICATION_LISTING';
      else if (['HTML', 'PDF', 'Excel', 'EXCEL', 'CSV', 'JSON'].includes(rawMethod)) strat = 'SCRAPER';

      let pubParamsObj: Record<string, any> = {};
      try {
        if (table.publication_parameters) {
          pubParamsObj = JSON.parse(table.publication_parameters);
        }
      } catch (e) {}

      const normPubType = normalizePublicationType(table.publication_type);
      setPublicationType(normPubType);

      const isListing = normPubType === 'PUBLICATION_LISTING';

      reset({
        table_name: table.table_name || '',
        organization: table.organization || '',
        source_url: table.source_url || table.base_source_url || '',
        monitoring_endpoint_url: table.monitoring_endpoint_url || table.source_url || '',
        publication_heading: table.publication_heading || table.publication_name || '',
        publication_section: table.publication_section || '',
        publication_target: table.publication_target || '',
        publication_variant: table.publication_variant || '',
        publication_keywords: table.publication_keywords || '',
        publication_exclude_keywords: table.publication_exclude_keywords || '',
        acquisition_strategy: isListing ? 'PUBLICATION_LISTING' : strat,
        api_url: table.api_url || (table as any).official_api_endpoint || (table as any).api_endpoint || (table as any).api_base_url || '',
        api_parameters: table.api_parameters || '',
        publication_parameters: table.publication_parameters || '',
        target_type: isListing ? 'PUBLICATION_LISTING' : (normPubType === 'INTERACTIVE_DASHBOARD' ? 'DASHBOARD' : ((table.target_type as any) || 'AUTO')),
        publication_date_selector: pubParamsObj.publication_date_selector || pubParamsObj.publication_date?.selector || '',
        publication_date_format: pubParamsObj.publication_date_format || pubParamsObj.publication_date?.format || 'MMMM YYYY',
        uploaded_date_selector: pubParamsObj.uploaded_date_selector || pubParamsObj.uploaded_date?.selector || '',
        document_link_selector: pubParamsObj.document_link_selector || pubParamsObj.document?.selector || '',
        identity_strategy: pubParamsObj.identity_strategy || 'publication_date',
        retention: pubParamsObj.retention || 'KEEP_LATEST_ONLY',
        artifact_type: pubParamsObj.document?.type || pubParamsObj.artifact_type || 'PDF',
        publication_type: normPubType,
        frequency: (table.frequency as any) || 'DAILY',
        expected_release_month: table.expected_release_month || 0,
        expected_release_day: table.expected_release_day || 0,
        preferred_language: table.preferred_language || 'English',
        language_handling: table.language_handling || 'AUTO',
        active: table.active,
      });

      const tableApiUrl = table.api_url || (table as any).official_api_endpoint || (table as any).api_endpoint || (table as any).api_base_url || '';
      setVerifyApiUrl(isListing ? (table.monitoring_endpoint_url || table.source_url || '') : tableApiUrl);
      setVerifyParams(table.api_parameters || '');
      setVerifyResult(null);
      setServerError(null);
    }
  }, [table, isOpen, reset]);

  if (!table) return null;

  // Handle copying configuration from existing table into form state (NO AUTO-SAVE)
  const handleCopyConfig = (sourceConfig: Record<string, any>, selectedFields: Record<string, boolean>) => {
    // Blank-Value Rule:
    // If selected, populated source value is set; if empty/null in source, destination is set to "".
    // Unselected fields are never touched.
    // Table identity (table_name, table_number) is NEVER modified.

    if (selectedFields.source_url) {
      setValue('source_url', sourceConfig.website_url || sourceConfig.source_url || '', { shouldDirty: true });
    }
    if (selectedFields.monitoring_endpoint_url) {
      setValue('monitoring_endpoint_url', sourceConfig.monitoring_endpoint_url || '', { shouldDirty: true });
    }
    if (selectedFields.organization) {
      setValue('organization', sourceConfig.organization || '', { shouldDirty: true });
    }
    if (selectedFields.publication_heading) {
      const headingVal = sourceConfig.publication_heading || sourceConfig.publication_name || '';
      setValue('publication_heading', headingVal, { shouldDirty: true });
    }
    if (selectedFields.publication_section) {
      setValue('publication_section', sourceConfig.publication_section || '', { shouldDirty: true });
    }
    if (selectedFields.publication_target) {
      setValue('publication_target', sourceConfig.publication_target || sourceConfig.publication_title || '', { shouldDirty: true });
    }
    if (selectedFields.publication_variant) {
      setValue('publication_variant', sourceConfig.publication_variant || '', { shouldDirty: true });
    }
    if (selectedFields.publication_keywords) {
      setValue('publication_keywords', sourceConfig.publication_keywords || '', { shouldDirty: true });
    }
    if (selectedFields.publication_exclude_keywords) {
      setValue('publication_exclude_keywords', sourceConfig.publication_exclude_keywords || '', { shouldDirty: true });
    }
    if (selectedFields.api_url) {
      const urlVal = sourceConfig.api_url || sourceConfig.official_api_endpoint || sourceConfig.api_endpoint || sourceConfig.api_base_url || '';
      setValue('api_url', urlVal, { shouldDirty: true });
      setVerifyApiUrl(urlVal);
    }
    if (selectedFields.api_parameters) {
      const paramsVal = sourceConfig.api_parameters || '';
      setValue('api_parameters', paramsVal, { shouldDirty: true });
      setVerifyParams(paramsVal);
    }
    if (selectedFields.publication_parameters) {
      const pubParamsVal = sourceConfig.publication_parameters || '';
      setValue('publication_parameters', pubParamsVal, { shouldDirty: true });
      try {
        if (pubParamsVal) {
          const parsed = JSON.parse(pubParamsVal);
          setValue('publication_date_selector', parsed.publication_date_selector || parsed.publication_date?.selector || '', { shouldDirty: true });
          setValue('publication_date_format', parsed.publication_date_format || parsed.publication_date?.format || 'MMMM YYYY', { shouldDirty: true });
          setValue('uploaded_date_selector', parsed.uploaded_date_selector || parsed.uploaded_date?.selector || '', { shouldDirty: true });
          setValue('document_link_selector', parsed.document_link_selector || parsed.document?.selector || '', { shouldDirty: true });
          setValue('identity_strategy', parsed.identity_strategy || 'publication_date', { shouldDirty: true });
          setValue('retention', parsed.retention || 'KEEP_LATEST_ONLY', { shouldDirty: true });
          setValue('artifact_type', parsed.document?.type || parsed.artifact_type || 'PDF', { shouldDirty: true });
        }
      } catch (e) {}
    }
    if (selectedFields.access_method) {
      const rawMethod = String(sourceConfig.access_method || 'AUTO');
      let strat: 'AUTO' | 'API' | 'SCRAPER' | 'PUBLICATION_LISTING' = 'AUTO';
      if (rawMethod === 'API') strat = 'API';
      else if (rawMethod === 'PUBLICATION_LISTING') strat = 'PUBLICATION_LISTING';
      else if (['HTML', 'PDF', 'Excel', 'CSV', 'JSON', 'SCRAPER'].includes(rawMethod)) strat = 'SCRAPER';
      setValue('acquisition_strategy', strat, { shouldDirty: true });
    }
    if (selectedFields.preferred_language) {
      setValue('preferred_language', sourceConfig.preferred_language || 'English', { shouldDirty: true });
    }
    if (selectedFields.language_handling) {
      setValue('language_handling', sourceConfig.language_handling || 'AUTO', { shouldDirty: true });
    }
    if (selectedFields.publication_type) {
      const normType = normalizePublicationType(sourceConfig.publication_type);
      setPublicationType(normType);
      setValue('publication_type', normType as any, { shouldDirty: true });
      if (normType === 'PUBLICATION_LISTING') {
        setValue('target_type', 'PUBLICATION_LISTING', { shouldDirty: true });
      } else if (normType === 'INTERACTIVE_DASHBOARD') {
        setValue('target_type', 'DASHBOARD', { shouldDirty: true });
      }
    }
  };

  const handleRunVerification = async () => {
    const isPubListing = publicationType === 'PUBLICATION_LISTING';
    const testUrl = (isPubListing ? (watch('monitoring_endpoint_url') || watch('source_url') || verifyApiUrl) : verifyApiUrl).trim();

    if (!testUrl) {
      alert(isPubListing ? 'Please enter a Monitoring Endpoint or Source URL to test.' : 'Please enter an Official API Endpoint URL to test.');
      return;
    }

    const startTime = Date.now();
    try {
      setIsVerifying(true);
      setVerifyResult(null);

      let pubParamsPayload = watch('publication_parameters') || '';
      if (!pubParamsPayload && (watch('publication_date_selector') || watch('uploaded_date_selector') || watch('document_link_selector') || watch('retention') || watch('artifact_type'))) {
        pubParamsPayload = JSON.stringify({
          target_type: "publication_listing",
          publication_date: {
            mode: "latest",
            format: watch('publication_date_format') || "MMMM YYYY",
            selector: watch('publication_date_selector') || undefined,
          },
          uploaded_date: {
            enabled: true,
            selector: watch('uploaded_date_selector') || undefined,
          },
          document: {
            required: true,
            selector: watch('document_link_selector') || undefined,
            type: watch('artifact_type') || "PDF",
          },
          identity_strategy: watch('identity_strategy') || "publication_date",
          retention: watch('retention') || "KEEP_LATEST_ONLY",
          artifact_hash: true,
        });
      }

      if (isPubListing) {
        const res = await tablesApi.verifyTarget({
          target_url: testUrl,
          target_type: 'PUBLICATION_LISTING',
          publication_parameters: pubParamsPayload || undefined,
          publication_target: watch('publication_target'),
          publication_section: watch('publication_section'),
          publication_variant: watch('publication_variant'),
          publication_keywords: watch('publication_keywords'),
          publication_exclude_keywords: watch('publication_exclude_keywords'),
          table_name: table.table_name,
          table_number: table.table_number,
          organization: table.organization,
          preferred_language: watch('preferred_language') || 'English',
          language_handling: watch('language_handling') || 'AUTO',
        });
        setVerifyResult(res);
      } else {
        const res = await tablesApi.verifyApiEndpoint({
          api_url: testUrl,
          publication_target: watch('publication_target'),
          publication_section: watch('publication_section'),
          publication_variant: watch('publication_variant'),
          publication_keywords: watch('publication_keywords'),
          publication_exclude_keywords: watch('publication_exclude_keywords'),
          table_name: table.table_name,
          organization: table.organization,
          api_parameters: verifyParams.trim() || undefined,
          preferred_language: watch('preferred_language') || 'English',
          language_handling: watch('language_handling') || 'AUTO',
        });
        setVerifyResult(res);
      }
    } catch (err: any) {
      const elapsed = Math.max(1, Date.now() - startTime);
      let errorMessage = err.message || 'Verification failed';
      const statusCode = err.status && err.status > 0 ? err.status : undefined;

      if (
        !statusCode ||
        errorMessage === 'Failed to fetch' ||
        errorMessage === 'Network connection failed' ||
        errorMessage === 'Unable to connect to monitoring backend'
      ) {
        errorMessage = 'Unable to connect to monitoring backend (network error or server unreachable)';
      } else if (statusCode === 400) {
        const rawMsg = err.message || 'Invalid target URL or parameters';
        errorMessage = rawMsg.startsWith('API Verification Failed:') ? rawMsg : `API Verification Failed: ${rawMsg}`;
      } else if (statusCode === 401 || statusCode === 403) {
        errorMessage = `Authentication error (${statusCode}): ${err.message}`;
      } else if (statusCode === 404) {
        errorMessage = `Backend verification endpoint not found (404)`;
      } else if (statusCode >= 500) {
        errorMessage = `Backend server error (${statusCode}): ${err.message}`;
      }

      setVerifyResult({
        success: false,
        error: errorMessage,
        http_status: statusCode,
        response_time_ms: elapsed,
        records_found: 0,
        accepted_candidates_count: 0,
        status: 'FAILED',
      });
    } finally {
      setIsVerifying(false);
    }
  };

  const onSubmit = async (data: EditFormValues) => {
    setServerError(null);
    try {
      const selectedPubType = normalizePublicationType(publicationType || data.publication_type);

      let targetTypePayload: 'AUTO' | 'DOCUMENT' | 'API' | 'DASHBOARD' | 'PUBLICATION_LISTING' = 'AUTO';
      let accessMethodPayload: string = data.acquisition_strategy;

      let pubParamsPayload = '';
      if (selectedPubType === 'PUBLICATION_LISTING') {
        targetTypePayload = 'PUBLICATION_LISTING';
        accessMethodPayload = 'PUBLICATION_LISTING';
        pubParamsPayload = data.publication_parameters || '';
        if (!pubParamsPayload && (data.publication_date_selector || data.uploaded_date_selector || data.document_link_selector || data.retention || data.artifact_type)) {
          pubParamsPayload = JSON.stringify({
            target_type: "publication_listing",
            publication_date: {
              mode: "latest",
              format: data.publication_date_format || "MMMM YYYY",
              selector: data.publication_date_selector || undefined,
            },
            uploaded_date: {
              enabled: true,
              selector: data.uploaded_date_selector || undefined,
            },
            document: {
              required: true,
              selector: data.document_link_selector || undefined,
              type: data.artifact_type || "PDF",
            },
            identity_strategy: data.identity_strategy || "publication_date",
            retention: data.retention || "KEEP_LATEST_ONLY",
            artifact_hash: true,
          });
        }
      } else if (selectedPubType === 'INTERACTIVE_DASHBOARD') {
        targetTypePayload = 'DASHBOARD';
        accessMethodPayload = data.acquisition_strategy;
      } else if (data.acquisition_strategy === 'API') {
        targetTypePayload = 'API';
        accessMethodPayload = 'API';
      } else if (data.acquisition_strategy === 'AUTO') {
        targetTypePayload = 'AUTO';
        accessMethodPayload = 'AUTO';
      } else {
        targetTypePayload = 'DOCUMENT';
        accessMethodPayload = data.acquisition_strategy;
      }

      const cleanApi = data.api_url?.trim() || '';
      const updateRes = await tablesApi.updateTable(table.table_number, {
        table_name: data.table_name.trim(),
        organization: data.organization.trim(),
        source_url: data.source_url.trim(),
        monitoring_endpoint_url: data.monitoring_endpoint_url?.trim() || '',
        publication_heading: data.publication_heading?.trim() || '',
        publication_name: data.publication_heading?.trim() || '',
        publication_target: data.publication_target?.trim() || '',
        publication_section: data.publication_section?.trim() || '',
        publication_variant: data.publication_variant?.trim() || '',
        publication_keywords: data.publication_keywords?.trim() || '',
        publication_exclude_keywords: data.publication_exclude_keywords?.trim() || '',
        preferred_language: data.preferred_language || 'English',
        language_handling: data.language_handling || 'AUTO',
        api_url: cleanApi,
        api_endpoint: cleanApi,
        official_api_endpoint: cleanApi,
        api_parameters: data.api_parameters?.trim() || '',
        publication_parameters: selectedPubType === 'PUBLICATION_LISTING' ? (pubParamsPayload || undefined) : '',
        target_type: targetTypePayload,
        access_method: accessMethodPayload,
        publication_type: selectedPubType,
        frequency: data.frequency,
        expected_release_month: data.expected_release_month || 0,
        expected_release_day: data.expected_release_day || 0,
        active: data.active,
      });

      if (updateRes && updateRes.publication_type) {
        setPublicationType(normalizePublicationType(updateRes.publication_type));
      }

      if (queryClient) {
        await queryClient.invalidateQueries({ queryKey: ['tables'] });
        await queryClient.invalidateQueries({ queryKey: ['table'] });
        await queryClient.invalidateQueries({ queryKey: ['dashboard'] });
      }

      onSuccess();
      onClose();
    } catch (err: any) {
      setServerError(err.message || 'Failed to update table');
    }
  };

  return (
    <Modal
      isOpen={isOpen}
      onClose={onClose}
      title={`✏️ Edit Table ${table.table_number}`}
      subtitle={`Organization: ${table.organization} | Table: ${table.table_name}`}
      maxWidth="4xl"
    >
      {serverError && (
        <div className="rounded-lg border border-red-200 bg-red-50 p-3 text-xs text-red-700 font-semibold mb-4">
          ⚠️ {serverError}
        </div>
      )}

      <form onSubmit={handleSubmit(onSubmit)} className="space-y-4">
        {/* Configure Source with Universal Onboarding */}
        {onConfigureSource && table && (
          <div className="bg-indigo-50 border border-indigo-200 rounded-lg p-3 flex items-center justify-between">
            <div>
              <div className="text-xs font-semibold text-indigo-950">Universal Publication Onboarding</div>
              <div className="text-[11px] text-indigo-700">Inspect the portal URL, discover editions, or run an interactive browser session for this table.</div>
            </div>
            <button
              type="button"
              onClick={() => {
                onClose();
                onConfigureSource(table);
              }}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-semibold rounded-md bg-indigo-600 text-white hover:bg-indigo-700 shadow-sm transition"
            >
              <Globe className="w-3.5 h-3.5" />
              Configure Source
            </button>
          </div>
        )}

        {/* Copy Configuration From Existing Table */}
        <CopyConfigDropdown
          tables={availableTables}
          currentTableNumber={table.table_number}
          onCopyConfig={handleCopyConfig}
        />

        <div className="grid grid-cols-1 md:grid-cols-2 gap-5">
          {/* Column 1 */}
          <div className="space-y-3.5">
            <div>
              <label className="block text-xs font-bold text-slate-800 mb-1">Table Name</label>
              <input
                type="text"
                {...register('table_name')}
                className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 focus:border-blue-500 focus:outline-none"
              />
              {errors.table_name && <p className="text-[11px] text-red-500 mt-0.5">{errors.table_name.message}</p>}
            </div>

            <div>
              <label className="block text-xs font-bold text-slate-800 mb-1">Organization</label>
              <input
                type="text"
                {...register('organization')}
                className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 focus:border-blue-500 focus:outline-none"
              />
            </div>

            <div>
              <label className="block text-xs font-bold text-slate-800 mb-1">Source URL (Reference)</label>
              <input
                type="text"
                {...register('source_url')}
                className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 focus:border-blue-500 focus:outline-none"
              />
            </div>

            <div>
              <label className="block text-xs font-bold text-slate-800 mb-1">Exact Monitoring Endpoint</label>
              <input
                type="text"
                {...register('monitoring_endpoint_url')}
                className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 focus:border-blue-500 focus:outline-none"
              />
            </div>

            <div>
              <label className="block text-xs font-bold text-slate-800 mb-1">Acquisition Strategy</label>
              <select
                {...register('acquisition_strategy')}
                className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 focus:border-blue-500 focus:outline-none bg-white"
              >
                <option value="AUTO">AUTO — API First → Scraper Fallback</option>
                <option value="API">API ONLY</option>
                <option value="SCRAPER">SCRAPER ONLY</option>
              </select>
            </div>

            <div>
              <label className="block text-xs font-bold text-slate-800 mb-1">Official API Endpoint</label>
              <input
                type="text"
                placeholder="https://api..."
                {...register('api_url')}
                className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 focus:border-blue-500 focus:outline-none"
              />
              <p className="text-[10px] text-slate-400 mt-0.5">Primary acquisition method. Table-scoped API endpoint is authoritative.</p>
            </div>

            <div>
              <label className="block text-xs font-bold text-slate-800 mb-1">API Parameters (Optional)</label>
              <input
                type="text"
                {...register('api_parameters')}
                className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 font-mono"
              />
            </div>

            <div className="p-3 bg-slate-50 border border-slate-200 rounded-lg text-[11px] space-y-1 text-slate-600">
              <div>
                ⚡ <strong>API Status:</strong> <code>{table.api_status || 'NOT CONFIGURED'}</code> · 📥{' '}
                <strong>Last Acquisition:</strong> <code>{table.last_acquisition || '—'}</code>
              </div>
              <div>
                🔑 <strong>Current Hash:</strong> <code className="font-mono">{table.current_hash || '—'}</code>
              </div>
              <div>
                📅 <strong>Last Checked:</strong> {table.last_checked} · <strong>Next Check:</strong> {table.next_check}
              </div>
            </div>
          </div>

          {/* Column 2 */}
          <div className="space-y-3.5">
            <div>
              <label className="block text-xs font-bold text-slate-800 mb-1">Publication Heading</label>
              <input
                type="text"
                placeholder="e.g. Chapter / Heading title"
                {...register('publication_heading')}
                className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 focus:border-blue-500 focus:outline-none"
              />
            </div>

            <div>
              <label className="block text-xs font-bold text-slate-800 mb-1">Publication Section</label>
              <input
                type="text"
                placeholder="e.g. Section on the page"
                {...register('publication_section')}
                className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 focus:border-blue-500 focus:outline-none"
              />
            </div>

            <div>
              <label className="block text-xs font-bold text-slate-800 mb-1">Publication Target</label>
              <input
                type="text"
                {...register('publication_target')}
                className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 focus:border-blue-500 focus:outline-none"
              />
            </div>

            <div>
              <label className="block text-xs font-bold text-slate-800 mb-1">Publication Variant (Optional)</label>
              <input
                type="text"
                {...register('publication_variant')}
                className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 focus:border-blue-500 focus:outline-none"
              />
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="block text-xs font-bold text-slate-800 mb-1">Preferred Language</label>
                <select
                  {...register('preferred_language')}
                  className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 bg-white"
                >
                  <option value="English">English</option>
                </select>
                <p className="text-[10px] text-slate-400 mt-0.5">Enforce English-First acquisition.</p>
              </div>
              <div>
                <label className="block text-xs font-bold text-slate-800 mb-1">Language Handling</label>
                <select
                  {...register('language_handling')}
                  className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 bg-white"
                >
                  <option value="AUTO">AUTO (Automatic English Switch)</option>
                  <option value="MANUAL">MANUAL</option>
                </select>
                <p className="text-[10px] text-slate-400 mt-0.5">Detect & switch non-English pages.</p>
              </div>
            </div>

            <div>
              <label className="block text-xs font-bold text-slate-800 mb-1">Publication Keywords (Optional)</label>
              <input
                type="text"
                {...register('publication_keywords')}
                className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 focus:border-blue-500 focus:outline-none"
              />
            </div>

            <div>
              <label className="block text-xs font-bold text-slate-800 mb-1">Exclude Keywords (Optional)</label>
              <input
                type="text"
                {...register('publication_exclude_keywords')}
                className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 focus:border-blue-500 focus:outline-none"
              />
            </div>

            <div>
              <label className="block text-xs font-bold text-slate-800 mb-1">Frequency</label>
              <select
                {...register('frequency')}
                className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 bg-white"
              >
                <option value="DAILY">DAILY</option>
                <option value="WEEKLY">WEEKLY</option>
                <option value="MONTHLY">MONTHLY</option>
                <option value="IRREGULAR">IRREGULAR</option>
              </select>
            </div>

            {/* Optional Advanced Troubleshooting & Overrides Section */}
            <div className="rounded-lg border border-slate-200 bg-slate-50/70 p-3">
              <button
                type="button"
                onClick={() => setShowAdvancedOverrides(!showAdvancedOverrides)}
                className="flex items-center justify-between w-full text-xs font-semibold text-slate-700 hover:text-slate-900"
              >
                <span className="flex items-center gap-1.5">
                  <span>⚙️ Advanced Troubleshooting & Overrides</span>
                  <span className="text-[10px] font-normal text-slate-500">
                    {publicationType === 'AUTO' ? '(Auto-detection active)' : `(${publicationType} forced)`}
                  </span>
                </span>
                {showAdvancedOverrides ? <ChevronUp className="w-4 h-4" /> : <ChevronDown className="w-4 h-4" />}
              </button>
              {showAdvancedOverrides && (
                <div className="mt-2.5 pt-2 border-t border-slate-200/80 space-y-2.5">
                  <p className="text-[11px] text-slate-600">
                    Website publication type is automatically detected (HTML, REST API, or Playwright browser rendering).
                    Manual override is optional and only recommended for troubleshooting.
                  </p>
                  <div>
                    <label className="block text-xs font-bold text-slate-800 mb-1">Publication Type Override</label>
                    <select
                      id="publication_type"
                      value={publicationType}
                      onChange={(e) => {
                        const val = normalizePublicationType(e.target.value);
                        setPublicationType(val);
                        setValue('publication_type', val as any, { shouldDirty: true });
                      }}
                      className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-xs text-slate-900 bg-white"
                    >
                      {PUBLICATION_TYPE_OPTIONS.map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>
              )}
            </div>

            {publicationType === 'PUBLICATION_LISTING' && (
              <div className="rounded-lg border border-blue-200 bg-blue-50/50 p-3.5 space-y-3">
                <div className="flex items-center justify-between">
                  <h4 className="text-xs font-bold text-blue-900 flex items-center gap-1.5">
                    <span>📅 Publication Listing Configuration (Month + Year)</span>
                  </h4>
                  <span className="text-[10px] font-semibold text-blue-700 bg-blue-100 px-2 py-0.5 rounded">
                    Target: PUBLICATION_LISTING
                  </span>
                </div>
                <p className="text-[11px] text-blue-800">
                  Latest publication is determined dynamically from the publication month/year. No month/year needs to be hardcoded.
                </p>

                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                  <div>
                    <label className="block text-[11px] font-bold text-slate-800 mb-1">Publication Date Selector</label>
                    <input
                      type="text"
                      {...register('publication_date_selector')}
                      placeholder="e.g. td:nth-child(1), .pub-date"
                      className="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900"
                    />
                  </div>

                  <div>
                    <label className="block text-[11px] font-bold text-slate-800 mb-1">Publication Date Format</label>
                    <input
                      type="text"
                      {...register('publication_date_format')}
                      defaultValue="MMMM YYYY"
                      placeholder="MMMM YYYY"
                      className="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900"
                    />
                  </div>

                  <div>
                    <label className="block text-[11px] font-bold text-slate-800 mb-1">Uploaded Date Selector</label>
                    <input
                      type="text"
                      {...register('uploaded_date_selector')}
                      placeholder="e.g. td:nth-child(2), .upload-date"
                      className="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900"
                    />
                  </div>

                  <div>
                    <label className="block text-[11px] font-bold text-slate-800 mb-1">Document Link Selector</label>
                    <input
                      type="text"
                      {...register('document_link_selector')}
                      placeholder="e.g. td:nth-child(3) a, a[href$='.pdf']"
                      className="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900"
                    />
                  </div>

                  <div>
                    <label className="block text-[11px] font-bold text-slate-800 mb-1">Latest Publication</label>
                    <input
                      type="text"
                      disabled
                      value="Automatically detect latest month/year"
                      className="w-full rounded-md border border-slate-200 bg-slate-100 px-2.5 py-1.5 text-xs text-slate-600 italic cursor-not-allowed"
                    />
                  </div>

                  <div>
                    <label className="block text-[11px] font-bold text-slate-800 mb-1">Identity Strategy</label>
                    <select
                      {...register('identity_strategy')}
                      className="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900"
                    >
                      <option value="publication_date">Publication Date (Normalized Period)</option>
                      <option value="uploaded_date">Uploaded Date</option>
                    </select>
                  </div>

                  <div>
                    <label className="block text-[11px] font-bold text-slate-800 mb-1">Retention Strategy</label>
                    <select
                      {...register('retention')}
                      className="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900"
                    >
                      <option value="KEEP_LATEST_ONLY">Keep Latest Only (Atomic Replacement)</option>
                    </select>
                  </div>

                  <div>
                    <label className="block text-[11px] font-bold text-slate-800 mb-1">Artifact Type</label>
                    <select
                      {...register('artifact_type')}
                      className="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900"
                    >
                      <option value="PDF">PDF Document (*.pdf)</option>
                      <option value="Excel">Excel Spreadsheet (*.xlsx, *.xls)</option>
                      <option value="CSV">CSV (*.csv)</option>
                    </select>
                  </div>
                </div>
              </div>
            )}

            {selectedFrequency === 'IRREGULAR' && (
              <div className="grid grid-cols-2 gap-3 p-2.5 rounded bg-slate-50 border border-slate-200">
                <div>
                  <label className="block text-xs font-bold text-slate-800 mb-1">Expected Month (1-12) *</label>
                  <input
                    type="number"
                    min={1}
                    max={12}
                    {...register('expected_release_month')}
                    className="w-full rounded-md border border-slate-300 px-2 py-1 text-xs text-slate-900"
                  />
                </div>
                <div>
                  <label className="block text-xs font-bold text-slate-800 mb-1">Expected Day (1-31) *</label>
                  <input
                    type="number"
                    min={1}
                    max={31}
                    {...register('expected_release_day')}
                    className="w-full rounded-md border border-slate-300 px-2 py-1 text-xs text-slate-900"
                  />
                </div>
              </div>
            )}

            <div className="pt-2">
              <label className="inline-flex items-center gap-2 text-xs font-semibold text-slate-800 cursor-pointer">
                <input
                  type="checkbox"
                  {...register('active')}
                  className="rounded border-slate-300 text-blue-600 focus:ring-blue-500"
                />
                <span>Active in Monitoring Schedule</span>
              </label>
            </div>
          </div>
        </div>

        {/* Copy Configuration Shortcut Button */}
        <div className="flex items-center justify-between border-t border-slate-200 pt-3 text-xs">
          <span className="text-slate-500">Need to reuse this table's configuration across other tables?</span>
          <button
            type="button"
            onClick={() => onTriggerCopy && onTriggerCopy(table)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50 transition"
          >
            <Copy className="h-3.5 w-3.5" />
            📋 Copy Configuration to Other Tables
          </button>
        </div>

        {/* Dry-run Target Verification Section */}
        <div className="rounded-lg border border-slate-200 bg-slate-50 overflow-hidden">
          <button
            type="button"
            onClick={() => setShowVerify(!showVerify)}
            className="w-full flex items-center justify-between px-4 py-3 text-xs font-bold text-slate-800 hover:bg-slate-100/70 transition"
          >
            <span className="flex items-center gap-1.5">
              ⚡ Verify {publicationType === 'PUBLICATION_LISTING' ? 'Publication Listing Target' : 'Official API Endpoint'} (Dry Run Test)
            </span>
            {showVerify ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
          </button>

          {showVerify && (
            <div className="p-4 border-t border-slate-200 bg-white space-y-3 text-xs">
              <p className="text-slate-500 text-[11px]">
                Perform an immediate read-only test of the {publicationType === 'PUBLICATION_LISTING' ? 'target endpoint' : 'official API endpoint'} to verify discovery, period parsing, and document download. <strong>Does not modify baseline or database history.</strong>
              </p>

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label className="block text-[11px] font-semibold text-slate-600 mb-1">
                    {publicationType === 'PUBLICATION_LISTING' ? 'Listing URL to Verify' : 'API URL to Verify'}
                  </label>
                  <input
                    type="text"
                    value={verifyApiUrl}
                    onChange={(e) => setVerifyApiUrl(e.target.value)}
                    placeholder="https://..."
                    className="w-full rounded border border-slate-300 px-2.5 py-1 text-xs"
                  />
                </div>
                <div>
                  <label className="block text-[11px] font-semibold text-slate-600 mb-1">
                    {publicationType === 'PUBLICATION_LISTING' ? 'Parameters / Selectors (Optional JSON)' : 'API Parameters (Optional)'}
                  </label>
                  <input
                    type="text"
                    value={verifyParams}
                    onChange={(e) => setVerifyParams(e.target.value)}
                    placeholder={publicationType === 'PUBLICATION_LISTING' ? '{"identity_strategy": "publication_date"}' : 'sk=SRSB&include_resources=true'}
                    className="w-full rounded border border-slate-300 px-2.5 py-1 text-xs font-mono"
                  />
                </div>
              </div>

              <button
                type="button"
                onClick={handleRunVerification}
                disabled={isVerifying}
                className="inline-flex items-center gap-1.5 rounded bg-blue-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-blue-700 disabled:opacity-50 transition shadow-sm"
              >
                <Play className={`h-3 w-3 ${isVerifying ? 'animate-spin' : ''}`} />
                {isVerifying ? 'Verifying API Endpoint...' : 'Run API Verification'}
              </button>

              {/* Verification Outcome */}
              {verifyResult && (
                <div
                  className={`p-3.5 rounded-lg border text-xs space-y-2.5 ${
                    verifyResult.success
                      ? 'bg-emerald-50/80 border-emerald-300 text-emerald-950'
                      : 'bg-red-50/80 border-red-300 text-red-950'
                  }`}
                >
                  <div className="font-bold flex items-center justify-between">
                    <div className="flex items-center gap-1.5">
                      {verifyResult.success ? (
                        <CheckCircle2 className="h-4 w-4 text-emerald-600 flex-shrink-0" />
                      ) : (
                        <XCircle className="h-4 w-4 text-red-600 flex-shrink-0" />
                      )}
                      <span>
                        {publicationType === 'PUBLICATION_LISTING'
                          ? `Target Verification: ${verifyResult.success ? 'SUCCESS' : 'FAILED'}`
                          : `API Connection: ${verifyResult.success ? 'SUCCESS' : 'FAILED'} | Validation: ${verifyResult.success ? 'SUCCESS' : 'FAILED'} (Status: ${verifyResult.status || (verifyResult.success ? 'VERIFIED' : 'FAILED')})`}
                      </span>
                    </div>
                    <span
                      className={`px-2 py-0.5 rounded text-[10px] font-bold uppercase tracking-wider ${
                        verifyResult.status === 'VERIFIED'
                          ? 'bg-emerald-200 text-emerald-800'
                          : 'bg-red-200 text-red-800'
                      }`}
                    >
                      {verifyResult.status || (verifyResult.success ? 'VERIFIED' : 'FAILED')}
                    </span>
                  </div>

                  {(verifyResult.error || verifyResult.error_detail) && (
                    <div className="p-2 rounded bg-red-100/70 border border-red-200 text-red-800 text-[11px] font-mono">
                      {verifyResult.error || verifyResult.error_detail}
                    </div>
                  )}

                  {/* Language Resolution Details */}
                  {verifyResult.language_status && (
                    <div className="flex items-center gap-2 p-2 rounded bg-white/70 border border-slate-200 text-[11px]">
                      <span>Language Resolution:</span>
                      <span className={`px-2 py-0.5 rounded text-[10px] font-bold ${verifyResult.language_status === 'ENGLISH' ? 'bg-emerald-100 text-emerald-800' : 'bg-red-100 text-red-800'}`}>
                        {verifyResult.language_status === 'ENGLISH' ? 'English (Verified ✓)' : 'LANGUAGE_SWITCH_FAILED ✗'}
                      </span>
                      {verifyResult.detected_language && (
                        <span className="text-slate-500">Detected: <strong>{verifyResult.detected_language}</strong></span>
                      )}
                    </div>
                  )}

                  {/* Section Discovery Details */}
                  {verifyResult.section && (
                    <div className="grid grid-cols-1 sm:grid-cols-3 gap-2 p-2 rounded bg-white/70 border border-slate-200 text-[11px]">
                      <div>
                        Configured Section: <strong className="text-slate-900">{verifyResult.section}</strong>
                      </div>
                      <div>
                        Section Found:{' '}
                        <strong className={verifyResult.section_found ? 'text-emerald-700' : 'text-red-700'}>
                          {verifyResult.section_found ? 'YES ✓' : 'NO ✗'}
                        </strong>
                      </div>
                      <div>
                        Discovered Sections: <strong className="text-slate-900">{verifyResult.discovered_sections_count ?? 0}</strong>
                      </div>
                    </div>
                  )}

                  <div className="grid grid-cols-2 sm:grid-cols-5 gap-2 text-[11px]">
                    <div>HTTP Status: <strong>{verifyResult.http_status ?? 'N/A'}</strong></div>
                    <div>Latency: <strong>{verifyResult.response_time_ms ?? 0} ms</strong></div>
                    <div>Entries Found: <strong>{verifyResult.records_found ?? 0}</strong></div>
                    <div>Accepted Candidates: <strong>{verifyResult.accepted_candidates_count ?? 0}</strong></div>
                    <div>Target Type: <strong>{verifyResult.target_type || 'PUBLICATION_LISTING'}</strong></div>
                  </div>

                  {(verifyResult.latest_publication || verifyResult.publication_title) && (
                    <div className="p-2.5 rounded bg-white/80 border border-slate-200 text-[11px] space-y-1">
                      <div className="flex items-center justify-between">
                        <div>
                          Latest Publication: <strong className="text-slate-900">{verifyResult.latest_publication || verifyResult.publication_title}</strong>
                          {(verifyResult.publication_period || verifyResult.normalized_period) && (
                            <span className="ml-2 text-blue-700 font-mono font-semibold">({verifyResult.publication_period || verifyResult.normalized_period})</span>
                          )}
                        </div>
                        {verifyResult.comparison && (
                          <span className={`px-2 py-0.5 rounded text-[10px] font-bold ${
                            verifyResult.comparison === 'NEW PUBLICATION' ? 'bg-emerald-100 text-emerald-800' :
                            verifyResult.comparison === 'CONTENT CHANGED' ? 'bg-amber-100 text-amber-800' :
                            verifyResult.comparison === 'NO UPDATE' ? 'bg-blue-100 text-blue-800' :
                            'bg-purple-100 text-purple-800'
                          }`}>
                            {verifyResult.comparison}
                          </span>
                        )}
                      </div>

                      {verifyResult.uploaded_date && (
                        <div className="text-slate-700">
                          Uploaded Date: <strong>{verifyResult.uploaded_date}</strong>
                        </div>
                      )}

                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 pt-1 border-t border-slate-100">
                        <div>
                          Current SHA-256: <code className="font-mono text-[10px] bg-slate-100 px-1 py-0.5 rounded">{String(verifyResult.sha256 || verifyResult.artifact_sha256 || 'N/A').slice(0, 20)}...</code>
                          {verifyResult.file_size !== undefined && verifyResult.file_size !== null && (
                            <span className="ml-1 text-slate-500 font-mono">({verifyResult.file_size} B)</span>
                          )}
                        </div>
                        <div>
                          Previous SHA-256: <code className="font-mono text-[10px] bg-slate-100 px-1 py-0.5 rounded">{verifyResult.previous_sha256 ? `${String(verifyResult.previous_sha256).slice(0, 20)}...` : 'None (Baseline)'}</code>
                        </div>
                      </div>
                    </div>
                  )}

                  {verifyResult.document_url && (
                    <div className="text-[11px] truncate">
                      Document Artifact:{' '}
                      <a
                        href={verifyResult.document_url}
                        target="_blank"
                        rel="noreferrer"
                        className="underline text-blue-600 hover:text-blue-800 font-medium"
                      >
                        {verifyResult.document_url}
                      </a>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>

        {/* Footer Actions */}
        <div className="flex items-center justify-end gap-2.5 pt-4 border-t border-slate-200">
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-slate-300 bg-white px-4 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50 transition"
          >
            Cancel
          </button>

          <button
            type="submit"
            disabled={isSubmitting}
            className="rounded-lg bg-blue-600 px-5 py-2 text-xs font-semibold text-white shadow hover:bg-blue-700 active:bg-blue-800 disabled:opacity-50 transition"
          >
            {isSubmitting ? 'Saving Changes...' : '💾 Save Changes'}
          </button>
        </div>
      </form>
    </Modal>
  );
};
