import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'

export function formatTokens(value) {
  return Number(value || 0).toLocaleString()
}

export async function activatePlan(planId) {
  const res = await fetch('/api/billing/activate', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ planId }),
  })
  const data = await res.json().catch(() => ({}))
  if (!res.ok) {
    const error = new Error('activate_failed')
    error.code = data.detail?.code || 'activate_failed'
    throw error
  }
  return data
}

const EYEBROW = {
  trial: 'plans.eyebrowTrial',
  circle: 'plans.eyebrowCircle',
  commons: 'plans.eyebrowCommons',
}

const SUMMARY = {
  trial: 'plans.summaryTrial',
  circle: 'plans.summaryCircle',
  commons: 'plans.summaryCommons',
}

function benefitRows(plan, t) {
  const full = plan.id !== 'circle'
  const people = plan.maxParticipants == null
    ? t('plans.benefits.peopleUnlimited')
    : t('plans.benefits.people', { count: plan.maxParticipants })
  return [
    { included: true, text: people },
    { included: true, text: t('plans.benefits.hosts', { count: plan.maxHosts }) },
    { included: true, text: t('plans.benefits.coreRoom') },
    { included: full, text: t('plans.benefits.commonGround') },
    { included: full, text: t('plans.benefits.repeatAi') },
    { included: true, text: t('plans.benefits.export') },
    { included: full, text: t('plans.benefits.publicReport') },
    { included: true, text: full ? t('plans.benefits.votingLong') : t('plans.benefits.votingShort') },
  ]
}

export default function PlanPicker({ account, onActivated }) {
  const { t } = useTranslation()
  const [plans, setPlans] = useState([])
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')

  useEffect(() => {
    let cancelled = false
    fetch('/api/plans')
      .then((res) => (res.ok ? res.json() : Promise.reject()))
      .then((data) => {
        if (!cancelled) setPlans(data.plans || [])
      })
      .catch(() => {
        if (!cancelled) setError(t('plans.errors.load'))
      })
    return () => {
      cancelled = true
    }
  }, [t])

  async function choose(planId) {
    setBusy(planId)
    setError('')
    try {
      const next = await activatePlan(planId)
      onActivated?.(next)
    } catch (err) {
      setError(t(`plans.errors.${err.code || 'activate_failed'}`))
    } finally {
      setBusy('')
    }
  }

  return (
    <div className="plan-picker" data-testid="plan-picker">
      <p className="plan-picker-note">{t('plans.notCharged')}</p>
      <div className="plan-grid">
        {plans.map((plan) => {
          const current = account?.planId === plan.id && !account?.accessBlock
          const trialLocked = plan.id === 'trial' && account?.trialUsed
          const renewing = current && plan.id !== 'trial'
          let label = t('plans.choose', { name: plan.name })
          if (trialLocked) label = t('plans.trialUsed')
          else if (current) label = t('plans.current')
          const disabled = Boolean(busy) || trialLocked || current
          return (
            <article
              key={plan.id}
              className={`plan-card${current ? ' is-current' : ''}${plan.id === 'commons' ? ' is-max' : ''}`}
              data-testid={`plan-${plan.id}`}
            >
              <div className="plan-kicker-row">
                <p className="plan-kicker">{t(EYEBROW[plan.id] || 'plans.eyebrowCircle')}</p>
                {current && <p className="plan-badge">{t('plans.yourPlan')}</p>}
              </div>
              <header className="plan-card-head">
                <h3>{plan.name}</h3>
                <p className="plan-price">
                  {plan.priceUsd ? (
                    <>
                      <span className="plan-price-amount">${plan.priceUsd}</span>
                      <span className="plan-price-suffix">{t('plans.perMonth')}</span>
                    </>
                  ) : (
                    <span className="plan-price-amount">{t('plans.free')}</span>
                  )}
                </p>
              </header>
              <p className="plan-summary">{t(SUMMARY[plan.id] || 'plans.summaryCircle')}</p>
              <p className="plan-allowance">
                <span>{plan.periodDays} {t('plans.daysUnit')}</span>
                <span>{formatTokens(plan.tokenLimit)} {t('plans.tokensUnit')}</span>
              </p>
              <ul className="plan-benefits">
                {benefitRows(plan, t).map((row) => (
                  <li key={row.text} className={row.included ? '' : 'is-off'}>
                    <span className="plan-check" aria-hidden="true">{row.included ? '✓' : '–'}</span>
                    <span>{row.text}</span>
                  </li>
                ))}
              </ul>
              <div className="plan-actions">
                <button
                  type="button"
                  className="btn primary plan-choose"
                  disabled={disabled}
                  onClick={() => choose(plan.id)}
                  data-testid={`plan-choose-${plan.id}`}
                >
                  {busy === plan.id && !renewing ? t('plans.working') : label}
                </button>
                {renewing && (
                  <button
                    type="button"
                    className="plan-renew"
                    disabled={Boolean(busy)}
                    onClick={() => choose(plan.id)}
                    data-testid={`plan-renew-${plan.id}`}
                  >
                    {busy === plan.id ? t('plans.working') : t('plans.renew', { name: plan.name })}
                  </button>
                )}
              </div>
            </article>
          )
        })}
      </div>
      {error && <p className="auth-form-error" data-testid="plan-error">{error}</p>}
    </div>
  )
}
