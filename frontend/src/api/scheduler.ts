import { apiClient } from './client';
import type { SchedulerInfo } from '../types';

export const schedulerApi = {
  /** Poll live status for an active manual monitoring run. */
  getStatus: (): Promise<SchedulerInfo> => {
    return apiClient<SchedulerInfo>('/api/scheduler/status');
  },
};
