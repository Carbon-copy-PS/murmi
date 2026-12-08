import { useCallback, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import ThemeToggle from '../ThemeToggle'
import { EyeIcon } from '../account/AuthForm'
import { adminFetch } from './api'
import Overview from './Overview'
import Accounts from './Accounts'
import Applications from './Applications'
import Tools from './Tools'
import './admin.css'

const TABS = ['overview', 'accounts', 'applications', 'tools']

function LoginScreen({ onSignedIn, unavailable }) {
  const { t } = useTranslation()
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function submit(event) {
    event.preventDefault()
    if (busy) return
    setBusy(true)
    setError('')
    try {
      const me = await adminFetch('POST', '/login', { email, password })
      setPassword('')
      onSignedIn(me)
    } catch (err) {
      if (err.status === 429) setError(t('admin.login.throttled'))
      else if (err.status === 404) setError(t('admin.login.unavailable'))
      else if (err.message === 'network') setError(t('admin.errors.network'))
      else setError(t('admin.login.error'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <main className="admin-page admin-login-page" data-testid="admin-page">
      <div className="admin-login-top"><ThemeToggle /></div>
      <form className="admin-login-card" onSubmit={submit} data-testid="admin-login">
        <div className="admin-login-intro">
          <AdminLogo />
          <h1>{t('admin.login.title')}</h1>
          <p className="admin-muted">{t('admin.login.lead')}</p>
        </div>
        {unavailable ? (
          <p className="admin-alert" role="alert" data-testid="admin-unavailable">{t('admin.login.unavailable')}</p>
        ) : (
          <>
            <label className="field">
              <span className="field-label">{t('admin.login.email')}</span>
              <input
                type="email"
                autoComplete="username"
                inputMode="email"
                value={email}
                onChange={(event) => setEmail(event.target.value)}
                required
                data-testid="admin-email"
              />
            </label>
            <div className="field">
              <label className="field-label" htmlFor="admin-password">{t('admin.login.password')}</label>
              <span className="admin-password">
                <input
                  id="admin-password"
                  type={showPassword ? 'text' : 'password'}
                  autoComplete="current-password"
                  value={password}
                  onChange={(event) => setPassword(event.target.value)}
                  required
                  data-testid="admin-password"
                />
                <button
                  type="button"
                  className="admin-password-toggle"
                  onClick={() => setShowPassword((open) => !open)}
                  aria-label={showPassword ? t('admin.login.hide') : t('admin.login.show')}
                  aria-pressed={showPassword}
                  data-testid="admin-password-toggle"
                >
                  <EyeIcon open={showPassword} />
                </button>
              </span>
            </div>
            {error && <p className="admin-alert" role="alert" data-testid="admin-login-error">{error}</p>}
            <button type="submit" className="btn primary" disabled={busy} data-testid="admin-login-submit">
              {busy ? t('admin.login.submitting') : t('admin.login.submit')}
            </button>
          </>
        )}
      </form>
    </main>
  )
}


function AdminLogo() {
  return (
    <span className="admin-logo">
      <img src="/favicon.svg" alt="" width={32} height={32} decoding="async" />
      <span className="admin-logo-name">Murmi</span>
    </span>
  )
}

export default function AdminPage() {
  const { t } = useTranslation()
  // undefined: checking; null: signed out; object: the /me payload.
  const [me, setMe] = useState(undefined)
  const [unavailable, setUnavailable] = useState(false)
  const [tab, setTab] = useState('overview')

  useEffect(() => {
    document.title = 'Murmi admin'
    let cancelled = false
    adminFetch('GET', '/me')
      .then((data) => { if (!cancelled) setMe(data) })
      .catch((err) => {
        if (cancelled) return
        if (err.status === 404) setUnavailable(true)
        setMe(null)
      })
    return () => { cancelled = true }
  }, [])

  // Any 401 from a dashboard call ends the session and shows the sign-in screen.
  const onUnauthorized = useCallback(() => setMe(null), [])

  async function signOut() {
    try {
      await adminFetch('POST', '/logout')
    } catch {
      /* signed out locally either way */
    }
    setMe(null)
    setTab('overview')
  }

  if (me === undefined) {
    return <main className="admin-page admin-login-page" data-testid="admin-page"><p className="admin-muted">{t('admin.loading')}</p></main>
  }
  if (me === null) {
    return <LoginScreen onSignedIn={setMe} unavailable={unavailable} />
  }

  const tabs = TABS.filter((name) => name !== 'tools' || me.devTools)
  const active = tabs.includes(tab) ? tab : 'overview'

  return (
    <main className="admin-page" data-testid="admin-page">
      <header className="admin-header">
        <div className="admin-brand">
          <a className="admin-logo-link" href="/" aria-label="Murmi">
            <AdminLogo />
          </a>
          <span className="admin-brand-divider" aria-hidden="true" />
          <h1>{t('admin.title')}</h1>
        </div>
        <div className="admin-header-actions">
          {me.email && <span className="admin-signed-in" data-testid="admin-signed-in">{t('admin.signedInAs', { email: me.email })}</span>}
          <ThemeToggle />
          <button type="button" className="btn sm" onClick={signOut} data-testid="admin-sign-out">{t('admin.signOut')}</button>
        </div>
      </header>
      <nav className="admin-tabs" role="tablist" aria-label={t('admin.title')}>
        {tabs.map((name) => (
          <button
            key={name}
            type="button"
            role="tab"
            id={`admin-tab-${name}`}
            aria-selected={active === name}
            aria-controls={`admin-panel-${name}`}
            className={`admin-tab${active === name ? ' active' : ''}`}
            onClick={() => setTab(name)}
            data-testid={`admin-tab-${name}`}
          >
            {t(`admin.tabs.${name}`)}
          </button>
        ))}
      </nav>
      <section
        className="admin-panel"
        role="tabpanel"
        id={`admin-panel-${active}`}
        aria-labelledby={`admin-tab-${active}`}
      >
        {active === 'overview' && <Overview onUnauthorized={onUnauthorized} />}
        {active === 'accounts' && <Accounts onUnauthorized={onUnauthorized} />}
        {active === 'applications' && <Applications onUnauthorized={onUnauthorized} />}
        {active === 'tools' && <Tools onUnauthorized={onUnauthorized} />}
      </section>
    </main>
  )
}
