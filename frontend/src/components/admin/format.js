export function formatDate(value, language, withTime = false) {
  if (value === null || value === undefined || value === '') return '–'
  const date = typeof value === 'number' ? new Date(value * 1000) : new Date(value)
  if (Number.isNaN(date.getTime())) return '–'
  try {
    return new Intl.DateTimeFormat(language, withTime
      ? { dateStyle: 'medium', timeStyle: 'short' }
      : { dateStyle: 'medium' }).format(date)
  } catch {
    return date.toISOString().slice(0, withTime ? 16 : 10)
  }
}

export function formatNumber(value, language) {
  if (value === null || value === undefined) return '–'
  try {
    return new Intl.NumberFormat(language).format(value)
  } catch {
    return String(value)
  }
}

export function formatChf(value, language) {
  if (value === null || value === undefined) return '–'
  try {
    return new Intl.NumberFormat(language, { style: 'currency', currency: 'CHF', maximumFractionDigits: 2 }).format(value)
  } catch {
    return `CHF ${value}`
  }
}
