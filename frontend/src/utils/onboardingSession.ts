export const TERMINAL_BROWSER_STATES = ['CLOSED', 'EXPIRED', 'FAILED', 'COMPLETED'] as const;

export const isTerminalBrowserStatus = (status?: string | null): boolean =>
  Boolean(status && TERMINAL_BROWSER_STATES.includes(status as any));

export const extractOnboardingErrorMessage = (err: any, fallback: string): string =>
  err?.data?.detail || err?.response?.data?.detail || err?.message || fallback;

export const detectTerminalStatusFromHttpError = (err: any): string | null => {
  const msg = String(err?.data?.detail || err?.response?.data?.detail || err?.message || '').toUpperCase();
  if (err?.status === 410 || msg.includes('EXPIRED')) {
    return msg.includes('CLOSED') && !msg.includes('EXPIRED') ? 'CLOSED' : 'EXPIRED';
  }
  if (err?.status === 404 || msg.includes('NOT FOUND') || msg.includes('CLOSED')) {
    return 'CLOSED';
  }
  if (msg.includes('CRASH') || msg.includes('FAILED')) {
    return 'FAILED';
  }
  return null;
};

export const readFileAsBase64 = (file: File): Promise<string> =>
  new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const res = String(reader.result || '');
      resolve(res.includes(',') ? res.split(',', 2)[1] : res);
    };
    reader.onerror = () => reject(reader.error || new Error('Failed to read local file.'));
    reader.readAsDataURL(file);
  });
