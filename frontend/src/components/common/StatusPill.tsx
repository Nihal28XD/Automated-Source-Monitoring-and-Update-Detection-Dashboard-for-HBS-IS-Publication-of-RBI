import React from 'react';
import {
  cn,
  formatStatusLabel,
  getStatusBadgeClass,
  getTableListStatusDisplay,
} from '../../utils/formatters';

interface StatusPillProps {
  status?: string | null;
  className?: string;
  mode?: 'default' | 'table-list';
}

export const StatusPill: React.FC<StatusPillProps> = ({
  status,
  className,
  mode = 'default',
}) => {
  if (mode === 'table-list') {
    const tableDisplay = getTableListStatusDisplay(status);
    if (!tableDisplay) {
      return null;
    }
    return (
      <span
        data-testid="table-list-status-pill"
        className={cn('status-pill', tableDisplay.badgeClass, className)}
      >
        <span className="status-pill-dot" />
        <span>{tableDisplay.label}</span>
      </span>
    );
  }

  const badgeClass = getStatusBadgeClass(status || undefined);
  const label = formatStatusLabel(status || undefined);

  return (
    <span className={cn('status-pill', badgeClass, className)}>
      <span className="status-pill-dot" />
      <span>{label}</span>
    </span>
  );
};
