import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'

const INTERESTS = ['protocol', 'sponsored_feature', 'facilitation', 'self_hosting', 'sla', 'ai_hours']
const TURNSTILE_SRC = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit'

function loadTurnstile() {
  if (window.turnstile) return Promise.resolve(window.turnstile)
  return new Promise((resolve, reject) => {
    let script = document.querySelector(`script[src="${TURNSTILE_SRC}"]`)
    if (!script) {
      script = document.createElement('script')
      script.src = TURNSTILE_SRC
      script.async = true
      document.head.appendChild(script)
    }
    script.addEventListener('load', () => resolve(window.turnstile))
    script.addEventListener('error', reject)
  })
}

// Used on its own at /partner and later embedded by the pricing page.
export default function PartnerContact({ defaultInterest = 'protocol' }) {
  const { t } = useTranslation()
  const [values, setValues] = useState({ name: '', org: '', email: '', message: '', interest: defaultInterest })
  const [siteKey, setSiteKey] = useState('')
  const [token, setToken] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [sent, setSent] = useState(false)
  const widgetBox = useRef(null)
  const widgetId = useRef(null)

  useEffect(() => {
    let cancelled = false
    fetch('/api/billing/config')
      .then((res) => res.json())
      .then((data) => {
        if (!cancelled) setSiteKey(data?.turnstileSiteKey || '')
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [])

  // The widget is rendered only when the server exposes a site key.
  useEffect(() => {
    if (!siteKey || !widgetBox.current) return undefined
    let cancelled = false
    loadTurnstile()
      .then((turnstile) => {
        if (cancelled || !turnstile || !widgetBox.current) return
        widgetId.current = turnstile.render(widgetBox.current, {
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
    }
  }, [siteKey])

  const set = (name) => (event) => setValues((current) => ({ ...current, [name]: event.target.value }))

  async function submit(event) {
    event.preventDefault()
    setError('')
    setBusy(true)
    try {
      const res = await fetch('/api/partner/contact', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...values, turnstileToken: token || null }),
      })
      const data = await res.json().catch(() => ({}))
      if (res.ok) {
        setSent(true)
        return
      }
      setError(t(`partner.errors.${data.detail?.code}`, { defaultValue: t('partner.errors.network') }))
      if (widgetId.current != null && window.turnstile) {
        window.turnstile.reset(widgetId.current)
        setToken('')
      }
    } catch {
      setError(t('partner.errors.network'))
    } finally {
      setBusy(false)
    }
  }

  if (sent) {
    return (
      <section className="programme-card" role="status" data-testid="partner-sent">
        <h2>{t('partner.sentTitle')}</h2>
        <p>{t('partner.sentBody')}</p>
      </section>
    )
  }

  return (
    <form className="programme-form" onSubmit={submit} data-testid="partner-form">
      <label className="field">
        <span className="field-label">{t('partner.name')}</span>
        <input value={values.name} onChange={set('name')} maxLength={200} required />
      </label>
      <label className="field">
        <span className="field-label">{t('partner.org')}</span>
        <input value={values.org} onChange={set('org')} maxLength={200} />
      </label>
      <label className="field">
        <span className="field-label">{t('partner.email')}</span>
        <input type="email" value={values.email} onChange={set('email')} maxLength={320} required />
      </label>
      <label className="field">
        <span className="field-label">{t('partner.interest')}</span>
        <select value={values.interest} onChange={set('interest')}>
          {INTERESTS.map((id) => (
            <option key={id} value={id}>
              {t(`partner.interests.${id}`)}
            </option>
          ))}
        </select>
      </label>
      <label className="field">
        <span className="field-label">{t('partner.message')}</span>
        <textarea rows={5} value={values.message} onChange={set('message')} maxLength={5000} required />
      </label>
      {siteKey && <div ref={widgetBox} data-testid="partner-turnstile" />}
      {error && (
        <p className="field-error" role="alert" data-testid="partner-error">
          {error}
        </p>
      )}
      <button type="submit" className="btn primary" disabled={busy || (Boolean(siteKey) && !token)}>
        {busy ? t('partner.sending') : t('partner.submit')}
      </button>
    </form>
  )
}

export function PartnerPage() {
  const { t } = useTranslation()
  return (
    <main className="programme-page" data-testid="partner-page">
      <h1>{t('partner.title')}</h1>
      <p className="programme-lead">{t('partner.lead')}</p>
      <PartnerContact />
    </main>
  )
}
