import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { fetchPlans, goToCheckout, goToPortal } from '../../utils/billing-api'
import { formatChf, formatDuration } from '../pricing/pricing-format'
import './billing.css'

const UPGRADE_PLANS = ['community', 'pro', 'organisation']
let plansPromise = null

function loadPlans() {
  if (!plansPromise) {
    plansPromise = fetchPlans().then((res) => {
      if (!res.ok) {
        plansPromise = null
        return null
      }
      return res.data
    })
  }
  return plansPromise
}

/**
 * Plans that add discussion time, for the billing owner. Checkout returns to `returnTo`
 * ("/" reopens the saved room). A plan the owner is already on offers "Manage" (portal).
 */
export default function UpgradeDialog({ reason = 'more', currentPlanId, inRoom = false, returnTo = '/', onClose }) {
  const { t, i18n } = useTranslation()
  const [catalogue, setCatalogue] = useState(null)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')

  useEffect(() => {
    let cancelled = false
    loadPlans().then((data) => {
      if (cancelled) return
      if (!data) setError(t('pricing.errors.load'))
      setCatalogue(data || { plans: [] })
    })
    return () => {
      cancelled = true
    }
  }, [t])

  useEffect(() => {
    const onKey = (e) => e.key === 'Escape' && onClose()
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  const language = i18n.language || 'en'
  const plans = (catalogue?.plans || []).filter((plan) => UPGRADE_PLANS.includes(plan.id))
  const eventPass = catalogue?.eventPass || null

  async function choose(planId) {
    setError('')
    setBusy(planId)
    const res = planId === 'portal' ? await goToPortal(returnTo) : await goToCheckout(planId, returnTo)
    if (!res.ok) {
      setBusy('')
      setError(t(`pricing.errors.${res.code}`, { defaultValue: t('pricing.errors.unknown') }))
    }
  }

  const titleKey = reason === 'paused' ? 'billing.upgrade.titlePaused'
    : reason === 'feature' ? 'billing.upgrade.titleFeature'
      : reason === 'low' ? 'billing.upgrade.titleLow'
        : 'billing.upgrade.title'

  return (
    <div className="modal-backdrop" onClick={onClose} data-testid="upgrade-backdrop">
      <div
        className="modal upgrade-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="upgrade-title"
        onClick={(e) => e.stopPropagation()}
        data-testid="upgrade-dialog"
      >
        <button type="button" className="modal-close" onClick={onClose} aria-label={t('common.close')}>
          <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">
            <path d="M6 6l12 12M18 6L6 18" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
          </svg>
        </button>
        <h2 id="upgrade-title" className="modal-title">{t(titleKey)}</h2>
        {reason === 'paused' && <p className="modal-sub">{t('billing.upgrade.leadPaused')}</p>}
        {reason === 'feature' && <p className="modal-sub">{t('billing.upgrade.leadFeature')}</p>}
        <p className="upgrade-explainer">{t('pricing.usageExplainer')}</p>

        <ul className="upgrade-list" aria-busy={!catalogue}>
          {!catalogue && <li className="upgrade-row is-skeleton" aria-hidden="true" />}
          {plans.map((plan) => {
            const current = plan.id === currentPlanId
            return (
              <li key={plan.id} className={`upgrade-row${current ? ' is-current' : ''}`} data-testid={`upgrade-plan-${plan.id}`}>
                <div className="upgrade-row-main">
                  <span className="upgrade-name">
                    {t(`pricing.plans.${plan.id}.name`)}
                    {plan.recommended && !current && <span className="upgrade-badge">{t('pricing.recommended')}</span>}
                    {current && <span className="upgrade-badge is-muted">{t('pricing.current')}</span>}
                  </span>
                  <span className="upgrade-meta">
                    {formatChf(plan.priceChf, language)} {t('pricing.perMonth')}
                    {' · '}
                    {t('billing.upgrade.perMonth', { time: formatDuration(plan.allowanceMinutes, t) })}
                  </span>
                </div>
                <button
                  type="button"
                  className={`billing-btn${plan.recommended && !current ? ' is-primary' : ''}`}
                  disabled={Boolean(busy)}
                  onClick={() => choose(current ? 'portal' : plan.id)}
                  data-testid={`upgrade-choose-${plan.id}`}
                >
                  {busy === plan.id || (current && busy === 'portal')
                    ? t('pricing.cta.working')
                    : current ? t('billing.upgrade.manage') : t('billing.upgrade.choose')}
                </button>
              </li>
            )
          })}
          {eventPass && (
            <li className="upgrade-row" data-testid="upgrade-plan-event_pass">
              <div className="upgrade-row-main">
                <span className="upgrade-name">{t('pricing.eventPass.name')}</span>
                <span className="upgrade-meta">
                  {formatChf(eventPass.priceChf, language)} {t('pricing.oneTime')}
                  {' · '}
                  {t('billing.upgrade.passMeta', { time: formatDuration(eventPass.minutes, t), days: eventPass.validityDays })}
                </span>
                {inRoom && <span className="upgrade-note">{t('billing.upgrade.passNextSession')}</span>}
              </div>
              <button
                type="button"
                className="billing-btn"
                disabled={Boolean(busy)}
                onClick={() => choose('event_pass')}
                data-testid="upgrade-choose-event_pass"
              >
                {busy === 'event_pass' ? t('pricing.cta.working') : t('billing.upgrade.choose')}
              </button>
            </li>
          )}
        </ul>

        {error && <p className="pricing-error" role="alert">{error}</p>}

        <div className="upgrade-footer">
          <a className="billing-link" href="/pricing" target="_blank" rel="noopener">{t('billing.upgrade.compare')}</a>
          <button type="button" className="btn" onClick={onClose} data-testid="upgrade-dismiss">
            {inRoom ? t('billing.upgrade.keepVoting') : t('billing.upgrade.notNow')}
          </button>
        </div>
      </div>
    </div>
  )
}
