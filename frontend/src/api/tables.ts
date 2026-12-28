import { apiClient } from './client';
import type {
  ApiVerificationResult,
  ArtifactChangeSummary,
  ArtifactVersion,
  CheckTableResult,
  PaginatedTablesResponse,
  TableBrief,
  TableCopyConfig,
  TableHistoryItem,
  TableItem,
  TableNotificationItem,
  TablePublicationsData,
  WorkbookChange,
} from '../types';

export interface TableQueryParams {
  page?: number;
  page_size?: number;
  search?: string;
  status?: string;
  active?: boolean;
  frequency?: string;
  access_method?: string;
  config_filter?: string;
  hidden?: string;
  sort_by?: string;
  sort_order?: 'asc' | 'desc';
  all?: boolean;
}

export const tablesApi = {
  getTables: (params: TableQueryParams = {}) => {
    const searchParams = new URLSearchParams();
    if (params.page !== undefined) searchParams.set('page', params.page.toString());
    if (params.page_size !== undefined) searchParams.set('page_size', params.page_size.toString());
    if (params.search) searchParams.set('search', params.search);
    if (params.status && params.status !== 'All' && params.status !== 'All Statuses') {
      searchParams.set('status', params.status);
    }
    if (params.active !== undefined) searchParams.set('active', params.active.toString());
    if (params.frequency && params.frequency !== 'All' && params.frequency !== 'All Frequencies') {
      searchParams.set('frequency', params.frequency);
    }
    if (params.access_method && params.access_method !== 'All' && params.access_method !== 'All Methods') {
      searchParams.set('access_method', params.access_method);
    }
    if (params.config_filter && params.config_filter !== 'All Configurations') {
      searchParams.set('config_filter', params.config_filter);
    }
    if (params.hidden) searchParams.set('hidden', params.hidden);
    if (params.sort_by) searchParams.set('sort_by', params.sort_by);
    if (params.sort_order) searchParams.set('sort_order', params.sort_order);
    if (params.all) searchParams.set('all', 'true');

    return apiClient<PaginatedTablesResponse>(`/api/tables?${searchParams.toString()}`);
  },

  getAllBrief: () => {
    return apiClient<TableBrief[]>('/api/tables/all-brief');
  },

  getTableCopyConfig: (tableNumber: string) => {
    return apiClient<TableCopyConfig>(`/api/tables/${encodeURIComponent(tableNumber)}/copy-configuration`);
  },

  getTable: (tableNumber: string) => {
    return apiClient<TableItem>(`/api/tables/${encodeURIComponent(tableNumber)}`);
  },

  getTableById: (tableId: number) => {
    return apiClient<TableItem>(`/api/hbs-tables/${tableId}`);
  },

  createTable: (data: Record<string, any>) => {
    return apiClient<{ success: boolean; message: string; table_number: string }>('/api/tables', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  },

  updateTable: (tableNumber: string, data: Record<string, any>) => {
    return apiClient<{ success: boolean; message: string; publication_type?: string; table_number?: string }>(
      `/api/tables/${encodeURIComponent(tableNumber)}`,
      {
        method: 'PUT',
        body: JSON.stringify(data),
      }
    );
  },

  toggleActive: (tableNumber: string, active: boolean) => {
    return apiClient<{ success: boolean; table_number: string; active: boolean }>(
      `/api/tables/${encodeURIComponent(tableNumber)}/toggle-active`,
      {
        method: 'PATCH',
        body: JSON.stringify({ active }),
      }
    );
  },

  toggleHidden: (tableIdentifier: string | number, isHidden: boolean) => {
    return apiClient<{ success: boolean; table_number: string; id: number; is_hidden: boolean }>(
      `/api/tables/${encodeURIComponent(tableIdentifier)}/toggle-hidden`,
      {
        method: 'PATCH',
        body: JSON.stringify({ is_hidden: isHidden }),
      }
    );
  },

  deleteTable: (tableIdOrNumber: string | number) => {
    return apiClient<{ success: boolean; message: string; table_number?: string; table_id?: number }>(
      `/api/tables/${encodeURIComponent(tableIdOrNumber)}`,
      {
        method: 'DELETE',
      }
    );
  },

  checkTableNow: (tableNumber: string | number) => {
    return apiClient<CheckTableResult>(`/api/tables/${encodeURIComponent(String(tableNumber))}/check`, {
      method: 'POST',
    });
  },

  getTableHistory: (tableNumber: string, limit = 20) => {
    return apiClient<TableHistoryItem[]>(`/api/tables/${encodeURIComponent(tableNumber)}/history?limit=${limit}`);
  },

  getTablePublications: (tableNumber: string, dateFilter = 'all', startDate?: string, endDate?: string) => {
    const params = new URLSearchParams({ date_filter: dateFilter });
    if (startDate) params.set('start_date', startDate);
    if (endDate) params.set('end_date', endDate);
    return apiClient<TablePublicationsData>(`/api/tables/${encodeURIComponent(tableNumber)}/publications?${params.toString()}`);
  },

  getTableNotifications: (tableNumber: string, limit = 10) => {
    return apiClient<TableNotificationItem[]>(`/api/tables/${encodeURIComponent(tableNumber)}/notifications?limit=${limit}`);
  },

  verifyApiEndpoint: (data: {
    api_url: string;
    publication_target?: string;
    publication_section?: string;
    publication_variant?: string;
    publication_keywords?: string;
    publication_exclude_keywords?: string;
    preferred_language?: string;
    language_handling?: string;
    table_name?: string;
    organization?: string;
    api_parameters?: string;
    publication_parameters?: string;
    target_type?: string;
  }) => {
    return apiClient<ApiVerificationResult>('/api/tables/verify-api', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  },

  verifyTarget: (data: {
    target_url: string;
    target_type?: string;
    publication_parameters?: string;
    publication_target?: string;
    publication_section?: string;
    publication_variant?: string;
    publication_keywords?: string;
    publication_exclude_keywords?: string;
    preferred_language?: string;
    language_handling?: string;
    table_name?: string;
    table_number?: string;
    organization?: string;
    api_parameters?: string;
    dashboard_parameters?: string;
  }) => {
    return apiClient<ApiVerificationResult>('/api/tables/verify-target', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  },

  previewCopyConfig: (
    sourceTableNumber: string,
    targetTableNumbers: string[],
    fields?: string[],
    sourceTableId?: number,
    targetTableIds?: number[]
  ) => {
    return apiClient<any>('/api/tables/copy-configuration/preview', {
      method: 'POST',
      body: JSON.stringify({
        source_table_number: sourceTableNumber,
        source_table_id: sourceTableId,
        target_table_numbers: targetTableNumbers,
        target_table_ids: targetTableIds,
        fields,
      }),
    });
  },

  applyCopyConfig: (
    sourceTableNumber: string,
    targetTableNumbers: string[],
    fields?: string[],
    sourceTableId?: number,
    targetTableIds?: number[]
  ) => {
    return apiClient<any>('/api/tables/copy-configuration/apply', {
      method: 'POST',
      body: JSON.stringify({
        source_table_number: sourceTableNumber,
        source_table_id: sourceTableId,
        target_table_numbers: targetTableNumbers,
        target_table_ids: targetTableIds,
        fields,
      }),
    });
  },

  getTableChanges: (tableIdentifier: string, limit: number = 200) => {
    return apiClient<WorkbookChange[]>(`/api/tables/${encodeURIComponent(tableIdentifier)}/changes?limit=${limit}`);
  },

  getTableArtifacts: (tableIdentifier: string) => {
    return apiClient<ArtifactVersion[]>(`/api/tables/${encodeURIComponent(tableIdentifier)}/artifacts`);
  },

  getTableArtifactSummary: (tableIdentifier: string) => {
    return apiClient<ArtifactChangeSummary>(`/api/tables/${encodeURIComponent(tableIdentifier)}/artifact-summary`);
  },

  getArtifactDownloadUrl: (tableIdentifier: string, versionNumber: string | number) => {
    return `/api/tables/${encodeURIComponent(tableIdentifier)}/artifacts/${encodeURIComponent(versionNumber)}/download`;
  },
};
