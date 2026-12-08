import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import BackLink from './BackLink'
import { apiUrl } from '../../utils/api-origin'

const CATEGORIES = [
  'association',
  'foundation',
  'school',
  'university',
  'citizen_assembly',
  'participatory_democracy',
  'research',
]

const EMPTY = { orgName: '', registryOrWebsite: '', intendedUse: '', category: CATEGORIES[0] }

export default function NonprofitForm() {
  const { t } = useTranslation()
  const [status, setStatus] = useState('loading') // loading | anonymous | form | pending
  const [info, setInfo] = useState(null)
  const [values, setValues] = useState(EMPTY)
  const [error, setError] = useState('')
  const [fieldError, setFieldError] = useState('')
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let cancelled = false
    fetch(apiUrl('/api/nonprofit/application'), { credentials: 'include' })
      .then(async (res) => {
        if (res.status === 401) return cancelled || setStatus('anonymous')
        const data = await res.json()
        if (cancelled) return
        setInfo(data)
        const last = data.application
        if (last) {
          // Renewal: the form is prefilled with the previous application.
          setValues({
            orgName: last.orgName || '',
            registryOrWebsite: last.registryOrWebsite || '',
            intendedUse: last.intendedUse || '',
            category: CATEGORIES.includes(last.category) ? last.category : CATEGORIES[0],
          })
        }
        setStatus(last?.status === 'pending' ? 'pending' : 'form')
      })
      .catch(() => {
        if (!cancelled) setStatus('anonymous')
      })
    return () => {
      cancelled = true
    }
  }, [])

  const set = (name) => (event) => setValues((current) => ({ ...current, [name]: event.target.value }))

  async function submit(event) {
    event.preventDefault()
    setError('')
    setFieldError('')
    setBusy(true)
    try {
      const res = await fetch(apiUrl('/api/nonprofit/apply'), {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(values),
      })
      const data = await res.json().catch(() => ({}))
      if (res.ok) {
        setStatus('pending')
        return
      }
      const code = data.detail?.code
      if (data.detail?.field) setFieldError(data.detail.field)
      setError(t(`nonprofit.errors.${code}`, { defaultValue: t('nonprofit.errors.network') }))
    } catch {
      setError(t('nonprofit.errors.network'))
    } finally {
      setBusy(false)
    }
  }

  const approvedUntil =
    info?.nonprofitStatus === 'approved' && info.nonprofitUntil
      ? new Date(info.nonprofitUntil).toLocaleDateString()
      : null

  return (
    <main className="programme-page" data-testid="nonprofit-page">
      <BackLink />
      <h1>{t('nonprofit.title')}</h1>
      <p className="programme-lead">{t('nonprofit.lead')}</p>
      <p className="programme-note">{t('nonprofit.review')}</p>

      {status === 'loading' && <p className="programme-note">{t('nonprofit.checking')}</p>}

      {status === 'anonymous' && (
        <p data-testid="nonprofit-signin">
          {t('nonprofit.signIn')} <a href="/dashboard">{t('nonprofit.signInLink')}</a>
        </p>
      )}

      {status === 'pending' && (
        <section className="programme-card" role="status" data-testid="nonprofit-pending">
          <h2>{t('nonprofit.pendingTitle')}</h2>
          <p>{t('nonprofit.pendingBody')}</p>
        </section>
      )}

      {status === 'form' && (
        <form className="programme-form" onSubmit={submit} data-testid="nonprofit-form">
          <p className="programme-note">{t('nonprofit.scope')}</p>
          {approvedUntil && (
            <p className="programme-note">
              {t('nonprofit.approvedUntil', { date: approvedUntil })} {t('nonprofit.renewHint')}
            </p>
          )}
          <label className="field">
            <span className="field-label">{t('nonprofit.orgName')}</span>
            <input
              className={fieldError === 'orgName' ? 'invalid' : undefined}
              value={values.orgName}
              onChange={set('orgName')}
              maxLength={200}
              required
            />
          </label>
          <label className="field">
            <span className="field-label">{t('nonprofit.category')}</span>
            <select value={values.category} onChange={set('category')}>
              {CATEGORIES.map((id) => (
                <option key={id} value={id}>
                  {t(`nonprofit.categories.${id}`)}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span className="field-label">{t('nonprofit.registry')}</span>
            <input
              className={fieldError === 'registryOrWebsite' ? 'invalid' : undefined}
              value={values.registryOrWebsite}
              onChange={set('registryOrWebsite')}
              maxLength={500}
              required
            />
          </label>
          <label className="field">
            <span className="field-label">{t('nonprofit.intendedUse')}</span>
            <textarea
              className={fieldError === 'intendedUse' ? 'invalid' : undefined}
              rows={4}
              value={values.intendedUse}
              onChange={set('intendedUse')}
              maxLength={2000}
              required
            />
          </label>
          {error && (
            <p className="field-error" role="alert" data-testid="nonprofit-error">
              {error}
            </p>
          )}
          <button type="submit" className="btn primary" disabled={busy}>
            {busy ? t('nonprofit.submitting') : t('nonprofit.submit')}
          </button>
        </form>
      )}
    </main>
  )
}
