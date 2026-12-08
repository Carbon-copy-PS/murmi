// Shared helpers for the organiser's billing UI (room, create form, dashboard).
// Client numbers are informational only: every allowance check runs on the server.

export const LOW_TIME_MINUTES = 15
export const WARN_FRACTION = 0.8
export const ACCOUNT_EVENT = 'murmi:account-updated'

/** 134 → "2 h 14 min left", 120 → "2 h left", 9 → "9 min left". */
export function formatTimeLeft(minutes, t) {
  const value = Math.max(0, Math.floor(Number(minutes) || 0))
  const h = Math.floor(value / 60)
  const m = value % 60
  if (h > 0 && m > 0) return t('billing.time.hoursMinutesLeft', { h, m })
  if (h > 0) return t('billing.time.hoursLeft', { h })
  return t('billing.time.minutesLeft', { m })
}

/** 754 → "12:34". */
export function formatCountdown(seconds) {
  const value = Math.max(0, Math.floor(Number(seconds) || 0))
  const mm = String(Math.floor(value / 60)).padStart(2, '0')
  const ss = String(value % 60).padStart(2, '0')
  return `${mm}:${ss}`
}

export function formatDate(iso, language) {
  if (!iso) return ''
  const date = typeof iso === 'number' ? new Date(iso * 1000) : new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  try {
    return new Intl.DateTimeFormat(language || 'en', { day: 'numeric', month: 'long', year: 'numeric' }).format(date)
  } catch {
    return date.toISOString().slice(0, 10)
  }
}

/** Minutes this room can still use: the session's pass, else the plan (and free trial). */
export function sessionMinutesLeft(plan) {
  if (!plan) return null
  if (plan.sessionSource === 'pass') return Number(plan.sessionPassMinutesLeft ?? 0)
  return Number(plan.minutesLeft ?? 0)
}

/** Share of this period's allowance already used (plan sessions only), or null. */
export function usedFraction(plan) {
  if (!plan || plan.sessionSource === 'pass') return null
  const allowance = Number(plan.allowanceMinutes || 0)
  if (allowance <= 0) return null
  return Math.min(1, Number(plan.minutesUsed || 0) / allowance)
}

function storage() {
  try {
    return window.localStorage
  } catch {
    return null
  }
}

export function readFlag(key) {
  try {
    return storage()?.getItem(key) === '1'
  } catch {
    return false
  }
}

export function writeFlag(key) {
  try {
    storage()?.setItem(key, '1')
  } catch {
    /* storage unavailable: the banner just comes back next time */
  }
}

/** One dismissal per organiser and allowance period (the free trial counts as one period). */
export function warn80Key(plan) {
  const period = plan?.sessionSource === 'pass' ? 'pass' : plan?.periodEnd || 'trial'
  return `murmi.warn80.${plan?.hostId || 'host'}.${period}`
}

export function announceAccount(account) {
  try {
    window.dispatchEvent(new CustomEvent(ACCOUNT_EVENT, { detail: account }))
  } catch {
    /* old browsers: the server push still updates an open room */
  }
}
