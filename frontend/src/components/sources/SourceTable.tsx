import React, { useState } from 'react';
import type { SourceSummaryItem } from '../../types';
import { StatusPill } from '../common/StatusPill';
import { ExternalLink, Search, ShieldAlert } from 'lucide-react';

interface SourceTableProps {
  sources: SourceSummaryItem[];
}

export const SourceTable: React.FC<SourceTableProps> = ({ sources }) => {
  const [search, setSearch] = useState('');

  const filtered = sources.filter(
    (s) =>
      s.source_name.toLowerCase().includes(search.toLowerCase()) ||
      s.organization.toLowerCase().includes(search.toLowerCase()) ||
      s.publication_name.toLowerCase().includes(search.toLowerCase())
  );

  return (
    <div className="rounded-xl border border-slate-200 bg-white shadow-sm overflow-hidden">
      {/* Top search & isolation notice */}
      <div className="p-4 border-b border-slate-200 flex flex-col sm:flex-row items-stretch sm:items-center justify-between gap-3 bg-slate-50/50">
        <div className="relative max-w-sm">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-slate-400" />
          <input
            type="text"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search sources by name or organization..."
            className="w-full rounded-md border border-slate-300 pl-9 pr-3 py-1.5 text-xs focus:border-blue-500 focus:outline-none"
          />
        </div>

        <div className="flex items-center gap-1.5 text-[11px] text-blue-800 bg-blue-50 border border-blue-200 px-3 py-1 rounded-md">
          <ShieldAlert className="h-3.5 w-3.5 text-blue-600 flex-shrink-0" />
          <span>
            <strong>API Isolation Enforced:</strong> Table API endpoints remain strictly table-scoped and never mutate parent source URLs.
          </span>
        </div>
      </div>

      {/* Table */}
      <div className="overflow-x-auto">
        <table className="w-full text-left text-xs">
          <thead className="bg-slate-50 text-slate-700 font-bold border-b border-slate-200 uppercase text-[11px] tracking-wider">
            <tr>
              <th className="px-5 py-3">Source & Organization</th>
              <th className="px-5 py-3">Tables</th>
              <th className="px-5 py-3">Access Strategy</th>
              <th className="px-5 py-3">API Status</th>
              <th className="px-5 py-3">Failures</th>
              <th className="px-5 py-3">Last Successful</th>
              <th className="px-5 py-3">Action</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {filtered.length === 0 ? (
              <tr>
                <td colSpan={7} className="text-center py-8 text-slate-400">
                  No government data sources match search.
                </td>
              </tr>
            ) : (
              filtered.map((s) => (
                <tr key={s.source_id} className="hover:bg-slate-50/70 transition">
                  <td className="px-5 py-3.5">
                    <div className="font-bold text-slate-900">{s.source_name}</div>
                    <div className="text-[11px] text-slate-500">{s.organization}</div>
                    <div className="text-[11px] text-slate-400 truncate max-w-xs mt-0.5">{s.publication_name}</div>
                  </td>

                  <td className="px-5 py-3.5">
                    <span className="font-bold text-blue-600 font-mono text-sm">{s.table_count}</span>
                    <div className="text-[10px] text-slate-400 truncate max-w-[140px]" title={s.table_numbers}>
                      {s.table_numbers || 'None'}
                    </div>
                  </td>

                  <td className="px-5 py-3.5 font-medium text-slate-700">
                    <span className="bg-slate-100 text-slate-800 px-2 py-0.5 rounded text-[11px] font-semibold">
                      {s.access_method}
                    </span>
                  </td>

                  <td className="px-5 py-3.5">
                    <StatusPill status={s.api_status} />
                  </td>

                  <td className="px-5 py-3.5">
                    <span
                      className={`font-bold font-mono px-2 py-0.5 rounded text-xs ${
                        s.failure_count > 0 ? 'bg-red-100 text-red-700' : 'bg-emerald-100 text-emerald-800'
                      }`}
                    >
                      {s.failure_count}
                    </span>
                  </td>

                  <td className="px-5 py-3.5 text-slate-600 text-[11px]">
                    <div>{s.last_successful_check || 'Never'}</div>
                    {s.last_failed_check && (
                      <div className="text-red-500 text-[10px]">Failed: {s.last_failed_check}</div>
                    )}
                  </td>

                  <td className="px-5 py-3.5">
                    <a
                      href={s.source_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1 rounded border border-slate-300 bg-white px-2.5 py-1 text-xs font-semibold text-slate-700 hover:bg-slate-50 transition"
                    >
                      <ExternalLink className="h-3 w-3 text-slate-500" />
                      Open
                    </a>
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
};
