import React, { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Header } from '../components/layout/Header';
import { HistoryFilters } from '../components/monitoring/HistoryFilters';
import { HistoryTable } from '../components/monitoring/HistoryTable';
import { Pagination } from '../components/common/Pagination';
import { LoadingSkeleton } from '../components/common/LoadingSkeleton';
import { ErrorBanner } from '../components/common/ErrorBanner';
import { monitoringApi } from '../api/monitoring';
import { sourcesApi } from '../api/sources';

export const MonitoringHistory: React.FC = () => {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(25);
  const [searchTerm, setSearchTerm] = useState('');
  const [statusFilter, setStatusFilter] = useState('All');
  const [orgFilter, setOrgFilter] = useState('All');

  // Query sources for organization filter options
  const { data: sourcesData } = useQuery({
    queryKey: ['sources'],
    queryFn: sourcesApi.getSources,
  });

  const organizations: string[] = Array.from(
    new Set((sourcesData?.sources || []).map((s: { organization?: string }) => s.organization).filter((Boolean as unknown) as (x: unknown) => x is string))
  ).sort();

  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ['monitoring', 'history', page, pageSize, searchTerm, statusFilter, orgFilter],
    queryFn: () =>
      monitoringApi.getHistory({
        page,
        page_size: pageSize,
        search: searchTerm || undefined,
        status: statusFilter,
        organization: orgFilter,
      }),
  });

  const handleClearFilters = () => {
    setSearchTerm('');
    setStatusFilter('All');
    setOrgFilter('All');
    setPage(1);
  };

  return (
    <div className="flex-1 pb-12">
      <Header
        title="Monitoring History"
        subtitle="Historical verification audit trail, response latency, and document changes"
      />

      <div className="p-8 max-w-7xl mx-auto space-y-6">
        <HistoryFilters
          searchTerm={searchTerm}
          onSearchChange={(val) => {
            setSearchTerm(val);
            setPage(1);
          }}
          statusFilter={statusFilter}
          onStatusChange={(val) => {
            setStatusFilter(val);
            setPage(1);
          }}
          orgFilter={orgFilter}
          onOrgChange={(val) => {
            setOrgFilter(val);
            setPage(1);
          }}
          onClear={handleClearFilters}
          organizations={organizations}
        />

        {isLoading ? (
          <LoadingSkeleton rows={8} />
        ) : isError ? (
          <ErrorBanner message={(error as any)?.message} onRetry={() => refetch()} />
        ) : data ? (
          <div className="space-y-4">
            <HistoryTable items={data.items} />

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
