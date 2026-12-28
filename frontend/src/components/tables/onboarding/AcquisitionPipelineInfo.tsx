import React from 'react';
import { Globe, Sparkles } from 'lucide-react';

interface AcquisitionPipelineInfoProps {
  variant?: 'compact' | 'detailed';
}

/** Shared informational card explaining the three-stage automatic acquisition pipeline. */
export const AcquisitionPipelineInfo: React.FC<AcquisitionPipelineInfoProps> = ({
  variant = 'compact',
}) => {
  if (variant === 'detailed') {
    return (
      <div
        data-testid="automatic-acquisition-pipeline-card"
        className="p-4 bg-slate-50 border border-slate-200 rounded-lg space-y-3"
      >
        <div className="flex items-center space-x-2">
          <Sparkles className="w-4 h-4 text-blue-600" />
          <h4 className="text-sm font-semibold text-gray-900">
            Automatic Acquisition Pipeline
          </h4>
        </div>
        <p className="text-xs text-gray-600 leading-relaxed">
          The system automatically attempts standard discovery methods first. If they cannot retrieve and validate the requested publication, it automatically switches to the visible interactive browser.
        </p>
        <div className="grid grid-cols-1 md:grid-cols-3 gap-2.5 pt-1">
          <div className="p-2.5 bg-white border border-slate-200 rounded-md">
            <div className="flex items-center space-x-1.5 text-xs font-semibold text-gray-800">
              <span className="w-5 h-5 rounded-full bg-blue-100 text-blue-700 flex items-center justify-center text-[11px] font-bold">
                1
              </span>
              <span>Automated Discovery</span>
            </div>
            <p className="text-[11px] text-gray-500 mt-1 pl-6">
              First attempt via official APIs, static HTML, feeds, sitemaps, and headless browser.
            </p>
          </div>
          <div className="p-2.5 bg-white border border-slate-200 rounded-md">
            <div className="flex items-center space-x-1.5 text-xs font-semibold text-gray-800">
              <span className="w-5 h-5 rounded-full bg-purple-100 text-purple-700 flex items-center justify-center text-[11px] font-bold">
                2
              </span>
              <span>Interactive Browser</span>
            </div>
            <p className="text-[11px] text-gray-500 mt-1 pl-6">
              Automatic fallback if automated retrieval fails, access is denied, or challenge occurs.
            </p>
          </div>
          <div className="p-2.5 bg-white border border-slate-200 rounded-md">
            <div className="flex items-center space-x-1.5 text-xs font-semibold text-gray-800">
              <span className="w-5 h-5 rounded-full bg-emerald-100 text-emerald-700 flex items-center justify-center text-[11px] font-bold">
                3
              </span>
              <span>Artifact Validation</span>
            </div>
            <p className="text-[11px] text-gray-500 mt-1 pl-6">
              Required magic byte checks, SHA-256 calculation, and integrity validation before acceptance.
            </p>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div
      data-testid="automatic-acquisition-pipeline-card"
      className="rounded-lg border border-slate-200 bg-slate-50/80 p-3.5 space-y-2"
    >
      <div className="flex items-center justify-between">
        <span className="text-xs font-semibold text-slate-900 flex items-center gap-1.5">
          <Globe className="h-3.5 w-3.5 text-blue-600" />
          Automatic Acquisition Pipeline
        </span>
        <span className="text-[11px] text-slate-500">Fully Automated Fallback</span>
      </div>
      <div className="grid grid-cols-1 md:grid-cols-3 gap-2 text-[11px] text-slate-600">
        <div className="p-2 bg-white rounded border border-slate-200/80 flex items-center gap-2">
          <span className="flex-shrink-0 w-5 h-5 rounded-full bg-blue-100 text-blue-700 font-bold flex items-center justify-center text-[10px]">
            1
          </span>
          <div>
            <strong className="text-slate-800 block">Automated Discovery</strong>
            <span>First attempt via APIs & direct HTTP</span>
          </div>
        </div>
        <div className="p-2 bg-white rounded border border-slate-200/80 flex items-center gap-2">
          <span className="flex-shrink-0 w-5 h-5 rounded-full bg-indigo-100 text-indigo-700 font-bold flex items-center justify-center text-[10px]">
            2
          </span>
          <div>
            <strong className="text-slate-800 block">Interactive Browser</strong>
            <span>Automatic fallback if standard fails</span>
          </div>
        </div>
        <div className="p-2 bg-white rounded border border-slate-200/80 flex items-center gap-2">
          <span className="flex-shrink-0 w-5 h-5 rounded-full bg-emerald-100 text-emerald-700 font-bold flex items-center justify-center text-[10px]">
            3
          </span>
          <div>
            <strong className="text-slate-800 block">Artifact Validation</strong>
            <span>Format check & SHA-256 verification</span>
          </div>
        </div>
      </div>
      <p className="text-[11px] text-slate-500 italic">
        The system automatically attempts standard discovery methods first. If they cannot retrieve and validate the requested publication, it automatically switches to the visible interactive browser.
      </p>
    </div>
  );
};
