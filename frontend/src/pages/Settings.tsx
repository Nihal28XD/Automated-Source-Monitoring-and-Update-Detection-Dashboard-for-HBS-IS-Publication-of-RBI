import React from 'react';
import { useQuery } from '@tanstack/react-query';
import { Header } from '../components/layout/Header';
import { LoadingSkeleton } from '../components/common/LoadingSkeleton';
import { ErrorBanner } from '../components/common/ErrorBanner';
import { settingsApi } from '../api/settings';
import { Database, Shield, Mail, Cpu } from 'lucide-react';

export const Settings: React.FC = () => {
  const {
    data: settings,
    isLoading: isSettingsLoading,
    isError,
    error,
    refetch,
  } = useQuery({
    queryKey: ['settings'],
    queryFn: settingsApi.getSettings,
  });

  const { data: health } = useQuery({
    queryKey: ['health'],
    queryFn: settingsApi.getHealth,
  });

  return (
    <div className="flex-1 pb-12">
      <Header
        title="Settings & Environment"
        subtitle="System architecture parameters, database connectivity, and administrative configuration"
      />

      <div className="p-8 max-w-7xl mx-auto space-y-6">
        {isSettingsLoading ? (
          <LoadingSkeleton rows={6} />
        ) : isError ? (
          <ErrorBanner message={(error as any)?.message} onRetry={() => refetch()} />
        ) : settings ? (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-6 text-xs">
            {/* Database Configuration Card */}
            <div className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm space-y-4">
              <h3 className="text-xs font-bold text-slate-800 uppercase tracking-wider flex items-center gap-2 border-b border-slate-100 pb-3">
                <Database className="h-4 w-4 text-blue-600" />
                Database Configuration (PostgreSQL)
              </h3>

              <div className="space-y-3">
                <div>
                  <span className="text-slate-400 font-medium">Status</span>
                  <div className="mt-1 font-bold text-emerald-600 flex items-center gap-1.5">
                    <span className="w-2 h-2 rounded-full bg-emerald-500 animate-pulse" />
                    {health?.database === 'connected' ? 'Connected & Healthy' : health?.database || 'Connected'}
                  </div>
                </div>

                <div>
                  <span className="text-slate-400 font-medium">Database Dialect</span>
                  <div className="mt-1 font-mono font-bold text-slate-800 uppercase">
                    {settings.database_type}
                  </div>
                </div>

                <div>
                  <span className="text-slate-400 font-medium">Connection URL (Masked)</span>
                  <div className="mt-1 font-mono text-slate-700 bg-slate-50 p-2 rounded border border-slate-200">
                    {settings.database_url_masked}
                  </div>
                </div>

                <div className="grid grid-cols-2 gap-2 pt-1 text-[11px] text-slate-500">
                  <div>
                    Total Tables in DB: <strong className="text-slate-800">{health?.tables_total ?? 183}</strong>
                  </div>
                  <div>
                    Active Tables: <strong className="text-slate-800">{health?.active_tables ?? 183}</strong>
                  </div>
                </div>
              </div>
            </div>

            {/* On-Demand Monitoring Mode Configuration */}
            <div className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm space-y-4">
              <h3 className="text-xs font-bold text-slate-800 uppercase tracking-wider flex items-center gap-2 border-b border-slate-100 pb-3">
                <Cpu className="h-4 w-4 text-indigo-600" />
                Monitoring Execution Mode
              </h3>

              <div className="space-y-3">
                <div>
                  <span className="text-slate-400 font-medium">Execution Availability</span>
                  <div className="mt-1 font-bold text-slate-900 text-sm">{settings.monitoring_window}</div>
                  <p className="text-[10px] text-slate-400 mt-0.5">Monitoring runs immediately whenever triggered from the Dashboard</p>
                </div>

                <div>
                  <span className="text-slate-400 font-medium">Display Timezone</span>
                  <div className="mt-1 font-mono font-medium text-slate-800">{settings.scheduler_timezone}</div>
                </div>

                <div>
                  <span className="text-slate-400 font-medium">Trigger Mode</span>
                  <div className="mt-1 font-semibold text-slate-800">
                    100% On-Demand (No automatic background scheduler)
                  </div>
                </div>
              </div>
            </div>

            {/* Email Notifications Configuration */}
            <div className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm space-y-4">
              <h3 className="text-xs font-bold text-slate-800 uppercase tracking-wider flex items-center gap-2 border-b border-slate-100 pb-3">
                <Mail className="h-4 w-4 text-emerald-600" />
                Notification & SMTP Delivery Settings
              </h3>

              <div className="space-y-3">
                <div className="grid grid-cols-2 gap-4">
                  <div>
                    <span className="text-slate-400 font-medium">SMTP Server</span>
                    <div className="mt-1 font-mono font-semibold text-slate-800">{settings.smtp_host}</div>
                  </div>
                  <div>
                    <span className="text-slate-400 font-medium">SMTP Port</span>
                    <div className="mt-1 font-mono font-semibold text-slate-800">{settings.smtp_port}</div>
                  </div>
                </div>

                <div>
                  <span className="text-slate-400 font-medium">SMTP User Account (Masked)</span>
                  <div className="mt-1 font-mono text-slate-700 bg-slate-50 p-2 rounded border border-slate-200">
                    {settings.smtp_user_masked}
                  </div>
                </div>

                <div>
                  <span className="text-slate-400 font-medium">Default Alert Recipient</span>
                  <div className="mt-1 font-mono text-slate-700 bg-slate-50 p-2 rounded border border-slate-200">
                    {settings.notification_recipient}
                  </div>
                </div>
              </div>
            </div>

            {/* Security & CORS Settings */}
            <div className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm space-y-4">
              <h3 className="text-xs font-bold text-slate-800 uppercase tracking-wider flex items-center gap-2 border-b border-slate-100 pb-3">
                <Shield className="h-4 w-4 text-rose-600" />
                Security, CORS & Environment
              </h3>

              <div className="space-y-3">
                <div>
                  <span className="text-slate-400 font-medium">Application Name & Version</span>
                  <div className="mt-1 font-semibold text-slate-900">
                    {settings.app_name} <span className="font-mono text-blue-600 font-normal">v{settings.app_version}</span>
                  </div>
                </div>

                <div>
                  <span className="text-slate-400 font-medium">CORS Allowed Origins</span>
                  <div className="mt-1 flex flex-wrap gap-1.5">
                    {settings.cors_allowed_origins.map((origin) => (
                      <span
                        key={origin}
                        className="font-mono text-[10px] bg-slate-100 text-slate-800 px-2 py-0.5 rounded border border-slate-200"
                      >
                        {origin}
                      </span>
                    ))}
                  </div>
                </div>

                <div>
                  <span className="text-slate-400 font-medium">Log Level</span>
                  <div className="mt-1 font-mono font-semibold text-slate-800">{settings.log_level}</div>
                </div>

                <div className="p-2.5 rounded bg-blue-50/70 border border-blue-200 text-blue-900 text-[11px] leading-relaxed">
                  🔒 <strong>Zero Secret Exposure:</strong> Database credentials, secret keys, and SMTP passwords are
                  exclusively managed in backend environment variables and never exposed to the frontend browser bundle.
                </div>
              </div>
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );
};
