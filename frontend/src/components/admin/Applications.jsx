import { useCallback, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { adminFetch, query } from './api'
import Pager from './Pager'
import { formatDate } from './format'
import useAdminAction, { StatusLine } from './useAdminAction.jsx'

export default function Applications({ onUnauthorized }) {
  const { t, i18n } = useTranslation()
  const lang = i18n.language
  const [pendingData, setPendingData] = useState(null)
  const [decidedData, setDecidedData] = useState(null)
  const [pendingPage, setPendingPage] = useState({ page: 1, pageSize: 10 })
  const [decidedPage, setDecidedPage] = useState({ page: 1, pageSize: 25 })
  const [notes, setNotes] = useState({})
  const [busy, setBusy] = useState('')
  const { error, message, run } = useAdminAction(onUnauthorized)

  const loadPending = useCallback(async () => {
    const data = await run(() => adminFetch('GET', `/nonprofit${query({ status: 'pending', ...pendingPage })}`))
    if (data) setPendingData(data)
  }, [pendingPage, run])

  const loadDecided = useCallback(async () => {
    const data = await run(() => adminFetch('GET', `/nonprofit${query({ status: 'decided', ...decidedPage })}`))
    if (data) setDecidedData(data)
  }, [decidedPage, run])

  const load = useCallback(() => { loadPending(); loadDecided() }, [loadPending, loadDecided])

  useEffect(() => { loadPending() }, [loadPending])
  useEffect(() => { loadDecided() }, [loadDecided])


  async function decide(id, approve) {
    setBusy(id)
    const done = await run(
      () => adminFetch('POST', `/nonprofit/${encodeURIComponent(id)}/decision`, { approve, note: notes[id] || '' }),
      () => t('admin.decided'),
    )
    setBusy('')
    if (done) load()
  }

  const pending = pendingData?.applications || []
  const decided = decidedData?.applications || []

  return (
    <div className="admin-stack" data-testid="admin-applications">
      <div className="admin-section-head">
        <h2>{t('admin.pendingTitle')}</h2>
        <button type="button" className="btn sm" onClick={load}>{t('admin.refresh')}</button>
      </div>
      <StatusLine error={error} message={message} />
      {pendingData && pendingData.total === 0 && <p className="admin-muted">{t('admin.none')}</p>}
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
      <Pager
        data={pendingData}
        onPage={(page) => setPendingPage((current) => ({ ...current, page }))}
        onPageSize={(pageSize) => setPendingPage({ page: 1, pageSize })}
        testId="admin-pending-pager"
      />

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
          <Pager
            data={decidedData}
            onPage={(page) => setDecidedPage((current) => ({ ...current, page }))}
            onPageSize={(pageSize) => setDecidedPage({ page: 1, pageSize })}
            testId="admin-decided-pager"
          />
        </>
      )}
    </div>
  )
}
