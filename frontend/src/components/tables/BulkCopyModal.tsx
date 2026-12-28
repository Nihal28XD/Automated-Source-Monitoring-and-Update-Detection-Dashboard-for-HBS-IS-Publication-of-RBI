import React, { useState, useEffect } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { Modal } from '../common/Modal';
import { tablesApi } from '../../api/tables';
import type { TableBrief, TableItem } from '../../types';
import { Copy, Search, AlertCircle, CheckCircle2 } from 'lucide-react';

interface BulkCopyModalProps {
  isOpen: boolean;
  onClose: () => void;
  onSuccess: () => void;
  sourceTable: TableItem | null;
  allTables: TableBrief[];
}

export const BulkCopyModal: React.FC<BulkCopyModalProps> = ({
  isOpen,
  onClose,
  onSuccess,
  sourceTable,
  allTables,
}) => {
  const queryClient = useQueryClient();
  const [copyMode, setCopyMode] = useState<'all' | 'selected'>('selected');
  const [selectedFields, setSelectedFields] = useState<Record<string, boolean>>({
    website_url: true,
    monitoring_endpoint_url: true,
    organization: true,
    access_method: true,
    api_url: true,
    api_parameters: true,
    dashboard_parameters: true,
    publication_title: true,
    publication_heading: true,
    publication_section: true,
    publication_target: true,
    publication_variant: true,
    publication_keywords: true,
    publication_exclude_keywords: true,
    publication_type: true,
    publication_parameters: true,
    frequency: true,
    active: true,
  });

  const [targetSearch, setTargetSearch] = useState('');
  const [selectedTargetNumbers, setSelectedTargetNumbers] = useState<string[]>([]);
  const [selectedTargetIds, setSelectedTargetIds] = useState<number[]>([]);
  const [isApplying, setIsApplying] = useState(false);
  const [previewResult, setPreviewResult] = useState<any>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [successMsg, setSuccessMsg] = useState<string | null>(null);

  useEffect(() => {
    if (isOpen) {
      setSelectedTargetNumbers([]);
      setSelectedTargetIds([]);
      setPreviewResult(null);
      setErrorMsg(null);
      setSuccessMsg(null);
    }
  }, [isOpen, sourceTable?.table_number]);

  if (!sourceTable) return null;

  const candidateTargets = allTables
    .filter(
      (t) =>
        t.table_number !== sourceTable.table_number &&
        (!sourceTable.id || t.id !== sourceTable.id) &&
        (!sourceTable.table_id || t.id !== sourceTable.table_id)
    )
    .sort((a, b) => a.table_number.localeCompare(b.table_number, undefined, { numeric: true }));

  const filteredTargets = candidateTargets.filter(
    (t) =>
      t.table_number.toLowerCase().includes(targetSearch.toLowerCase()) ||
      t.table_name.toLowerCase().includes(targetSearch.toLowerCase()) ||
      (t.organization && t.organization.toLowerCase().includes(targetSearch.toLowerCase()))
  );

  const toggleField = (field: string) => {
    setSelectedFields((prev) => ({ ...prev, [field]: !prev[field] }));
  };

  const toggleTarget = (targetTable: TableBrief) => {
    const num = targetTable.table_number;
    const id = targetTable.id;
    setSelectedTargetNumbers((prev) =>
      prev.includes(num) ? prev.filter((n) => n !== num) : [...prev, num]
    );
    setSelectedTargetIds((prev) =>
      prev.includes(id) ? prev.filter((i) => i !== id) : [...prev, id]
    );
  };

  const selectAllFiltered = () => {
    const nums = filteredTargets.map((t) => t.table_number);
    const ids = filteredTargets.map((t) => t.id);
    setSelectedTargetNumbers((prev) => Array.from(new Set([...prev, ...nums])));
    setSelectedTargetIds((prev) => Array.from(new Set([...prev, ...ids])));
  };

  const clearTargets = () => {
    setSelectedTargetNumbers([]);
    setSelectedTargetIds([]);
  };

  const getActiveFieldsList = () => {
    if (copyMode === 'all') return undefined; // all safe fields
    return Object.keys(selectedFields).filter((k) => selectedFields[k]);
  };

  const handlePreview = async () => {
    if (selectedTargetNumbers.length === 0) {
      setErrorMsg('Please select at least one target table.');
      return;
    }
    setErrorMsg(null);

    try {
      const res = await tablesApi.previewCopyConfig(
        sourceTable.table_number,
        selectedTargetNumbers,
        getActiveFieldsList(),
        sourceTable.table_id || sourceTable.id,
        selectedTargetIds
      );
      setPreviewResult(res);
    } catch (err: any) {
      setErrorMsg(`Preview failed: ${err.message || err}`);
    }
  };

  const handleApply = async () => {
    if (selectedTargetNumbers.length === 0 || isApplying) {
      return;
    }
    setErrorMsg(null);
    setSuccessMsg(null);
    setIsApplying(true);

    try {
      const res = await tablesApi.applyCopyConfig(
        sourceTable.table_number,
        selectedTargetNumbers,
        getActiveFieldsList(),
        sourceTable.table_id || sourceTable.id,
        selectedTargetIds
      );
      if (res && res.success === false) {
        setErrorMsg(res.message || 'Copy failed.');
        return;
      }
      setSuccessMsg(res.message || `Configuration successfully copied to ${selectedTargetNumbers.length} tables.`);
      await queryClient.invalidateQueries({ queryKey: ['tables'] });
      await queryClient.invalidateQueries({ queryKey: ['table'] });
      onSuccess();
      setTimeout(() => {
        onClose();
      }, 700);
    } catch (err: any) {
      setErrorMsg(`Copy failed: ${err.message || err}`);
    } finally {
      setIsApplying(false);
    }
  };

  return (
    <Modal
      isOpen={isOpen}
      onClose={onClose}
      title={`📋 Copy Table Configuration to Other Tables`}
      subtitle={`Source: Table ${sourceTable.table_number} — ${sourceTable.table_name}`}
      maxWidth="4xl"
    >
      <div className="space-y-4 text-xs">
        {/* Source info banner */}
        <div className="p-3 bg-blue-50 border border-blue-200 rounded-lg text-blue-900">
          <strong>Source Table:</strong> Table {sourceTable.table_number} — {sourceTable.table_name} (
          {sourceTable.organization})<br />
          <span className="text-blue-700 text-[11px]">
            Copy safe monitoring, API, and publication discovery parameters to other HBS-IS tables without manual re-entry.
            Source organization and relationships are preserved.
          </span>
        </div>

        {/* Inline Alerts */}
        {errorMsg && (
          <div className="flex items-center gap-2 p-2.5 bg-red-50 border border-red-200 rounded-lg text-red-800 text-xs">
            <AlertCircle className="h-4 w-4 text-red-600 shrink-0" />
            <span>{errorMsg}</span>
          </div>
        )}
        {successMsg && (
          <div className="flex items-center gap-2 p-2.5 bg-emerald-50 border border-emerald-200 rounded-lg text-emerald-800 text-xs">
            <CheckCircle2 className="h-4 w-4 text-emerald-600 shrink-0" />
            <span>{successMsg}</span>
          </div>
        )}

        {/* Copy mode */}
        <div>
          <label className="block text-xs font-bold text-slate-800 mb-1.5">Copy Mode</label>
          <div className="flex items-center gap-4">
            <label className="inline-flex items-center gap-1.5 cursor-pointer font-medium text-slate-700">
              <input
                type="radio"
                name="copyMode"
                checked={copyMode === 'selected'}
                onChange={() => setCopyMode('selected')}
                className="text-blue-600"
              />
              <span>Copy Selected Fields</span>
            </label>

            <label className="inline-flex items-center gap-1.5 cursor-pointer font-medium text-slate-700">
              <input
                type="radio"
                name="copyMode"
                checked={copyMode === 'all'}
                onChange={() => setCopyMode('all')}
                className="text-blue-600"
              />
              <span>Copy All Safe Configuration</span>
            </label>
          </div>
        </div>

        {/* Field checkboxes if selected */}
        {copyMode === 'selected' ? (
          <div className="p-3 bg-slate-50 border border-slate-200 rounded-lg">
            <span className="font-bold text-slate-800 block mb-2">Select Configuration Fields to Copy:</span>
            <div className="grid grid-cols-2 md:grid-cols-3 gap-2">
              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.monitoring_endpoint_url}
                  onChange={() => toggleField('monitoring_endpoint_url')}
                  className="rounded text-blue-600"
                />
                <span>Monitoring Endpoint</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.access_method}
                  onChange={() => toggleField('access_method')}
                  className="rounded text-blue-600"
                />
                <span>Access Method</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.api_url}
                  onChange={() => toggleField('api_url')}
                  className="rounded text-blue-600"
                />
                <span>Official API Endpoint</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.website_url}
                  onChange={() => toggleField('website_url')}
                  className="rounded text-blue-600"
                />
                <span>Website URL</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.organization}
                  onChange={() => toggleField('organization')}
                  className="rounded text-blue-600"
                />
                <span>Organization</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.publication_title}
                  onChange={() => toggleField('publication_title')}
                  className="rounded text-blue-600"
                />
                <span>Publication Title</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.api_parameters}
                  onChange={() => toggleField('api_parameters')}
                  className="rounded text-blue-600"
                />
                <span>API Parameters</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.dashboard_parameters}
                  onChange={() => toggleField('dashboard_parameters')}
                  className="rounded text-blue-600"
                />
                <span>Dashboard Parameters</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.publication_heading}
                  onChange={() => toggleField('publication_heading')}
                  className="rounded text-blue-600"
                />
                <span>Publication Heading</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.publication_section}
                  onChange={() => toggleField('publication_section')}
                  className="rounded text-blue-600"
                />
                <span>Publication Section</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.publication_target}
                  onChange={() => toggleField('publication_target')}
                  className="rounded text-blue-600"
                />
                <span>Publication Target</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.publication_variant}
                  onChange={() => toggleField('publication_variant')}
                  className="rounded text-blue-600"
                />
                <span>Publication Variant</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.publication_keywords}
                  onChange={() => toggleField('publication_keywords')}
                  className="rounded text-blue-600"
                />
                <span>Keywords</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.publication_exclude_keywords}
                  onChange={() => toggleField('publication_exclude_keywords')}
                  className="rounded text-blue-600"
                />
                <span>Exclude Keywords</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.publication_type}
                  onChange={() => toggleField('publication_type')}
                  className="rounded text-blue-600"
                />
                <span>Publication Type</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.publication_parameters}
                  onChange={() => toggleField('publication_parameters')}
                  className="rounded text-blue-600"
                />
                <span>Publication Listing Parameters</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.frequency}
                  onChange={() => toggleField('frequency')}
                  className="rounded text-blue-600"
                />
                <span>Frequency</span>
              </label>

              <label className="flex items-center gap-1.5 cursor-pointer text-slate-700">
                <input
                  type="checkbox"
                  checked={selectedFields.active}
                  onChange={() => toggleField('active')}
                  className="rounded text-blue-600"
                />
                <span>Active Status</span>
              </label>
            </div>
          </div>
        ) : (
          <div className="p-3 bg-blue-50 border border-blue-200 rounded-lg text-blue-800 text-[11px]">
            💡 <strong>All Safe Fields Selected:</strong> Endpoint, Access Method, API URL, API Parameters, Dashboard Parameters,
            Section, Target, Variant, Keywords, Exclude Keywords, Pub Type, Frequency, and Active status will be copied.
          </div>
        )}

        {/* Target selection */}
        <div>
          <div className="flex items-center justify-between mb-1.5">
            <label className="block text-xs font-bold text-slate-800">
              Select Target Tables ({selectedTargetNumbers.length} selected)
            </label>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={selectAllFiltered}
                className="text-[11px] font-semibold text-blue-600 hover:underline"
              >
                Select Filtered ({filteredTargets.length})
              </button>
              <span>·</span>
              <button
                type="button"
                onClick={clearTargets}
                className="text-[11px] font-semibold text-slate-500 hover:underline"
              >
                Clear
              </button>
            </div>
          </div>

          <div className="relative mb-2">
            <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-slate-400" />
            <input
              type="text"
              value={targetSearch}
              onChange={(e) => setTargetSearch(e.target.value)}
              placeholder="Search target tables by number or name..."
              className="w-full rounded border border-slate-300 pl-8 pr-3 py-1.5 text-xs focus:border-blue-500 focus:outline-none"
            />
          </div>

          <div className="max-h-48 overflow-y-auto border border-slate-200 rounded-lg p-2 space-y-1 bg-white">
            {filteredTargets.length === 0 ? (
              <div className="text-center py-4 text-slate-400 text-xs">No tables match search.</div>
            ) : (
              filteredTargets.map((t) => {
                const isSelected = selectedTargetNumbers.includes(t.table_number);
                return (
                  <div
                    key={t.table_number}
                    onClick={() => toggleTarget(t)}
                    className={`flex items-center justify-between px-2.5 py-1.5 rounded cursor-pointer transition ${
                      isSelected ? 'bg-blue-50 text-blue-900 font-semibold' : 'hover:bg-slate-50 text-slate-700'
                    }`}
                  >
                    <div className="flex items-center gap-2 truncate">
                      <input
                        type="checkbox"
                        checked={isSelected}
                        onChange={() => {}} // handled by parent onClick
                        className="rounded text-blue-600 pointer-events-none"
                      />
                      <span>
                        Table {t.table_number} — {t.table_name} ({t.organization || 'RBI'})
                      </span>
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>

        {/* Action Buttons */}
        <div className="flex items-center justify-between pt-4 border-t border-slate-200">
          <button
            type="button"
            onClick={handlePreview}
            disabled={selectedTargetNumbers.length === 0}
            className="inline-flex items-center gap-1.5 rounded border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50 transition"
          >
            Preview Differences
          </button>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={onClose}
              className="rounded border border-slate-300 bg-white px-3.5 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50 transition"
            >
              Cancel
            </button>

            <button
              type="button"
              onClick={handleApply}
              disabled={isApplying || selectedTargetNumbers.length === 0}
              className="inline-flex items-center gap-1.5 rounded bg-blue-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-blue-700 disabled:opacity-50 transition"
            >
              <Copy className="h-3.5 w-3.5" />
              {isApplying ? 'Applying Copy...' : `Copy to ${selectedTargetNumbers.length} Tables`}
            </button>
          </div>
        </div>

        {/* Preview Output */}
        {previewResult && (
          <div className="mt-3 p-3 bg-slate-50 border border-slate-200 rounded-lg text-xs space-y-2">
            <span className="font-bold text-slate-800">Preview of Target Changes:</span>
            <p className="text-slate-600 text-[11px]">
              Ready to copy configuration to {previewResult.target_count || selectedTargetNumbers.length} target tables.
              Runtime state, table numbers, source organization, and history will remain untouched.
            </p>
          </div>
        )}
      </div>
    </Modal>
  );
};
