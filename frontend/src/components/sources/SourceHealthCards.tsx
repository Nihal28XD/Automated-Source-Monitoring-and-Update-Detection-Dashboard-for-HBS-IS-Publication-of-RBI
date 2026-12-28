import React from 'react';
import type { SourcesResponse } from '../../types';
import { ShieldCheck, AlertCircle, XCircle, CheckCircle2, Search } from 'lucide-react';

interface SourceHealthCardsProps {
  data: SourcesResponse;
}

export const SourceHealthCards: React.FC<SourceHealthCardsProps> = ({ data }) => {
  return (
    <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3.5 mb-6 text-xs">
      <div className="rounded-xl border border-emerald-200 bg-emerald-50/50 p-4 shadow-sm">
        <div className="flex items-center justify-between text-emerald-800 font-semibold mb-1">
          <span>Healthy</span>
          <ShieldCheck className="h-4 w-4 text-emerald-600" />
        </div>
        <div className="text-2xl font-black text-emerald-900">{data.healthy_count}</div>
        <p className="text-[10px] text-emerald-700 mt-0.5">Zero failures recorded</p>
      </div>

      <div className="rounded-xl border border-amber-200 bg-amber-50/50 p-4 shadow-sm">
        <div className="flex items-center justify-between text-amber-800 font-semibold mb-1">
          <span>Degraded</span>
          <AlertCircle className="h-4 w-4 text-amber-600" />
        </div>
        <div className="text-2xl font-black text-amber-900">{data.degraded_count}</div>
        <p className="text-[10px] text-amber-700 mt-0.5">1–2 transient failures</p>
      </div>

      <div className="rounded-xl border border-rose-200 bg-rose-50/50 p-4 shadow-sm">
        <div className="flex items-center justify-between text-rose-800 font-semibold mb-1">
          <span>Unavailable</span>
          <XCircle className="h-4 w-4 text-rose-600" />
        </div>
        <div className="text-2xl font-black text-rose-900">{data.unavailable_count}</div>
        <p className="text-[10px] text-rose-700 mt-0.5">3+ sequential errors</p>
      </div>

      <div className="rounded-xl border border-blue-200 bg-blue-50/50 p-4 shadow-sm">
        <div className="flex items-center justify-between text-blue-800 font-semibold mb-1">
          <span>API Verified</span>
          <CheckCircle2 className="h-4 w-4 text-blue-600" />
        </div>
        <div className="text-2xl font-black text-blue-900">{data.api_verified_count}</div>
        <p className="text-[10px] text-blue-700 mt-0.5">Official REST endpoints</p>
      </div>

      <div className="rounded-xl border border-slate-200 bg-slate-50 p-4 shadow-sm">
        <div className="flex items-center justify-between text-slate-800 font-semibold mb-1">
          <span>Scraper Fallback</span>
          <Search className="h-4 w-4 text-slate-600" />
        </div>
        <div className="text-2xl font-black text-slate-900">{data.scraper_count}</div>
        <p className="text-[10px] text-slate-500 mt-0.5">HTML / Document parsing</p>
      </div>
    </div>
  );
};
