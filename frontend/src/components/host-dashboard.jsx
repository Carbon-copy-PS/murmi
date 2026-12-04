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

function Icon({ children }) {
  return (
    <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="1.8"
      strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
      {children}
    </svg>
  )
}
const PlusIcon = () => <Icon><path d="M12 5v14M5 12h14" /></Icon>
const ArrowIcon = () => <Icon><path d="M5 12h14M13 6l6 6-6 6" /></Icon>
const ClockIcon = () => <Icon><circle cx="12" cy="12" r="8.5" /><path d="M12 7.5V12l3 2" /></Icon>
const RoomIcon = () => <Icon><path d="M4 6.5A2.5 2.5 0 0 1 6.5 4h11A2.5 2.5 0 0 1 20 6.5v7a2.5 2.5 0 0 1-2.5 2.5H10l-4 4v-4h0a2 2 0 0 1-2-2z" /></Icon>
const PeopleIcon = () => <Icon><circle cx="9" cy="9" r="3.2" /><path d="M3.5 19a5.5 5.5 0 0 1 11 0" /><path d="M16 6.2a3 3 0 0 1 0 5.6M17.5 19a5 5 0 0 0-2.2-4.1" /></Icon>
const WaveIcon = () => <Icon><path d="M3 12h2M7 8v8M11 5v14M15 9v6M19 11v2" /></Icon>

/** Same input rules as formatDate: epoch seconds or an ISO string. */
function toDate(value) {
  if (!value) return null
  const date = typeof value === 'number' ? new Date(value * 1000) : new Date(value)
  return Number.isNaN(date.getTime()) ? null : date
}

/** Share of the allowance used, as a ring. */
function UsageRing({ pct, low, label }) {
  const r = 26
  const c = 2 * Math.PI * r
  const used = Math.max(0, Math.min(100, pct))
  return (
    <div className={`dash-ring${low ? ' is-low' : ''}`} role="img" aria-label={label}>
      <svg viewBox="0 0 64 64" width="64" height="64" aria-hidden="true">
        <circle className="dash-ring-track" cx="32" cy="32" r={r} />
        {used > 0 && <circle
          className="dash-ring-fill"
          cx="32"
          cy="32"
          r={r}
          strokeDasharray={`${(c * used) / 100} ${c}`}
          transform="rotate(-90 32 32)"
        />}
      </svg>
      <span className="dash-ring-text">{used}%</span>
    </div>
  )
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
  const totals = (history || []).reduce(
    (sum, item) => ({
      sessions: sum.sessions + 1,
      participants: sum.participants + (item.participantCount || 0),
      minutes: sum.minutes + Math.round(item.billedMinutes || 0),
    }),
    { sessions: 0, participants: 0, minutes: 0 },
  )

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
            <header className="dash-hero">
              <div className="dash-hero-text">
                <p className="pricing-kicker">{t('dashboard.kicker')}</p>
                <h1 className="pricing-h1 dash-title">{t('dashboard.title')}</h1>
                <p className="dash-hero-email">{account.email}</p>
              </div>
              <div className="dash-hero-actions">
                <a className="billing-btn is-primary dash-cta" href="/?host=1" data-testid="dash-host">
                  <PlusIcon />
                  {t('nav.host')}
                </a>
                <a className="billing-btn dash-ghost" href="/pricing">{t('dashboard.seePlans')}</a>
              </div>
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

            <section className="dash-stats" aria-label={t('dashboard.stats.label')} data-testid="dash-stats">
              {account.billingMode === 'on' && (
                <div className={`dash-stat is-accent${usedPct >= 80 ? ' is-low' : ''}`}>
                  <span className="dash-stat-icon" aria-hidden="true"><ClockIcon /></span>
                  <span className="dash-stat-value">{formatTimeLeft(account.minutesLeft, t)}</span>
                  <span className="dash-stat-label">{t('dashboard.stats.timeLeft')}</span>
                </div>
              )}
              <div className="dash-stat">
                <span className="dash-stat-icon" aria-hidden="true"><RoomIcon /></span>
                <span className="dash-stat-value">{history === null ? '–' : totals.sessions}</span>
                <span className="dash-stat-label">{t('dashboard.stats.sessions', { count: totals.sessions })}</span>
              </div>
              <div className="dash-stat">
                <span className="dash-stat-icon" aria-hidden="true"><PeopleIcon /></span>
                <span className="dash-stat-value">{history === null ? '–' : totals.participants}</span>
                <span className="dash-stat-label">{t('dashboard.stats.participants', { count: totals.participants })}</span>
              </div>
              <div className="dash-stat">
                <span className="dash-stat-icon" aria-hidden="true"><WaveIcon /></span>
                <span className="dash-stat-value">{history === null ? '–' : totals.minutes}</span>
                <span className="dash-stat-label">{t('dashboard.stats.minutes', { count: totals.minutes })}</span>
              </div>
            </section>

            <div className="dash-cols">
              <div className="dash-col-main">
                <section className="dash-card dash-sessions" data-testid="dash-history">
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
                  {history && visibleHistory.length === 0 && (
                    <div className="dash-empty">
                      <span className="dash-empty-icon" aria-hidden="true"><RoomIcon /></span>
                      <p className="dash-empty-title">{t('dashboard.history.empty')}</p>
                      <p className="dash-muted">{t('dashboard.history.emptyLead')}</p>
                      <a className="billing-btn is-primary dash-cta" href="/?host=1">
                        <PlusIcon />
                        {t('dashboard.history.emptyCta')}
                      </a>
                    </div>
                  )}
                  {visibleHistory.length > 0 && (
                    <ul className="dash-list dash-session-list">
                      {visibleHistory.map((item) => {
                        const expired = item.expiresAt != null && item.expiresAt * 1000 < Date.now()
                        const created = toDate(item.createdAt)
                        return (
                          <li
                            key={item.id}
                            className={`dash-session${expired ? ' is-expired' : ''}`}
                            data-testid={`dash-session-${item.id}`}
                          >
                            <span className="dash-date" aria-hidden="true">
                              <span className="dash-date-day">{created ? created.getDate() : '–'}</span>
                              <span className="dash-date-month">
                                {created ? created.toLocaleDateString(language, { month: 'short' }) : ''}
                              </span>
                            </span>
                            <div className="dash-session-main">
                              <span className="dash-session-topic">{item.topic || t('dashboard.history.untitled')}</span>
                              <span className="dash-session-meta">
                                <span className="dash-sr">{formatDate(item.createdAt, language)}</span>
                                <span className="dash-chip">
                                  <WaveIcon />
                                  {t('dashboard.history.minutes', { count: Math.round(item.billedMinutes || 0) })}
                                </span>
                                <span className="dash-chip">
                                  <PeopleIcon />
                                  {t('dashboard.history.participants', { count: item.participantCount || 0 })}
                                </span>
                                {item.archived && <span className="dash-pill">{t('dashboard.history.archived')}</span>}
                                {expired && <span className="dash-pill is-muted">{t('dashboard.history.expired')}</span>}
                              </span>
                            </div>
                            <div className="dash-session-actions">
                              <button type="button" className="billing-btn dash-open" disabled={expired} onClick={() => openSession(item)}>
                                {t('dashboard.history.open')}
                                <ArrowIcon />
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
              </div>

              <aside className="dash-col-side">
                <section className="dash-card dash-plan" data-testid="dash-plan">
                  <div className="dash-plan-head">
                    <div>
                      <p className="pricing-kicker">{t('dashboard.yourPlan')}</p>
                      <h2 className="dash-plan-name">{planName}</h2>
                    </div>
                    {account.billingMode === 'on' && (
                      <UsageRing pct={usedPct} low={usedPct >= 80} label={t('dashboard.stats.usedPct', { pct: usedPct })} />
                    )}
                  </div>

                  {account.billingMode === 'on' && (
                    <>
                      <p className="dash-meter-text" data-testid="dash-minutes">
                        <strong>{formatTimeLeft(account.minutesLeft, t)}</strong>
                        {' · '}
                        {isFree
                          ? t('dashboard.usedTrial', { used, allowance })
                          : t('dashboard.usedPeriod', { used, allowance })}
                      </p>
                      <div className="dash-meter" aria-hidden="true">
                        <span className={usedPct >= 80 ? 'is-low' : ''} style={{ width: `${usedPct}%` }} />
                      </div>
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

                  {isFree && account.billingMode === 'on' && (
                    <a className="dash-upsell" href="/pricing" data-testid="dash-upsell">
                      <span>
                        <strong>{t('dashboard.upsell.title')}</strong>
                        <span className="dash-muted">{t('dashboard.upsell.text')}</span>
                      </span>
                      <ArrowIcon />
                    </a>
                  )}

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

                <section className="dash-card dash-nonprofit" data-testid="dash-nonprofit">
                  <div className="dash-row">
                    <h2 className="dash-h">{t('dashboard.nonprofit.title')}</h2>
                    {nonprofitStatus === 'approved' && <span className="dash-pill is-ok">{t('dashboard.nonprofit.badgeApproved')}</span>}
                    {nonprofitStatus === 'pending' && <span className="dash-pill is-warn">{t('dashboard.nonprofit.badgePending')}</span>}
                  </div>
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
              </aside>
            </div>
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
