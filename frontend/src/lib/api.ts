export type RequestLog = {
  method: string;
  path: string;
  status: number | 'ERR';
  requestId: string;
  ok: boolean;
  ms: number;
};

export const AUTH_TOKEN_STORAGE_KEY = 'cogent.auth_token';
let memoryAuthToken = '';

export function readAuthToken(): string {
  try {
    if (typeof localStorage !== 'undefined') {
      const stored = localStorage.getItem(AUTH_TOKEN_STORAGE_KEY);
      if (typeof stored === 'string') {
        memoryAuthToken = stored.trim();
        return memoryAuthToken;
      }
    }
  } catch {
    // Fall back to in-memory token when browser storage is unavailable.
  }
  return memoryAuthToken;
}

export function writeAuthToken(token: string): void {
  const normalized = token.trim();
  memoryAuthToken = normalized;
  try {
    if (typeof localStorage !== 'undefined') {
      if (normalized) localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, normalized);
      else localStorage.removeItem(AUTH_TOKEN_STORAGE_KEY);
    }
  } catch {
    // Keep memoryAuthToken active for the current tab session.
  }
}

export function buildIdentityHeaders(userId: string, explicitToken?: string): Record<string, string> {
  const headers: Record<string, string> = {
    'X-User-ID': (userId || '').trim() || 'demo_user',
  };
  const token = (explicitToken !== undefined ? explicitToken : readAuthToken()).trim();
  if (token) {
    headers['Authorization'] = `Bearer ${token}`;
  }
  return headers;
}

export function notifyAuthRequired(path: string): void {
  if (typeof window !== 'undefined' && typeof CustomEvent !== 'undefined') {
    window.dispatchEvent(new CustomEvent('cogent:auth-required', { detail: { path } }));
  }
}

export class ApiError extends Error {
  constructor(public status: number, public body: unknown, detail: string) {
    super(`${status} ${detail}`);
    this.name = 'ApiError';
  }
}

export function errorDetail(body: unknown, fallback: string): string {
  if (typeof body === 'string') return body || fallback;
  if (!body || typeof body !== 'object') return fallback;
  const detail = (body as { detail?: unknown }).detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) return detail.map(item =>
    `${(item.loc || []).slice(1).join('.') || 'request'}: ${item.msg || 'invalid'}`).join('；');
  if (detail && typeof detail === 'object') {
    const value = detail as { message?: string; error?: string; code?: string };
    return value.message || value.error || value.code || fallback;
  }
  return fallback;
}

export function createApiClient(options: {
  base?: string;
  userId: () => string;
  authToken?: () => string;
  onRequest?: (entry: RequestLog) => void;
  fetch?: typeof fetch;
}) {
  const pending = new Set<AbortController>();
  return {
    async request<T = unknown>(path: string, init: RequestInit = {}): Promise<T> {
      const controller = new AbortController();
      const abort = () => controller.abort(init.signal?.reason);
      if (init.signal?.aborted) abort();
      else init.signal?.addEventListener('abort', abort, { once: true });
      pending.add(controller);
      const startedAt = performance.now();
      let status: number | 'ERR' = 'ERR';
      let requestId = '';
      let ok = false;
      try {
        const headers = new Headers(init.headers);
        const identity = buildIdentityHeaders(
          options.userId(),
          options.authToken ? options.authToken() : undefined,
        );
        headers.set('X-User-ID', identity['X-User-ID']);
        if (identity['Authorization'] && !headers.has('Authorization')) {
          headers.set('Authorization', identity['Authorization']);
        }
        if (!(init.body instanceof FormData) && !headers.has('Content-Type')) {
          headers.set('Content-Type', 'application/json');
        }
        const response = await (options.fetch || fetch)(`${options.base ?? '/api/v1'}${path}`, {
          ...init, headers, signal: controller.signal,
        });
        status = response.status;
        requestId = response.headers.get('X-Request-ID') || '';
        const text = await response.text();
        let body: unknown = null;
        if (text) {
          try { body = JSON.parse(text); } catch { body = text; }
        }
        if (!response.ok) {
          if (status === 401 && path !== '/health') {
            notifyAuthRequired(path);
          }
          throw new ApiError(status, body, errorDetail(body, response.statusText));
        }
        // Some test transports and proxies can deliver after cancellation.
        controller.signal.throwIfAborted();
        ok = true;
        return body as T;
      } finally {
        pending.delete(controller);
        init.signal?.removeEventListener('abort', abort);
        options.onRequest?.({ method: init.method || 'GET', path, status, requestId, ok,
          ms: Math.round(performance.now() - startedAt) });
      }
    },
    abortAll() {
      pending.forEach(controller => controller.abort());
      pending.clear();
    },
  };
}
