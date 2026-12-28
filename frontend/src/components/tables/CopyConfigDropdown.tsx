import React, { useState } from 'react';
import type { TableBrief } from '../../types';
import { tablesApi } from '../../api/tables';
import { Copy, Check, Search, CheckSquare, Square, AlertCircle, X } from 'lucide-react';

export const COPYABLE_CONFIG_FIELDS: { key: string; label: string }[] = [
  { key: 'source_url', label: 'Base Source URL' },
  { key: 'monitoring_endpoint_url', label: 'Exact Monitoring Endpoint' },
  { key: 'organization', label: 'Organization' },
  { key: 'access_method', label: 'Access Method / Strategy' },
  { key: 'api_url', label: 'Official API Endpoint' },
  { key: 'api_parameters', label: 'API Parameters' },
  { key: 'publication_heading', label: 'Publication Heading' },
  { key: 'publication_section', label: 'Publication Section' },
  { key: 'publication_target', label: 'Publication Target' },
  { key: 'publication_variant', label: 'Publication Variant' },
  { key: 'publication_keywords', label: 'Publication Keywords' },
  { key: 'publication_exclude_keywords', label: 'Exclude Keywords' },
  { key: 'publication_type', label: 'Publication Type' },
  { key: 'publication_parameters', label: 'Publication Listing Parameters' },
];

const DEFAULT_SELECTED_FIELDS: Record<string, boolean> = {
  source_url: true,
  monitoring_endpoint_url: true,
  organization: true,
  access_method: true,
  api_url: true,
  api_parameters: true,
  publication_heading: true,
  publication_section: true,
  publication_target: true,
  publication_variant: true,
  publication_keywords: true,
  publication_exclude_keywords: true,
  publication_type: true,
  publication_parameters: true,
};

interface CopyConfigDropdownProps {
  tables: TableBrief[];
  currentTableNumber?: string;
  onCopyConfig?: (sourceConfig: Record<string, any>, selectedFields: Record<string, boolean>) => void;
  onSelectTableConfig?: (sourceTable: TableBrief) => void;
}

export const CopyConfigDropdown: React.FC<CopyConfigDropdownProps> = ({
  tables,
  currentTableNumber,
  onCopyConfig,
  onSelectTableConfig,
}) => {
  const [selectedNum, setSelectedNum] = useState<string>('');
  const [searchFilter, setSearchFilter] = useState<string>('');
  const [selectedFields, setSelectedFields] = useState<Record<string, boolean>>(DEFAULT_SELECTED_FIELDS);
  const [copiedSuccess, setCopiedSuccess] = useState(false);
  const [copiedTableNum, setCopiedTableNum] = useState<string>('');
  const [isLoading, setIsLoading] = useState(false);

  // Filter out destination table if provided
  const candidateTables = tables.filter(
    (t) => !currentTableNumber || t.table_number !== currentTableNumber
  );

  const sortedTables = [...candidateTables].sort((a, b) =>
    a.table_number.localeCompare(b.table_number, undefined, { numeric: true })
  );

  const filteredTables = sortedTables.filter(
    (t) =>
      t.table_number.toLowerCase().includes(searchFilter.toLowerCase()) ||
      t.table_name.toLowerCase().includes(searchFilter.toLowerCase()) ||
      (t.organization && t.organization.toLowerCase().includes(searchFilter.toLowerCase()))
  );

  const toggleField = (fieldKey: string) => {
    setSelectedFields((prev) => ({ ...prev, [fieldKey]: !prev[fieldKey] }));
  };

  const handleSelectAll = () => {
    const next: Record<string, boolean> = {};
    COPYABLE_CONFIG_FIELDS.forEach((f) => {
      next[f.key] = true;
    });
    setSelectedFields(next);
  };

  const handleClearAll = () => {
    const next: Record<string, boolean> = {};
    COPYABLE_CONFIG_FIELDS.forEach((f) => {
      next[f.key] = false;
    });
    setSelectedFields(next);
  };

  const hasAnyFieldSelected = Object.values(selectedFields).some(Boolean);

  const handleCopy = async () => {
    const matched = sortedTables.find((t) => t.table_number === selectedNum);
    if (!matched) return;

    setIsLoading(true);
    let fullConfig: Record<string, any> = { ...matched };

    try {
      const remoteConfig = await tablesApi.getTableCopyConfig(selectedNum);
      if (remoteConfig) {
        fullConfig = { ...matched, ...remoteConfig };
      }
    } catch {
      // Fallback to local brief object if offline or in test environment
    } finally {
      setIsLoading(false);
    }

    if (onCopyConfig) {
      onCopyConfig(fullConfig, selectedFields);
    }
    if (onSelectTableConfig) {
      onSelectTableConfig(fullConfig as TableBrief);
    }

    setCopiedTableNum(selectedNum);
    setCopiedSuccess(true);
  };

  return (
    <div className="rounded-lg border border-blue-200 bg-blue-50/70 p-3.5 mb-4 text-xs">
      <div className="flex items-center gap-1.5 font-bold text-blue-900 mb-1">
        <Copy className="h-3.5 w-3.5 text-blue-700" />
        <span>Copy Configuration From Existing Table</span>
      </div>
      <p className="text-slate-600 text-[11px] mb-2.5">
        Select an existing HBS table and pick the fields to copy into this form. Table number, name,
        and monitoring state are <strong>never copied</strong>. Changes populate this form for your review
        and are only saved when you click <strong>Save Changes</strong>.
      </p>

      {/* Success Notification Banner */}
      {copiedSuccess && (
        <div className="mb-3 flex items-center justify-between rounded-md border border-emerald-300 bg-emerald-50 px-3 py-2 text-xs font-semibold text-emerald-800">
          <div className="flex items-center gap-2">
            <Check className="h-4 w-4 text-emerald-600 shrink-0" />
            <span>
              Configuration copied from Table {copiedTableNum}. Review the changes below before saving.
            </span>
          </div>
          <button
            type="button"
            onClick={() => setCopiedSuccess(false)}
            className="text-emerald-600 hover:text-emerald-900 transition ml-2"
            title="Dismiss notification"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {/* Search Filter */}
      <div className="relative mb-2">
        <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-slate-400" />
        <input
          type="text"
          value={searchFilter}
          onChange={(e) => setSearchFilter(e.target.value)}
          placeholder="Filter tables by number, name, or organization..."
          className="w-full rounded border border-slate-300 bg-white pl-8 pr-3 py-1 text-xs text-slate-800 placeholder:text-slate-400 focus:border-blue-500 focus:outline-none"
        />
      </div>

      {/* Table Selector Dropdown */}
      <div className="mb-3">
        <select
          value={selectedNum}
          onChange={(e) => {
            setSelectedNum(e.target.value);
            setCopiedSuccess(false);
          }}
          className="w-full rounded-md border border-slate-300 bg-white px-3 py-1.5 text-xs text-slate-800 focus:border-blue-500 focus:outline-none"
        >
          <option value="">— Select source table to copy from ({filteredTables.length} available) —</option>
          {filteredTables.map((t) => (
            <option key={t.table_number} value={t.table_number}>
              Table {t.table_number} — {t.table_name} ({t.organization || 'RBI'})
            </option>
          ))}
        </select>
      </div>

      {/* Configuration Fields Selection Section */}
      <div className="rounded-md border border-slate-200 bg-white p-2.5 mb-3">
        <div className="flex items-center justify-between mb-2 pb-1.5 border-b border-slate-100">
          <span className="font-bold text-slate-700 text-[11px]">Select Fields to Copy:</span>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={handleSelectAll}
              className="inline-flex items-center gap-1 px-2 py-0.5 text-[10px] font-medium text-blue-700 bg-blue-50 hover:bg-blue-100 rounded border border-blue-200 transition"
            >
              <CheckSquare className="h-3 w-3" />
              <span>Select All</span>
            </button>
            <button
              type="button"
              onClick={handleClearAll}
              className="inline-flex items-center gap-1 px-2 py-0.5 text-[10px] font-medium text-slate-600 bg-slate-50 hover:bg-slate-100 rounded border border-slate-200 transition"
            >
              <Square className="h-3 w-3" />
              <span>Clear All</span>
            </button>
          </div>
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-3 gap-x-3 gap-y-1.5 text-[11px]">
          {COPYABLE_CONFIG_FIELDS.map((f) => (
            <label
              key={f.key}
              className="inline-flex items-center gap-1.5 cursor-pointer text-slate-700 hover:text-slate-900 select-none py-0.5"
            >
              <input
                type="checkbox"
                checked={Boolean(selectedFields[f.key])}
                onChange={() => toggleField(f.key)}
                className="h-3.5 w-3.5 rounded border-slate-300 text-blue-600 focus:ring-blue-500"
              />
              <span className="truncate">{f.label}</span>
            </label>
          ))}
        </div>
      </div>

      {/* Copy Action Button */}
      <div className="flex items-center justify-end gap-2">
        {!hasAnyFieldSelected && selectedNum && (
          <span className="text-[11px] text-amber-700 flex items-center gap-1">
            <AlertCircle className="h-3.5 w-3.5 text-amber-600" />
            Please select at least one field to copy.
          </span>
        )}

        <button
          type="button"
          onClick={handleCopy}
          disabled={!selectedNum || !hasAnyFieldSelected || isLoading}
          className="inline-flex items-center justify-center gap-1.5 rounded-md bg-blue-600 px-4 py-1.5 text-xs font-semibold text-white shadow-sm hover:bg-blue-700 active:bg-blue-800 disabled:opacity-50 transition"
        >
          {isLoading ? (
            <span>Fetching Config...</span>
          ) : copiedSuccess ? (
            <>
              <Check className="h-3.5 w-3.5 text-emerald-300" />
              <span>Configuration Copied!</span>
            </>
          ) : (
            <>
              <Copy className="h-3.5 w-3.5" />
              <span>Copy Configuration</span>
            </>
          )}
        </button>
      </div>
    </div>
  );
};
