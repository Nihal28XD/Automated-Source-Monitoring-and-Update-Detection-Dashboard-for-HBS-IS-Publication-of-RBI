import { apiClient, setCsrfToken } from './client';

export interface AuthSessionResponse {
  authenticated: boolean;
  auth_required: boolean;
  username?: string | null;
  role?: string | null;
  expires_at?: number | null;
  csrf_token?: string | null;
}

export const authApi = {
  getSession: async (): Promise<AuthSessionResponse> => {
    const data = await apiClient<AuthSessionResponse>('/api/auth/session', {
      method: 'GET',
    });
    setCsrfToken(data.csrf_token || null);
    return data;
  },

  login: async (username: string, password: string): Promise<AuthSessionResponse> => {
    const data = await apiClient<AuthSessionResponse>('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    });
    setCsrfToken(data.csrf_token || null);
    return data;
  },

  logout: async (): Promise<void> => {
    try {
      await apiClient<{ authenticated: boolean; message: string }>('/api/auth/logout', {
        method: 'POST',
      });
    } finally {
      setCsrfToken(null);
    }
  },
};
