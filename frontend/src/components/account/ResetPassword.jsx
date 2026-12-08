import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { authErrorKey, resetPassword } from '../../utils/billing-api'
import AccountShell from './AccountShell'
import { EyeIcon } from './AuthForm'

// Pure: StrictMode may call a useState initializer twice.
function readLinkParam() {
  return new URLSearchParams(window.location.search).get('token') || ''
}

// Keep the one-time link out of history and referrers once it has been read.
function hideLinkParam() {
  if (window.location.search && window.history?.replaceState) {
    window.history.replaceState(null, '', window.location.pathname)
  }
}

/** /reset?token=… sets a new password and signs the organiser in. */
export default function ResetPassword() {
  const { t } = useTranslation()
  const [linkValue] = useState(readLinkParam)
  const [password, setPassword] = useState('')
  const [show, setShow] = useState(false)
  const [error, setError] = useState(linkValue ? '' : t('auth.errors.link_invalid'))
  const [busy, setBusy] = useState(false)
  const [done, setDone] = useState(false)

  useEffect(hideLinkParam, [])

  async function submit(event) {
    event.preventDefault()
    setError('')
    setBusy(true)
    const res = await resetPassword(linkValue, password)
    setBusy(false)
    if (res.ok) setDone(true)
    else setError(t(authErrorKey(res.code)))
  }

  if (done) {
    return (
      <AccountShell testId="reset-page">
        <h1 className="account-title">{t('auth.resetDoneTitle')}</h1>
        <p className="account-lead" role="status">{t('auth.resetDone')}</p>
        <a className="btn primary account-btn" href="/?host=1" data-testid="reset-continue">{t('auth.backToHosting')}</a>
      </AccountShell>
    )
  }

  return (
    <AccountShell testId="reset-page">
      <h1 className="account-title">{t('auth.resetTitle')}</h1>
      <p className="account-lead">{t('auth.resetLead')}</p>
      <form className="account-form" onSubmit={submit} noValidate>
        <div className="field">
          <label className="field-label" htmlFor="reset-password">{t('auth.newPassword')}</label>
          <span className="auth-password">
            <input
              id="reset-password"
              type={show ? 'text' : 'password'}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              autoComplete="new-password"
              minLength={8}
              required
              disabled={!linkValue}
              data-testid="reset-password"
            />
            <button
              type="button"
              className="auth-password-toggle"
              onClick={() => setShow((open) => !open)}
              aria-label={show ? t('auth.hidePassword') : t('auth.showPassword')}
              aria-pressed={show}
            >
              <EyeIcon open={show} />
            </button>
          </span>
          <span className="authf-hint">{t('auth.passwordHint')}</span>
        </div>
        {error && <p className="auth-form-error" role="alert" data-testid="reset-error">{error}</p>}
        <button type="submit" className="btn primary account-btn" disabled={busy || !linkValue} data-testid="reset-submit">
          {busy ? t('auth.working') : t('auth.resetSubmit')}
        </button>
        {!linkValue && <a className="authf-link center" href="/?host=1">{t('auth.backToHosting')}</a>}
      </form>
    </AccountShell>
  )
}
