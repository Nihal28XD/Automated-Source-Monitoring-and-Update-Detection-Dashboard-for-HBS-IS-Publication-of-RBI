import { apiClient } from './client';
import type { DashboardStats, OrgStatItem, TrendItem } from '../types';

export const dashboardApi = {
  getStats: () => {
    return apiClient<DashboardStats>('/api/dashboard/stats');
  },

  getTrend: () => {
    return apiClient<TrendItem[]>('/api/dashboard/trend');
  },

  getOrgStats: () => {
    return apiClient<OrgStatItem[]>('/api/dashboard/org-stats');
  },
};
