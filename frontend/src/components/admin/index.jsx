import { useCallback, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'

const STORAGE_KEY = 'murmi-admin-key'

function readKey() {
  try {
    return window.sessionStorage.getItem(STORAGE_KEY) || ''
  } catch {
    return ''
  }
}

function writeKey(value) {
  try {
    if (value) window.sessionStorage.setItem(STORAGE_KEY, value)
    else window.sessionStorage.removeItem(STORAGE_KEY)
  } catch {
    /* sessionStorage unavailable: the key lives in memory only */
  }
}

export default function AdminPage() {
  const { t } = useTranslation()
  const [key, setKey] = useState(readKey)
  const [draft, setDraft] = useState('')
  const [applications, setApplications] = useState(null)
  const [notes, setNotes] = useState({})
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [invoice, setInvoice] = useState({ hostId: '', plan: 'organisation', daysUntilDue: 30 })
  const [invoiceId, setInvoiceId] = useState('')
  const [partner, setPartner] = useState({ hostId: '', minutesPerMonth: '', byok: false })
  // A 409 existing_subscription waiting for the admin to confirm a replace:
  // { path, body, successText, detail }.
  const [conflict, setConflict] = useState(null)

  const call = useCallback(
    async (method, path, body) => {
      const res = await fetch(`/api/admin${path}`, {
        method,
        headers: {
          Authorization: `Bearer ${key}`,
          ...(body ? { 'Content-Type': 'application/json' } : {}),
        },
        body: body ? JSON.stringify(body) : undefined,
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        const code = res.status === 404 && !data.detail?.code ? 'not_found' : data.detail?.code
        const err = new Error(code || 'failed')
        err.status = res.status
        err.detail = data.detail
        throw err
      }
      return data
    },
    [key],
  )

  const fail = useCallback(
    (err) => {
      if (err.status === 401) {
        writeKey('')
        setKey('')
      }
      setMessage('')
      setError(t(`admin.errors.${err.message}`, { defaultValue: t('admin.errors.failed') }))
    },
    [t],
  )

  const load = useCallback(async () => {
    try {
      const data = await call('GET', '/nonprofit')
      setApplications(data.applications)
      setError('')
    } catch (err) {
      setApplications(null)
      fail(err)
    }
  }, [call, fail])

  useEffect(() => {
    if (key) load()
  }, [key, load])

  function signIn(event) {
    event.preventDefault()
    const value = draft.trim()
    if (!value) return
    writeKey(value)
    setKey(value)
    setDraft('')
    setError('')
  }

  function signOut() {
    writeKey('')
    setKey('')
    setApplications(null)
    setMessage('')
    setError('')
  }

  async function run(action, successText) {
    setError('')
    setMessage('')
    try {
      const data = await action()
      setMessage(successText(data))
      return data
    } catch (err) {
      fail(err)
      return null
    }
  }

  // Invoice subscription and Partner plan: an existing subscription is refused (409)
  // until the admin confirms; the confirm resends the same body with replaceExisting.
  async function submitReplaceable(path, body, successText) {
    setConflict(null)
    setError('')
    setMessage('')
    try {
      const data = await call('POST', path, body)
      setMessage(successText(data))
    } catch (err) {
      if (err.message === 'existing_subscription') {
        setConflict({ path, body, successText, detail: err.detail || {} })
      }
      fail(err)
    }
  }

  function confirmReplace() {
    if (!conflict) return
    const { path, body, successText } = conflict
    setConflict(null)
    run(() => call('POST', path, { ...body, replaceExisting: true }), successText)
  }

  function keepCurrent() {
    setConflict(null)
    setError('')
    setMessage(t('admin.conflictKept'))
  }

  async function decide(id, approve) {
    const done = await run(
      () => call('POST', `/nonprofit/${encodeURIComponent(id)}/decision`, { approve, note: notes[id] || '' }),
      () => t('admin.decided'),
    )
    if (done) load()
  }

  const submitInvoice = (event) => {
    event.preventDefault()
    submitReplaceable(
      '/invoice-subscription',
      {
        hostId: invoice.hostId.trim(),
        plan: invoice.plan,
        daysUntilDue: Number(invoice.daysUntilDue) || 30,
      },
      (data) => t('admin.invoiceCreated', { invoice: data.invoiceNumber || data.invoiceId || '' }),
    )
  }

  const submitPaid = (event) => {
    event.preventDefault()
    run(
      () => call('POST', `/invoice/${encodeURIComponent(invoiceId.trim())}/mark-paid`),
      () => t('admin.markedPaid'),
    )
  }

  const submitPartner = (event) => {
    event.preventDefault()
    submitReplaceable(
      '/partner',
      {
        hostId: partner.hostId.trim(),
        minutesPerMonth: Number(partner.minutesPerMonth) || 0,
        byok: partner.byok,
      },
      () => t('admin.partnerSaved'),
    )
  }

  if (!key) {
    return (
      <main className="programme-page" data-testid="admin-page">
        <h1>{t('admin.title')}</h1>
        <form className="programme-form" onSubmit={signIn}>
          <label className="field">
            <span className="field-label">{t('admin.keyLabel')}</span>
            <input
              type="password"
              autoComplete="off"
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              data-testid="admin-key"
            />
          </label>
          {error && <p className="field-error" role="alert">{error}</p>}
          <button type="submit" className="btn primary">{t('admin.load')}</button>
        </form>
      </main>
    )
  }

  return (
    <main className="programme-page" data-testid="admin-page">
      <header className="programme-head">
        <h1>{t('admin.title')}</h1>
        <button type="button" className="btn sm" onClick={signOut}>{t('admin.signOut')}</button>
      </header>
      {error && <p className="field-error" role="alert" data-testid="admin-error">{error}</p>}
      {message && <p className="programme-note" role="status" data-testid="admin-message">{message}</p>}
      {conflict && (
        <section className="programme-card" role="alertdialog" aria-labelledby="admin-conflict-title" data-testid="admin-conflict">
          <h2 id="admin-conflict-title">{t('admin.conflictTitle')}</h2>
          <p>
            {t('admin.conflictBody', {
              plan: conflict.detail.planId || '?',
              status: conflict.detail.status || '?',
              reference: conflict.detail.subscriptionId || t('admin.conflictManual'),
            })}
          </p>
          <p className="programme-note">{t('admin.conflictWarning')}</p>
          <div className="programme-actions">
            <button type="button" className="btn primary sm" onClick={confirmReplace} data-testid="admin-conflict-confirm">
              {t('admin.conflictConfirm')}
            </button>
            <button type="button" className="btn sm" onClick={keepCurrent}>
              {t('admin.conflictCancel')}
            </button>
          </div>
        </section>
      )}

      <section className="programme-card">
        <h2>{t('admin.pendingTitle')}</h2>
        {applications && applications.length === 0 && <p className="programme-note">{t('admin.none')}</p>}
        {(applications || []).map((item) => (
          <article key={item.id} className="programme-application" data-testid="admin-application">
            <p><strong>{item.orgName}</strong> ({t(`nonprofit.categories.${item.category}`, { defaultValue: item.category })})</p>
            <p className="programme-note">{item.email}</p>
            <p className="programme-note">{item.registryOrWebsite}</p>
            <p>{item.intendedUse}</p>
            <label className="field">
              <span className="field-label">{t('admin.note')}</span>
              <input
                value={notes[item.id] || ''}
                onChange={(event) => setNotes((current) => ({ ...current, [item.id]: event.target.value }))}
              />
            </label>
            <div className="programme-actions">
              <button type="button" className="btn primary sm" onClick={() => decide(item.id, true)}>
                {t('admin.approve')}
              </button>
              <button type="button" className="btn sm" onClick={() => decide(item.id, false)}>
                {t('admin.reject')}
              </button>
            </div>
          </article>
        ))}
      </section>

      <form className="programme-card programme-form" onSubmit={submitInvoice}>
        <h2>{t('admin.invoiceTitle')}</h2>
        <label className="field">
          <span className="field-label">{t('admin.hostId')}</span>
          <input value={invoice.hostId} onChange={(e) => setInvoice({ ...invoice, hostId: e.target.value })} required />
        </label>
        <label className="field">
          <span className="field-label">{t('admin.plan')}</span>
          <select value={invoice.plan} onChange={(e) => setInvoice({ ...invoice, plan: e.target.value })}>
            <option value="organisation">Organisation</option>
            <option value="partner">Partner</option>
          </select>
        </label>
        <label className="field">
          <span className="field-label">{t('admin.daysUntilDue')}</span>
          <input
            type="number" min="1" max="365" value={invoice.daysUntilDue}
            onChange={(e) => setInvoice({ ...invoice, daysUntilDue: e.target.value })}
          />
        </label>
        <button type="submit" className="btn primary">{t('admin.invoiceCreate')}</button>
      </form>

      <form className="programme-card programme-form" onSubmit={submitPaid}>
        <h2>{t('admin.markPaidTitle')}</h2>
        <label className="field">
          <span className="field-label">{t('admin.invoiceId')}</span>
          <input value={invoiceId} onChange={(e) => setInvoiceId(e.target.value)} placeholder="in_…" required />
        </label>
        <button type="submit" className="btn primary">{t('admin.markPaid')}</button>
      </form>

      <form className="programme-card programme-form" onSubmit={submitPartner}>
        <h2>{t('admin.partnerTitle')}</h2>
        <label className="field">
          <span className="field-label">{t('admin.hostId')}</span>
          <input value={partner.hostId} onChange={(e) => setPartner({ ...partner, hostId: e.target.value })} required />
        </label>
        <label className="field">
          <span className="field-label">{t('admin.minutes')}</span>
          <input
            type="number" min="1" value={partner.minutesPerMonth}
            onChange={(e) => setPartner({ ...partner, minutesPerMonth: e.target.value })} required
          />
        </label>
        <label className="programme-check">
          <input
            type="checkbox" checked={partner.byok}
            onChange={(e) => setPartner({ ...partner, byok: e.target.checked })}
          />
          <span>{t('admin.byok')}</span>
        </label>
        <button type="submit" className="btn primary">{t('admin.partnerSave')}</button>
      </form>
    </main>
  )
}
