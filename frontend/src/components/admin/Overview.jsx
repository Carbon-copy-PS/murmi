import { useCallback, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { adminFetch } from './api'
import { formatChf, formatDate, formatNumber } from './format'
import useAdminAction, { StatusLine } from './useAdminAction.jsx'

function Stat({ label, value, hint, testId }) {
  return (
    <div className="admin-stat" data-testid={testId}>
      <span className="admin-stat-label">{label}</span>
      <span className="admin-stat-value">{value}</span>
      {hint && <span className="admin-stat-hint">{hint}</span>}
    </div>
  )
}

function Breakdown({ title, entries }) {
  return (
    <div className="admin-card">
      <h3>{title}</h3>
      <ul className="admin-breakdown">
        {entries.map(([label, value]) => (
          <li key={label}>
            <span>{label}</span>
            <strong>{value}</strong>
          </li>
        ))}
      </ul>
    </div>
  )
}

export default function Overview({ onUnauthorized }) {
  const { t, i18n } = useTranslation()
  const lang = i18n.language
  const [data, setData] = useState(null)
  const { error, run } = useAdminAction(onUnauthorized)

  const load = useCallback(async () => {
    const result = await run(() => adminFetch('GET', '/overview'))
    if (result) setData(result)
  }, [run])

  useEffect(() => { load() }, [load])

  const n = (value) => formatNumber(value, lang)

  return (
    <div className="admin-stack" data-testid="admin-overview">
      <div className="admin-section-head">
        <h2>{t('admin.tabs.overview')}</h2>
        <div className="admin-section-actions">
          {data && <span className="admin-muted">{t('admin.overview.updated', { time: formatDate(data.generatedAt, lang, true) })}</span>}
          <button type="button" className="btn sm" onClick={load}>{t('admin.refresh')}</button>
        </div>
      </div>
      <StatusLine error={error} />
      {!data && !error && <p className="admin-muted">{t('admin.loading')}</p>}
      {data && (
        <>
          <div className="admin-stats">
            <Stat testId="admin-stat-accounts" label={t('admin.overview.accounts')} value={n(data.accounts.total)}
              hint={t('admin.overview.verified', { count: data.accounts.verified })} />
            <Stat testId="admin-stat-paying" label={t('admin.overview.paying')} value={n(data.activePaying)}
              hint={data.customPricedPaying ? t('admin.overview.customPriced', { count: data.customPricedPaying }) : null} />
            <Stat testId="admin-stat-mrr" label={t('admin.overview.mrr')} value={formatChf(data.mrrChf, lang)}
              hint={t('admin.overview.mrrHint')} />
            <Stat label={t('admin.overview.minutesUsed')} value={n(data.minutesUsedThisPeriod)} />
            <Stat label={t('admin.overview.trials')} value={n(data.trialAccounts)} />
            <Stat label={t('admin.overview.pendingNonprofit')} value={n(data.pendingNonprofit)} />
            <Stat label={t('admin.overview.passes')} value={n(data.eventPassesActive)} />
            <Stat label={t('admin.overview.sessions7')} value={n(data.sessionsCreated7d)} />
            <Stat label={t('admin.overview.sessions30')} value={n(data.sessionsCreated30d)} />
            <Stat label={t('admin.overview.liveRooms')} value={n(data.liveRooms)}
              hint={t('admin.overview.recording', { count: data.recordingRooms })} />
          </div>
          <div className="admin-grid-2">
            <Breakdown
              title={t('admin.overview.byPlan')}
              entries={Object.entries(data.accounts.byPlan).map(([plan, count]) => [
                t(`admin.plans.${plan}`, { defaultValue: plan }), n(count),
              ])}
            />
            <Breakdown
              title={t('admin.overview.byStatus')}
              entries={Object.entries(data.accounts.byStatus).map(([status, count]) => [
                t(`admin.statuses.${status}`, { defaultValue: status }), n(count),
              ])}
            />
          </div>
          <p className="admin-muted">
            {t('admin.overview.billingMode', { mode: t(`admin.overview.billing_${data.billingMode}`) })}
          </p>
        </>
      )}
    </div>
  )
}
