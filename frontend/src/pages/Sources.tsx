import React, { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Header } from '../components/layout/Header';
import { SourceHealthCards } from '../components/sources/SourceHealthCards';
import { SourceTable } from '../components/sources/SourceTable';
import { LoadingSkeleton } from '../components/common/LoadingSkeleton';
import { ErrorBanner } from '../components/common/ErrorBanner';
import { OnboardUrlModal } from '../components/tables/OnboardUrlModal';
import { sourcesApi } from '../api/sources';
import { Sparkles } from 'lucide-react';

export const Sources: React.FC = () => {
  const [isOnboardOpen, setIsOnboardOpen] = useState(false);

  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ['sources'],
    queryFn: sourcesApi.getSources,
  });

  return (
    <div className="flex-1 pb-12">
      <Header
        title="Source Health"
        subtitle="Endpoint health, availability, and table dependencies across government data providers"
        actions={
          <button
            onClick={() => setIsOnboardOpen(true)}
            className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-1.5 text-xs font-semibold text-white shadow-sm hover:bg-indigo-700 active:bg-indigo-800 transition"
            title="Inspect and onboard a publication from URL"
          >
            <Sparkles className="h-4 w-4" />
            <span>Onboard from URL</span>
          </button>
        }
      />

      <div className="p-8 max-w-7xl mx-auto space-y-6">
        {isLoading ? (
          <LoadingSkeleton rows={6} />
        ) : isError ? (
          <ErrorBanner message={(error as any)?.message} onRetry={() => refetch()} />
        ) : data ? (
          <>
            <SourceHealthCards data={data} />
            <SourceTable sources={data.sources} />
          </>
        ) : null}
      </div>

      <OnboardUrlModal
        isOpen={isOnboardOpen}
        onClose={() => setIsOnboardOpen(false)}
        onSuccess={() => refetch()}
      />
    </div>
  );
};
