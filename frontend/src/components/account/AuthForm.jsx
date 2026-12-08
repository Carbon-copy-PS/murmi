import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  authErrorKey,
  fetchBillingConfig,
  fetchMe,
  forgotPassword,
  login,
  logout,
  resendVerification,
  signup,
} from '../../utils/billing-api'
import { loadTurnstile, preconnectTurnstile } from '../../utils/turnstile'

export function EyeIcon({ open }) {
  return open ? (
    <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true">
      <path d="M3 3l18 18M10.6 10.7a2 2 0 002.8 2.8" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
      <path d="M9.9 5.2A10.7 10.7 0 0112 5c5 0 9.3 3.1 11 7a11.8 11.8 0 01-4.2 5.1M6.1 6.7A11.6 11.6 0 001 12c1.7 3.9 6 7 11 7 1.3 0 2.5-.2 3.6-.6" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
    </svg>
  ) : (
    <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true">
      <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z" fill="none" stroke="currentColor" strokeWidth="1.8" />
      <circle cx="12" cy="12" r="3" fill="none" stroke="currentColor" strokeWidth="1.8" />
    </svg>
  )
}

// Turnstile appears on sign-up only; the script is fetched the first time it is needed.
function useTurnstile(active) {
  const [siteKey, setSiteKey] = useState('')
  const [token, setToken] = useState('')
  const box = useRef(null)
  const widgetId = useRef(null)

  useEffect(() => {
    if (!active) return undefined
    let cancelled = false
    preconnectTurnstile()
    fetchBillingConfig().then((res) => {
      if (!cancelled) setSiteKey(res.data?.turnstileSiteKey || '')
    })
    return () => {
      cancelled = true
    }
  }, [active])

  useEffect(() => {
    if (!active || !siteKey || !box.current) return undefined
    let cancelled = false
    loadTurnstile()
      .then((turnstile) => {
        if (cancelled || !turnstile || !box.current) return
        widgetId.current = turnstile.render(box.current, {
          sitekey: siteKey,
          callback: setToken,
          'expired-callback': () => setToken(''),
          'error-callback': () => setToken(''),
        })
      })
      .catch(() => {})
    return () => {
      cancelled = true
      if (widgetId.current != null && window.turnstile) window.turnstile.remove(widgetId.current)
      widgetId.current = null
      setToken('')
    }
  }, [active, siteKey])

  function reset() {
    if (widgetId.current != null && window.turnstile) window.turnstile.reset(widgetId.current)
    setToken('')
  }

  return { box, siteKey: active ? siteKey : '', token, reset }
}

/**
 * Organiser sign-up / sign-in / forgot password. Calls onAuthenticated(account) with the
 * /api/auth payload after sign-up or sign-in; the caller decides what comes next.
 */
export default function AuthForm({ initialMode = 'signup', onAuthenticated }) {
  const { t } = useTranslation()
  const [mode, setMode] = useState(initialMode) // signup | login | forgot | forgotSent
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const turnstile = useTurnstile(mode === 'signup')

  const switchTo = (next) => {
    setMode(next)
    setError('')
  }

  async function submit(event) {
    event.preventDefault()
    setError('')
    setBusy(true)
    try {
      if (mode === 'forgot') {
        const res = await forgotPassword(email.trim())
        if (res.ok) setMode('forgotSent')
        else setError(t(authErrorKey(res.code)))
        return
      }
      const res = mode === 'login'
        ? await login(email.trim(), password)
        : await signup(email.trim(), password, turnstile.token)
      if (!res.ok) {
        if (res.code === 'email_taken') setMode('login')
        setError(t(authErrorKey(res.code)))
        if (mode === 'signup') turnstile.reset()
        return
      }
      onAuthenticated?.(res.data)
    } finally {
      setBusy(false)
    }
  }

  if (mode === 'forgotSent') {
    return (
      <div className="auth-form authf" data-testid="auth-forgot-sent">
        <div className="auth-form-fields">
          <p className="authf-note" role="status">{t('auth.forgotSent')}</p>
        </div>
        <div className="auth-form-footer">
          <button type="button" className="btn primary auth-submit" onClick={() => switchTo('login')}>
            {t('auth.backToLogin')}
          </button>
        </div>
      </div>
    )
  }

  const submitLabel = {
    signup: t('auth.signup'),
    login: t('auth.login'),
    forgot: t('auth.forgotSubmit'),
  }[mode]
  const needsCaptcha = mode === 'signup' && Boolean(turnstile.siteKey)

  return (
    <form className="auth-form authf" noValidate onSubmit={submit} data-testid="auth-form">
      <div className="auth-form-fields">
        {mode === 'forgot' ? (
          <div className="authf-intro">
            <p className="authf-title">{t('auth.forgotTitle')}</p>
            <p className="authf-note">{t('auth.forgotLead')}</p>
          </div>
        ) : (
          <div className="auth-mode-switch" role="tablist" aria-label={t('auth.switchLabel')}>
            <button
              type="button"
              role="tab"
              aria-selected={mode === 'signup'}
              className={mode === 'signup' ? 'on' : ''}
              onClick={() => switchTo('signup')}
              data-testid="auth-signup-tab"
            >
              {t('auth.signup')}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === 'login'}
              className={mode === 'login' ? 'on' : ''}
              onClick={() => switchTo('login')}
              data-testid="auth-login-tab"
            >
              {t('auth.login')}
            </button>
          </div>
        )}

        <label className="field">
          <span className="field-label">{t('auth.email')}</span>
          <input
            type="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            autoComplete="email"
            inputMode="email"
            required
            data-testid="auth-email"
          />
        </label>

        {mode !== 'forgot' && (
          <div className="field">
            <label className="field-label" htmlFor="auth-password">{t('auth.password')}</label>
            <span className="auth-password">
              <input
                id="auth-password"
                type={showPassword ? 'text' : 'password'}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                autoComplete={mode === 'login' ? 'current-password' : 'new-password'}
                minLength={8}
                required
                data-testid="auth-password"
              />
              <button
                type="button"
                className="auth-password-toggle"
                onClick={() => setShowPassword((open) => !open)}
                aria-label={showPassword ? t('auth.hidePassword') : t('auth.showPassword')}
                aria-pressed={showPassword}
              >
                <EyeIcon open={showPassword} />
              </button>
            </span>
            {mode === 'signup' && <span className="authf-hint">{t('auth.passwordHint')}</span>}
            {mode === 'login' && (
              <button type="button" className="authf-link" onClick={() => switchTo('forgot')} data-testid="auth-forgot">
                {t('auth.forgotLink')}
              </button>
            )}
          </div>
        )}

        {needsCaptcha && <div ref={turnstile.box} className="authf-captcha" data-testid="auth-turnstile" />}
        {error && <p className="auth-form-error" role="alert" data-testid="auth-error">{error}</p>}
      </div>
      <div className="auth-form-footer">
        <button
          type="submit"
          className="btn primary auth-submit"
          disabled={busy || (needsCaptcha && !turnstile.token)}
          data-testid="auth-submit"
        >
          {busy ? t('auth.working') : submitLabel}
        </button>
        {mode === 'forgot' && (
          <button type="button" className="authf-link center" onClick={() => switchTo('login')}>
            {t('auth.backToLogin')}
          </button>
        )}
      </div>
    </form>
  )
}

/**
 * The caller shows the "Check your email" heading. Shown after sign-up until the email is confirmed. Re-checks /api/auth/me when the tab
 * regains focus (and every few seconds while visible) so that confirming the link in
 * another tab continues here without another click.
 */
export function CheckEmail({ account, onVerified, onSignedOut }) {
  const { t } = useTranslation()
  const [status, setStatus] = useState('') // '' | sent | notYet | error
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const done = useRef(false)

  async function check(manual) {
    const me = await fetchMe()
    if (done.current) return
    if (me?.authenticated && me.emailVerified) {
      done.current = true
      onVerified?.(me)
    } else if (manual) {
      setStatus('notYet')
    }
  }

  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === 'visible') check(false)
    }
    window.addEventListener('focus', onVisible)
    document.addEventListener('visibilitychange', onVisible)
    const timer = window.setInterval(onVisible, 5000)
    return () => {
      window.removeEventListener('focus', onVisible)
      document.removeEventListener('visibilitychange', onVisible)
      window.clearInterval(timer)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  async function resend() {
    setBusy(true)
    setError('')
    const res = await resendVerification()
    setBusy(false)
    if (res.ok) {
      if (res.data?.sent === false) return check(true)
      setStatus('sent')
    } else {
      setStatus('error')
      setError(t(authErrorKey(res.code)))
    }
  }

  async function signOut() {
    await logout()
    onSignedOut?.()
  }

  return (
    <div className="auth-form authf" data-testid="check-email">
      <div className="auth-form-fields">
        <p className="authf-note">{t('auth.checkEmailBody', { email: account?.email || '' })}</p>
        {status === 'sent' && <p className="authf-note" role="status">{t('auth.resent')}</p>}
        {status === 'notYet' && <p className="authf-note" role="status">{t('auth.notYet')}</p>}
        {status === 'error' && <p className="auth-form-error" role="alert">{error}</p>}
      </div>
      <div className="auth-form-footer">
        <button type="button" className="btn primary auth-submit" onClick={() => check(true)} data-testid="check-email-continue">
          {t('auth.checkAgain')}
        </button>
        <div className="authf-row">
          <button type="button" className="authf-link" onClick={resend} disabled={busy} data-testid="check-email-resend">
            {t('auth.resend')}
          </button>
          <button type="button" className="authf-link" onClick={signOut}>
            {t('auth.useOther')}
          </button>
        </div>
      </div>
    </div>
  )
}
