import { useState, useCallback } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { tablesApi } from '../api/tables';
import type { CheckTableResult, TableItem } from '../types';

export interface CheckExecutionResult {
  tableNumber: string;
  tableId?: number;
  tableName?: string;
  status: string;
  latency: number;
  method: string;
  detectedMethod?: string | null;
  diagnosticReason?: string | null;
  title: string;
  alert: string;
  alertError?: string | null;
  currentHash?: string | null;
  checkedAt: string;
  changeDetected: boolean;
}

export function useMonitoringCheck() {
  const queryClient = useQueryClient();
  const [checkingTables, setCheckingTables] = useState<Record<string, boolean>>({});
  const [checkResult, setCheckResult] = useState<CheckExecutionResult | null>(null);
  const [checkError, setCheckError] = useState<{ tableNumber: string; message: string } | null>(null);

  const isChecking = useCallback(
    (identifier: string | number): boolean => {
      const key = String(identifier).trim();
      return Boolean(checkingTables[key]);
    },
    [checkingTables]
  );

  const executeCheck = useCallback(
    async (
      target: string | number | TableItem | { id?: number; table_number: string; table_name?: string }
    ): Promise<CheckTableResult | null> => {
      let identifier: string;
      let tableId: number | undefined;
      let tableName: string | undefined;

      if (typeof target === 'object' && target !== null) {
        identifier = target.table_number || String(target.id || '');
        tableId = target.id;
        tableName = (target as any).table_name;
      } else {
        identifier = String(target).trim();
      }

      if (!identifier) {
        console.error('Cannot execute check: Missing table identifier');
        return null;
      }

      const key = identifier;

      // Prevent duplicate concurrent checks on the same table
      if (checkingTables[key]) {
        console.warn(`Check already in progress for table ${key}`);
        return null;
      }

      setCheckingTables((prev) => ({ ...prev, [key]: true }));
      setCheckError(null);

      try {
        const res = await tablesApi.checkTableNow(identifier);

        const executionData: CheckExecutionResult = {
          tableNumber: res.table_number || identifier,
          tableId: res.table_id || tableId,
          tableName: res.table_name || tableName,
          status: res.status,
          latency: res.latency_ms || 0,
          method: res.access_method || 'AUTO',
          detectedMethod: res.detected_acquisition_method || null,
          diagnosticReason: res.diagnostic_reason || res.summary || null,
          title: res.latest_publication_title || 'N/A',
          alert: res.notification_status || (res.notification_sent ? 'SENT' : 'NOT REQUIRED'),
          alertError: res.notification_error || null,
          currentHash: res.current_hash || res.current_sha256 || null,
          checkedAt: res.checked_at,
          changeDetected: res.change_detected,
        };

        setCheckResult(executionData);

        // Invalidate relevant React Query caches to trigger immediate UI refresh
        await Promise.all([
          queryClient.invalidateQueries({ queryKey: ['tables'] }),
          queryClient.invalidateQueries({ queryKey: ['tables-brief'] }),
          queryClient.invalidateQueries({ queryKey: ['dashboard-stats'] }),
          queryClient.invalidateQueries({ queryKey: ['table', identifier] }),
        ]);

        return res;
      } catch (err: any) {
        const errMsg = err?.response?.data?.detail || err?.message || String(err);
        setCheckError({ tableNumber: identifier, message: errMsg });
        return null;
      } finally {
        setCheckingTables((prev) => {
          const next = { ...prev };
          delete next[key];
          return next;
        });
      }
    },
    [checkingTables, queryClient]
  );

  const clearResult = useCallback(() => {
    setCheckResult(null);
  }, []);

  const clearError = useCallback(() => {
    setCheckError(null);
  }, []);

  return {
    isChecking,
    checkingTables,
    checkResult,
    checkError,
    executeCheck,
    clearResult,
    clearError,
  };
}
