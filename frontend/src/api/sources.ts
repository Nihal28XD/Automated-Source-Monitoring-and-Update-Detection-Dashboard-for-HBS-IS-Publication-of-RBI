import { apiClient } from './client';
import type { SourcesResponse } from '../types';

export const sourcesApi = {
  getSources: () => {
    return apiClient<SourcesResponse>('/api/sources');
  },
};
