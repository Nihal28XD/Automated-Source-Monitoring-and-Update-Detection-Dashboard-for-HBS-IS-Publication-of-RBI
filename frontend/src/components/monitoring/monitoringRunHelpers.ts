import type { TableRunResultItem } from '../../types';

export const formatRunTimestamp = (iso?: string | null): string => {
  if (!iso) return '—';
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  return dt.toLocaleString(undefined, {
    month: 'short',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
};

export const formatFullTimestamp = (iso?: string | null): string => {
  if (!iso) return '—';
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  return dt.toLocaleString(undefined, {
    year: 'numeric',
    month: 'short',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
};

export const formatDuration = (secs?: number | null): string => {
  if (secs === null || secs === undefined || Number.isNaN(secs)) return '—';
  if (secs < 60) return `${secs.toFixed(1)}s`;
  const mins = Math.floor(secs / 60);
  const rem = Math.round(secs % 60);
  return `${mins}m ${rem}s`;
};

export const formatMmSs = (secs?: number | null): string => {
  if (secs === null || secs === undefined || Number.isNaN(secs)) return '00:00';
  const clamped = Math.max(0, Math.floor(secs));
  const mins = Math.floor(clamped / 60);
  const rem = clamped % 60;
  return `${String(mins).padStart(2, '0')}:${String(rem).padStart(2, '0')}`;
};

export type SourceUrlResolution =
  | { ok: true; url: string }
  | { ok: false; reason: string };

export const resolveConfiguredSourceUrl = (
  config: {
    website_url?: string | null;
    monitoring_endpoint_url?: string | null;
    source_url?: string | null;
  },
  tableNumber: string
): SourceUrlResolution => {
  const raw =
    config.website_url?.trim() ||
    config.monitoring_endpoint_url?.trim() ||
    config.source_url?.trim() ||
    '';

  if (!raw) {
    return {
      ok: false,
      reason: `No valid official source URL is configured for Table ${tableNumber}.`,
    };
  }

  try {
    const parsed = new URL(raw);
    if ((parsed.protocol !== 'http:' && parsed.protocol !== 'https:') || !parsed.hostname) {
      return {
        ok: false,
        reason: `Configured source URL for Table ${tableNumber} must use an http:// or https:// scheme.`,
      };
    }
    return { ok: true, url: raw };
  } catch {
    return {
      ok: false,
      reason: `Configured source URL for Table ${tableNumber} is not a valid URL.`,
    };
  }
};

export type RunRowCategory =
  | 'PROCESSING'
  | 'DEFERRED'
  | 'NEW_DATA'
  | 'NO_NEW_DATA'
  | 'FAILED'
  | 'SKIPPED'
  | 'NOT_STARTED';

export const getRowCategory = (item: TableRunResultItem): RunRowCategory => {
  const st = (item.status || '').toUpperCase();
  const disp = (item.display_status || '').toUpperCase();
  if (st === 'PROCESSING' || st === 'RUNNING' || st === 'CHECKING' || disp === 'PROCESSING') {
    return 'PROCESSING';
  }
  if (st === 'DEFERRED' || disp.startsWith('DEFERRED')) {
    return 'DEFERRED';
  }
  if (st === 'SKIPPED' || disp === 'SKIPPED') {
    return 'SKIPPED';
  }
  if (
    item.change_detected ||
    st === 'UPDATED' ||
    st === 'NEW_DATA_DETECTED' ||
    st === 'NEW_PUBLICATION' ||
    st === 'CONTENT_CHANGED'
  ) {
    return 'NEW_DATA';
  }
  if (
    st === 'CANCELLED' ||
    disp === 'CANCELLED' ||
    st === 'PENDING' ||
    st === 'NOT_RUN' ||
    disp === 'NOT STARTED' ||
    disp === 'NOT RUN'
  ) {
    return 'NOT_STARTED';
  }
  if (
    (st === 'NO_NEW_DATA' || st === 'NO_CHANGE' || st === 'BASELINE_ESTABLISHED') &&
    !item.error_message
  ) {
    return 'NO_NEW_DATA';
  }
  return 'FAILED';
};

export const isChangedResult = (res: TableRunResultItem): boolean =>
  Boolean(
    res.change_detected ||
      res.status === 'UPDATED' ||
      res.status === 'NEW_PUBLICATION' ||
      res.status === 'CONTENT_CHANGED'
  );

export const isNotRunOrPendingResult = (res: TableRunResultItem): boolean =>
  res.status === 'NOT_RUN' ||
  res.status === 'PENDING' ||
  res.status === 'RUNNING' ||
  res.status === 'CHECKING';

export const isFailedResult = (res: TableRunResultItem): boolean => {
  if (isChangedResult(res) || isNotRunOrPendingResult(res)) return false;
  const isCleanNoNewData =
    (res.status === 'NO_NEW_DATA' || res.status === 'NO_CHANGE') && !res.error_message;
  return !isCleanNoNewData;
};
