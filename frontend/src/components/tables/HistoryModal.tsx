import React, { useEffect, useState } from 'react';
import { Modal } from '../common/Modal';
import { tablesApi } from '../../api/tables';
import type { TableHistoryItem, TableItem, TableNotificationItem } from '../../types';
import { StatusPill } from '../common/StatusPill';
import { Clock, Bell } from 'lucide-react';
import { LoadingSkeleton } from '../common/LoadingSkeleton';

interface HistoryModalProps {
  isOpen: boolean;
  onClose: () => void;
  table: TableItem | null;
}

export const HistoryModal: React.FC<HistoryModalProps> = ({
  isOpen,
  onClose,
  table,
}) => {
  const [activeTab, setActiveTab] = useState<'checks' | 'alerts'>('checks');
  const [loading, setLoading] = useState(false);
  const [checks, setChecks] = useState<TableHistoryItem[]>([]);
  const [alerts, setAlerts] = useState<TableNotificationItem[]>([]);

  useEffect(() => {
    if (isOpen && table) {
      loadData();
    }
  }, [isOpen, table]);

  const loadData = async () => {
    if (!table) return;
    try {
      setLoading(true);
      const [histRes, notifRes] = await Promise.all([
        tablesApi.getTableHistory(table.table_number, 20),
        tablesApi.getTableNotifications(table.table_number, 10),
      ]);
      setChecks(histRes);
      setAlerts(notifRes);
    } catch (err: any) {
      console.error('Failed to load table history:', err);
    } finally {
      setLoading(false);
    }
  };

  if (!table) return null;

  return (
    <Modal
      isOpen={isOpen}
      onClose={onClose}
      title={`📜 Monitoring History & Audit Trail — Table ${table.table_number}`}
      subtitle={table.table_name}
      maxWidth="4xl"
    >
      <div className="flex border-b border-slate-200 mb-4">
        <button
          onClick={() => setActiveTab('checks')}
          className={`px-4 py-2 text-xs font-bold border-b-2 -mb-px flex items-center gap-1.5 transition ${
            activeTab === 'checks'
              ? 'border-blue-600 text-blue-600'
              : 'border-transparent text-slate-500 hover:text-slate-800'
          }`}
        >
          <Clock className="h-4 w-4" />
          Endpoint Checks ({checks.length})
        </button>

        <button
          onClick={() => setActiveTab('alerts')}
          className={`px-4 py-2 text-xs font-bold border-b-2 -mb-px flex items-center gap-1.5 transition ${
            activeTab === 'alerts'
              ? 'border-blue-600 text-blue-600'
              : 'border-transparent text-slate-500 hover:text-slate-800'
          }`}
        >
          <Bell className="h-4 w-4" />
          Alerts Sent ({alerts.length})
        </button>
      </div>

      {loading ? (
        <LoadingSkeleton rows={4} />
      ) : activeTab === 'checks' ? (
        <div className="space-y-3">
          {checks.length === 0 ? (
            <div className="text-center py-8 text-xs text-slate-400">
              No historical checks recorded yet.
            </div>
          ) : (
            checks.map((h) => (
              <div
                key={h.id}
                className="p-3.5 rounded-lg border border-slate-200 bg-white hover:border-slate-300 shadow-sm text-xs space-y-1"
              >
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-2">
                    <span className="font-bold text-slate-900">{h.detected_at}</span>
                    <StatusPill status={h.status} />
                  </div>
                  <span className="text-[11px] font-mono text-slate-500">
                    {h.response_time_ms} ms · {h.access_method_used}
                  </span>
                </div>

                <div className="text-slate-700">
                  Publication: <em>{h.publication_title || 'N/A'}</em> (Date: {h.publication_date || 'N/A'})
                </div>

                {h.remarks && (
                  <div className="text-[11px] text-slate-500">
                    Remarks: <span>{h.remarks}</span>
                  </div>
                )}
              </div>
            ))
          )}
        </div>
      ) : (
        <div className="space-y-3">
          {alerts.length === 0 ? (
            <div className="text-center py-8 text-xs text-slate-400">
              No notification alerts triggered for this table.
            </div>
          ) : (
            alerts.map((n) => (
              <div
                key={n.id}
                className="p-3.5 rounded-lg border border-slate-200 bg-white hover:border-slate-300 shadow-sm text-xs space-y-1"
              >
                <div className="flex items-center justify-between">
                  <span className="font-bold text-slate-900">{n.sent_at}</span>
                  <StatusPill status={n.delivery_status} />
                </div>
                <div className="text-slate-700">
                  To: <code className="bg-slate-100 px-1 py-0.5 rounded">{n.recipient}</code> · Subject:{' '}
                  <strong>{n.subject}</strong>
                </div>
                {n.error_message && (
                  <div className="text-[11px] text-red-600">Error: {n.error_message}</div>
                )}
              </div>
            ))
          )}
        </div>
      )}
    </Modal>
  );
};
