// Thin client for the organiser account and billing endpoints.
// Every call resolves to { ok, status, data, code } and never throws.
// Paths go through apiUrl() because the backend may live on another origin
// (VITE_API_ORIGIN); credentials: 'include' sends the host cookie there too.

import { apiUrl } from './api-origin'

async function request(method, url, body) {
  try {
    const res = await fetch(apiUrl(url), {
      method,
      credentials: 'include',
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    const data = await res.json().catch(() => ({}))
    const detail = data && typeof data.detail === 'object' ? data.detail : null
    return { ok: res.ok, status: res.status, data, detail, code: res.ok ? null : detail?.code || 'unknown' }
  } catch {
    return { ok: false, status: 0, data: null, detail: null, code: 'network' }
  }
}

const get = (url) => request('GET', url)
const post = (url, body = {}) => request('POST', url, body)
const del = (url) => request('DELETE', url)

export async function fetchMe() {
  const res = await get('/api/auth/me')
  // Unknown (offline / old server): treat as billing off so hosting is never blocked here;
  // the server still enforces sign-in when billing is on.
  if (!res.ok || !res.data) return { authenticated: false, billingMode: 'unknown' }
  return res.data
}

export const fetchPlans = () => get('/api/plans')
export const fetchBillingConfig = () => get('/api/billing/config')

export const signup = (email, password, turnstileToken) =>
  post('/api/auth/signup', { email, password, turnstileToken: turnstileToken || null })
export const login = (email, password) => post('/api/auth/login', { email, password })
export const logout = () => post('/api/auth/logout')
export const verifyEmail = (token) => post('/api/auth/verify', { token })
export const resendVerification = () => post('/api/auth/resend-verification')
export const forgotPassword = (email) => post('/api/auth/forgot', { email })
export const resetPassword = (token, password) => post('/api/auth/reset', { token, password })

/** `interval` is 'monthly' (default) or 'yearly' (subscriptions only, when annual billing is on). */
export const startCheckout = (plan, returnTo, interval = 'monthly') =>
  post('/api/billing/checkout', { plan, returnTo, interval })
export const openPortal = (returnTo) => post('/api/billing/portal', { returnTo })
export const confirmCheckout = (cs) => post('/api/billing/confirm', { cs })

export const fetchAccountSessions = () => get('/api/account/sessions')
export const archiveSession = (id, archived = true) =>
  post(`/api/account/sessions/${encodeURIComponent(id)}/archive`, { archived })
export const deleteAccount = () => del('/api/account')
export const fetchNonprofitApplication = () => get('/api/nonprofit/application')

/**
 * Send the browser to Stripe Checkout, or to the portal when a subscription already exists.
 * A plan set up by the Murmi team (manual Partner) has nothing to manage in the portal: the
 * result then carries code `existing_subscription`, shown as `pricing.errors.existing_subscription`.
 */
export async function goToCheckout(plan, returnTo = '/dashboard', interval = 'monthly') {
  const res = await startCheckout(plan, returnTo, interval)
  if (res.ok && res.data?.url) {
    window.location.assign(res.data.url)
    return res
  }
  if (res.status === 409 && res.detail?.code === 'use_portal' && res.detail.portalUrl) {
    window.location.assign(res.detail.portalUrl)
    return { ...res, ok: true }
  }
  if (res.status === 409 && res.detail?.code === 'existing_subscription') {
    return { ...res, ok: false, code: 'existing_subscription' }
  }
  return res
}

export async function goToPortal(returnTo = '/pricing') {
  const res = await openPortal(returnTo)
  if (res.ok && res.data?.url) window.location.assign(res.data.url)
  return res
}

// A paid plan chosen while signed out: kept for this tab until sign-in completes.
const PENDING_PLAN_KEY = 'murmi.pendingPlan'
const PENDING_INTERVAL_KEY = 'murmi.pendingInterval'
export const CHECKOUT_PLANS = ['community', 'pro', 'organisation', 'event_pass']
export const BILLING_INTERVALS = ['monthly', 'yearly']

export function setPendingPlan(plan, interval = 'monthly') {
  try {
    if (plan) {
      sessionStorage.setItem(PENDING_PLAN_KEY, plan)
      sessionStorage.setItem(PENDING_INTERVAL_KEY, interval)
    } else {
      sessionStorage.removeItem(PENDING_PLAN_KEY)
      sessionStorage.removeItem(PENDING_INTERVAL_KEY)
    }
  } catch {
    /* storage unavailable */
  }
}

export function getPendingInterval() {
  try {
    const interval = sessionStorage.getItem(PENDING_INTERVAL_KEY)
    return BILLING_INTERVALS.includes(interval) ? interval : 'monthly'
  } catch {
    return 'monthly'
  }
}

export function getPendingPlan() {
  try {
    const plan = sessionStorage.getItem(PENDING_PLAN_KEY)
    return CHECKOUT_PLANS.includes(plan) ? plan : null
  } catch {
    return null
  }
}

/** Account error codes → i18n keys under `auth.errors` (keys avoid the word for link secrets). */
const ERROR_KEYS = {
  invalid_token: 'link_invalid',
  token_expired: 'link_expired',
}

export function authErrorKey(code) {
  return `auth.errors.${ERROR_KEYS[code] || code || 'unknown'}`
}
