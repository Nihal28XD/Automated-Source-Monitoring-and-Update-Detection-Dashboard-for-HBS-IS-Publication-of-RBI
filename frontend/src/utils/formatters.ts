import { clsx, type ClassValue } from 'clsx';
import { twMerge } from 'tailwind-merge';

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

export function formatDate(dateString?: string | null): string {
  if (!dateString || dateString === 'None' || dateString === 'N/A' || dateString === 'Never') {
    return 'Never';
  }
  try {
    const d = new Date(dateString);
    if (isNaN(d.getTime())) return dateString;
    return new Intl.DateTimeFormat('en-IN', {
      day: '2-digit',
      month: 'short',
      year: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    }).format(d);
  } catch {
    return dateString;
  }
}

export function formatShortDate(dateString?: string | null): string {
  if (!dateString || dateString === 'None' || dateString === 'N/A') return '—';
  try {
    const d = new Date(dateString);
    if (isNaN(d.getTime())) return dateString;
    return new Intl.DateTimeFormat('en-IN', {
      day: '2-digit',
      month: 'short',
      year: 'numeric',
    }).format(d);
  } catch {
    return dateString;
  }
}

export function getStatusBadgeClass(status?: string): string {
  if (!status) return 'neutral';
  const s = status.toUpperCase();
  if (['UPDATED', 'SUCCESS', 'NEW_DATA_DETECTED', 'NEW_PUBLICATION', 'CONTENT_CHANGED', 'ACTIVE', 'SENT', 'VERIFIED', 'AVAILABLE'].includes(s)) return 'updated';
  if (['NO_NEW_DATA', 'NO_CHANGE', 'AUTO', 'HTML', 'PDF', 'EXCEL', 'CSV'].includes(s)) return 'no-new-data';
  if (['PUBLICATION_DELAYED', 'DELAYED', 'PENDING', 'NEEDS_REVIEW'].includes(s)) return 'delayed';
  if ([
    'SOURCE_UNAVAILABLE',
    'UNAVAILABLE',
    'ERROR',
    'FAILED',
    'TECHNICAL_FAILURE',
    'VALIDATION_FAILED',
    'INACTIVE',
    'SECTION_NOT_FOUND',
    'DISCOVERY_FAILED',
    'API_FAILED',
    'DOWNLOAD_FAILED',
    'INVALID_ARTIFACT',
    'METADATA_VALIDATION_FAILED',
    'DYNAMIC_PAGE_UNRESOLVED',
    'CANDIDATE_MISMATCH',
    'EXPORT_CONTROL_NOT_READY',
    'VIEWER_NOT_READY',
    'ACCESS_RESTRICTED',
  ].includes(s)) return 'error';
  return 'neutral';
}

export function formatStatusLabel(status?: string): string {
  if (!status) return 'Unknown';
  const s = status.toUpperCase();
  if (s === 'UPDATED' || s === 'SUCCESS' || s === 'NEW_DATA_DETECTED' || s === 'CONTENT_CHANGED' || s === 'NEW_PUBLICATION') {
    return 'NEW DATA DETECTED';
  }
  if (s === 'NO_NEW_DATA' || s === 'NO_CHANGE') {
    return 'NO NEW DATA';
  }
  return status.replace(/_/g, ' ');
}

export interface TableListStatusDisplay {
  label: 'New Data Detected' | 'No New Data';
  badgeClass: 'updated' | 'no-new-data';
}

/**
 * Centralized HBS Tables list status mapper.
 * Only permits 'New Data Detected' (green) and 'No New Data' (neutral grey).
 * All technical/failure/pending/unknown statuses return null (no badge rendered).
 */
export function getTableListStatusDisplay(
  status?: string | null
): TableListStatusDisplay | null {
  if (!status) return null;
  const s = status.trim().toUpperCase();
  if (
    s === 'UPDATED' ||
    s === 'NEW_DATA_DETECTED' ||
    s === 'NEW_PUBLICATION' ||
    s === 'CONTENT_CHANGED'
  ) {
    return { label: 'New Data Detected', badgeClass: 'updated' };
  }
  if (s === 'NO_NEW_DATA' || s === 'NO_CHANGE') {
    return { label: 'No New Data', badgeClass: 'no-new-data' };
  }
  return null;
}
