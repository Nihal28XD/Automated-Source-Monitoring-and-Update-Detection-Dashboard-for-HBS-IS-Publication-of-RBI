import React from 'react';
import { ShieldAlert, X } from 'lucide-react';
import { Sidebar } from './Sidebar';
import { useAuth } from '../../context/AuthContext';

interface LayoutProps {
  children: React.ReactNode;
}

export const Layout: React.FC<LayoutProps> = ({ children }) => {
  const { forbiddenMessage, clearForbiddenMessage } = useAuth();

  return (
    <div className="flex h-screen overflow-hidden bg-slate-50 font-sans text-slate-900">
      <Sidebar />
      <main className="flex-1 flex flex-col min-w-0 overflow-y-auto">
        {forbiddenMessage && (
          <div
            role="alert"
            className="mx-8 mt-4 flex items-center justify-between gap-3 rounded-lg border border-amber-200 bg-amber-50 px-4 py-2.5 text-xs text-amber-800 shadow-sm"
          >
            <div className="flex items-center gap-2">
              <ShieldAlert className="h-4 w-4 flex-shrink-0 text-amber-600" />
              <span>{forbiddenMessage}</span>
            </div>
            <button
              type="button"
              onClick={clearForbiddenMessage}
              className="rounded p-1 hover:bg-amber-100 text-amber-700"
              aria-label="Dismiss access warning"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
        )}
        {children}
      </main>
    </div>
  );
};
