// Where the backend lives. Empty (the default) means the same origin as the page,
// which is how local dev (Vite proxy) and a single-server deploy work.
// Set VITE_API_ORIGIN (e.g. https://api.murmi.org) when the frontend is hosted
// separately, for example on AWS Amplify.
const API_ORIGIN = String(import.meta.env.VITE_API_ORIGIN || '').replace(/\/+$/, '')

/** URL for an HTTP API path such as `/api/sessions`. */
export function apiUrl(path) {
  return `${API_ORIGIN}${path}`
}

/** URL for a WebSocket path such as `/ws/ABCD`. */
export function wsUrl(path) {
  if (API_ORIGIN) {
    return `${API_ORIGIN.replace(/^http/, 'ws')}${path}`
  }
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${protocol}//${window.location.host}${path}`
}
