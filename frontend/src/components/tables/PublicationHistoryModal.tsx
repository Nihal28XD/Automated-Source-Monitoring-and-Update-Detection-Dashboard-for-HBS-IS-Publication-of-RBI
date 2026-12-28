import React, { useEffect, useState } from 'react';
import { Modal } from '../common/Modal';
import { tablesApi } from '../../api/tables';
import type { TableItem, TablePublicationsData } from '../../types';
import { CheckCircle2, XCircle, Calendar } from 'lucide-react';
import { LoadingSkeleton } from '../common/LoadingSkeleton';

interface PublicationHistoryModalProps {
  isOpen: boolean;
  onClose: () => void;
  table: TableItem | null;
}

export const PublicationHistoryModal: React.FC<PublicationHistoryModalProps> = ({
  isOpen,
  onClose,
  table,
}) => {
  const [activeTab, setActiveTab] = useState<'accepted' | 'rejected'>('accepted');
  const [dateFilter, setDateFilter] = useState('all');
  const [startDate, setStartDate] = useState('');
  const [endDate, setEndDate] = useState('');
  const [loading, setLoading] = useState(false);
  const [data, setData] = useState<TablePublicationsData | null>(null);

  useEffect(() => {
    if (isOpen && table) {
      loadPublications();
    }
  }, [isOpen, table, dateFilter, startDate, endDate]);

  const loadPublications = async () => {
    if (!table) return;
    try {
      setLoading(true);
      const res = await tablesApi.getTablePublications(
        table.table_number,
        dateFilter,
        dateFilter === 'custom' ? startDate : undefined,
        dateFilter === 'custom' ? endDate : undefined
      );
      setData(res);
    } catch (err: any) {
      console.error('Failed to load publications:', err);
    } finally {
      setLoading(false);
    }
  };

  if (!table) return null;

  const acceptedList = data?.accepted_publications || data?.publications || [];
  const rejectedList = data?.rejected_candidates || [];

  return (
    <Modal
      isOpen={isOpen}
      onClose={onClose}
      title={`📚 Monitored Publications — Table ${table.table_number}`}
      subtitle={table.table_name}
      maxWidth="5xl"
    >
      {/* Date Filter Toolbar */}
      <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-3 bg-slate-50 p-3 rounded-lg border border-slate-200 mb-4 text-xs">
        <div className="flex items-center gap-2">
          <Calendar className="h-4 w-4 text-slate-500" />
          <span className="font-semibold text-slate-700">Filter By Date:</span>
          <select
            value={dateFilter}
            onChange={(e) => setDateFilter(e.target.value)}
            className="rounded border border-slate-300 bg-white px-2.5 py-1 text-xs text-slate-800"
          >
            <option value="all">All Records</option>
            <option value="1y">Last 1 Year</option>
            <option value="3y">Last 3 Years</option>
            <option value="5y">Last 5 Years</option>
            <option value="custom">Custom Range</option>
          </select>
        </div>

        {dateFilter === 'custom' && (
          <div className="flex items-center gap-2">
            <input
              type="date"
              value={startDate}
              onChange={(e) => setStartDate(e.target.value)}
              className="rounded border border-slate-300 bg-white px-2 py-1 text-xs"
            />
            <span>to</span>
            <input
              type="date"
              value={endDate}
              onChange={(e) => setEndDate(e.target.value)}
              className="rounded border border-slate-300 bg-white px-2 py-1 text-xs"
            />
          </div>
        )}
      </div>

      {/* Targeting Configuration Card */}
      <div className="rounded-lg bg-slate-50 border border-slate-200 p-3.5 mb-4 text-xs text-slate-700 space-y-1">
        <div>
          🎯 <strong>Publication Target:</strong>{' '}
          <code className="bg-white px-1.5 py-0.5 rounded border border-slate-200">{table.publication_target || 'Not configured'}</code> · 📂{' '}
          <strong>Section:</strong>{' '}
          <code className="bg-white px-1.5 py-0.5 rounded border border-slate-200">{table.publication_section || 'Not configured'}</code> · 🏷️{' '}
          <strong>Variant:</strong>{' '}
          <code className="bg-white px-1.5 py-0.5 rounded border border-slate-200">{table.publication_variant || 'None'}</code>
        </div>
        <div>
          🔑 <strong>Keywords:</strong> <code>{table.publication_keywords || 'None'}</code> · 🚫 <strong>Exclude:</strong>{' '}
          <code>{table.publication_exclude_keywords || 'None'}</code>
        </div>
        <div>
          🌐 <strong>Endpoint:</strong>{' '}
          <a
            href={table.monitoring_endpoint_url || table.source_url}
            target="_blank"
            rel="noopener noreferrer"
            className="text-blue-600 hover:underline"
          >
            {table.monitoring_endpoint_url || table.source_url}
          </a>
        </div>
      </div>

      {/* Tabs */}
      <div className="flex border-b border-slate-200 mb-4">
        <button
          onClick={() => setActiveTab('accepted')}
          className={`px-4 py-2 text-xs font-bold border-b-2 -mb-px flex items-center gap-1.5 transition ${
            activeTab === 'accepted'
              ? 'border-emerald-600 text-emerald-700'
              : 'border-transparent text-slate-500 hover:text-slate-800'
          }`}
        >
          <CheckCircle2 className="h-4 w-4" />
          Accepted Publications ({acceptedList.length})
        </button>

        <button
          onClick={() => setActiveTab('rejected')}
          className={`px-4 py-2 text-xs font-bold border-b-2 -mb-px flex items-center gap-1.5 transition ${
            activeTab === 'rejected'
              ? 'border-red-600 text-red-700'
              : 'border-transparent text-slate-500 hover:text-slate-800'
          }`}
        >
          <XCircle className="h-4 w-4" />
          Rejected Candidates ({rejectedList.length})
        </button>
      </div>

      {/* Content */}
      {loading ? (
        <LoadingSkeleton rows={4} />
      ) : activeTab === 'accepted' ? (
        <div className="space-y-3">
          {acceptedList.length === 0 ? (
            <div className="text-center py-8 text-xs text-slate-400">
              No accepted publication records found for this period.
            </div>
          ) : (
            acceptedList.map((pub, idx) => (
              <div
                key={idx}
                className="rounded-lg border border-slate-200 bg-white p-3.5 hover:border-slate-300 shadow-sm text-xs space-y-1"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-bold text-slate-900">
                    {idx + 1}. {pub.title}
                  </span>
                  <span className="bg-emerald-100 text-emerald-800 text-[10px] font-semibold px-2 py-0.5 rounded">
                    {pub.status}
                  </span>
                </div>

                <div className="text-slate-600 text-[11px] flex flex-wrap items-center gap-x-2.5 gap-y-1">
                  <span>
                    📅 Reporting Period:{' '}
                    <strong className="text-purple-700 bg-purple-50 px-1.5 py-0.5 rounded border border-purple-200">
                      {pub.reporting_period || pub.period || '—'}
                    </strong>
                  </span>
                  <span>·</span>
                  <span>
                    🕒 Source Upload Date:{' '}
                    <strong className="text-slate-800 bg-slate-100 px-1.5 py-0.5 rounded" title={pub.source_date_evidence || 'Source upload date'}>
                      {pub.source_last_updated_at
                        ? new Date(pub.source_last_updated_at).toLocaleDateString('en-GB')
                        : pub.uploaded_date && pub.uploaded_date !== '—'
                        ? pub.uploaded_date
                        : pub.publication_date && pub.publication_date !== '—'
                        ? pub.publication_date
                        : 'Upload date unavailable'}
                    </strong>
                  </span>
                  <span>·</span>
                  <span>
                    🤖 System Detected: <strong className="text-slate-700">{pub.detected_at || '—'}</strong>
                  </span>
                  <span>·</span>
                  <span>Access: <code>{pub.access_method_used}</code></span>
                </div>

                <div className="truncate text-slate-500 text-[11px]">
                  URL:{' '}
                  {pub.url && pub.url !== '—' ? (
                    <a href={pub.url} target="_blank" rel="noreferrer" className="text-blue-600 hover:underline">
                      {pub.url}
                    </a>
                  ) : (
                    '—'
                  )}
                  {pub.file_name && <span> · File: <code>{pub.file_name}</code></span>}
                </div>

                <div className="text-[11px] font-mono text-slate-600">
                  🔑 <strong>SHA-256:</strong> <code>{pub.file_hash}</code>
                </div>
              </div>
            ))
          )}
        </div>
      ) : (
        <div className="space-y-3">
          {rejectedList.length === 0 ? (
            <div className="text-center py-8 text-xs text-slate-400">
              No candidate records rejected for this table. All items matched table criteria.
            </div>
          ) : (
            rejectedList.map((rej, idx) => (
              <div
                key={idx}
                className="rounded-lg border border-red-100 bg-red-50/40 p-3.5 text-xs space-y-1"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-bold text-slate-900">
                    {idx + 1}. {rej.title}
                  </span>
                  <span className="bg-red-100 text-red-800 text-[10px] font-bold px-1.5 py-0.5 rounded">
                    REJECTED
                  </span>
                </div>

                <div className="text-[11px] text-red-700 font-medium">
                  🚫 <strong>Reason:</strong> {rej.reason || rej.rejection_reason || 'Rejection rule applied'}
                </div>

                {rej.url && (
                  <div className="truncate text-[11px] text-slate-500">
                    URL: <a href={rej.url} target="_blank" rel="noreferrer" className="text-blue-600 hover:underline">{rej.url}</a>
                  </div>
                )}
              </div>
            ))
          )}
        </div>
      )}
    </Modal>
  );
};
