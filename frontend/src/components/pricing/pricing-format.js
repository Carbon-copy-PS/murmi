// Display helpers for the pricing page. Amounts come from /api/plans (CHF, minutes).

// /api/plans lists the four public plans; the Event Pass is sold from its own strip.
export const EVENT_PASS = { id: 'event_pass', priceChf: 19, allowanceMinutes: 180, validDays: 30 }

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
