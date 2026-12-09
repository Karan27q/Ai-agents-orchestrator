// Single source of truth for the API base URL.
//
// Production: the SPA is served by FastAPI, so a same-origin relative path
// keeps the Content-Security-Policy tight (`connect-src 'self'`).
// Development: Vite proxies /api to http://localhost:8000 (see vite.config.js),
// or set VITE_API_URL to point at a different backend.
export const API_URL = import.meta.env.VITE_API_URL || '/api/v1';

// Backend serializes naive UTC timestamps; append 'Z' when timezone info is absent.
export function parseUtcDate(value) {
  if (!value) return new Date(NaN);
  if (typeof value === 'string' && !value.endsWith('Z') && !/[+-]\d{2}:?\d{2}$/.test(value)) {
    return new Date(`${value}Z`);
  }
  return new Date(value);
}
