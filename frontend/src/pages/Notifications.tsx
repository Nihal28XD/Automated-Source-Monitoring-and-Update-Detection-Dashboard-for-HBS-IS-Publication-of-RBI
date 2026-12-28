import React, { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useSearchParams } from 'react-router-dom';
import { Header } from '../components/layout/Header';
import { NotificationStatsCards } from '../components/notifications/NotificationStatsCards';
import { NotificationTable } from '../components/notifications/NotificationTable';
import { Pagination } from '../components/common/Pagination';
import { LoadingSkeleton } from '../components/common/LoadingSkeleton';
import { ErrorBanner } from '../components/common/ErrorBanner';
import { notificationsApi } from '../api/notifications';
import { Search, X } from 'lucide-react';

export const Notifications: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(25);
  const [search, setSearch] = useState('');

  const statusFilter = searchParams.get('status') || 'All';

  const { data: stats } = useQuery({
    queryKey: ['notifications', 'stats'],
    queryFn: notificationsApi.getStats,
  });

  const {
    data,
    isLoading: isTableLoading,
    isError,
    error,
    refetch,
  } = useQuery({
    queryKey: ['notifications', 'list', page, pageSize, statusFilter, search],
    queryFn: () =>
      notificationsApi.getNotifications({
        page,
        page_size: pageSize,
        delivery_status: statusFilter !== 'All' ? statusFilter : undefined,
        search: search || undefined,
      }),
  });

  const handleStatusChange = (val: string) => {
    if (val === 'All') {
      searchParams.delete('status');
    } else {
      searchParams.set('status', val);
    }
    setSearchParams(searchParams);
    setPage(1);
  };

  return (
    <div className="flex-1 pb-12">
      <Header
        title="Outbound Notifications"
        subtitle="Outbound email delivery status, recipient logs, and SMTP delivery diagnostics"
      />

      <div className="p-8 max-w-7xl mx-auto space-y-6">
        {stats && <NotificationStatsCards stats={stats} />}

        {/* Filter Toolbar */}
        <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm flex flex-col sm:flex-row items-stretch sm:items-center justify-between gap-3 text-xs">
          <div className="relative max-w-sm flex-1">
            <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-slate-400" />
            <input
              type="text"
              value={search}
              onChange={(e) => {
                setSearch(e.target.value);
                setPage(1);
              }}
              placeholder="Search notifications by recipient, table, or subject..."
              className="w-full rounded-md border border-slate-300 pl-8 pr-7 py-1.5 text-xs focus:border-blue-500 focus:outline-none"
            />
            {search && (
              <button
                onClick={() => {
                  setSearch('');
                  setPage(1);
                }}
                className="absolute right-2 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            )}
          </div>

          <div className="flex items-center gap-2">
            <span className="text-slate-500 font-semibold">Delivery Status:</span>
            <select
              value={statusFilter}
              onChange={(e) => handleStatusChange(e.target.value)}
              className="rounded-md border border-slate-300 bg-white px-3 py-1.5 text-xs text-slate-800 focus:border-blue-500 focus:outline-none"
            >
              <option value="All">All Statuses</option>
              <option value="SENT">SENT (Delivered)</option>
              <option value="FAILED">FAILED (Exception)</option>
              <option value="PENDING">PENDING</option>
            </select>
          </div>
        </div>

        {/* Table & Pagination */}
        {isTableLoading ? (
          <LoadingSkeleton rows={6} />
        ) : isError ? (
          <ErrorBanner message={(error as any)?.message} onRetry={() => refetch()} />
        ) : data ? (
          <div className="space-y-4">
            <NotificationTable notifications={data.items} />

            <Pagination
              currentPage={data.page}
              totalPages={data.total_pages}
              totalItems={data.total}
              pageSize={data.page_size}
              onPageChange={(p) => setPage(p)}
              onPageSizeChange={(sz) => {
                setPageSize(sz);
                setPage(1);
              }}
            />
          </div>
        ) : null}
      </div>
    </div>
  );
};
