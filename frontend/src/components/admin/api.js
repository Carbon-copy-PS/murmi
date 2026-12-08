// Admin API: the httpOnly murmi_admin cookie authenticates; X-Murmi-Admin is the CSRF header
// the backend requires on every cookie-authenticated request that changes state.
// The backend may be on another origin (VITE_API_ORIGIN), so the cookie needs
// credentials: 'include' and the backend's CORS must allow this origin and header.

import { apiUrl } from '../../utils/api-origin'

export class AdminError extends Error {
  constructor(code, status, detail) {
    super(code)
    this.status = status
    this.detail = detail
  }
}

export async function adminFetch(method, path, body) {
  let res
  try {
    res = await fetch(apiUrl(`/api/admin${path}`), {
      method,
      credentials: 'include',
      headers: {
        'X-Murmi-Admin': '1',
        ...(body ? { 'Content-Type': 'application/json' } : {}),
      },
      body: body ? JSON.stringify(body) : undefined,
    })
  } catch {
    throw new AdminError('network', 0, null)
  }
  const data = await res.json().catch(() => ({}))
  if (!res.ok) {
    const detail = data && typeof data.detail === 'object' ? data.detail : null
    const code = detail?.code || (res.status === 404 ? 'not_found' : res.status === 401 ? 'admin_unauthorized' : 'failed')
    throw new AdminError(code, res.status, detail)
  }
  return data
}

export function query(params) {
  const search = new URLSearchParams()
  Object.entries(params).forEach(([key, value]) => {
    if (value !== '' && value !== null && value !== undefined) search.set(key, String(value))
  })
  const text = search.toString()
  return text ? `?${text}` : ''
}
