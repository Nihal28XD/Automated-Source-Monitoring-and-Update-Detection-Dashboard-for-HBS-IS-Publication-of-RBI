/**
 * Canonical Publication Type definitions and normalization helper.
 */

export const CANONICAL_PUBLICATION_TYPES = [
  'AUTO',
  'HTML',
  'PDF',
  'EXCEL',
  'CSV',
  'JSON',
  'PUBLICATION_LISTING',
  'INTERACTIVE_DASHBOARD',
] as const;

export type CanonicalPublicationType = (typeof CANONICAL_PUBLICATION_TYPES)[number];

export interface PublicationTypeOption {
  value: CanonicalPublicationType;
  label: string;
}

export const PUBLICATION_TYPE_OPTIONS: readonly PublicationTypeOption[] = [
  { value: 'AUTO', label: 'Automatic (Recommended)' },
  { value: 'HTML', label: 'HTML' },
  { value: 'PDF', label: 'PDF' },
  { value: 'EXCEL', label: 'Excel' },
  { value: 'CSV', label: 'CSV' },
  { value: 'JSON', label: 'JSON' },
  { value: 'PUBLICATION_LISTING', label: 'Publication Listing' },
  { value: 'INTERACTIVE_DASHBOARD', label: 'Interactive Dashboard' },
] as const;

/**
 * Normalizes any publication type representation into its single canonical string value.
 * Handles:
 * - AUTO / AUTOMATIC / AUTO_DETECT / DETECT
 * - PUBLICATION_LISTING / publication_listing / Publication Listing
 * - DASHBOARD / INTERACTIVE_DASHBOARD / Interactive Dashboard
 * - EXCEL / Excel / xlsx / xls
 * - HTML / PDF / CSV / JSON
 * - null / undefined
 */
export function normalizePublicationType(value?: string | null): CanonicalPublicationType {
  if (!value) return 'AUTO';
  const val = String(value).trim().toUpperCase();

  if (val === 'AUTO' || val === 'AUTOMATIC' || val === 'AUTO_DETECT' || val === 'DETECT') {
    return 'AUTO';
  }
  if (val === 'DASHBOARD' || val === 'INTERACTIVE_DASHBOARD' || val === 'INTERACTIVE DASHBOARD') {
    return 'INTERACTIVE_DASHBOARD';
  }
  if (val === 'PUBLICATION_LISTING' || val === 'PUBLICATION LISTING') {
    return 'PUBLICATION_LISTING';
  }
  if (val === 'EXCEL' || val === 'XLSX' || val === 'XLS') {
    return 'EXCEL';
  }
  if (val === 'PDF') return 'PDF';
  if (val === 'CSV') return 'CSV';
  if (val === 'JSON') return 'JSON';
  if (val === 'HTML') return 'HTML';

  return 'AUTO';
}
