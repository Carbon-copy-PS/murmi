import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { APP_NAME } from '../constants/app'
import { getSavedName, saveName, saveSession } from '../identity'
import LanguageSelect from './language-select'
import PlanPicker, { formatTokens } from './plan-picker'

const TABS = ['overview', 'sessions', 'plans']

function accountNeedsPlan(data) {
  return !data?.authenticated || !data.planId || Boolean(data.accessBlock)
}

function Panel({ locked, children }) {
  return (
    <div className={`host-panel${locked ? ' is-locked' : ''}`}>
      <div className="host-panel-body" aria-disabled={locked || undefined}>
        {children}
      </div>
    </div>
  )
}

export default function HostDashboard() {
  const { t } = useTranslation()
  const [account, setAccount] = useState(null)
  const [status, setStatus] = useState('loading')
  const [tab, setTab] = useState('plans')
  const [name, setName] = useState(getSavedName)
  const [language, setLanguage] = useState('en')
  const [topic, setTopic] = useState('')
  const [voteType, setVoteType] = useState('likert')
  const [errors, setErrors] = useState({})
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    let cancelled = false
    fetch('/api/auth/me')
      .then((res) => res.json())
      .then((data) => {
        if (cancelled) return
        if (!data?.authenticated) {
          window.location.replace('/?host=1')
          return
        }
        setAccount(data)
        setStatus('ready')
        setTab(accountNeedsPlan(data) ? 'plans' : 'overview')
      })
      .catch(() => {
        if (!cancelled) window.location.replace('/?host=1')
      })
    return () => {
      cancelled = true
    }
  }, [])

  async function handleLogout() {
    await fetch('/api/auth/logout', { method: 'POST' })
    window.location.assign('/')
  }

  async function handleCreate(event) {
    event.preventDefault()
    const value = name.trim()
    if (!value) return setErrors({ name: 'Please enter your name' })
    if (value.length < 2) return setErrors({ name: 'Name is too short' })
    setErrors({})
    setLoading(true)
    try {
      const res = await fetch('/api/sessions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ topic: topic.trim() || null, voteType, language }),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        const code = data.detail?.code || 'create'
        if (code === 'auth_required') {
          window.location.replace('/?host=1')
          return
        } else {
          setTab('plans')
        }
        setErrors({ form: t(`plans.errors.${code}`) })
        return
      }
      saveName(value)
      saveSession({
        sessionId: data.sessionId,
        userName: value,
        userLanguage: language,
        wantsHost: true,
      })
      window.location.assign('/')
    } catch {
      setErrors({ form: 'Could not create session. Try again.' })
    } finally {
      setLoading(false)
    }
  }

  const needsPlan = status === 'ready' && accountNeedsPlan(account)
  const leads = {
    overview: needsPlan ? t('plans.lockedPanel') : t('plans.sessionLead'),
    sessions: needsPlan ? t('plans.lockedPanel') : t('plans.sessionLead'),
    plans: t('plans.planLead'),
  }

  return (
    <div className="host-dash" data-testid="host-dashboard">
      <aside className="host-dash-side">
        <a className="host-dash-brand" href="/">
          <img src="/favicon.svg" alt="" width={28} height={28} />
          <span>{APP_NAME}</span>
        </a>
        <nav className="host-dash-tabs" role="tablist" aria-label={t('plans.dashboardTitle')}>
          {TABS.map((id) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={tab === id}
              className={`host-dash-tab${tab === id ? ' is-on' : ''}`}
              onClick={() => setTab(id)}
              data-testid={`dash-tab-${id}`}
            >
              {t(`plans.tabs.${id}`)}
            </button>
          ))}
        </nav>
        <div className="host-dash-side-foot">
          {account?.email && <span className="host-dash-email">{account.email}</span>}
          {status === 'ready' && (
            <button type="button" className="host-dash-logout" onClick={handleLogout} data-testid="host-logout">
              {t('plans.logout')}
            </button>
          )}
        </div>
      </aside>

      <main className="host-dash-stage">
        {status === 'loading' && <p className="host-dash-status">{t('plans.checking')}</p>}

        {status === 'ready' && (
          <section className="host-dash-canvas" role="tabpanel">
            <header className="host-dash-head">
              <h1>{t(`plans.tabs.${tab}`)}</h1>
              <p>{leads[tab]}</p>
            </header>

            {tab === 'overview' && (
              <Panel locked={needsPlan}>
                <article className="host-plan-summary">
                  <header className="host-plan-summary-head">
                    <p className="host-dash-kicker">{t('plans.yourPlan')}</p>
                    <h2>{needsPlan ? t('plans.noPlanYet') : account.planName}</h2>
                    {!needsPlan && (
                      <p className="host-plan-price">
                        {account.priceUsd
                          ? <>${account.priceUsd}<span>{t('plans.perMonth')}</span></>
                          : t('plans.free')}
                      </p>
                    )}
                  </header>
                  <div className="host-plan-facts">
                    <article className="host-stat">
                      <p className="host-dash-kicker">{t('plans.daysUnit')}</p>
                      <p className="host-dash-plan-name">{needsPlan ? '—' : account.daysLeft ?? 0}</p>
                    </article>
                    <article className="host-stat">
                      <p className="host-dash-kicker">{t('plans.tokensUnit')}</p>
                      <p className="host-dash-plan-name">
                        {needsPlan ? '—' : `${formatTokens(account.tokensUsed)} / ${formatTokens(account.tokensLimit)}`}
                      </p>
                    </article>
                    <article className="host-stat">
                      <p className="host-dash-kicker">{t('plans.peopleLabel')}</p>
                      <p className="host-dash-plan-name">
                        {needsPlan ? '—' : (account.maxParticipants == null ? t('plans.unlimited') : account.maxParticipants)}
                      </p>
                    </article>
                    <article className="host-stat">
                      <p className="host-dash-kicker">{t('plans.hostsLabel')}</p>
                      <p className="host-dash-plan-name">{needsPlan ? '—' : account.maxHosts ?? '—'}</p>
                    </article>
                  </div>
                </article>
              </Panel>
            )}

            {tab === 'sessions' && (
              <Panel locked={needsPlan}>
                <form className="host-dash-session" data-testid="create-form" noValidate onSubmit={handleCreate}>
                  <h2 className="host-dash-session-title">{t('plans.newSession')}</h2>
                  <div className="host-dash-fields">
                  <label className="field">
                    <span className="field-label">Your name <span className="req" aria-hidden="true">*</span></span>
                    <input
                      type="text"
                      value={name}
                      onChange={(e) => { setName(e.target.value); setErrors((prev) => ({ ...prev, name: undefined })) }}
                      placeholder="e.g. Alex"
                      disabled={needsPlan}
                      data-testid="host-name"
                    />
                    {errors.name && <span className="field-error" data-testid="error-name">{errors.name}</span>}
                  </label>
                  <label className="field">
                    <span className="field-label">Topic <span className="field-optional">(optional)</span></span>
                    <input
                      type="text"
                      value={topic}
                      onChange={(e) => setTopic(e.target.value)}
                      placeholder="What is the group discussing?"
                      disabled={needsPlan}
                      data-testid="host-topic"
                    />
                  </label>
                  <label className="field">
                    <span className="field-label">Spoken language</span>
                    <LanguageSelect value={language} onChange={setLanguage} data-testid="host-language" singleLine disabled={needsPlan} night />
                  </label>
                  <div className="field">
                    <span className="field-label">Vote scale</span>
                    <div className="vote-type-seg" role="group" aria-label="Vote scale">
                      <button
                        type="button"
                        className={`vote-type-opt ${voteType === 'binary' ? 'on' : ''}`}
                        onClick={() => setVoteType('binary')}
                        aria-pressed={voteType === 'binary'}
                        disabled={needsPlan}
                        data-testid="create-vote-type-binary"
                      >
                        Agree / Disagree
                      </button>
                      <button
                        type="button"
                        className={`vote-type-opt ${voteType === 'likert' ? 'on' : ''}`}
                        onClick={() => setVoteType('likert')}
                        aria-pressed={voteType === 'likert'}
                        disabled={needsPlan}
                        data-testid="create-vote-type-likert"
                      >
                        Likert (5-point)
                      </button>
                    </div>
                  </div>
                  </div>
                  {errors.form && <p className="auth-form-error" data-testid="form-error">{errors.form}</p>}
                  <button type="submit" className="btn primary host-dash-session-submit" disabled={loading || needsPlan} data-testid="create-submit">
                    {loading ? 'Creating…' : 'Create session'}
                  </button>
                </form>
              </Panel>
            )}

            {tab === 'plans' && (
              <PlanPicker
                account={account}
                onActivated={(next) => {
                  setAccount(next)
                  setErrors({})
                  if (!accountNeedsPlan(next)) setTab('overview')
                }}
              />
            )}
          </section>
        )}
      </main>
    </div>
  )
}
