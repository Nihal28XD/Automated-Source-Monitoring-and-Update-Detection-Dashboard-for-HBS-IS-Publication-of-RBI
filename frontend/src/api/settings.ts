import { apiClient } from './client';
import type { HealthData, SettingsData } from '../types';

export const settingsApi = {
  getSettings: () => {
    return apiClient<SettingsData>('/api/settings');
  },

  getHealth: () => {
    return apiClient<HealthData>('/api/health');
  },
};
