import React from 'react';
import type { PublicationQCStats } from '../../types';
import { CheckCircle2, AlertCircle, HelpCircle, Layers } from 'lucide-react';

interface PublicationQCToolbarProps {
  stats: PublicationQCStats;
  totalTables: number;
}

export const PublicationQCToolbar: React.FC<PublicationQCToolbarProps> = ({ stats, totalTables }) => {
  return (
    <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm mb-6">
      <div className="flex items-center gap-2 mb-3">
        <Layers className="h-4 w-4 text-blue-600" />
        <h4 className="text-xs font-bold text-slate-800 uppercase tracking-wider">
          Publication Targeting Quality Control
        </h4>
      </div>

      <div className="grid grid-cols-2 md:grid-cols-4 gap-4 text-xs">
        <div className="rounded-lg bg-emerald-50/60 border border-emerald-200/80 p-3 flex items-start gap-2.5">
          <CheckCircle2 className="h-4 w-4 text-emerald-600 flex-shrink-0 mt-0.5" />
          <div>
            <span className="text-slate-500 font-medium">Fully Configured</span>
            <div className="text-base font-bold text-emerald-900 mt-0.5">
              {stats.configured_count} <span className="text-xs font-normal text-slate-500">/ {totalTables}</span>
            </div>
            <p className="text-[10px] text-slate-400 mt-0.5">Target & Endpoint specified</p>
          </div>
        </div>

        <div className="rounded-lg bg-amber-50/60 border border-amber-200/80 p-3 flex items-start gap-2.5">
          <AlertCircle className="h-4 w-4 text-amber-600 flex-shrink-0 mt-0.5" />
          <div>
            <span className="text-slate-500 font-medium">Missing Target</span>
            <div className="text-base font-bold text-amber-900 mt-0.5">
              {stats.missing_target_count}
            </div>
            <p className="text-[10px] text-slate-400 mt-0.5">Publication target required</p>
          </div>
        </div>

        <div className="rounded-lg bg-indigo-50/60 border border-indigo-200/80 p-3 flex items-start gap-2.5">
          <HelpCircle className="h-4 w-4 text-indigo-600 flex-shrink-0 mt-0.5" />
          <div>
            <span className="text-slate-500 font-medium">Missing Endpoint</span>
            <div className="text-base font-bold text-indigo-900 mt-0.5">
              {stats.missing_endpoint_count}
            </div>
            <p className="text-[10px] text-slate-400 mt-0.5">Using parent source URL</p>
          </div>
        </div>

        <div className="rounded-lg bg-rose-50/60 border border-rose-200/80 p-3 flex items-start gap-2.5">
          <AlertCircle className="h-4 w-4 text-rose-600 flex-shrink-0 mt-0.5" />
          <div>
            <span className="text-slate-500 font-medium">Missing Both</span>
            <div className="text-base font-bold text-rose-900 mt-0.5">
              {stats.missing_both_count}
            </div>
            <p className="text-[10px] text-slate-400 mt-0.5">Needs immediate mapping</p>
          </div>
        </div>
      </div>
    </div>
  );
};
