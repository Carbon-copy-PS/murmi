import { useCallback, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  archiveSession,
  deleteAccount,
  fetchAccountSessions,
  fetchBillingConfig,
  fetchMe,
  fetchNonprofitApplication,
  fetchPlans,
  goToPortal,
  logout,
} from '../utils/billing-api'
import { getSavedName, saveSession } from '../identity'
import SiteHeader from './pricing/SiteHeader'
import AuthForm, { CheckEmail } from './account/AuthForm'
import ConfirmDialog from './ConfirmDialog'
import { ACCOUNT_EVENT, formatDate, formatTimeLeft } from './billing/billing-ui'
import './billing/billing.css'
import './host-dashboard.css'

const ARCHIVE_PLANS = ['organisation', 'partner']
const PRIORITY_PLANS = ['organisation', 'partner']

function errorText(t, code) {
  return t(`pricing.errors.${code}`, { defaultValue: t('pricing.errors.unknown') })
}

/** Organiser dashboard (/dashboard): plan, time, passes, nonprofit, history, billing, account. */
export default function HostDashboard() {
  const { t, i18n } = useTranslation()
  const language = i18n.language || 'en'
  const [account, setAccount] = useState(null)
  const [plans, setPlans] = useState([])
  const [config, setConfig] = useState({})
  const [history, setHistory] = useState(null)
  const [nonprofit, setNonprofit] = useState(null)
  const [showArchived, setShowArchived] = useState(false)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [confirmDelete, setConfirmDelete] = useState(false)

  useEffect(() => {
    document.title = t('dashboard.documentTitle')
  }, [t])

  const loadAccount = useCallback(async () => {
    const me = await fetchMe()
    setAccount(me)
    return me
  }, [])

  useEffect(() => {
    let cancelled = false
    loadAccount()
    Promise.all([fetchPlans(), fetchBillingConfig()]).then(([plansRes, configRes]) => {
      if (cancelled) return
      setPlans(plansRes.ok ? plansRes.data?.plans || [] : [])
      setConfig(configRes.ok ? configRes.data || {} : {})
    })
    return () => {
      cancelled = true
    }
  }, [loadAccount])

  // Back from checkout: CheckoutReturn confirms and announces the fresh account.
  useEffect(() => {
    const onAccount = (event) => {
      if (event.detail?.authenticated) setAccount(event.detail)
    }
    window.addEventListener(ACCOUNT_EVENT, onAccount)
    return () => window.removeEventListener(ACCOUNT_EVENT, onAccount)
  }, [])

  const signedIn = Boolean(account?.authenticated && account.emailVerified)
  useEffect(() => {
    if (!signedIn) return
    let cancelled = false
    fetchAccountSessions().then((res) => {
      if (!cancelled) setHistory(res.ok ? res.data?.sessions || [] : [])
    })
    fetchNonprofitApplication().then((res) => {
      if (!cancelled && res.ok) setNonprofit(res.data)
    })
    return () => {
      cancelled = true
    }
  }, [signedIn, account?.hostId])

  async function handleLogout() {
    await logout()
    window.location.assign('/')
  }

  async function portal(kind) {
    setError('')
    setBusy(kind)
    const res = await goToPortal('/dashboard')
    if (!res.ok) {
      setBusy('')
      setError(errorText(t, res.code))
    }
  }

  function openSession(item) {
    saveSession({
      sessionId: item.id,
      userName: getSavedName() || t('dashboard.history.hostName'),
      userLanguage: null,
      wantsHost: true,
    })
    window.location.assign('/')
  }

  async function toggleArchive(item) {
    setError('')
    setBusy(`archive:${item.id}`)
    const res = await archiveSession(item.id, !item.archived)
    setBusy('')
    if (!res.ok) {
      setError(res.code === 'feature_locked' ? t('dashboard.history.archiveLocked') : errorText(t, res.code))
      return
    }
    setHistory((list) => list.map((s) => (s.id === item.id ? { ...s, archived: res.data.archived } : s)))
  }

  async function handleDelete() {
    setConfirmDelete(false)
    setError('')
    setBusy('delete')
    const res = await deleteAccount()
    if (!res.ok) {
      setBusy('')
      setError(errorText(t, res.code))
      return
    }
    window.location.assign('/')
  }

  const plan = account?.planId ? plans.find((p) => p.id === account.planId) : null
  const planName = account?.planId ? t(`pricing.plans.${account.planId}.name`, { defaultValue: account.planName }) : ''
  const isFree = account?.planId === 'free'
  const canArchive = ARCHIVE_PLANS.includes(account?.planId)
  const priority = PRIORITY_PLANS.includes(account?.planId) || account?.features?.prioritySupport
  const pendingName = account?.pendingPlanId
    ? t(`pricing.plans.${account.pendingPlanId}.name`, { defaultValue: account.pendingPlanId })
    : ''
  const visibleHistory = (history || []).filter((s) => showArchived || !s.archived)
  const archivedCount = (history || []).filter((s) => s.archived).length
  const hasBilling = Boolean(account?.subscriptionStatus) || (account?.passes || []).length > 0
  const used = Number(account?.minutesUsed || 0)
  const allowance = Number(account?.allowanceMinutes || 0)
  const usedPct = allowance > 0 ? Math.min(100, Math.round((used / allowance) * 100)) : 0
  const nonprofitStatus = nonprofit?.nonprofitStatus || account?.nonprofitStatus || 'none'

  return (
    <div className="pricing dash" data-testid="host-dashboard">
      <SiteHeader>
        {account?.authenticated && (
          <button type="button" className="pricing-toggle-btn" onClick={handleLogout} data-testid="host-logout">
            {t('dashboard.logout')}
          </button>
        )}
      </SiteHeader>
      <main className="pricing-main dash-main">
        {!account && <p className="pricing-lead" role="status">{t('host.checking')}</p>}

        {account && !account.authenticated && (
          <section className="dash-card dash-auth" data-testid="dash-signed-out">
            <h1 className="pricing-h2">{t('dashboard.signInTitle')}</h1>
            <p className="pp-who">{t('dashboard.signInLead')}</p>
            <div className="dash-auth-form">
              <AuthForm initialMode="login" onAuthenticated={setAccount} />
            </div>
          </section>
        )}

        {account?.authenticated && !account.emailVerified && (
          <section className="dash-card dash-auth">
            <div className="dash-auth-form">
              <CheckEmail
                account={account}
                onVerified={setAccount}
                onSignedOut={() => setAccount({ authenticated: false, billingMode: account.billingMode })}
              />
            </div>
          </section>
        )}

        {signedIn && (
          <>
            <header className="dash-head">
              <p className="pricing-kicker">{t('dashboard.kicker')}</p>
              <h1 className="pricing-h1 dash-title">{t('dashboard.title')}</h1>
              <p className="pp-who">{account.email}</p>
            </header>

            {error && <p className="pricing-error" role="alert">{error}</p>}

            {account.pastDue && (
              <section className="dash-card dash-alert" role="alert" data-testid="dash-past-due">
                <div>
                  <h2 className="dash-h">{t('dashboard.pastDue.title')}</h2>
                  <p>{t('dashboard.pastDue.text', { count: Number(account.pastDueDaysLeft ?? 0) })}</p>
                </div>
                <button type="button" className="billing-btn is-primary" disabled={Boolean(busy)} onClick={() => portal('pastDue')}>
                  {busy === 'pastDue' ? t('pricing.cta.working') : t('dashboard.pastDue.cta')}
                </button>
              </section>
            )}

            <section className="dash-card" data-testid="dash-plan">
              <div className="dash-row">
                <div>
                  <p className="pricing-kicker">{t('dashboard.yourPlan')}</p>
                  <h2 className="dash-plan-name">{planName}</h2>
                </div>
                <div className="dash-actions">
                  <a className="billing-btn is-primary" href="/?host=1" data-testid="dash-host">{t('nav.host')}</a>
                  <a className="billing-btn" href="/pricing">{t('dashboard.seePlans')}</a>
                </div>
              </div>

              {account.billingMode === 'on' && (
                <>
                  <div className="dash-meter" aria-hidden="true">
                    <span style={{ width: `${usedPct}%` }} />
                  </div>
                  <p className="dash-meter-text" data-testid="dash-minutes">
                    <strong>{formatTimeLeft(account.minutesLeft, t)}</strong>
                    {' · '}
                    {isFree
                      ? t('dashboard.usedTrial', { used, allowance })
                      : t('dashboard.usedPeriod', { used, allowance })}
                  </p>
                  <p className="dash-fine">{t('pricing.usageExplainer')}</p>
                </>
              )}

              <ul className="dash-facts">
                {!isFree && account.periodEnd && (
                  <li data-testid="dash-period-end">
                    {account.cancelAtPeriodEnd
                      ? t('dashboard.endsOn', { date: formatDate(account.periodEnd, language) })
                      : t('dashboard.renewsOn', { date: formatDate(account.periodEnd, language) })}
                  </li>
                )}
                {isFree && <li>{t('dashboard.freeOnce')}</li>}
                {account.pendingPlanId && account.periodEnd && (
                  <li data-testid="dash-pending">
                    {t('dashboard.pendingChange', { plan: pendingName, date: formatDate(account.periodEnd, language) })}
                  </li>
                )}
                {plan?.retentionDays != null && <li>{t('dashboard.retention', { count: plan.retentionDays })}</li>}
              </ul>

              {hasBilling && (
                <div className="dash-actions">
                  <button type="button" className="billing-btn" disabled={Boolean(busy)} onClick={() => portal('manage')} data-testid="dash-manage">
                    {busy === 'manage' ? t('pricing.cta.working') : t('dashboard.manageBilling')}
                  </button>
                </div>
              )}
            </section>

            {(account.passes || []).length > 0 && (
              <section className="dash-card" data-testid="dash-passes">
                <h2 className="dash-h">{t('dashboard.passes.title')}</h2>
                <ul className="dash-list">
                  {account.passes.map((p) => (
                    <li key={p.id} className="dash-list-row">
                      <span>{t('pricing.eventPass.name')}</span>
                      <span className="dash-muted">
                        {t('dashboard.passes.row', {
                          left: formatTimeLeft(p.minutesLeft, t),
                          date: formatDate(p.expiresAt, language),
                        })}
                      </span>
                    </li>
                  ))}
                </ul>
                <p className="dash-fine">{t('dashboard.passes.hint')}</p>
              </section>
            )}

            <section className="dash-card" data-testid="dash-nonprofit">
              <h2 className="dash-h">{t('dashboard.nonprofit.title')}</h2>
              {nonprofitStatus === 'approved' ? (
                <p>
                  {nonprofit?.nonprofitUntil
                    ? t('dashboard.nonprofit.approvedUntil', { date: formatDate(nonprofit.nonprofitUntil, language) })
                    : t('dashboard.nonprofit.approved')}
                </p>
              ) : nonprofitStatus === 'pending' ? (
                <p>{t('dashboard.nonprofit.pending')}</p>
              ) : (
                <p>
                  {nonprofitStatus === 'rejected' && <>{t('dashboard.nonprofit.rejected')} </>}
                  <a href="/nonprofit">{t('pricing.nonprofit')}</a>
                </p>
              )}
            </section>

            <section className="dash-card" data-testid="dash-history">
              <div className="dash-row">
                <h2 className="dash-h">{t('dashboard.history.title')}</h2>
                {archivedCount > 0 && (
                  <label className="dash-toggle">
                    <input type="checkbox" checked={showArchived} onChange={(e) => setShowArchived(e.target.checked)} />
                    {t('dashboard.history.showArchived', { count: archivedCount })}
                  </label>
                )}
              </div>
              {history === null && <p className="dash-muted" role="status">{t('host.checking')}</p>}
              {history && visibleHistory.length === 0 && <p className="dash-muted">{t('dashboard.history.empty')}</p>}
              {visibleHistory.length > 0 && (
                <ul className="dash-list">
                  {visibleHistory.map((item) => {
                    const expired = item.expiresAt != null && item.expiresAt * 1000 < Date.now()
                    return (
                      <li key={item.id} className="dash-session" data-testid={`dash-session-${item.id}`}>
                        <div className="dash-session-main">
                          <span className="dash-session-topic">{item.topic || t('dashboard.history.untitled')}</span>
                          <span className="dash-muted">
                            {formatDate(item.createdAt, language)}
                            {' · '}
                            {t('dashboard.history.minutes', { count: Math.round(item.billedMinutes || 0) })}
                            {' · '}
                            {t('dashboard.history.participants', { count: item.participantCount || 0 })}
                            {item.archived && <> · {t('dashboard.history.archived')}</>}
                            {expired && <> · {t('dashboard.history.expired')}</>}
                          </span>
                        </div>
                        <div className="dash-session-actions">
                          <button type="button" className="billing-btn" disabled={expired} onClick={() => openSession(item)}>
                            {t('dashboard.history.open')}
                          </button>
                          {canArchive && (
                            <button
                              type="button"
                              className="billing-btn"
                              disabled={busy === `archive:${item.id}`}
                              onClick={() => toggleArchive(item)}
                            >
                              {item.archived ? t('dashboard.history.unarchive') : t('dashboard.history.archive')}
                            </button>
                          )}
                        </div>
                      </li>
                    )
                  })}
                </ul>
              )}
            </section>

            {priority && (config.dpaUrl || config.supportPriorityEmail) && (
              <section className="dash-card" data-testid="dash-organisation">
                <h2 className="dash-h">{t('dashboard.organisation.title')}</h2>
                <ul className="dash-facts">
                  {config.dpaUrl && (
                    <li><a href={config.dpaUrl} target="_blank" rel="noopener noreferrer">{t('dashboard.organisation.dpa')}</a></li>
                  )}
                  {config.supportPriorityEmail && (
                    <li>
                      <a href={`mailto:${config.supportPriorityEmail}`}>{t('dashboard.organisation.support')}</a>
                      {' '}<span className="dash-muted">{config.supportPriorityEmail}</span>
                    </li>
                  )}
                </ul>
              </section>
            )}

            <section className="dash-card dash-danger" data-testid="dash-account">
              <h2 className="dash-h">{t('dashboard.account.title')}</h2>
              <p className="dash-muted">{t('dashboard.account.deleteHint')}</p>
              <div className="dash-actions">
                <button type="button" className="billing-btn is-danger" disabled={Boolean(busy)} onClick={() => setConfirmDelete(true)} data-testid="dash-delete">
                  {t('dashboard.account.delete')}
                </button>
              </div>
            </section>
          </>
        )}
      </main>

      {confirmDelete && (
        <ConfirmDialog
          title={t('dashboard.account.confirmTitle')}
          message={t('dashboard.account.confirmText')}
          confirmLabel={t('dashboard.account.delete')}
          danger
          onConfirm={handleDelete}
          onCancel={() => setConfirmDelete(false)}
        />
      )}
    </div>
  )
}
