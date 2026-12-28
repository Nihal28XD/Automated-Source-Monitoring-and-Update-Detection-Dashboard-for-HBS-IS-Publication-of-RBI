import React, { useState } from 'react';
import { Navigate, useLocation, useNavigate } from 'react-router-dom';
import { AlertCircle, Clock, Lock, ShieldCheck } from 'lucide-react';
import { useAuth } from '../context/AuthContext';
import { ApiError } from '../api/client';

export const LoginPage: React.FC = () => {
  const { status, user, authRequired, sessionExpired, login } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const fromPath = (location.state as { from?: { pathname?: string; search?: string } } | null)?.from;
  const redirectTarget = fromPath?.pathname
    ? `${fromPath.pathname}${fromPath.search || ''}`
    : '/';

  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  if (status === 'authenticated' && (user || !authRequired)) {
    return <Navigate to={redirectTarget} replace />;
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setErrorMsg(null);
    const trimmedUser = username.trim();
    if (!trimmedUser || !password) {
      setErrorMsg('Please enter both username and password.');
      return;
    }

    setSubmitting(true);
    try {
      await login(trimmedUser, password);
      setPassword('');
      navigate(redirectTarget, { replace: true });
    } catch (err: any) {
      if (err instanceof ApiError) {
        if (err.status === 401) {
          setErrorMsg(err.message || 'Invalid username or password.');
        } else if (err.status === 403) {
          setErrorMsg(err.message || 'Request blocked by security policy.');
        } else if (err.status === 429) {
          setErrorMsg(err.message || 'Too many login attempts. Please wait and try again.');
        } else {
          setErrorMsg(err.message || 'Sign-in failed. Please try again.');
        }
      } else {
        setErrorMsg(err?.message || 'Unable to connect to authentication server.');
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="min-h-screen bg-slate-900 flex items-center justify-center p-6">
      <div className="w-full max-w-md rounded-2xl bg-white shadow-2xl border border-slate-200 overflow-hidden">
        <div className="bg-slate-950 px-8 py-6 text-white flex items-center gap-3 border-b border-slate-800">
          <div className="w-10 h-10 rounded-lg bg-blue-600 flex items-center justify-center shadow-md shadow-blue-500/20">
            <ShieldCheck className="h-5 w-5 text-white" />
          </div>
          <div>
            <h1 className="font-bold text-base tracking-wide leading-tight">RBI Source Monitor</h1>
            <p className="text-[11px] font-medium text-blue-400 uppercase tracking-wider">
              Authenticated Portal
            </p>
          </div>
        </div>

        <form onSubmit={handleSubmit} className="p-8 space-y-5" noValidate>
          <div>
            <h2 className="text-lg font-bold text-slate-900">Sign in</h2>
            <p className="text-xs text-slate-500 mt-1">
              Enter your portal credentials to access monitoring controls and history.
            </p>
          </div>

          {sessionExpired && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2.5 text-xs text-amber-800"
            >
              <Clock className="h-4 w-4 flex-shrink-0 mt-0.5 text-amber-600" />
              <span>Your session has expired. Please sign in again to continue.</span>
            </div>
          )}

          {errorMsg && (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2.5 text-xs text-rose-700"
            >
              <AlertCircle className="h-4 w-4 flex-shrink-0 mt-0.5 text-rose-600" />
              <span>{errorMsg}</span>
            </div>
          )}

          <div className="space-y-1.5">
            <label htmlFor="login-username" className="block text-xs font-semibold text-slate-700">
              Username
            </label>
            <input
              id="login-username"
              name="username"
              type="text"
              autoComplete="username"
              required
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              placeholder="Enter username"
              disabled={submitting}
            />
          </div>

          <div className="space-y-1.5">
            <label htmlFor="login-password" className="block text-xs font-semibold text-slate-700">
              Password
            </label>
            <input
              id="login-password"
              name="password"
              type="password"
              autoComplete="current-password"
              required
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              placeholder="Enter password"
              disabled={submitting}
            />
          </div>

          <button
            type="submit"
            disabled={submitting}
            className="w-full inline-flex items-center justify-center gap-2 rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-semibold text-white shadow-sm hover:bg-blue-700 active:bg-blue-800 disabled:opacity-60 transition"
          >
            <Lock className="h-4 w-4" />
            <span>{submitting ? 'Signing in...' : 'Sign in'}</span>
          </button>

          <p className="text-[11px] text-slate-400 text-center">
            Sessions use HttpOnly cookies with signed CSRF protection. No tokens are stored in localStorage.
          </p>
        </form>
      </div>
    </div>
  );
};
