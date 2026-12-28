import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { AuthProvider } from '../context/AuthContext';
import { AppRoutes } from '../App';
import { apiClient, setCsrfToken } from '../api/client';

function renderApp(initialEntries: string[] = ['/']) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <AuthProvider>
        <MemoryRouter initialEntries={initialEntries}>
          <AppRoutes />
        </MemoryRouter>
      </AuthProvider>
    </QueryClientProvider>
  );
}

function jsonResponse(body: any, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

describe('Frontend Authentication Flow', () => {
  beforeEach(() => {
    setCsrfToken(null);
    localStorage.clear();
    sessionStorage.clear();
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('redirects unauthenticated users to login when auth is required', async () => {
    const fetchMock = vi.fn().mockImplementation(async (url: string) => {
      if (url.endsWith('/api/auth/session')) {
        return jsonResponse({ authenticated: false, auth_required: true });
      }
      return jsonResponse({ detail: 'Authentication required.' }, 401);
    });
    vi.stubGlobal('fetch', fetchMock);

    renderApp(['/settings']);
    expect(await screen.findByRole('heading', { name: /sign in/i })).toBeInTheDocument();
    expect(localStorage.length).toBe(0);
  });

  it('shows error retry screen instead of redirect loop when /api/auth/session fails', async () => {
    const fetchMock = vi.fn().mockRejectedValue(new TypeError('Failed to fetch'));
    vi.stubGlobal('fetch', fetchMock);

    renderApp(['/']);
    expect(await screen.findByText(/Authentication Service Unavailable/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /retry/i })).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('completes login, attaches CSRF header on mutations, stores nothing in localStorage, and logs out', async () => {
    let loggedIn = false;
    const csrfVal = 'nonce123.sig456';
    const fetchMock = vi.fn().mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/api/auth/session')) {
        return loggedIn
          ? jsonResponse({
              authenticated: true,
              auth_required: true,
              username: 'portal_user',
              role: 'admin',
              expires_at: Math.floor(Date.now() / 1000) + 3600,
              csrf_token: csrfVal,
            })
          : jsonResponse({ authenticated: false, auth_required: true });
      }
      if (url.endsWith('/api/auth/login')) {
        loggedIn = true;
        return jsonResponse({
          authenticated: true,
          auth_required: true,
          username: 'portal_user',
          role: 'admin',
          expires_at: Math.floor(Date.now() / 1000) + 3600,
          csrf_token: csrfVal,
        });
      }
      if (url.endsWith('/api/auth/logout')) {
        const hdrs = (init?.headers || {}) as Record<string, string>;
        expect(hdrs['X-CSRF-Token']).toBe(csrfVal);
        loggedIn = false;
        return jsonResponse({ authenticated: false, message: 'Logged out.' });
      }
      if (url.includes('/api/dashboard/stats')) {
        return jsonResponse({
          total_tables: 1,
          active_tables: 1,
          inactive_tables: 0,
          checked_today: 0,
          pending_today: 1,
          updated_today: 0,
          no_new_data_today: 0,
          unavailable_today: 0,
          errors_today: 0,
          emails_sent_today: 0,
          emails_failed_today: 0,
          last_monitoring_run: 'Never',
          due_tables: 1,
          status_distribution: {},
        });
      }
      if (url.includes('/api/dashboard/trend') || url.includes('/api/dashboard/org-stats')) {
        return jsonResponse([]);
      }
      if (url.includes('/api/scheduler/status')) {
        return jsonResponse({
          scheduler_status: 'ON_DEMAND',
          is_live_run: false,
          current_run_status: 'IDLE',
          monitoring_window: '24/7 On-Demand',
          tables_total: 1,
          tables_checked: 0,
          tables_due: 1,
          tables_scheduled_today: 0,
          tables_pending: 0,
          tables_updated: 0,
          tables_no_new_data: 0,
          tables_unavailable: 0,
          tables_failed: 0,
        });
      }
      if (url.includes('/api/tables')) {
        return jsonResponse({ items: [], total: 0, page: 1, page_size: 25, total_pages: 1 });
      }
      return jsonResponse({});
    });
    vi.stubGlobal('fetch', fetchMock);

    renderApp(['/']);
    const userInput = await screen.findByLabelText(/username/i);
    const pwInput = screen.getByLabelText(/password/i);

    fireEvent.change(userInput, { target: { value: 'portal_user' } });
    fireEvent.change(pwInput, { target: { value: 'StrongPassword!123' } });
    fireEvent.click(screen.getByRole('button', { name: /sign in/i }));

    // Authenticated dashboard renders with user badge and Logout button
    expect(await screen.findByText('portal_user')).toBeInTheDocument();
    expect(localStorage.length).toBe(0);
    expect(sessionStorage.length).toBe(0);

    // Unsafe API request attaches X-CSRF-Token and credentials: include
    await apiClient('/api/monitoring/run', { method: 'POST', body: JSON.stringify({ force_all: false, table_ids: [1] }) });
    const runCall = fetchMock.mock.calls.find(([u]) => String(u).endsWith('/api/monitoring/run'));
    expect(runCall).toBeTruthy();
    expect(runCall?.[1]?.credentials).toBe('include');
    expect((runCall?.[1]?.headers as Record<string, string>)['X-CSRF-Token']).toBe(csrfVal);

    // Logout clears session and returns to login
    fireEvent.click(screen.getByRole('button', { name: /logout/i }));
    expect(await screen.findByRole('heading', { name: /sign in/i })).toBeInTheDocument();
  });

  it('restores authenticated session after page refresh', async () => {
    const fetchMock = vi.fn().mockImplementation(async (url: string) => {
      if (url.endsWith('/api/auth/session')) {
        return jsonResponse({
          authenticated: true,
          auth_required: true,
          username: 'officer',
          role: 'employee',
          expires_at: Math.floor(Date.now() / 1000) + 3600,
          csrf_token: 'tok.sig',
        });
      }
      if (url.includes('/api/settings')) {
        return jsonResponse({
          app_name: 'RBI Source Monitor',
          app_version: '1.0.0',
          database_type: 'postgresql',
          database_url_masked: 'postgresql://***',
          monitoring_window: '24/7',
          check_interval_minutes: 60,
          scheduler_timezone: 'Asia/Kolkata',
          smtp_host: 'smtp.example.com',
          smtp_port: 587,
          smtp_user_masked: 'not configured',
          notification_recipient: 'not configured',
          log_level: 'INFO',
          cors_allowed_origins: ['http://localhost:5173'],
        });
      }
      if (url.includes('/api/health')) {
        return jsonResponse({ status: 'healthy', database: 'connected', tables_total: 10, active_tables: 10 });
      }
      return jsonResponse({});
    });
    vi.stubGlobal('fetch', fetchMock);

    renderApp(['/settings']);
    expect(await screen.findByText('officer')).toBeInTheDocument();
    expect(await screen.findByText('Settings & Environment')).toBeInTheDocument();
  });

  it('handles 401 session expiration cleanly by redirecting to login with notice', async () => {
    const fetchMock = vi.fn().mockImplementation(async (url: string) => {
      if (url.endsWith('/api/auth/session')) {
        return jsonResponse({
          authenticated: true,
          auth_required: true,
          username: 'admin',
          role: 'admin',
          expires_at: Math.floor(Date.now() / 1000) + 3600,
          csrf_token: 'tok.sig',
        });
      }
      if (url.includes('/api/settings')) {
        return jsonResponse({ detail: 'Authentication required.' }, 401);
      }
      return jsonResponse({});
    });
    vi.stubGlobal('fetch', fetchMock);

    renderApp(['/settings']);
    expect(await screen.findByRole('heading', { name: /sign in/i })).toBeInTheDocument();
    expect(screen.getByText(/Your session has expired/i)).toBeInTheDocument();
  });

  it('displays 403 error consistently without redirecting to login', async () => {
    const fetchMock = vi.fn().mockImplementation(async (url: string) => {
      if (url.endsWith('/api/auth/session')) {
        return jsonResponse({
          authenticated: true,
          auth_required: true,
          username: 'admin',
          role: 'admin',
          expires_at: Math.floor(Date.now() / 1000) + 3600,
          csrf_token: 'tok.sig',
        });
      }
      if (url.includes('/api/settings')) {
        return jsonResponse({ detail: 'Invalid or missing CSRF token or origin.' }, 403);
      }
      return jsonResponse({});
    });
    vi.stubGlobal('fetch', fetchMock);

    renderApp(['/settings']);
    await waitFor(() => {
      expect(screen.getAllByText(/Invalid or missing CSRF token or origin/i).length).toBeGreaterThanOrEqual(1);
    });
    expect(screen.queryByRole('heading', { name: /sign in/i })).not.toBeInTheDocument();
  });

  it('allows unauthenticated access when backend reports auth_required: false (local dev)', async () => {
    const fetchMock = vi.fn().mockImplementation(async (url: string) => {
      if (url.endsWith('/api/auth/session')) {
        return jsonResponse({ authenticated: false, auth_required: false });
      }
      if (url.includes('/api/settings')) {
        return jsonResponse({
          app_name: 'RBI Source Monitor',
          app_version: '1.0.0',
          database_type: 'sqlite',
          database_url_masked: 'sqlite:///:memory:',
          monitoring_window: '24/7',
          check_interval_minutes: 60,
          scheduler_timezone: 'Asia/Kolkata',
          smtp_host: 'localhost',
          smtp_port: 587,
          smtp_user_masked: 'not configured',
          notification_recipient: 'not configured',
          log_level: 'INFO',
          cors_allowed_origins: ['http://localhost:5173'],
        });
      }
      if (url.includes('/api/health')) {
        return jsonResponse({ status: 'healthy', database: 'connected', tables_total: 0, active_tables: 0 });
      }
      return jsonResponse({});
    });
    vi.stubGlobal('fetch', fetchMock);

    renderApp(['/settings']);
    expect(await screen.findByText('Settings & Environment')).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: /sign in/i })).not.toBeInTheDocument();
  });
});
