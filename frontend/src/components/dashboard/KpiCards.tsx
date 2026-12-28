import React from 'react';
import { useNavigate } from 'react-router-dom';
import type { DashboardStats } from '../../types';
import {
  TableProperties,
  Zap,
  ArrowUpRight,
  MinusCircle,
  XCircle,
  AlertTriangle,
  Mail,
  MailX,
} from 'lucide-react';

interface KpiCardsProps {
  stats: DashboardStats;
}

export const KpiCards: React.FC<KpiCardsProps> = ({ stats }) => {
  const navigate = useNavigate();

  const cards = [
    {
      label: 'Total HBS-IS Tables',
      value: stats.total_tables,
      caption: `${stats.active_tables} Active Monitored Tables`,
      badge: 'Active Registry',
      badgeColor: 'bg-blue-100 text-blue-800',
      icon: TableProperties,
      onClick: () => navigate('/tables'),
    },
    {
      label: 'Checked Today',
      value: stats.checked_today,
      caption: 'Monitoring Executions Today',
      badge: 'Today Activity',
      badgeColor: 'bg-indigo-100 text-indigo-800',
      icon: Zap,
      onClick: () => navigate('/history'),
    },
    {
      label: 'Updated Today',
      value: stats.updated_today,
      caption: 'New Editions / Revisions',
      badge: 'Change Detected',
      badgeColor: 'bg-amber-100 text-amber-800 font-bold',
      icon: ArrowUpRight,
      onClick: () => navigate('/tables?status=UPDATED'),
    },
    {
      label: 'No New Data Today',
      value: stats.no_new_data_today,
      caption: 'Baseline Match Verified',
      badge: 'Unchanged',
      badgeColor: 'bg-emerald-100 text-emerald-800',
      icon: MinusCircle,
      onClick: () => navigate('/tables?status=NO_NEW_DATA'),
    },
    {
      label: 'Unavailable Today',
      value: stats.unavailable_today,
      caption: stats.unavailable_today > 0 ? 'Unreachable Endpoints' : 'All Reachable',
      badge: stats.unavailable_today > 0 ? 'Action Required' : 'Healthy',
      badgeColor: stats.unavailable_today > 0 ? 'bg-red-100 text-red-800 font-bold' : 'bg-emerald-100 text-emerald-800',
      icon: XCircle,
      onClick: () => navigate('/tables?status=SOURCE_UNAVAILABLE'),
    },
    {
      label: 'Errors Today',
      value: stats.errors_today,
      caption: stats.errors_today > 0 ? 'Failures Logged' : 'Zero Errors',
      badge: stats.errors_today > 0 ? 'Exception Logged' : 'Clean Run',
      badgeColor: stats.errors_today > 0 ? 'bg-red-100 text-red-800 font-bold' : 'bg-emerald-100 text-emerald-800',
      icon: AlertTriangle,
      onClick: () => navigate('/tables?status=ERROR'),
    },
    {
      label: 'Emails Sent Today',
      value: stats.emails_sent_today,
      caption: 'Delivered Alerts',
      badge: 'SMTP Delivered',
      badgeColor: 'bg-emerald-100 text-emerald-800',
      icon: Mail,
      onClick: () => navigate('/notifications?status=SENT'),
    },
    {
      label: 'Emails Failed Today',
      value: stats.emails_failed_today,
      caption: stats.emails_failed_today > 0 ? 'Failed Deliveries' : 'Zero Failures',
      badge: stats.emails_failed_today > 0 ? 'Delivery Error' : 'All Sent',
      badgeColor: stats.emails_failed_today > 0 ? 'bg-red-100 text-red-800 font-bold' : 'bg-emerald-100 text-emerald-800',
      icon: MailX,
      onClick: () => navigate('/notifications?status=FAILED'),
    },
  ];

  return (
    <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
      {cards.map((card, idx) => {
        const Icon = card.icon;
        return (
          <div
            key={idx}
            onClick={card.onClick}
            className="group relative rounded-xl border border-slate-200/90 bg-white p-4 shadow-sm hover:shadow-md hover:border-blue-400 cursor-pointer transition-all duration-200 flex flex-col justify-between"
          >
            <div>
              <div className="flex items-center justify-between">
                <span className="text-xs font-semibold text-slate-500 uppercase tracking-wider">
                  {card.label}
                </span>
                <div className="rounded-lg bg-slate-50 p-1.5 text-slate-600 group-hover:bg-blue-50 group-hover:text-blue-600 transition">
                  <Icon className="h-4 w-4" />
                </div>
              </div>
              <div className="mt-2 text-2xl font-black text-slate-900 tracking-tight">
                {card.value}
              </div>
            </div>

            <div className="mt-3 flex items-center justify-between border-t border-slate-100 pt-2 text-[11px]">
              <span className="text-slate-500 truncate max-w-[130px]">{card.caption}</span>
              <span className={`px-2 py-0.5 rounded-full text-[10px] font-semibold ${card.badgeColor}`}>
                {card.badge}
              </span>
            </div>
          </div>
        );
      })}
    </div>
  );
};
