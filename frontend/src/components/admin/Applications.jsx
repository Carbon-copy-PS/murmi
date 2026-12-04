import { useCallback, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { adminFetch } from './api'
import { formatDate } from './format'
import useAdminAction, { StatusLine } from './useAdminAction.jsx'

export default function Applications({ onUnauthorized }) {
  const { t, i18n } = useTranslation()
  const lang = i18n.language
  const [applications, setApplications] = useState(null)
  const [notes, setNotes] = useState({})
  const [busy, setBusy] = useState('')
  const { error, message, run } = useAdminAction(onUnauthorized)

  const load = useCallback(async () => {
    const data = await run(() => adminFetch('GET', '/nonprofit?status=all'))
    if (data) setApplications(data.applications)
  }, [run])

  useEffect(() => { load() }, [load])

  async function decide(id, approve) {
    setBusy(id)
    const done = await run(
      () => adminFetch('POST', `/nonprofit/${encodeURIComponent(id)}/decision`, { approve, note: notes[id] || '' }),
      () => t('admin.decided'),
    )
    setBusy('')
    if (done) load()
  }

  const pending = (applications || []).filter((item) => item.status === 'pending')
  const decided = (applications || []).filter((item) => item.status !== 'pending')

  return (
    <div className="admin-stack" data-testid="admin-applications">
      <div className="admin-section-head">
        <h2>{t('admin.pendingTitle')}</h2>
        <button type="button" className="btn sm" onClick={load}>{t('admin.refresh')}</button>
      </div>
      <StatusLine error={error} message={message} />
      {applications && pending.length === 0 && <p className="admin-muted">{t('admin.none')}</p>}
      <div className="admin-app-list">
        {pending.map((item) => (
          <article key={item.id} className="admin-card admin-application" data-testid="admin-application">
            <div className="admin-application-head">
              <strong>{item.orgName}</strong>
              <span className="admin-badge">{t(`nonprofit.categories.${item.category}`, { defaultValue: item.category })}</span>
            </div>
            <p className="admin-muted">{item.email} · {formatDate(item.createdAt, lang, true)}</p>
            <p className="admin-muted admin-break">{item.registryOrWebsite}</p>
            <p className="admin-break">{item.intendedUse}</p>
            <label className="field">
              <span className="field-label">{t('admin.note')}</span>
              <input
                value={notes[item.id] || ''}
                maxLength={2000}
                onChange={(event) => setNotes((current) => ({ ...current, [item.id]: event.target.value }))}
              />
            </label>
            <div className="admin-row">
              <button type="button" className="btn primary sm" disabled={busy === item.id} onClick={() => decide(item.id, true)}>
                {t('admin.approve')}
              </button>
              <button type="button" className="btn sm" disabled={busy === item.id} onClick={() => decide(item.id, false)}>
                {t('admin.reject')}
              </button>
            </div>
          </article>
        ))}
      </div>

      {decided.length > 0 && (
        <>
          <h2>{t('admin.decidedTitle')}</h2>
          <div className="admin-table-wrap">
            <table className="admin-table">
              <thead>
                <tr>
                  <th>{t('admin.organisation')}</th>
                  <th>{t('admin.accounts.email')}</th>
                  <th>{t('admin.accounts.status')}</th>
                  <th>{t('admin.reviewed')}</th>
                  <th>{t('admin.note')}</th>
                </tr>
              </thead>
              <tbody>
                {decided.map((item) => (
                  <tr key={item.id}>
                    <td>{item.orgName}</td>
                    <td>{item.email || '–'}</td>
                    <td>
                      <span className={`admin-badge ${item.status === 'approved' ? 'status-active' : 'status-canceled'}`}>
                        {t(`admin.nonprofitStatuses.${item.status}`, { defaultValue: item.status })}
                      </span>
                    </td>
                    <td className="admin-nowrap">{formatDate(item.reviewedAt, lang)}</td>
                    <td className="admin-ellipsis">{item.reviewerNote || '–'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </div>
  )
}
