import React from 'react';
import type { NotificationRecord } from '../../types';
import { StatusPill } from '../common/StatusPill';

interface NotificationTableProps {
  notifications: NotificationRecord[];
}

export const NotificationTable: React.FC<NotificationTableProps> = ({ notifications }) => {
  return (
    <div className="rounded-xl border border-slate-200 bg-white shadow-sm overflow-hidden">
      <div className="overflow-x-auto">
        <table className="w-full text-left text-xs">
          <thead className="bg-slate-50 text-slate-700 font-bold border-b border-slate-200 uppercase text-[11px] tracking-wider">
            <tr>
              <th className="px-5 py-3">Timestamp (UTC)</th>
              <th className="px-5 py-3">Source / Table</th>
              <th className="px-5 py-3">Type</th>
              <th className="px-5 py-3">Recipient</th>
              <th className="px-5 py-3">Delivery Status</th>
              <th className="px-5 py-3">Subject & Details</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {notifications.length === 0 ? (
              <tr>
                <td colSpan={6} className="text-center py-10 text-slate-400">
                  No notification records match criteria. Notifications trigger when publication changes are detected.
                </td>
              </tr>
            ) : (
              notifications.map((n) => (
                <tr key={n.id} className="hover:bg-slate-50/70 transition">
                  <td className="px-5 py-3.5 font-mono text-[11px] text-slate-600 whitespace-nowrap">
                    {n.sent_at}
                  </td>

                  <td className="px-5 py-3.5">
                    {n.table_number ? (
                      <div className="font-bold text-slate-900">
                        Table {n.table_number}
                        {n.table_name && <span className="font-normal text-slate-600"> — {n.table_name}</span>}
                      </div>
                    ) : (
                      <div className="font-bold text-slate-900">{n.source_name || 'System Notification'}</div>
                    )}
                  </td>

                  <td className="px-5 py-3.5">
                    <span className="font-semibold bg-slate-100 text-slate-700 px-2 py-0.5 rounded text-[10px]">
                      {n.notification_type}
                    </span>
                  </td>

                  <td className="px-5 py-3.5 font-mono text-slate-800">
                    <code className="bg-slate-50 px-1 py-0.5 rounded border border-slate-200 text-[11px]">
                      {n.recipient}
                    </code>
                  </td>

                  <td className="px-5 py-3.5 whitespace-nowrap">
                    <StatusPill status={n.delivery_status} />
                  </td>

                  <td className="px-5 py-3.5 text-[11px] text-slate-600 max-w-sm">
                    <div className="font-semibold text-slate-800 truncate" title={n.subject}>
                      {n.subject}
                    </div>
                    {n.error_message && n.error_message !== 'None' && (
                      <div className="text-red-600 truncate mt-0.5" title={n.error_message}>
                        Error: {n.error_message}
                      </div>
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
