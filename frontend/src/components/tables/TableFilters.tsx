import { Search, X } from 'lucide-react';

interface TableFiltersProps {
  searchTerm: string;
  onSearchChange: (value: string) => void;
  onSearchSubmit: () => void;
  onClearSearch: () => void;
  statusFilter: string;
  onStatusChange: (val: string) => void;
  configFilter: string;
  onConfigChange: (val: string) => void;
  activeFilter: string;
  onActiveChange: (val: string) => void;
  visibilityFilter: string;
  onVisibilityChange: (val: string) => void;
  freqFilter: string;
  onFreqChange: (val: string) => void;
  methodFilter: string;
  onMethodChange: (val: string) => void;
  sortBy: string;
  onSortChange: (val: string) => void;
  sortOrder: 'asc' | 'desc';
  onSortOrderChange: (val: 'asc' | 'desc') => void;
  totalFiltered: number;
  totalOverall: number;
}

export const TableFilters: React.FC<TableFiltersProps> = ({
  searchTerm,
  onSearchChange,
  onSearchSubmit,
  onClearSearch,
  statusFilter,
  onStatusChange,
  configFilter,
  onConfigChange,
  activeFilter,
  onActiveChange,
  visibilityFilter,
  onVisibilityChange,
  freqFilter,
  onFreqChange,
  methodFilter,
  onMethodChange,
  sortBy,
  onSortChange,
  sortOrder,
  onSortOrderChange,
  totalFiltered,
  totalOverall,
}) => {
  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    onSearchSubmit();
  };

  return (
    <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm mb-6 space-y-4">
      {/* Search Bar Form with Prominent Table Visibility Filter */}
      <form onSubmit={handleSubmit} className="flex flex-col sm:flex-row gap-2.5 items-stretch sm:items-center">
        {/* Table Visibility Selector: Visible Tables | Hidden Tables | All Tables */}
        <div className="sm:w-48 flex-shrink-0">
          <label htmlFor="visibility-filter-select" className="sr-only">Table Visibility</label>
          <select
            id="visibility-filter-select"
            value={visibilityFilter}
            onChange={(e) => onVisibilityChange(e.target.value)}
            className="w-full rounded-lg border-2 border-indigo-200 bg-indigo-50/70 px-3 py-2 text-xs font-bold text-indigo-950 hover:border-indigo-300 focus:border-indigo-500 focus:ring-1 focus:ring-indigo-500 focus:outline-none shadow-xs cursor-pointer transition"
          >
            <option value="Visible Tables">Visible Tables</option>
            <option value="Hidden Tables">Hidden Tables</option>
            <option value="All Tables">All Tables</option>
          </select>
        </div>

        <div className="relative flex-1">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-slate-400" />
          <input
            type="text"
            value={searchTerm}
            onChange={(e) => onSearchChange(e.target.value)}
            placeholder="Search tables by number (e.g. 1, 001, 183), name, publication target, or source..."
            className="w-full rounded-lg border border-slate-300 bg-slate-50/50 pl-9 pr-8 py-2 text-xs text-slate-900 placeholder:text-slate-400 focus:border-blue-500 focus:bg-white focus:outline-none transition"
          />
          {searchTerm && (
            <button
              type="button"
              onClick={onClearSearch}
              className="absolute right-2.5 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600"
            >
              <X className="h-4 w-4" />
            </button>
          )}
        </div>

        <button
          type="submit"
          className="inline-flex items-center justify-center gap-1.5 rounded-lg bg-blue-600 px-4 py-2 text-xs font-semibold text-white shadow-sm hover:bg-blue-700 active:bg-blue-800 transition"
        >
          <Search className="h-3.5 w-3.5" />
          Search
        </button>

        {searchTerm && (
          <button
            type="button"
            onClick={onClearSearch}
            className="inline-flex items-center justify-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50 transition"
          >
            Clear
          </button>
        )}
      </form>

      {/* Exact Match Banner */}
      {totalFiltered === 1 && searchTerm && (
        <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-3.5 py-2 text-xs text-emerald-900 flex items-center gap-2">
          <span className="font-bold text-emerald-800">🎯 Exact Match Found:</span>
          <span>
            Displaying single table matching <em>"{searchTerm}"</em>
          </span>
        </div>
      )}

      {/* Secondary Filters Grid */}
      <div className="grid grid-cols-2 md:grid-cols-4 gap-3 text-xs pt-1">
        <div>
          <label className="block text-[11px] font-semibold text-slate-500 mb-1">Configuration</label>
          <select
            value={configFilter}
            onChange={(e) => onConfigChange(e.target.value)}
            className="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-800 focus:border-blue-500 focus:outline-none"
          >
            <option value="All Configurations">All Configurations</option>
            <option value="Publication Configuration Incomplete">Configuration Incomplete</option>
            <option value="Publication Target Configured">Target Configured</option>
          </select>
        </div>

        <div>
          <label className="block text-[11px] font-semibold text-slate-500 mb-1">Monitoring Status</label>
          <select
            value={statusFilter}
            onChange={(e) => onStatusChange(e.target.value)}
            className="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-800 focus:border-blue-500 focus:outline-none"
          >
            <option value="All Statuses">All Statuses</option>
            <option value="UPDATED">UPDATED</option>
            <option value="NO_NEW_DATA">NO NEW DATA</option>
            <option value="PUBLICATION_DELAYED">PUBLICATION DELAYED</option>
            <option value="SOURCE_UNAVAILABLE">SOURCE UNAVAILABLE</option>
            <option value="ERROR">ERROR</option>
          </select>
        </div>

        <div>
          <label className="block text-[11px] font-semibold text-slate-500 mb-1">Active State</label>
          <select
            value={activeFilter}
            onChange={(e) => onActiveChange(e.target.value)}
            className="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-800 focus:border-blue-500 focus:outline-none"
          >
            <option value="All Tables">All Tables</option>
            <option value="Active Only">Active Only</option>
            <option value="Inactive Only">Inactive Only</option>
          </select>
        </div>

        <div>
          <label className="block text-[11px] font-semibold text-slate-500 mb-1">Frequency</label>
          <select
            value={freqFilter}
            onChange={(e) => onFreqChange(e.target.value)}
            className="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-800 focus:border-blue-500 focus:outline-none"
          >
            <option value="All Frequencies">All Frequencies</option>
            <option value="DAILY">DAILY</option>
            <option value="WEEKLY">WEEKLY</option>
            <option value="MONTHLY">MONTHLY</option>
            <option value="IRREGULAR">IRREGULAR</option>
          </select>
        </div>
      </div>

      {/* Filter Row 2: Method, Sorting, Results count */}
      <div className="grid grid-cols-2 md:grid-cols-4 gap-3 text-xs pt-2 border-t border-slate-100">
        <div>
          <label className="block text-[11px] font-semibold text-slate-500 mb-1">Access Method</label>
          <select
            value={methodFilter}
            onChange={(e) => onMethodChange(e.target.value)}
            className="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-800 focus:border-blue-500 focus:outline-none"
          >
            <option value="All Methods">All Methods</option>
            <option value="AUTO">AUTO (API First → Scraper)</option>
            <option value="API">API ONLY</option>
            <option value="HTML">HTML</option>
            <option value="PDF">PDF</option>
            <option value="Excel">Excel</option>
            <option value="CSV">CSV</option>
          </select>
        </div>

        <div>
          <label className="block text-[11px] font-semibold text-slate-500 mb-1">Sort By</label>
          <select
            value={sortBy}
            onChange={(e) => onSortChange(e.target.value)}
            className="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-800 focus:border-blue-500 focus:outline-none"
          >
            <option value="table_number">Table Number</option>
            <option value="table_name">Table Name</option>
            <option value="organization">Organization</option>
            <option value="status">Status</option>
            <option value="last_checked">Last Checked</option>
            <option value="next_check">Next Check</option>
          </select>
        </div>

        <div>
          <label className="block text-[11px] font-semibold text-slate-500 mb-1">Sort Direction</label>
          <select
            value={sortOrder}
            onChange={(e) => onSortOrderChange(e.target.value as 'asc' | 'desc')}
            className="w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-800 focus:border-blue-500 focus:outline-none"
          >
            <option value="asc">Ascending (A → Z, 1 → 9)</option>
            <option value="desc">Descending (Z → A, 9 → 1)</option>
          </select>
        </div>

        <div className="flex flex-col justify-end">
          <div className="text-[11px] text-slate-500 font-medium pb-2 text-right">
            Showing <strong className="text-slate-900">{totalFiltered}</strong> of {totalOverall} total tables
          </div>
        </div>
      </div>
    </div>
  );
};
