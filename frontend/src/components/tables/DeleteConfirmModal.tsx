import React, { useState } from 'react';
import { Modal } from '../common/Modal';
import { tablesApi } from '../../api/tables';
import type { TableItem } from '../../types';
import { AlertTriangle, Info, Loader2, Trash2 } from 'lucide-react';

interface DeleteConfirmModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSuccess: (deletedTableNumber: string) => void;
  table: TableItem | null;
}

export const DeleteConfirmModal: React.FC<DeleteConfirmModalProps> = ({
  isOpen,
  onClose,
  onSuccess,
  table,
}) => {
  const [isDeleting, setIsDeleting] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  if (!table) return null;

  const handleClose = () => {
    if (isDeleting) return; // Prevent dismissing dialog while deletion is in-flight
    setErrorMessage(null);
    onClose();
  };

  const handleDelete = async () => {
    try {
      setIsDeleting(true);
      setErrorMessage(null);

      // Use the actual table primary key / identifier (table_id / id / table_number)
      const identifier = table.table_id || (table as any).id || table.table_number;
      await tablesApi.deleteTable(identifier);

      onSuccess(table.table_number);
      handleClose();
    } catch (err: any) {
      if (err?.status === 404) {
        setErrorMessage(`Table ${table.table_number} was already deleted or not found.`);
      } else {
        setErrorMessage(
          err?.message || `Unable to delete Table ${table.table_number}. Please try again.`
        );
      }
    } finally {
      setIsDeleting(false);
    }
  };

  return (
    <Modal
      isOpen={isOpen}
      onClose={handleClose}
      title={`Delete Table ${table.table_number}?`}
      subtitle={table.table_name}
      maxWidth="md"
    >
      <div className="space-y-4 text-xs">
        {errorMessage && (
          <div className="p-3 bg-red-100 border border-red-300 rounded-lg text-red-900 flex items-start gap-2">
            <AlertTriangle className="h-4 w-4 text-red-600 flex-shrink-0 mt-0.5" />
            <div className="flex-1 font-medium">{errorMessage}</div>
          </div>
        )}

        <div className="p-3.5 bg-red-50 border border-red-200 rounded-lg text-red-900 flex items-start gap-2.5">
          <AlertTriangle className="h-5 w-5 text-red-600 flex-shrink-0 mt-0.5" />
          <div className="space-y-1">
            <p className="font-semibold text-red-950">
              This will remove the table from the monitoring configuration and delete its associated table-level monitoring data.
            </p>
            <p className="text-red-700 font-bold">
              This action cannot be undone.
            </p>
          </div>
        </div>

        <div className="rounded-lg border border-slate-200 bg-slate-50 p-3 space-y-1.5 text-slate-600 text-[11px]">
          <div>
            <span className="text-slate-400 font-medium">Table Identifier:</span>{' '}
            <strong className="text-slate-900 font-mono">Table {table.table_number}</strong>
            {table.table_id && <span className="text-slate-500 font-mono"> (Database ID: {table.table_id})</span>}
          </div>
          <div>
            <span className="text-slate-400 font-medium">Table Name:</span>{' '}
            <strong className="text-slate-900">{table.table_name}</strong>
          </div>
          <div>
            <span className="text-slate-400 font-medium">Organization:</span>{' '}
            <strong className="text-slate-800">{table.organization}</strong>
          </div>
          <div className="truncate">
            <span className="text-slate-400 font-medium">Endpoint:</span>{' '}
            <span className="text-slate-700 font-mono">{table.monitoring_endpoint_url || table.source_url}</span>
          </div>
        </div>

        <div className="p-3 bg-blue-50 border border-blue-200 rounded-lg text-blue-900 text-[11px] flex items-start gap-2">
          <Info className="h-4 w-4 text-blue-600 flex-shrink-0 mt-0.5" />
          <div>
            <strong>Need to suspend checks instead?</strong> Disabling monitoring suspends evaluation while retaining all historical run logs. Deletion permanently erases table-specific records.
          </div>
        </div>

        <div className="flex flex-col sm:flex-row items-center justify-end gap-2 pt-3 border-t border-slate-200">
          <button
            type="button"
            onClick={handleClose}
            disabled={isDeleting}
            className="w-full sm:w-auto rounded-lg border border-slate-300 bg-white px-3.5 py-2 font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50 transition"
          >
            Cancel
          </button>

          <button
            type="button"
            onClick={handleDelete}
            disabled={isDeleting}
            className="w-full sm:w-auto inline-flex items-center justify-center gap-1.5 rounded-lg bg-red-600 px-4 py-2 font-semibold text-white hover:bg-red-700 active:bg-red-800 disabled:opacity-50 transition shadow-sm"
          >
            {isDeleting ? (
              <>
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
                <span>Deleting...</span>
              </>
            ) : (
              <>
                <Trash2 className="h-3.5 w-3.5" />
                <span>Delete Table</span>
              </>
            )}
          </button>
        </div>
      </div>
    </Modal>
  );
};
