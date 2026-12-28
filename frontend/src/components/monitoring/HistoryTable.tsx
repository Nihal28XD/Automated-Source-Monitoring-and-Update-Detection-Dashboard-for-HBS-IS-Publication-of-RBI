import React from 'react';
import type { MonitoringHistoryRecord } from '../../types';
import { StatusPill } from '../common/StatusPill';
import { ExternalLink } from 'lucide-react';

interface HistoryTableProps {
  items: MonitoringHistoryRecord[];
}

export const HistoryTable: React.FC<HistoryTableProps> = ({ items }) => {
  return (
    <div className="rounded-xl border border-slate-200 bg-white shadow-sm overflow-hidden">
      <div className="overflow-x-auto">
        <table className="w-full text-left text-xs">
          <thead className="bg-slate-50 text-slate-700 font-bold border-b border-slate-200 uppercase text-[11px] tracking-wider">
            <tr>
              <th className="px-5 py-3">Timestamp (UTC)</th>
              <th className="px-5 py-3">Table / Source</th>
              <th className="px-5 py-3">Publication Title</th>
              <th className="px-5 py-3">Status</th>
              <th className="px-5 py-3">Method & Latency</th>
              <th className="px-5 py-3">SHA-256 Hash</th>
              <th className="px-5 py-3">Remarks</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {items.length === 0 ? (
              <tr>
                <td colSpan={7} className="text-center py-10 text-slate-400">
                  No historical monitoring records match criteria.
                </td>
              </tr>
            ) : (
              items.map((h) => (
                <tr key={h.history_id} className="hover:bg-slate-50/70 transition">
                  <td className="px-5 py-3 font-mono text-[11px] text-slate-600 whitespace-nowrap">
                    {h.detected_at}
                  </td>

                  <td className="px-5 py-3">
                    {h.table_number ? (
                      <div className="font-bold text-slate-900">
                        Table {h.table_number}
                        {h.table_name && <span className="font-normal text-slate-600"> — {h.table_name}</span>}
                      </div>
                    ) : (
                      <div className="font-bold text-slate-900">{h.source_name}</div>
                    )}
                    <div className="text-[11px] text-slate-500">{h.organization}</div>
                  </td>

                  <td className="px-5 py-3 text-slate-800">
                    <div className="font-medium truncate max-w-xs" title={h.publication_name}>
                      {h.publication_name}
                    </div>
                    <div className="text-[10px] text-slate-500 flex flex-wrap items-center gap-x-2 gap-y-0.5 mt-0.5">
                      <span>
                        Period: <strong className="text-purple-700">{h.publication_period || '—'}</strong>
                      </span>
                      <span>•</span>
                      <span>
                        Upload:{' '}
                        <span className="text-slate-700">
                          {h.source_last_updated_at
                            ? new Date(h.source_last_updated_at).toLocaleDateString('en-GB')
                            : h.uploaded_date && h.uploaded_date !== '—'
                            ? h.uploaded_date
                            : h.publication_date && h.publication_date !== 'N/A'
                            ? h.publication_date
                            : 'Upload date unavailable'}
                        </span>
                      </span>
                    </div>
                  </td>

                  <td className="px-5 py-3 whitespace-nowrap">
                    <StatusPill status={h.status} />
                  </td>

                  <td className="px-5 py-3 whitespace-nowrap">
                    <div className="font-medium text-slate-800">{h.access_method_used}</div>
                    <div className="text-[10px] font-mono text-slate-500">{h.response_time_ms} ms</div>
                  </td>

                  <td className="px-5 py-3 font-mono text-[11px] text-slate-600">
                    {h.hash_value ? (
                      <span title={h.hash_value}>
                        {h.hash_value.slice(0, 12)}...{h.hash_value.slice(-6)}
                      </span>
                    ) : (
                      '—'
                    )}
                  </td>

                  <td className="px-5 py-3 text-slate-500 text-[11px] max-w-xs">
                    <div className="truncate" title={h.remarks || ''}>
                      {h.remarks || '—'}
                    </div>
                    {h.source_url && (
                      <a
                        href={h.source_url}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex items-center gap-1 text-[10px] text-blue-600 hover:underline mt-0.5"
                      >
                        <ExternalLink className="h-2.5 w-2.5" /> Source Link
                      </a>
                    )}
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
