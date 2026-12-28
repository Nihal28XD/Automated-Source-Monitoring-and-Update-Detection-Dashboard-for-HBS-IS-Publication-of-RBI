import React from 'react';
import { RefreshCw, UserCheck } from 'lucide-react';
import { useQueryClient } from '@tanstack/react-query';

interface HeaderProps {
  title: string;
  subtitle?: string;
  actions?: React.ReactNode;
}

export const Header: React.FC<HeaderProps> = ({ title, subtitle, actions }) => {
  const queryClient = useQueryClient();
  const [isRefreshing, setIsRefreshing] = React.useState(false);
  const [lastRefreshed, setLastRefreshed] = React.useState<string>(() =>
    new Date().toLocaleTimeString('en-IN', { hour12: false })
  );

  const handleRefresh = async () => {
    setIsRefreshing(true);
    await queryClient.invalidateQueries();
    setLastRefreshed(new Date().toLocaleTimeString('en-IN', { hour12: false }));
    setTimeout(() => setIsRefreshing(false), 500);
  };

  return (
    <header className="sticky top-0 z-10 bg-white border-b border-slate-200 px-8 py-4 shadow-sm flex flex-col md:flex-row md:items-center justify-between gap-4">
      <div>
        <h1 className="text-xl font-bold text-slate-900 tracking-tight">{title}</h1>
        {subtitle && <p className="text-xs text-slate-500 mt-0.5">{subtitle}</p>}
      </div>

      <div className="flex items-center gap-4 flex-wrap">
        {actions}

        <button
          onClick={handleRefresh}
          disabled={isRefreshing}
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 shadow-sm hover:bg-slate-50 active:bg-slate-100 disabled:opacity-60 transition"
          title="Refresh dashboard data"
        >
          <RefreshCw className={`h-3.5 w-3.5 text-blue-600 ${isRefreshing ? 'animate-spin' : ''}`} />
          <span>Refresh</span>
        </button>

        <div className="hidden sm:flex flex-col text-right text-[11px] leading-tight text-slate-500 pl-2 border-l border-slate-200">
          <div>
            Refreshed: <span className="font-semibold text-slate-800">{lastRefreshed}</span>
          </div>
          <div className="flex items-center gap-1 justify-end font-semibold text-slate-700 mt-0.5">
            <UserCheck className="h-3 w-3 text-emerald-600" />
            <span>RBI Officer Portal</span>
          </div>
        </div>
      </div>
    </header>
  );
};
