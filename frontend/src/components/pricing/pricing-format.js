// Display helpers for the pricing page. Amounts come from /api/plans (CHF, minutes).

export const EVENT_PASS_ID = 'event_pass'

// Off by default; turn on if Carbon Copy wants the "provisional" note shown.
export const SHOW_PROVISIONAL_NOTE = false

export function formatChf(amount, language) {
  const value = Number(amount || 0)
  const whole = Number.isInteger(value)
  try {
    return new Intl.NumberFormat(language || 'en', {
      style: 'currency',
      currency: 'CHF',
      currencyDisplay: 'code',
      minimumFractionDigits: whole ? 0 : 2,
      maximumFractionDigits: 2,
    }).format(value)
  } catch {
    return `CHF ${value}`
  }
}

/** 30 → "30 min", 180 → "3 h", 90 → "90 min". */
export function formatDuration(minutes, t) {
  const value = Number(minutes || 0)
  if (value >= 60 && value % 60 === 0) return t('pricing.hours', { count: value / 60 })
  return t('pricing.minutes', { count: value })
}

export function retentionLabel(plan, t) {
  if (plan.retentionDays == null) {
    return plan.archive ? t('pricing.compare.values.unlimitedArchive') : t('pricing.compare.values.unlimited')
  }
  if (plan.retentionDays <= 2) return t('pricing.compare.values.hours', { count: plan.retentionDays * 24 })
  return t('pricing.compare.values.days', { count: plan.retentionDays })
}

// Advertised features that are not built yet (spec audit rows marked DEFERRED, T13/14).
// Exports (PDF, data), co-hosts and custom instructions work today and are not listed.
// Plan-card features are matched by their position in pricing.plans.<id>.features.
export const COMING_SOON_CARD_FEATURES = {
  community: [2], // big-screen presenter mode
  pro: [1, 3], // facilitator review, enhanced analysis
  organisation: [0, 1, 2], // parallel rooms, team workspace, research export and audit log
}

export const COMING_SOON_ROWS = new Set([
  'presenter',
  'review',
  'templates',
  'branding',
  'workspace',
  'parallelRooms',
  'workshop',
  'research',
  'enhanced',
  'transcription',
  'byok',
])

export const COMING_SOON_FAQ = new Set(['enhanced', 'parallel'])
