import { apiClient } from './client';
import type { NotificationStats, PaginatedNotificationsResponse } from '../types';

export interface NotificationQueryParams {
  page?: number;
  page_size?: number;
  delivery_status?: string;
  search?: string;
}

export const notificationsApi = {
  getNotifications: (params: NotificationQueryParams = {}) => {
    const searchParams = new URLSearchParams();
    if (params.page !== undefined) searchParams.set('page', params.page.toString());
    if (params.page_size !== undefined) searchParams.set('page_size', params.page_size.toString());
    if (params.delivery_status && params.delivery_status !== 'All') {
      searchParams.set('delivery_status', params.delivery_status);
    }
    if (params.search) searchParams.set('search', params.search);

    return apiClient<PaginatedNotificationsResponse>(`/api/notifications?${searchParams.toString()}`);
  },

  getStats: () => {
    return apiClient<NotificationStats>('/api/notifications/stats');
  },
};
