import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { fetchMe, goToPortal, logout } from '../utils/billing-api'
import SiteHeader from './pricing/SiteHeader'

// Interim organiser dashboard (rewritten in Task 12): reads the v2 /api/auth/me payload,
// shows the plan and remaining discussion time, and links to hosting and /pricing.
export default function HostDashboard() {
  const { t } = useTranslation()
  const [account, setAccount] = useState(null)
  const [error, setError] = useState('')

  useEffect(() => {
    let cancelled = false
    fetchMe().then((me) => {
      if (cancelled) return
      if (!me?.authenticated) {
        window.location.replace('/?host=1')
        return
      }
      setAccount(me)
    })
    return () => {
      cancelled = true
    }
  }, [])

  async function handleLogout() {
    await logout()
    window.location.assign('/')
  }

  async function manage() {
    setError('')
    const res = await goToPortal('/dashboard')
    if (!res.ok) setError(t(`pricing.errors.${res.code}`, { defaultValue: t('pricing.errors.unknown') }))
  }

  return (
    <div className="pricing" data-testid="host-dashboard">
      <SiteHeader>
        {account && (
          <button type="button" className="pricing-toggle-btn" onClick={handleLogout} data-testid="host-logout">
            {t('dashboard.logout')}
          </button>
        )}
      </SiteHeader>
      <main className="pricing-main dash-main">
        {!account && <p className="pricing-lead" role="status">{t('host.checking')}</p>}
        {account && (
          <section className="pp-card dash-card">
            <p className="pricing-kicker">{t('dashboard.yourPlan')}</p>
            <h1 className="pricing-h2">{account.planName || t('pricing.plans.free.name')}</h1>
            <p className="pp-allowance">
              <strong>{t('pricing.minutes', { count: Number(account.minutesLeft || 0) })}</strong>{' '}
              {t('dashboard.minutesLeft')}
            </p>
            {account.email && <p className="pp-who">{account.email}</p>}
            <div className="dash-actions">
              <a className="pp-cta is-primary" href="/?host=1" data-testid="dash-host">{t('nav.host')}</a>
              <a className="pp-cta" href="/pricing">{t('dashboard.seePlans')}</a>
              {account.subscriptionStatus && (
                <button type="button" className="pp-cta" onClick={manage}>{t('pricing.cta.manage')}</button>
              )}
            </div>
            {error && <p className="pricing-error" role="alert">{error}</p>}
          </section>
        )}
      </main>
    </div>
  )
}
