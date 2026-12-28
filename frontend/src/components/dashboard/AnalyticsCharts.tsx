import React from 'react';
import type { OrgStatItem, TrendItem } from '../../types';

interface AnalyticsChartsProps {
  statusDistribution: Record<string, number>;
  totalTables: number;
  orgStats: OrgStatItem[];
  trend: TrendItem[];
}

export const AnalyticsCharts: React.FC<AnalyticsChartsProps> = ({
  statusDistribution,
  totalTables,
  orgStats,
  trend,
}) => {
  const topOrgs = orgStats.slice(0, 6);
  const maxOrgCount = Math.max(...topOrgs.map((o) => o.count), 1);

  const statusColors: Record<string, { bg: string; text: string; fill: string }> = {
    UPDATED: { bg: 'bg-emerald-500', text: 'text-emerald-700', fill: '#10b981' },
    NO_NEW_DATA: { bg: 'bg-slate-500', text: 'text-slate-700', fill: '#64748b' },
    PUBLICATION_DELAYED: { bg: 'bg-amber-500', text: 'text-amber-700', fill: '#f59e0b' },
    SOURCE_UNAVAILABLE: { bg: 'bg-red-500', text: 'text-red-700', fill: '#ef4444' },
    ERROR: { bg: 'bg-red-600', text: 'text-red-800', fill: '#dc2626' },
  };

  const maxTrendChecked = Math.max(...trend.map((t) => t.checked), 1);

  return (
    <div className="grid grid-cols-1 lg:grid-cols-3 gap-6 mb-6">
      {/* Chart A: Status Distribution */}
      <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm flex flex-col justify-between">
        <div>
          <h3 className="text-xs font-bold text-slate-800 uppercase tracking-wider mb-1">
            A. Status Distribution
          </h3>
          <p className="text-[11px] text-slate-500 mb-4">Breakdown across {totalTables} monitored tables</p>

          <div className="space-y-3">
            {Object.entries(statusDistribution).map(([stat, count]) => {
              const pct = totalTables > 0 ? Math.round((count / totalTables) * 100) : 0;
              const style = statusColors[stat] || { bg: 'bg-blue-500', text: 'text-blue-700', fill: '#3b82f6' };
              return (
                <div key={stat} className="text-xs">
                  <div className="flex justify-between items-center mb-1">
                    <span className="font-semibold text-slate-700">{stat.replace(/_/g, ' ')}</span>
                    <span className="font-mono text-slate-600 font-bold">
                      {count} ({pct}%)
                    </span>
                  </div>
                  <div className="w-full bg-slate-100 rounded-full h-2 overflow-hidden">
                    <div className={`${style.bg} h-2 rounded-full`} style={{ width: `${pct}%` }} />
                  </div>
                </div>
              );
            })}
          </div>
        </div>
        <div className="mt-4 pt-3 border-t border-slate-100 text-[11px] text-slate-400 text-center">
          100% authoritative database status
        </div>
      </div>

      {/* Chart B: Tables by Organization */}
      <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm flex flex-col justify-between">
        <div>
          <h3 className="text-xs font-bold text-slate-800 uppercase tracking-wider mb-1">
            B. Tables by Organization
          </h3>
          <p className="text-[11px] text-slate-500 mb-4">Top government departments and statistical agencies</p>

          <div className="space-y-3">
            {topOrgs.map((org) => {
              const pct = Math.round((org.count / maxOrgCount) * 100);
              return (
                <div key={org.organization} className="text-xs">
                  <div className="flex justify-between items-center mb-1">
                    <span className="font-semibold text-slate-700 truncate max-w-[200px]" title={org.organization}>
                      {org.organization}
                    </span>
                    <span className="font-mono font-bold text-blue-600">{org.count} tables</span>
                  </div>
                  <div className="w-full bg-slate-100 rounded-full h-2 overflow-hidden">
                    <div className="bg-blue-600 h-2 rounded-full" style={{ width: `${pct}%` }} />
                  </div>
                </div>
              );
            })}
          </div>
        </div>
        <div className="mt-4 pt-3 border-t border-slate-100 text-[11px] text-slate-400 text-center">
          Distributed across 25 official sources
        </div>
      </div>

      {/* Chart C: Monitoring Activity Trend */}
      <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm flex flex-col justify-between">
        <div>
          <h3 className="text-xs font-bold text-slate-800 uppercase tracking-wider mb-1">
            C. Monitoring Activity (Last 7 Days)
          </h3>
          <p className="text-[11px] text-slate-500 mb-4">Daily document evaluations and change detections</p>

          {trend.length === 0 ? (
            <div className="text-xs text-slate-400 py-8 text-center">No trend data available</div>
          ) : (
            <div className="space-y-2">
              <div className="flex items-end justify-between gap-2 h-36 pt-4 pb-2 border-b border-slate-100">
                {trend.map((t, idx) => {
                  const heightPct = Math.max(10, Math.round((t.checked / maxTrendChecked) * 100));
                  return (
                    <div key={idx} className="flex-1 flex flex-col items-center gap-1 group">
                      <div className="text-[10px] font-bold text-slate-600 opacity-0 group-hover:opacity-100 transition">
                        {t.checked}
                      </div>
                      <div
                        className="w-full bg-blue-500 hover:bg-blue-600 rounded-t transition"
                        style={{ height: `${heightPct}%` }}
                        title={`${t.date}: ${t.checked} checks, ${t.updated} updates`}
                      />
                      <span className="text-[9px] text-slate-400 truncate w-full text-center">
                        {t.date.slice(5)}
                      </span>
                    </div>
                  );
                })}
              </div>
              <div className="flex items-center justify-center gap-4 text-[11px] pt-2">
                <span className="flex items-center gap-1.5 text-slate-600">
                  <span className="w-2.5 h-2.5 bg-blue-500 rounded-sm" /> Checked Tables
                </span>
                <span className="flex items-center gap-1.5 text-slate-600">
                  <span className="w-2.5 h-2.5 bg-emerald-500 rounded-sm" /> Updates Detected
                </span>
              </div>
            </div>
          )}
        </div>
        <div className="mt-4 pt-3 border-t border-slate-100 text-[11px] text-slate-400 text-center">
          Automated daytime monitoring
        </div>
      </div>
    </div>
  );
};
