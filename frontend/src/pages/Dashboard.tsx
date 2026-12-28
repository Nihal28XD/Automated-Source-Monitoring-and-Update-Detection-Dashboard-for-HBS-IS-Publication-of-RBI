import React, { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Header } from '../components/layout/Header';
import { KpiCards } from '../components/dashboard/KpiCards';
import { MonitoringControl } from '../components/dashboard/MonitoringControl';
import { AnalyticsCharts } from '../components/dashboard/AnalyticsCharts';
import { OverviewTablesTabs } from '../components/dashboard/OverviewTablesTabs';
import { OnboardUrlModal } from '../components/tables/OnboardUrlModal';
import { EditTableModal } from '../components/tables/EditTableModal';
import { BulkCopyModal } from '../components/tables/BulkCopyModal';
import { PublicationHistoryModal } from '../components/tables/PublicationHistoryModal';
import { HistoryModal } from '../components/tables/HistoryModal';
import { LoadingSkeleton } from '../components/common/LoadingSkeleton';
import { ErrorBanner } from '../components/common/ErrorBanner';
import { dashboardApi } from '../api/dashboard';
import { tablesApi } from '../api/tables';
import type { TableItem } from '../types';

export const Dashboard: React.FC = () => {
  const [editingTable, setEditingTable] = useState<TableItem | null>(null);
  const [copyingTable, setCopyingTable] = useState<TableItem | null>(null);
  const [pubsTable, setPubsTable] = useState<TableItem | null>(null);
  const [historyTable, setHistoryTable] = useState<TableItem | null>(null);
  const [reconfiguringTable, setReconfiguringTable] = useState<TableItem | null>(null);

  // Queries
  const {
    data: stats,
    isLoading: statsLoading,
    error: statsError,
    refetch: refetchStats,
  } = useQuery({
    queryKey: ['dashboard', 'stats'],
    queryFn: dashboardApi.getStats,
    refetchInterval: 15000,
  });

  const { data: trend } = useQuery({
    queryKey: ['dashboard', 'trend'],
    queryFn: dashboardApi.getTrend,
  });

  const { data: orgStats } = useQuery({
    queryKey: ['dashboard', 'org-stats'],
    queryFn: dashboardApi.getOrgStats,
  });

  const {
    data: tablesData,
    isLoading: tablesLoading,
    refetch: refetchTables,
  } = useQuery({
    queryKey: ['tables', 'overview'],
    queryFn: () => tablesApi.getTables({ page: 1, page_size: 100 }),
  });

  const { data: briefTables } = useQuery({
    queryKey: ['tables', 'brief'],
    queryFn: tablesApi.getAllBrief,
  });

  if (statsLoading || tablesLoading) {
    return (
      <div className="flex-1 p-8">
        <Header title="Overview" subtitle="Real-time monitoring status for HBS-IS tables and government sources" />
        <div className="mt-6">
          <LoadingSkeleton rows={6} />
        </div>
      </div>
    );
  }

  if (statsError) {
    return (
      <div className="flex-1 p-8">
        <Header title="Overview" subtitle="Real-time monitoring status for HBS-IS tables and government sources" />
        <ErrorBanner
          message={(statsError as any)?.message}
          onRetry={() => {
            refetchStats();
            refetchTables();
          }}
        />
      </div>
    );
  }

  return (
    <div className="flex-1 pb-12">
      <Header title="Overview" subtitle="Real-time monitoring status for HBS-IS tables and government sources" />

      <div className="p-8 space-y-6 max-w-7xl mx-auto">
        {/* Monitoring Trigger Controls */}
        {stats && (
          <MonitoringControl
            dueTablesCount={stats.due_tables}
            activeTablesCount={stats.active_tables}
            lastRunTime={stats.last_monitoring_run}
          />
        )}

        {/* 8 High-Contrast Interactive KPI Cards */}
        {stats && <KpiCards stats={stats} />}

        {/* Analytics Charts */}
        {stats && (
          <AnalyticsCharts
            statusDistribution={stats.status_distribution}
            totalTables={stats.total_tables}
            orgStats={orgStats || []}
            trend={trend || []}
          />
        )}

        {/* Overview Tables Tabs */}
        {tablesData && (
          <OverviewTablesTabs
            tables={tablesData.items}
            onEditTable={(t) => setEditingTable(t)}
            onConfigureSource={(t) => setReconfiguringTable(t)}
            onCopyTable={(t) => setCopyingTable(t)}
            onViewPubs={(t) => setPubsTable(t)}
            onViewHistory={(t) => setHistoryTable(t)}
          />
        )}
      </div>

      {/* Modals */}
      <EditTableModal
        isOpen={Boolean(editingTable)}
        onClose={() => setEditingTable(null)}
        onSuccess={() => {
          refetchTables();
          refetchStats();
        }}
        onConfigureSource={(t) => {
          setEditingTable(null);
          setReconfiguringTable(t);
        }}
        onTriggerCopy={(t) => {
          setEditingTable(null);
          setCopyingTable(t);
        }}
        table={editingTable}
      />

      {/* Reconfigure Existing Table via Universal Onboarding */}
      <OnboardUrlModal
        isOpen={Boolean(reconfiguringTable)}
        onClose={() => setReconfiguringTable(null)}
        onSuccess={() => {
          refetchTables();
          refetchStats();
        }}
        existingTable={reconfiguringTable || undefined}
      />

      <BulkCopyModal
        isOpen={Boolean(copyingTable)}
        onClose={() => setCopyingTable(null)}
        onSuccess={() => {
          refetchTables();
          refetchStats();
        }}
        sourceTable={copyingTable}
        allTables={briefTables || []}
      />

      <PublicationHistoryModal
        isOpen={Boolean(pubsTable)}
        onClose={() => setPubsTable(null)}
        table={pubsTable}
      />

      <HistoryModal
        isOpen={Boolean(historyTable)}
        onClose={() => setHistoryTable(null)}
        table={historyTable}
      />
    </div>
  );
};
