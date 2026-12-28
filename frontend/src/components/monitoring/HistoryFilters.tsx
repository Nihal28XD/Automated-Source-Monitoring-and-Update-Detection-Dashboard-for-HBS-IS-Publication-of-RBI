import React from 'react';
import { Search, X } from 'lucide-react';

interface HistoryFiltersProps {
  searchTerm: string;
  onSearchChange: (val: string) => void;
  statusFilter: string;
  onStatusChange: (val: string) => void;
  orgFilter: string;
  onOrgChange: (val: string) => void;
  onClear: () => void;
  organizations: string[];
}

export const HistoryFilters: React.FC<HistoryFiltersProps> = ({
  searchTerm,
  onSearchChange,
  statusFilter,
  onStatusChange,
  orgFilter,
  onOrgChange,
  onClear,
  organizations,
}) => {
  return (
    <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm mb-6 flex flex-col sm:flex-row items-stretch sm:items-center gap-3 text-xs">
      <div className="relative flex-1">
        <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-slate-400" />
        <input
          type="text"
          value={searchTerm}
          onChange={(e) => onSearchChange(e.target.value)}
          placeholder="Filter history by table number, name, source, or publication..."
          className="w-full rounded-md border border-slate-300 pl-8 pr-7 py-1.5 text-xs focus:border-blue-500 focus:outline-none"
        />
        {searchTerm && (
          <button
            onClick={() => onSearchChange('')}
            className="absolute right-2 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        )}
      </div>

      <div className="flex items-center gap-2">
        <select
          value={statusFilter}
          onChange={(e) => onStatusChange(e.target.value)}
          className="rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-800 focus:border-blue-500 focus:outline-none"
        >
          <option value="All">All Statuses</option>
          <option value="UPDATED">UPDATED</option>
          <option value="NO_NEW_DATA">NO NEW DATA</option>
          <option value="PUBLICATION_DELAYED">PUBLICATION DELAYED</option>
          <option value="SOURCE_UNAVAILABLE">SOURCE UNAVAILABLE</option>
          <option value="ERROR">ERROR</option>
        </select>

        <select
          value={orgFilter}
          onChange={(e) => onOrgChange(e.target.value)}
          className="rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-800 focus:border-blue-500 focus:outline-none max-w-[180px]"
        >
          <option value="All">All Organizations</option>
          {organizations.map((org) => (
            <option key={org} value={org}>
              {org}
            </option>
          ))}
        </select>

        {(searchTerm || statusFilter !== 'All' || orgFilter !== 'All') && (
          <button
            onClick={onClear}
            className="rounded border border-slate-300 bg-slate-50 px-2.5 py-1.5 text-xs font-semibold text-slate-600 hover:bg-slate-100 transition"
          >
            Reset
          </button>
        )}
      </div>
    </div>
  );
};
