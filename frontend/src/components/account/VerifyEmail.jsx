import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { authErrorKey, getPendingPlan, verifyEmail } from '../../utils/billing-api'
import AccountShell from './AccountShell'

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

/** /verify?token=… confirms the email, then continues to hosting (or to a chosen plan). */
export default function VerifyEmail() {
  const { t } = useTranslation()
  const [linkValue] = useState(readLinkParam)
  const [status, setStatus] = useState(linkValue ? 'working' : 'error')
  const [error, setError] = useState(linkValue ? '' : t('auth.errors.link_invalid'))
  const started = useRef(false)

  useEffect(() => {
    hideLinkParam()
    if (!linkValue || started.current) return
    started.current = true
    verifyEmail(linkValue).then((res) => {
      if (!res.ok) {
        setStatus('error')
        setError(t(authErrorKey(res.code)))
        return
      }
      setStatus('done')
      const next = getPendingPlan() ? '/pricing?continue=1' : '/?host=1&verified=1'
      window.location.replace(next)
    })
  }, [linkValue, t])

  return (
    <AccountShell testId="verify-page">
      {status === 'working' && <p className="account-lead" role="status">{t('auth.verifying')}</p>}
      {status === 'done' && <p className="account-lead" role="status">{t('auth.verified')}</p>}
      {status === 'error' && (
        <>
          <h1 className="account-title">{t('auth.verifyFailedTitle')}</h1>
          <p className="account-lead" role="alert" data-testid="verify-error">{error}</p>
          <p className="account-note">{t('auth.verifyFailedHelp')}</p>
          <a className="btn primary account-btn" href="/?host=1">{t('auth.backToHosting')}</a>
        </>
      )}
    </AccountShell>
  )
}
