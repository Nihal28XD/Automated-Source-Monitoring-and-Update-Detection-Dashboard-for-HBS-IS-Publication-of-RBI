/** HTTP API Client with cookie credentials, signed CSRF headers, and consistent 401/403 handling. */

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || '';
const UNSAFE_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);
const AUTH_ENDPOINTS = ['/api/auth/login', '/api/auth/logout', '/api/auth/session'];

let inMemoryCsrfToken: string | null = null;
let onUnauthorizedCallback: ((endpoint: string) => void) | null = null;
let onForbiddenCallback: ((message: string, endpoint: string) => void) | null = null;

export function setCsrfToken(token: string | null): void {
  inMemoryCsrfToken = token || null;
}

export function getCsrfToken(): string | null {
  if (inMemoryCsrfToken) {
    return inMemoryCsrfToken;
  }
  if (typeof document !== 'undefined' && document.cookie) {
    const match = document.cookie
      .split(';')
      .map((part) => part.trim())
      .find((part) => part.startsWith('rbi_csrf='));
    if (match) {
      return decodeURIComponent(match.slice('rbi_csrf='.length));
    }
  }
  return null;
}

export function setUnauthorizedHandler(handler: ((endpoint: string) => void) | null): void {
  onUnauthorizedCallback = handler;
}

export function setForbiddenHandler(handler: ((message: string, endpoint: string) => void) | null): void {
  onForbiddenCallback = handler;
}

function isAuthEndpoint(endpoint: string): boolean {
  const path = endpoint.split('?')[0];
  return AUTH_ENDPOINTS.some((prefix) => path === prefix || path.endsWith(prefix));
}

export class ApiError extends Error {
  status: number;
  data: any;

  constructor(message: string, status: number, data?: any) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.data = data;
  }
}

export async function apiClient<T>(endpoint: string, options: RequestInit = {}): Promise<T> {
  const url = endpoint.startsWith('http') ? endpoint : `${API_BASE_URL}${endpoint}`;
  const method = (options.method || 'GET').toUpperCase();

  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(options.headers as Record<string, string>),
  };

  if (UNSAFE_METHODS.has(method) && !headers['X-CSRF-Token'] && !headers['x-csrf-token']) {
    const csrf = getCsrfToken();
    if (csrf) {
      headers['X-CSRF-Token'] = csrf;
    }
  }

  const config: RequestInit = {
    ...options,
    method,
    headers,
    credentials: 'include',
  };

  try {
    const response = await fetch(url, config);

    let data: any;
    const contentType = response.headers.get('content-type');
    if (contentType && contentType.includes('application/json')) {
      data = await response.json();
    } else {
      data = await response.text();
    }

    if (!response.ok) {
      const detailVal = data && typeof data === 'object' ? (data.detail ?? data.message) : null;
      const errorMessage =
        detailVal && typeof detailVal === 'object'
          ? (detailVal.message || JSON.stringify(detailVal))
          : (detailVal || `Request failed with status ${response.status}`);

      if (response.status === 401 && !isAuthEndpoint(endpoint) && onUnauthorizedCallback) {
        onUnauthorizedCallback(endpoint);
      } else if (response.status === 403 && onForbiddenCallback) {
        onForbiddenCallback(errorMessage, endpoint);
      }

      throw new ApiError(errorMessage, response.status, data);
    }

    return data as T;
  } catch (error: any) {
    if (error instanceof ApiError) {
      throw error;
    }
    const msg =
      error?.message === 'Failed to fetch'
        ? 'Unable to connect to monitoring backend'
        : (error?.message || 'Network connection failed');
    throw new ApiError(msg, 0);
  }
}
