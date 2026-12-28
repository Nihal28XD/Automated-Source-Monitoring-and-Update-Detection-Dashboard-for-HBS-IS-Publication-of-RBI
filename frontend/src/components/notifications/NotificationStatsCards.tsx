import React from 'react';
import type { NotificationStats } from '../../types';
import { Mail, MailX, CheckCircle, Percent } from 'lucide-react';

interface NotificationStatsCardsProps {
  stats: NotificationStats;
}

export const NotificationStatsCards: React.FC<NotificationStatsCardsProps> = ({ stats }) => {
  return (
    <div className="grid grid-cols-2 md:grid-cols-4 gap-4 mb-6 text-xs">
      <div className="rounded-xl border border-emerald-200 bg-emerald-50/50 p-4 shadow-sm">
        <div className="flex items-center justify-between text-emerald-800 font-semibold mb-1">
          <span>Delivered Alerts</span>
          <Mail className="h-4 w-4 text-emerald-600" />
        </div>
        <div className="text-2xl font-black text-emerald-900">{stats.sent}</div>
        <p className="text-[10px] text-emerald-700 mt-0.5">Dispatched via SMTP</p>
      </div>

      <div className="rounded-xl border border-rose-200 bg-rose-50/50 p-4 shadow-sm">
        <div className="flex items-center justify-between text-rose-800 font-semibold mb-1">
          <span>Delivery Failures</span>
          <MailX className="h-4 w-4 text-rose-600" />
        </div>
        <div className="text-2xl font-black text-rose-900">{stats.failed}</div>
        <p className="text-[10px] text-rose-700 mt-0.5">Connection / Auth errors</p>
      </div>

      <div className="rounded-xl border border-blue-200 bg-blue-50/50 p-4 shadow-sm">
        <div className="flex items-center justify-between text-blue-800 font-semibold mb-1">
          <span>Delivery Success Rate</span>
          <Percent className="h-4 w-4 text-blue-600" />
        </div>
        <div className="text-2xl font-black text-blue-900">{stats.delivery_rate}%</div>
        <p className="text-[10px] text-blue-700 mt-0.5">Successful outbound alerts</p>
      </div>

      <div className="rounded-xl border border-slate-200 bg-slate-50 p-4 shadow-sm">
        <div className="flex items-center justify-between text-slate-800 font-semibold mb-1">
          <span>Total Recorded</span>
          <CheckCircle className="h-4 w-4 text-slate-600" />
        </div>
        <div className="text-2xl font-black text-slate-900">{stats.total}</div>
        <p className="text-[10px] text-slate-500 mt-0.5">In notification_logs</p>
      </div>
    </div>
  );
};
