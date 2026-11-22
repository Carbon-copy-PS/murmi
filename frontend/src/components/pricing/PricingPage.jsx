import { useCallback, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import AuthDialog from '../account/AuthDialog'
import AuthForm, { CheckEmail } from '../account/AuthForm'
import PartnerContact from '../account/PartnerContact'
import {
  fetchBillingConfig,
  fetchMe,
  fetchPlans,
  getPendingInterval,
  getPendingPlan,
  goToCheckout,
  goToPortal,
  setPendingPlan,
} from '../../utils/billing-api'
import ComingSoon from './ComingSoon'
import ComparisonTable from './ComparisonTable'
import PricingFaq from './PricingFaq'
import SiteHeader from './SiteHeader'
import { COMING_SOON_CARD_FEATURES, EVENT_PASS_ID, SHOW_PROVISIONAL_NOTE, formatChf, formatDuration } from './pricing-format'
import './pricing.css'

const CHECKOUT_RETURN = '/dashboard'

function Check() {
  return (
    <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
      <path d="M3.5 8.5l3 3 6-7" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}

function FeatureList({ items, soon = [] }) {
  return (
    <ul className="pp-features">
      {items.map((item, index) => (
        <li key={item}>
          <Check />
          <span>
            {item}
            {soon.includes(index) && <ComingSoon />}
          </span>
        </li>
      ))}
    </ul>
  )
}

function asList(value) {
  return Array.isArray(value) ? value : []
}

function PlanCard({ plan, account, busy, onChoose, onManage, language, interval }) {
  const { t, i18n } = useTranslation()
  const isFree = plan.billing === 'free'
  const signedIn = Boolean(account?.authenticated)
  const isCurrent = signedIn && account.planId === plan.id
  const yearly = interval === 'year' && plan.priceChfYearly != null
  const price = yearly ? plan.priceChfYearly : plan.priceChf
  const saving = yearly && plan.priceChf
    ? Math.round(100 * (1 - plan.priceChfYearly / (12 * plan.priceChf)))
    : 0
  const amount = formatDuration(plan.allowanceMinutes, t)
  const includesKey = `pricing.plans.${plan.id}.includes`
  const includes = i18n.exists(includesKey) ? t(includesKey) : ''

  let cta
  if (isFree) {
    cta = (
      <a className="pp-cta" href="/?host=1" data-testid={`pricing-cta-${plan.id}`}>
        {signedIn ? t('pricing.cta.host') : t('pricing.cta.free')}
      </a>
    )
  } else if (isCurrent) {
    cta = (
      <button type="button" className="pp-cta" onClick={onManage} disabled={busy} data-testid={`pricing-cta-${plan.id}`}>
        {t('pricing.cta.manage')}
      </button>
    )
  } else {
    cta = (
      <button
        type="button"
        className={`pp-cta${plan.recommended ? ' is-primary' : ''}`}
        onClick={() => onChoose(plan.id, yearly ? 'yearly' : 'monthly')}
        disabled={busy}
        data-testid={`pricing-cta-${plan.id}`}
      >
        {busy === plan.id ? t('pricing.cta.working') : t('pricing.cta.choose', { plan: t(`pricing.plans.${plan.id}.name`) })}
      </button>
    )
  }

  return (
    <article
      className={`pp-card${plan.recommended ? ' is-recommended' : ''}${isCurrent ? ' is-current' : ''}`}
      data-testid={`pricing-card-${plan.id}`}
    >
      <header className="pp-card-head">
        <h3 className="pp-name">{t(`pricing.plans.${plan.id}.name`)}</h3>
        {plan.recommended && <span className="pp-badge" data-testid="pricing-recommended">{t('pricing.recommended')}</span>}
        {isCurrent && <span className="pp-badge is-muted">{t('pricing.current')}</span>}
      </header>
      <p className="pp-who">{t(`pricing.plans.${plan.id}.who`)}</p>
      <p className="pp-price">
        <span className="pp-amount">{formatChf(price, language)}</span>
        <span className="pp-per">
          {isFree ? t('pricing.forever') : yearly ? t('pricing.perYear') : t('pricing.perMonth')}
        </span>
      </p>
      {yearly && (
        <p className="pp-yearly-note" data-testid={`pricing-yearly-note-${plan.id}`}>
          {t('pricing.yearlyNote', { percent: saving })}
        </p>
      )}
      <p className="pp-allowance">
        <strong>{amount}</strong>{' '}
        {isFree ? t('pricing.allowanceOnce') : t('pricing.allowanceMonth')}
      </p>
      {cta}
      <div className="pp-divider" />
      {includes && <p className="pp-includes">{includes}</p>}
      <FeatureList
        items={asList(t(`pricing.plans.${plan.id}.features`, { returnObjects: true }))}
        soon={COMING_SOON_CARD_FEATURES[plan.id]}
      />
    </article>
  )
}

export default function PricingPage() {
  const { t, i18n } = useTranslation()
  const [plans, setPlans] = useState(null)
  const [eventPass, setEventPass] = useState(null)
  const [config, setConfig] = useState({})
  const [account, setAccount] = useState(null)
  const [interval, setIntervalChoice] = useState('month')
  const [dialogPlan, setDialogPlan] = useState(null)
  const [dialogInterval, setDialogInterval] = useState('monthly')
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [partnerOpen, setPartnerOpen] = useState(false)
  const continued = useRef(false)

  useEffect(() => {
    document.title = t('pricing.documentTitle')
    let cancelled = false
    Promise.all([fetchPlans(), fetchBillingConfig(), fetchMe()]).then(([plansRes, configRes, me]) => {
      if (cancelled) return
      setPlans(plansRes.ok ? plansRes.data?.plans || [] : [])
      setEventPass(plansRes.ok ? plansRes.data?.eventPass || null : null)
      setConfig(configRes.ok ? configRes.data || {} : {})
      setAccount(me)
      if (!plansRes.ok) setError(t('pricing.errors.load'))
    })
    return () => {
      cancelled = true
    }
  }, [t])

  const checkout = useCallback(async (planId, billingInterval = 'monthly') => {
    setError('')
    setBusy(planId)
    setPendingPlan(null)
    const res = await goToCheckout(planId, CHECKOUT_RETURN, billingInterval)
    if (!res.ok) {
      setBusy('')
      setError(t(`pricing.errors.${res.code}`, { defaultValue: t('pricing.errors.unknown') }))
    }
  }, [t])

  // Back from /verify in this tab with a plan chosen before sign-up: continue to checkout.
  useEffect(() => {
    if (!account || continued.current) return
    const params = new URLSearchParams(window.location.search)
    if (!params.has('continue')) return
    continued.current = true
    window.history?.replaceState?.(null, '', '/pricing')
    const pending = getPendingPlan()
    if (!pending) return
    const pendingInterval = getPendingInterval()
    setDialogInterval(pendingInterval)
    if (account.authenticated && account.emailVerified) checkout(pending, pendingInterval)
    else setDialogPlan(pending)
  }, [account, checkout])

  // Only subscriptions can be billed yearly, and only while annual billing is on.
  function intervalFor(planId, requested) {
    return requested === 'yearly' && config.annualEnabled && planId !== EVENT_PASS_ID ? 'yearly' : 'monthly'
  }

  function choose(planId, requested = 'monthly') {
    const billingInterval = intervalFor(planId, requested)
    setError('')
    if (account?.billingMode === 'off') {
      setError(t('pricing.errors.billing_not_configured'))
      return
    }
    if (account?.authenticated && account.emailVerified) {
      checkout(planId, billingInterval)
      return
    }
    setPendingPlan(planId, billingInterval)
    setDialogInterval(billingInterval)
    setDialogPlan(planId)
  }

  async function manage() {
    setError('')
    setBusy('portal')
    const res = await goToPortal('/pricing')
    if (!res.ok) {
      setBusy('')
      setError(t(`pricing.errors.${res.code}`, { defaultValue: t('pricing.errors.unknown') }))
    }
  }

  function closeDialog() {
    setDialogPlan(null)
    setPendingPlan(null)
  }

  function handleAuthenticated(next) {
    setAccount(next)
    if (next?.emailVerified && dialogPlan) {
      const planId = dialogPlan
      setDialogPlan(null)
      checkout(planId, dialogInterval)
    }
  }

  const language = i18n.language || 'en'
  const dialogPlanName = dialogPlan
    ? t(dialogPlan === EVENT_PASS_ID ? 'pricing.eventPass.name' : `pricing.plans.${dialogPlan}.name`)
    : ''
  const needsVerify = account?.authenticated && !account.emailVerified

  return (
    <div className="pricing" data-testid="pricing-page">
      <SiteHeader current="pricing" />
      <main className="pricing-main">
        <section className="pricing-hero">
          <p className="pricing-kicker">{t('pricing.kicker')}</p>
          <h1 className="pricing-h1">{t('pricing.title')}</h1>
          <p className="pricing-lead">{t('pricing.lead')}</p>
          {config.annualEnabled && (
            <div className="pricing-interval" role="group" aria-label={t('pricing.interval.label')} data-testid="pricing-interval">
              {['month', 'year'].map((id) => (
                <button
                  key={id}
                  type="button"
                  className={interval === id ? 'is-on' : ''}
                  aria-pressed={interval === id}
                  onClick={() => setIntervalChoice(id)}
                >
                  {t(`pricing.interval.${id}`)}
                </button>
              ))}
            </div>
          )}
        </section>

        {error && <p className="pricing-error" role="alert" data-testid="pricing-error">{error}</p>}

        <section className="pp-grid" aria-label={t('pricing.plansLabel')} aria-busy={!plans}>
          {(plans || []).map((plan) => (
            <PlanCard
              key={plan.id}
              plan={plan}
              account={account}
              busy={busy}
              onChoose={choose}
              onManage={manage}
              language={language}
              interval={interval}
            />
          ))}
          {!plans && [0, 1, 2, 3].map((n) => <div key={n} className="pp-card is-skeleton" aria-hidden="true" />)}
        </section>

        <p className="pricing-nonprofit" data-testid="pricing-nonprofit">
          <a href="/nonprofit">{t('pricing.nonprofit')}</a>
        </p>

        {eventPass && (
          <section className="pp-strip" data-testid="pricing-event-pass">
            <div className="pp-strip-main">
              <div className="pp-strip-title">
                <h3 className="pp-name">{t('pricing.eventPass.name')}</h3>
                <span className="pp-strip-price">
                  {formatChf(eventPass.priceChf, language)} <span>{t('pricing.oneTime')}</span>
                </span>
              </div>
              <p className="pp-strip-text">
                <strong>{formatDuration(eventPass.minutes, t)}</strong>{' '}
                {t('pricing.eventPass.allowance', { days: eventPass.validityDays })}{' '}
                {t('pricing.eventPass.who')}
              </p>
            </div>
            <button
              type="button"
              className="pp-cta"
              onClick={() => choose(EVENT_PASS_ID)}
              disabled={Boolean(busy)}
              data-testid="pricing-cta-event_pass"
            >
              {busy === EVENT_PASS_ID ? t('pricing.cta.working') : t('pricing.eventPass.cta')}
            </button>
          </section>
        )}

        <section className="pp-partner" data-testid="pricing-partner">
          <div className="pp-partner-copy">
            <h3 className="pp-name">{t('pricing.partner.name')}</h3>
            <p className="pp-partner-price">{t('pricing.partner.price')}</p>
            <p className="pp-who">{t('pricing.partner.who')}</p>
            {!partnerOpen && (
              <button
                type="button"
                className="pp-cta"
                onClick={() => setPartnerOpen(true)}
                data-testid="pricing-cta-partner"
              >
                {t('pricing.partner.cta')}
              </button>
            )}
          </div>
          <FeatureList items={asList(t('pricing.partner.features', { returnObjects: true }))} />
          {partnerOpen && (
            <div className="pp-partner-form" data-testid="pricing-partner-form">
              <PartnerContact />
            </div>
          )}
        </section>

        {plans && plans.length > 0 && <ComparisonTable plans={plans} />}

        <PricingFaq dpaUrl={config.dpaUrl} />

        <footer className="pricing-notes">
          <p>{t('pricing.notes.currency')}</p>
          <p>{t('pricing.notes.reset')}</p>
          {config.pricesIncludeVat && <p>{t('pricing.notes.vat')}</p>}
          {SHOW_PROVISIONAL_NOTE && <p>{t('pricing.notes.provisional')}</p>}
        </footer>
      </main>

      {dialogPlan && (
        <AuthDialog
          title={needsVerify ? t('auth.checkEmailTitle') : t('pricing.auth.title', { plan: dialogPlanName })}
          lead={needsVerify ? null : t('pricing.auth.lead')}
          onClose={closeDialog}
        >
          {needsVerify ? (
            <CheckEmail
              account={account}
              onVerified={handleAuthenticated}
              onSignedOut={() => setAccount({ authenticated: false, billingMode: account.billingMode })}
            />
          ) : (
            <AuthForm onAuthenticated={handleAuthenticated} />
          )}
        </AuthDialog>
      )}
    </div>
  )
}
