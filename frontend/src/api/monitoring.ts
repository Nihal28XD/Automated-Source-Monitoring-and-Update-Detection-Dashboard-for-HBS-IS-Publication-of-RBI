import { apiClient } from './client';
import type {
  MonitoringRunCancelResponse,
  MonitoringRunListResponse,
  MonitoringRunQueueModifyResponse,
  MonitoringRunResponse,
  PaginatedHistoryResponse,
  ValidationEvidenceDetail,
} from '../types';

export interface HistoryQueryParams {
  page?: number;
  page_size?: number;
  search?: string;
  status?: string;
  organization?: string;
  table_number?: string;
}

export interface MonitoringRunOptions {
  force_all?: boolean;
  table_ids?: (number | string)[];
}

export const monitoringApi = {
  getHistory: (params: HistoryQueryParams = {}) => {
    const searchParams = new URLSearchParams();
    if (params.page !== undefined) searchParams.set('page', params.page.toString());
    if (params.page_size !== undefined) searchParams.set('page_size', params.page_size.toString());
    if (params.search) searchParams.set('search', params.search);
    if (params.status && params.status !== 'All') searchParams.set('status', params.status);
    if (params.organization && params.organization !== 'All') searchParams.set('organization', params.organization);
    if (params.table_number) searchParams.set('table_number', params.table_number);

    return apiClient<PaginatedHistoryResponse>(`/api/monitoring/history?${searchParams.toString()}`);
  },

  triggerRun: (options: boolean | MonitoringRunOptions = false) => {
    const body = typeof options === 'boolean'
      ? { force_all: options }
      : { force_all: options.force_all ?? false, table_ids: options.table_ids };

    return apiClient<MonitoringRunResponse>('/api/monitoring/run', {
      method: 'POST',
      body: JSON.stringify(body),
    });
  },

  getRuns: (limit = 20, offset = 0) => {
    return apiClient<MonitoringRunListResponse>(`/api/monitoring/runs?limit=${limit}&offset=${offset}`);
  },

  getActiveRun: () => {
    return apiClient<MonitoringRunResponse | null>('/api/monitoring/runs/active');
  },

  getRunDetail: (runId: string) => {
    return apiClient<MonitoringRunResponse>(`/api/monitoring/runs/${encodeURIComponent(runId)}`);
  },

  getValidationEvidence: (runId: string, tableNumber: string) => {
    return apiClient<ValidationEvidenceDetail>(
      `/api/monitoring/runs/${encodeURIComponent(runId)}/tables/${encodeURIComponent(tableNumber)}/validation-evidence`
    );
  },

  cancelRun: (runId: string) => {
    return apiClient<MonitoringRunCancelResponse>(`/api/monitoring/runs/${encodeURIComponent(runId)}/cancel`, {
      method: 'POST',
    });
  },

  addTablesToRun: (runId: string, tableIds: (number | string)[]) => {
    return apiClient<MonitoringRunQueueModifyResponse>(`/api/monitoring/runs/${encodeURIComponent(runId)}/queue/add`, {
      method: 'POST',
      body: JSON.stringify({ table_ids: tableIds }),
    });
  },

  removeTablesFromRun: (runId: string, tableIds: (number | string)[]) => {
    return apiClient<MonitoringRunQueueModifyResponse>(`/api/monitoring/runs/${encodeURIComponent(runId)}/queue/remove`, {
      method: 'POST',
      body: JSON.stringify({ table_ids: tableIds }),
    });
  },

  cancelCurrentTable: (runId: string, tableId?: number | string) => {
    return apiClient<MonitoringRunQueueModifyResponse>(`/api/monitoring/runs/${encodeURIComponent(runId)}/cancel-table`, {
      method: 'POST',
      body: JSON.stringify(tableId !== undefined ? { table_id: tableId } : {}),
    });
  },
};
