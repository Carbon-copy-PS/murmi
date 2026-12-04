import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { adminFetch } from './api'
import useAdminAction, { StatusLine } from './useAdminAction.jsx'

// QA only (shown when the backend reports devTools, i.e. not a public deployment).
export default function Tools({ onUnauthorized }) {
  const { t } = useTranslation()
  const [debit, setDebit] = useState({ hostId: '', seconds: 600 })
  const { error, message, run } = useAdminAction(onUnauthorized)

  function submit(event) {
    event.preventDefault()
    run(
      () => adminFetch('POST', '/debit', { hostId: debit.hostId.trim(), seconds: Number(debit.seconds) || 0 }),
      (data) => t('admin.tools.debited', {
        status: data.status,
        minutes: data.minutesLeft ?? '–',
        mode: t(`admin.tools.mode_${data.mode}`, { defaultValue: data.mode }),
      }),
    )
  }

  return (
    <div className="admin-stack" data-testid="admin-tools">
      <h2>{t('admin.tabs.tools')}</h2>
      <p className="admin-muted">{t('admin.tools.lead')}</p>
      <form className="admin-card admin-form admin-narrow" onSubmit={submit}>
        <h3>{t('admin.tools.debitTitle')}</h3>
        <p className="admin-muted">{t('admin.tools.debitLead')}</p>
        <label className="field">
          <span className="field-label">{t('admin.hostId')}</span>
          <input value={debit.hostId} onChange={(e) => setDebit({ ...debit, hostId: e.target.value })} required />
        </label>
        <label className="field">
          <span className="field-label">{t('admin.tools.seconds')}</span>
          <input
            type="number" min="1" max="1000000" value={debit.seconds}
            onChange={(e) => setDebit({ ...debit, seconds: e.target.value })} required
          />
        </label>
        <StatusLine error={error} message={message} />
        <button type="submit" className="btn primary sm">{t('admin.tools.debit')}</button>
      </form>
    </div>
  )
}
