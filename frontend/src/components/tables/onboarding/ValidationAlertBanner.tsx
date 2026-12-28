import React from 'react';
import { AlertCircle, AlertTriangle, CheckCircle2, Loader2 } from 'lucide-react';

export interface ValidationAlert {
  type: 'success' | 'error' | 'warning' | 'loading';
  message: string;
  details?: string;
}

interface ValidationAlertBannerProps {
  alert: ValidationAlert;
}

/** Shared status banner for URL inspection, validation, and candidate selection flows. */
export const ValidationAlertBanner: React.FC<ValidationAlertBannerProps> = ({ alert }) => (
  <div
    role="alert"
    data-testid="validation-alert"
    className={`p-4 rounded-lg border flex items-start space-x-3 ${
      alert.type === 'success'
        ? 'bg-green-50 border-green-200 text-green-800'
        : alert.type === 'warning'
        ? 'bg-amber-50 border-amber-200 text-amber-800'
        : alert.type === 'loading'
        ? 'bg-blue-50 border-blue-200 text-blue-800'
        : 'bg-red-50 border-red-200 text-red-800'
    }`}
  >
    {alert.type === 'success' && (
      <CheckCircle2
        className="w-5 h-5 flex-shrink-0 mt-0.5 text-green-600"
        data-testid="check-circle-icon"
      />
    )}
    {alert.type === 'warning' && (
      <AlertTriangle
        className="w-5 h-5 flex-shrink-0 mt-0.5 text-amber-600"
        data-testid="warning-icon"
      />
    )}
    {alert.type === 'loading' && (
      <Loader2
        className="w-5 h-5 flex-shrink-0 mt-0.5 text-blue-600 animate-spin"
        data-testid="loading-icon"
      />
    )}
    {alert.type === 'error' && (
      <AlertCircle
        className="w-5 h-5 flex-shrink-0 mt-0.5 text-red-600"
        data-testid="error-icon"
      />
    )}
    <div className="flex-1 text-sm">
      <div className="font-medium">{alert.message}</div>
      {alert.details && <div className="text-xs mt-1 opacity-90">{alert.details}</div>}
    </div>
  </div>
);
