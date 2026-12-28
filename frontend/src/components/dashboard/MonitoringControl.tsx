import React, { useRef } from 'react';
import { Zap, Play } from 'lucide-react';

interface MonitoringControlProps {
  dueTablesCount: number;
  activeTablesCount: number;
  lastRunTime: string;
}

export const MonitoringControl: React.FC<MonitoringControlProps> = ({
  activeTablesCount,
  lastRunTime,
}) => {
  const launchLockRef = useRef(false);

  const handleOpenMonitoringTab = (e: React.MouseEvent<HTMLButtonElement>) => {
    e.preventDefault();
    e.stopPropagation();
    if (launchLockRef.current) return;
    launchLockRef.current = true;
    window.open('/monitoring/run', '_blank', 'noopener,noreferrer');
    setTimeout(() => {
      launchLockRef.current = false;
    }, 500);
  };

  return (
    <div className="rounded-xl border border-blue-200 bg-gradient-to-r from-blue-50/70 via-indigo-50/40 to-slate-50 p-4 shadow-sm mb-6 flex flex-col md:flex-row md:items-center justify-between gap-4">
      <div>
        <div className="flex items-center gap-2 font-bold text-slate-900 text-sm">
          <Zap className="h-4 w-4 text-blue-600" />
          <span>On-Demand Monitoring Control</span>
        </div>
        <p className="text-xs text-slate-600 mt-1">
          Last run: <span className="font-semibold text-slate-800">{lastRunTime}</span> &nbsp;|&nbsp;
          Active tables ready: <span className="font-semibold text-blue-700">{activeTablesCount}</span>
        </p>
      </div>

      <div className="flex items-center gap-3">
        <button
          type="button"
          onClick={handleOpenMonitoringTab}
          className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-4 py-2 text-xs font-semibold text-white shadow-sm hover:bg-blue-700 active:bg-blue-800 transition"
        >
          <Play className="h-3.5 w-3.5" />
          <span>Run Monitoring</span>
        </button>
      </div>
    </div>
  );
};
