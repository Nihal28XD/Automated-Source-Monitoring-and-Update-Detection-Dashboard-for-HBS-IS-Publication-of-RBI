import React, { useState, useEffect } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useSearchParams } from 'react-router-dom';
import { Header } from '../components/layout/Header';
import { PublicationQCToolbar } from '../components/tables/PublicationQCToolbar';
import { TableFilters } from '../components/tables/TableFilters';
import { TableCard } from '../components/tables/TableCard';
import { Pagination } from '../components/common/Pagination';
import { SourceConfigurationModal } from '../components/tables/SourceConfigurationModal';
import { OnboardUrlModal } from '../components/tables/OnboardUrlModal';
import { EditTableModal } from '../components/tables/EditTableModal';
import { WorkbookChangesModal } from '../components/tables/WorkbookChangesModal';
import { BulkCopyModal } from '../components/tables/BulkCopyModal';
import { PublicationHistoryModal } from '../components/tables/PublicationHistoryModal';
import { HistoryModal } from '../components/tables/HistoryModal';
import { DeleteConfirmModal } from '../components/tables/DeleteConfirmModal';
import { LoadingSkeleton } from '../components/common/LoadingSkeleton';
import { ErrorBanner } from '../components/common/ErrorBanner';
import { tablesApi } from '../api/tables';
import type { TableItem, TableBrief } from '../types';
import { Plus, CheckCircle2, AlertTriangle, Sparkles } from 'lucide-react';

export const Tables: React.FC = () => {
  const queryClient = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();

  // State from URL query or local state
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(25);
  const [searchInput, setSearchInput] = useState('');
  const [appliedSearch, setAppliedSearch] = useState('');

  const statusFilter = searchParams.get('status') || 'All Statuses';
  const [configFilter, setConfigFilter] = useState('All Configurations');
  const [activeFilter, setActiveFilter] = useState('All Tables');
  const [visibilityFilter, setVisibilityFilter] = useState('Visible Tables');
  const [freqFilter, setFreqFilter] = useState('All Frequencies');
  const [methodFilter, setMethodFilter] = useState('All Methods');
  const [sortBy, setSortBy] = useState('table_number');
  const [sortOrder, setSortOrder] = useState<'asc' | 'desc'>('asc');

  // Modal states
  const [isOnboardOpen, setIsOnboardOpen] = useState(false);
  const [isAddOpen, setIsAddOpen] = useState(false);
  const [checkingTable, setCheckingTable] = useState<TableItem | null>(null);
  const [editingTable, setEditingTable] = useState<TableItem | null>(null);
  const [reconfiguringTable, setReconfiguringTable] = useState<TableItem | null>(null);
  const [viewingChangesTable, setViewingChangesTable] = useState<TableItem | null>(null);
  const [copyingTable, setCopyingTable] = useState<TableItem | null>(null);
  const [pubsTable, setPubsTable] = useState<TableItem | null>(null);
  const [historyTable, setHistoryTable] = useState<TableItem | null>(null);
  const [deletingTable, setDeletingTable] = useState<TableItem | null>(null);
  const [feedbackMessage, setFeedbackMessage] = useState<{ type: 'success' | 'error'; text: string } | null>(null);

  useEffect(() => {
    if (!feedbackMessage) return;
    const timer = setTimeout(() => setFeedbackMessage(null), 6000);
    return () => clearTimeout(timer);
  }, [feedbackMessage]);

  // Active filter boolean
  let activeBool: boolean | undefined = undefined;
  if (activeFilter === 'Active Only') activeBool = true;
  else if (activeFilter === 'Inactive Only') activeBool = false;

  // Visibility parameter
  let hiddenParam: string = 'visible';
  if (visibilityFilter === 'Visible Tables' || visibilityFilter === 'Visible Only') hiddenParam = 'visible';
  else if (visibilityFilter === 'Hidden Tables' || visibilityFilter === 'Hidden Only') hiddenParam = 'hidden';
  else if (visibilityFilter === 'All Tables') hiddenParam = 'all';

  // Query paginated tables
  const {
    data,
    isLoading,
    isError,
    error,
    refetch,
  } = useQuery({
    queryKey: [
      'tables',
      'list',
      page,
      pageSize,
      appliedSearch,
      statusFilter,
      configFilter,
      activeFilter,
      visibilityFilter,
      freqFilter,
      methodFilter,
      sortBy,
      sortOrder,
    ],
    queryFn: () =>
      tablesApi.getTables({
        page,
        page_size: pageSize,
        search: appliedSearch || undefined,
        status: statusFilter,
        config_filter: configFilter,
        active: activeBool,
        hidden: hiddenParam,
        frequency: freqFilter,
        access_method: methodFilter,
        sort_by: sortBy,
        sort_order: sortOrder,
      }),
  });

  // Query brief tables for copy config dropdowns
  const { data: briefTables, refetch: refetchBrief } = useQuery({
    queryKey: ['tables', 'brief'],
    queryFn: tablesApi.getAllBrief,
  });

  const handleSearchSubmit = () => {
    setAppliedSearch(searchInput.trim());
    setPage(1);
  };

  const handleClearSearch = () => {
    setSearchInput('');
    setAppliedSearch('');
    setPage(1);
  };

  const handleStatusChange = (val: string) => {
    if (val === 'All' || val === 'All Statuses') {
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
        title="Table Management"
        subtitle="Manage monitored HBS-IS tables, source URLs, and access methods"
        actions={
          <div className="flex items-center gap-2">
            <button
              onClick={() => setIsOnboardOpen(true)}
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-1.5 text-xs font-semibold text-white shadow-sm hover:bg-indigo-700 active:bg-indigo-800 transition"
              title="Inspect and onboard a publication from URL"
            >
              <Sparkles className="h-4 w-4" />
              <span>Onboard from URL</span>
            </button>
            <button
              onClick={() => setIsAddOpen(true)}
              className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-1.5 text-xs font-semibold text-white shadow-sm hover:bg-blue-700 active:bg-blue-800 transition"
            >
              <Plus className="h-4 w-4" />
              <span>Add Table</span>
            </button>
          </div>
        }
      />

      <div className="p-8 max-w-7xl mx-auto space-y-6">
        {/* User Action Feedback Notification Banner */}
        {feedbackMessage && (
          <div
            className={`rounded-lg border p-4 text-xs font-semibold flex items-center justify-between shadow-sm transition ${
              feedbackMessage.type === 'success'
                ? 'bg-emerald-50 border-emerald-300 text-emerald-900'
                : 'bg-red-50 border-red-300 text-red-900'
            }`}
          >
            <div className="flex items-center gap-2">
              {feedbackMessage.type === 'success' ? (
                <CheckCircle2 className="h-4 w-4 text-emerald-600 flex-shrink-0" />
              ) : (
                <AlertTriangle className="h-4 w-4 text-red-600 flex-shrink-0" />
              )}
              <span>{feedbackMessage.text}</span>
            </div>
            <button
              onClick={() => setFeedbackMessage(null)}
              className="font-bold text-slate-400 hover:text-slate-700 px-2 text-sm"
              aria-label="Dismiss message"
            >
              ×
            </button>
          </div>
        )}

        {/* Quality Control Metrics Toolbar */}
        {data && <PublicationQCToolbar stats={data.config_stats} totalTables={data.config_stats.total_tables} />}

        {/* Filters & Search Toolbar */}
        <TableFilters
          searchTerm={searchInput}
          onSearchChange={setSearchInput}
          onSearchSubmit={handleSearchSubmit}
          onClearSearch={handleClearSearch}
          statusFilter={statusFilter}
          onStatusChange={handleStatusChange}
          configFilter={configFilter}
          onConfigChange={(val) => {
            setConfigFilter(val);
            setPage(1);
          }}
          activeFilter={activeFilter}
          onActiveChange={(val) => {
            setActiveFilter(val);
            setPage(1);
          }}
          visibilityFilter={visibilityFilter}
          onVisibilityChange={(val) => {
            setVisibilityFilter(val);
            setPage(1);
          }}
          freqFilter={freqFilter}
          onFreqChange={(val) => {
            setFreqFilter(val);
            setPage(1);
          }}
          methodFilter={methodFilter}
          onMethodChange={(val) => {
            setMethodFilter(val);
            setPage(1);
          }}
          sortBy={sortBy}
          onSortChange={(val) => {
            setSortBy(val);
            setPage(1);
          }}
          sortOrder={sortOrder}
          onSortOrderChange={(val) => {
            setSortOrder(val);
            setPage(1);
          }}
          totalFiltered={data?.total ?? 0}
          totalOverall={data?.config_stats?.total_tables ?? 183}
        />

        {/* Loading / Error / Table List */}
        {isLoading ? (
          <LoadingSkeleton rows={8} />
        ) : isError ? (
          <ErrorBanner message={(error as any)?.message} onRetry={() => refetch()} />
        ) : data && data.items.length === 0 ? (
          <div className="rounded-xl border border-slate-200 bg-white p-12 text-center text-xs text-slate-500 shadow-sm space-y-2">
            <p className="font-semibold text-slate-700">
              {visibilityFilter === 'Hidden Tables'
                ? 'No hidden tables found.'
                : 'No HBS-IS tables matched your active filter or search criteria.'}
            </p>
            {visibilityFilter === 'Hidden Tables' && (
              <p className="text-[11px] text-slate-400">
                All tables are currently visible. You can hide any table by clicking "Hide Table" on its card.
              </p>
            )}
          </div>
        ) : (
          data && (
            <div className="space-y-4">
              {data.items.map((table: TableItem, idx: number) => (
                <TableCard
                  key={table.table_number}
                  table={table}
                  index={(data.page - 1) * data.page_size + idx}
                  onConfigureSource={(t) => setReconfiguringTable(t)}
                  onViewChanges={(t) => setViewingChangesTable(t)}
                  onCopy={(t) => setCopyingTable(t)}
                  onViewHistory={(t) => setHistoryTable(t)}
                  onDelete={(t) => setDeletingTable(t)}
                  onHideToggle={(t, isHidden) => {
                    refetch();
                    refetchBrief();
                    setFeedbackMessage({
                      type: 'success',
                      text: isHidden
                        ? `Table ${t.table_number} is now hidden. Select "Hidden Tables" in the visibility filter above to view it.`
                        : `Table ${t.table_number} is now visible in the default view.`,
                    });
                  }}
                />
              ))}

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
          )
        )}
      </div>

      {/* Onboard from URL Modal (Standalone) */}
      <OnboardUrlModal
        isOpen={isOnboardOpen}
        onClose={() => setIsOnboardOpen(false)}
        onSuccess={() => {
          refetch();
          refetchBrief();
          queryClient.invalidateQueries({ queryKey: ['tables'] });
          queryClient.invalidateQueries({ queryKey: ['table'] });
          queryClient.invalidateQueries({ queryKey: ['dashboard'] });
        }}
      />

      {/* Configure Source Modal (Unified) */}
      <SourceConfigurationModal
        isOpen={Boolean(reconfiguringTable)}
        onClose={() => setReconfiguringTable(null)}
        mode="configure"
        table={reconfiguringTable}
        briefTables={(briefTables as TableBrief[]) || []}
        onSuccess={(_addedNext, message) => {
          if (message) {
            setFeedbackMessage({ type: 'success', text: message });
          }
          refetch();
          refetchBrief();
          queryClient.invalidateQueries({ queryKey: ['tables'] });
          queryClient.invalidateQueries({ queryKey: ['table'] });
          queryClient.invalidateQueries({ queryKey: ['dashboard'] });
        }}
      />

      {/* Check Table Configuration & Acquisition Modal (Unified) */}
      <SourceConfigurationModal
        isOpen={Boolean(checkingTable)}
        onClose={() => setCheckingTable(null)}
        mode="check"
        table={checkingTable}
        briefTables={(briefTables as TableBrief[]) || []}
        onSuccess={(_addedNext, message) => {
          if (message) {
            setFeedbackMessage({ type: 'success', text: message });
          }
          refetch();
          refetchBrief();
          queryClient.invalidateQueries({ queryKey: ['tables'] });
          queryClient.invalidateQueries({ queryKey: ['table'] });
          queryClient.invalidateQueries({ queryKey: ['dashboard'] });
        }}
      />

      {/* Workbook Cell Changes & Artifacts Modal */}
      <WorkbookChangesModal
        isOpen={Boolean(viewingChangesTable)}
        onClose={() => setViewingChangesTable(null)}
        table={viewingChangesTable}
      />

      {/* Add Table Modal (Save & Add Next + Copy Config) */}
      <SourceConfigurationModal
        isOpen={isAddOpen}
        onClose={() => setIsAddOpen(false)}
        mode="add"
        briefTables={(briefTables as TableBrief[]) || []}
        onSuccess={(addedNext, message) => {
          if (message) {
            setFeedbackMessage({ type: 'success', text: message });
          }
          refetch();
          refetchBrief();
          if (!addedNext) {
            setIsAddOpen(false);
          }
        }}
      />

      {/* Edit Table Modal */}
      <EditTableModal
        isOpen={Boolean(editingTable)}
        onClose={() => setEditingTable(null)}
        onSuccess={() => {
          refetch();
          refetchBrief();
        }}
        onTriggerCopy={(t) => {
          setEditingTable(null);
          setCopyingTable(t);
        }}
        onConfigureSource={(t) => {
          setEditingTable(null);
          setReconfiguringTable(t);
        }}
        table={editingTable}
      />

      {/* Bulk Copy Modal */}
      <BulkCopyModal
        isOpen={Boolean(copyingTable)}
        onClose={() => setCopyingTable(null)}
        onSuccess={() => {
          refetch();
          refetchBrief();
        }}
        sourceTable={copyingTable}
        allTables={(briefTables as TableBrief[]) || []}
      />

      {/* Publication History Modal */}
      <PublicationHistoryModal
        isOpen={Boolean(pubsTable)}
        onClose={() => setPubsTable(null)}
        table={pubsTable}
      />

      {/* History Modal */}
      <HistoryModal
        isOpen={Boolean(historyTable)}
        onClose={() => setHistoryTable(null)}
        table={historyTable}
      />

      {/* Delete Table Confirmation Modal */}
      <DeleteConfirmModal
        isOpen={Boolean(deletingTable)}
        onClose={() => setDeletingTable(null)}
        onSuccess={(deletedNum) => {
          setDeletingTable(null);
          refetch();
          refetchBrief();
          setFeedbackMessage({
            type: 'success',
            text: `Table ${deletedNum} deleted successfully.`,
          });
          if (data && data.items.length === 1 && page > 1) {
            setPage(page - 1);
          }
        }}
        table={deletingTable}
      />
    </div>
  );
};
