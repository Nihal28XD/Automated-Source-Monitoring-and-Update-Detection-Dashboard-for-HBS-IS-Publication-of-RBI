import React from 'react';
import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { AuthProvider } from './context/AuthContext';
import { ProtectedRoute } from './components/auth/ProtectedRoute';
import { Layout } from './components/layout/Layout';
import { LoginPage } from './pages/LoginPage';
import { Dashboard } from './pages/Dashboard';
import { Tables } from './pages/Tables';
import { TableDetails } from './pages/TableDetails';
import { Sources } from './pages/Sources';
import { MonitoringHistory } from './pages/MonitoringHistory';
import { MonitoringRunPage } from './pages/MonitoringRunPage';
import { MonitoringRuns } from './pages/MonitoringRuns';
import { Notifications } from './pages/Notifications';
import { Settings } from './pages/Settings';

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 1000 * 30, // 30 seconds
      refetchOnWindowFocus: false,
      retry: (failureCount, error: any) => {
        if (error?.status === 401 || error?.status === 403) {
          return false;
        }
        return failureCount < 1;
      },
    },
  },
});

export const AppRoutes: React.FC = () => (
  <Routes>
    <Route path="/login" element={<LoginPage />} />
    <Route
      path="/*"
      element={
        <ProtectedRoute>
          <Layout>
            <Routes>
              <Route path="/" element={<Dashboard />} />
              <Route path="/tables" element={<Tables />} />
              <Route path="/tables/:tableNumber" element={<TableDetails />} />
              <Route path="/sources" element={<Sources />} />
              <Route path="/history" element={<MonitoringHistory />} />
              <Route path="/monitoring/run" element={<MonitoringRunPage />} />
              <Route path="/monitoring/run/:runId" element={<MonitoringRunPage />} />
              <Route path="/monitoring-runs" element={<MonitoringRuns />} />
              <Route path="/monitoring-runs/:runId" element={<MonitoringRuns />} />
              <Route path="/notifications" element={<Notifications />} />
              <Route path="/settings" element={<Settings />} />
              <Route path="*" element={<Navigate to="/" replace />} />
            </Routes>
          </Layout>
        </ProtectedRoute>
      }
    />
  </Routes>
);

export const App: React.FC = () => {
  return (
    <QueryClientProvider client={queryClient}>
      <AuthProvider>
        <BrowserRouter>
          <AppRoutes />
        </BrowserRouter>
      </AuthProvider>
    </QueryClientProvider>
  );
};
export default App;
