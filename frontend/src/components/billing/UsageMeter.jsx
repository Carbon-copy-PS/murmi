import { useId, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { goToPortal } from '../../utils/billing-api'
import { LOW_TIME_MINUTES, formatTimeLeft, sessionMinutesLeft } from './billing-ui'
import './billing.css'

/**
 * Compact remaining-time indicator for the billing owner's room toolbar.
 * Render it only for the billing owner (`plan.billingOwner === true`).
 */
export default function UsageMeter({ plan, onOpen }) {
  const { t } = useTranslation()
  const explainerId = useId()
  const [busy, setBusy] = useState(false)
  if (!plan) return null

  const minutes = sessionMinutesLeft(plan)
  const pass = plan.sessionSource === 'pass'
  const explainer = t('pricing.usageExplainer')

  if (plan.pastDue && !pass) {
    const days = Number(plan.pastDueDaysLeft ?? 0)
    return (
      <>
        <button
          type="button"
          className="usage-meter is-alert"
          data-testid="usage-meter"
          title={explainer}
          aria-describedby={explainerId}
          disabled={busy}
          onClick={async () => {
            setBusy(true)
            const res = await goToPortal('/')
            if (!res.ok) setBusy(false)
          }}
        >
          {t('billing.meter.pastDue', { count: days })}
        </button>
        <span id={explainerId} className="sr-only">{explainer}</span>
      </>
    )
  }

  const tone = minutes <= 0 ? ' is-empty' : minutes < LOW_TIME_MINUTES ? ' is-low' : ''
  const label = formatTimeLeft(minutes, t)
  return (
    <>
      <button
        type="button"
        className={`usage-meter${tone}`}
        data-testid="usage-meter"
        title={explainer}
        aria-describedby={explainerId}
        onClick={onOpen}
      >
        <svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true">
          <circle cx="8" cy="8" r="6.25" fill="none" stroke="currentColor" strokeWidth="1.5" />
          <path d="M8 4.5V8l2.25 1.5" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
        </svg>
        <span>{pass ? t('billing.meter.pass', { time: label }) : label}</span>
      </button>
      <span id={explainerId} className="sr-only">{explainer}</span>
    </>
  )
}
