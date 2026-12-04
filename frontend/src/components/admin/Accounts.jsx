import { useCallback, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { adminFetch, query } from './api'
import { formatDate, formatNumber } from './format'
import useAdminAction, { StatusLine } from './useAdminAction.jsx'

const PLAN_FILTERS = ['free', 'community', 'pro', 'organisation', 'partner']
const STATUS_FILTERS = ['none', 'active', 'trialing', 'past_due', 'canceled', 'incomplete', 'unpaid']

function PlanBadge({ plan }) {
  const { t } = useTranslation()
  return <span className={`admin-badge plan-${plan}`}>{t(`admin.plans.${plan}`, { defaultValue: plan })}</span>
}

function StatusBadge({ status }) {
  const { t } = useTranslation()
  const key = status || 'none'
  return <span className={`admin-badge status-${key}`}>{t(`admin.statuses.${key}`, { defaultValue: key })}</span>
}

function Minutes({ used, allowance }) {
  const { t } = useTranslation()
  return <span className="admin-nowrap">{t('admin.accounts.minutesValue', { used, allowance })}</span>
}

// Set Partner, start invoice billing and mark an invoice paid, for one account.
// Invoice billing and Partner refuse an existing subscription (409) until confirmed;
// the confirm resends the same body with replaceExisting.
function AccountActions({ account, onUnauthorized, onChanged }) {
  const { t } = useTranslation()
  const { error, message, setMessage, setError, fail, run, clear } = useAdminAction(onUnauthorized)
  const [conflict, setConflict] = useState(null)
  const [invoice, setInvoice] = useState({ plan: 'organisation', daysUntilDue: 30 })
  const [invoiceId, setInvoiceId] = useState('')
  const [partner, setPartner] = useState({
    minutesPerMonth: account.customAllowanceMinutes || '',
    byok: Boolean(account.byok),
  })

  async function submitReplaceable(path, body, successText) {
    setConflict(null)
    clear()
    try {
      const data = await adminFetch('POST', path, body)
      setMessage(successText(data))
      onChanged()
    } catch (err) {
      if (err.message === 'existing_subscription') {
        setConflict({ path, body, successText, detail: err.detail || {} })
      }
      fail(err)
    }
  }

  async function confirmReplace() {
    if (!conflict) return
    const { path, body, successText } = conflict
    setConflict(null)
    const done = await run(() => adminFetch('POST', path, { ...body, replaceExisting: true }), successText)
    if (done) onChanged()
  }

  function keepCurrent() {
    setConflict(null)
    setError('')
    setMessage(t('admin.conflictKept'))
  }

  function submitInvoice(event) {
    event.preventDefault()
    submitReplaceable(
      '/invoice-subscription',
      { hostId: account.id, plan: invoice.plan, daysUntilDue: Number(invoice.daysUntilDue) || 30 },
      (data) => t('admin.invoiceCreated', { invoice: data.invoiceNumber || data.invoiceId || '' }),
    )
  }

  function submitPartner(event) {
    event.preventDefault()
    submitReplaceable(
      '/partner',
      { hostId: account.id, minutesPerMonth: Number(partner.minutesPerMonth) || 0, byok: partner.byok },
      () => t('admin.partnerSaved'),
    )
  }

  async function submitPaid(event) {
    event.preventDefault()
    const done = await run(
      () => adminFetch('POST', `/invoice/${encodeURIComponent(invoiceId.trim())}/mark-paid`),
      () => t('admin.markedPaid'),
    )
    if (done) {
      setInvoiceId('')
      onChanged()
    }
  }

  return (
    <div className="admin-stack" data-testid="admin-account-actions">
      <h3>{t('admin.detail.actions')}</h3>
      <StatusLine error={error} message={message} />
      {conflict && (
        <div className="admin-card admin-conflict" role="alertdialog" aria-labelledby="admin-conflict-title" data-testid="admin-conflict">
          <h4 id="admin-conflict-title">{t('admin.conflictTitle')}</h4>
          <p>
            {t('admin.conflictBody', {
              plan: conflict.detail.planId || '?',
              status: conflict.detail.status || '?',
              reference: conflict.detail.subscriptionId || t('admin.conflictManual'),
            })}
          </p>
          <p className="admin-muted">{t('admin.conflictWarning')}</p>
          <div className="admin-row">
            <button type="button" className="btn primary sm" onClick={confirmReplace} data-testid="admin-conflict-confirm">
              {t('admin.conflictConfirm')}
            </button>
            <button type="button" className="btn sm" onClick={keepCurrent}>{t('admin.conflictCancel')}</button>
          </div>
        </div>
      )}

      <form className="admin-card admin-form" onSubmit={submitPartner}>
        <h4>{t('admin.partnerTitle')}</h4>
        <label className="field">
          <span className="field-label">{t('admin.minutes')}</span>
          <input
            type="number" min="1" max="1000000" value={partner.minutesPerMonth} required
            onChange={(e) => setPartner({ ...partner, minutesPerMonth: e.target.value })}
          />
        </label>
        <label className="admin-check">
          <input type="checkbox" checked={partner.byok} onChange={(e) => setPartner({ ...partner, byok: e.target.checked })} />
          <span>{t('admin.byok')}</span>
        </label>
        <button type="submit" className="btn primary sm">{t('admin.partnerSave')}</button>
      </form>

      <form className="admin-card admin-form" onSubmit={submitInvoice}>
        <h4>{t('admin.invoiceTitle')}</h4>
        <div className="admin-form-row">
          <label className="field">
            <span className="field-label">{t('admin.plan')}</span>
            <select value={invoice.plan} onChange={(e) => setInvoice({ ...invoice, plan: e.target.value })}>
              <option value="organisation">{t('admin.plans.organisation')}</option>
              <option value="partner">{t('admin.plans.partner')}</option>
            </select>
          </label>
          <label className="field">
            <span className="field-label">{t('admin.daysUntilDue')}</span>
            <input
              type="number" min="1" max="365" value={invoice.daysUntilDue}
              onChange={(e) => setInvoice({ ...invoice, daysUntilDue: e.target.value })}
            />
          </label>
        </div>
        <button type="submit" className="btn primary sm">{t('admin.invoiceCreate')}</button>
      </form>

      <form className="admin-card admin-form" onSubmit={submitPaid}>
        <h4>{t('admin.markPaidTitle')}</h4>
        <label className="field">
          <span className="field-label">{t('admin.invoiceId')}</span>
          <input value={invoiceId} onChange={(e) => setInvoiceId(e.target.value)} placeholder="in_…" required />
        </label>
        <button type="submit" className="btn primary sm">{t('admin.markPaid')}</button>
      </form>
    </div>
  )
}

function DetailRow({ label, children }) {
  return (
    <div className="admin-detail-row">
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  )
}

function AccountDetail({ hostId, onClose, onUnauthorized, onChanged }) {
  const { t, i18n } = useTranslation()
  const lang = i18n.language
  const [account, setAccount] = useState(null)
  const { error, run } = useAdminAction(onUnauthorized)
  const closeRef = useRef(null)

  const load = useCallback(async () => {
    const data = await run(() => adminFetch('GET', `/accounts/${encodeURIComponent(hostId)}`))
    if (data) setAccount(data)
  }, [hostId, run])

  useEffect(() => { load() }, [load])
  useEffect(() => { closeRef.current?.focus() }, [hostId])
  useEffect(() => {
    const onKey = (event) => { if (event.key === 'Escape') onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  function changed() {
    load()
    onChanged()
  }

  const usage = account?.usageLast30Days?.bySource || {}

  return (
    <aside className="admin-drawer" role="dialog" aria-modal="false" aria-labelledby="admin-detail-title" data-testid="admin-account-detail">
      <div className="admin-drawer-head">
        <h2 id="admin-detail-title">{account ? account.email : t('admin.detail.title')}</h2>
        <button ref={closeRef} type="button" className="btn sm" onClick={onClose} data-testid="admin-detail-close">
          {t('admin.detail.close')}
        </button>
      </div>
      <StatusLine error={error} />
      {!account && !error && <p className="admin-muted">{t('admin.loading')}</p>}
      {account && (
        <div className="admin-stack">
          <dl className="admin-detail">
            <DetailRow label={t('admin.detail.hostId')}><code>{account.id}</code></DetailRow>
            <DetailRow label={t('admin.accounts.plan')}>
              <PlanBadge plan={account.planId} /> <StatusBadge status={account.status} />
            </DetailRow>
            <DetailRow label={t('admin.accounts.verified')}>{account.verified ? t('admin.yes') : t('admin.no')}</DetailRow>
            <DetailRow label={t('admin.accounts.minutes')}>
              <Minutes used={account.minutesUsed} allowance={account.allowanceMinutes} />
            </DetailRow>
            <DetailRow label={t('admin.detail.minutesLeft')}>{formatNumber(account.minutesLeft, lang)}</DetailRow>
            {account.trialMinutesLeft !== null && (
              <DetailRow label={t('admin.accounts.trial')}>{formatNumber(account.trialMinutesLeft, lang)}</DetailRow>
            )}
            <DetailRow label={t('admin.detail.interval')}>
              {account.billingInterval ? t(`admin.detail.interval_${account.billingInterval}`) : '–'}
            </DetailRow>
            <DetailRow label={t('admin.accounts.periodEnd')}>{formatDate(account.termEnd || account.currentPeriodEnd, lang)}</DetailRow>
            {account.cancelAtPeriodEnd && <DetailRow label={t('admin.detail.cancels')}>{t('admin.yes')}</DetailRow>}
            {account.pastDue && <DetailRow label={t('admin.detail.pastDue')}>{formatDate(account.pastDueSince, lang)}</DetailRow>}
            <DetailRow label={t('admin.accounts.nonprofit')}>
              {t(`admin.nonprofitStatuses.${account.nonprofitStatus}`, { defaultValue: account.nonprofitStatus })}
              {account.nonprofitUntil ? ` · ${formatDate(account.nonprofitUntil, lang)}` : ''}
            </DetailRow>
            <DetailRow label={t('admin.detail.stripeCustomer')}><code>{account.stripeCustomerId || '–'}</code></DetailRow>
            <DetailRow label={t('admin.detail.stripeSubscription')}><code>{account.stripeSubscriptionId || '–'}</code></DetailRow>
            {account.customAllowanceMinutes ? (
              <DetailRow label={t('admin.minutes')}>{formatNumber(account.customAllowanceMinutes, lang)}{account.byok ? ` · ${t('admin.byok')}` : ''}</DetailRow>
            ) : null}
            <DetailRow label={t('admin.accounts.created')}>{formatDate(account.createdAt, lang, true)}</DetailRow>
          </dl>

          <div className="admin-stack">
            <h3>{t('admin.detail.sessions')}</h3>
            {account.sessions.length === 0 ? (
              <p className="admin-muted">{t('admin.detail.noSessions')}</p>
            ) : (
              <div className="admin-table-wrap">
                <table className="admin-table compact">
                  <thead>
                    <tr>
                      <th>{t('admin.detail.session')}</th>
                      <th>{t('admin.accounts.created')}</th>
                      <th>{t('admin.detail.expires')}</th>
                      <th>{t('admin.detail.billed')}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {account.sessions.map((s) => (
                      <tr key={s.id}>
                        <td>
                          <code>{s.id}</code>
                          {s.live && <span className="admin-badge status-active">{s.recording ? t('admin.detail.recording') : t('admin.detail.live')}</span>}
                          {s.topic && <div className="admin-muted admin-ellipsis">{s.topic}</div>}
                        </td>
                        <td className="admin-nowrap">{formatDate(s.createdAt, lang, true)}</td>
                        <td className="admin-nowrap">{s.expiresAt ? formatDate(s.expiresAt, lang) : t('admin.detail.never')}</td>
                        <td className="admin-nowrap">{s.billedMinutes === null ? '–' : t('admin.detail.minutesShort', { value: formatNumber(s.billedMinutes, lang) })}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div className="admin-stack">
            <h3>{t('admin.detail.usage')}</h3>
            {Object.keys(usage).length === 0 ? (
              <p className="admin-muted">{t('admin.detail.usageNone')}</p>
            ) : (
              <ul className="admin-breakdown">
                {Object.entries(usage).map(([source, item]) => (
                  <li key={source}>
                    <span>{t(`admin.sources.${source}`, { defaultValue: source })}</span>
                    <strong>{t('admin.detail.minutesShort', { value: formatNumber(Math.round(item.secondsBilled / 6) / 10, lang) })}</strong>
                  </li>
                ))}
              </ul>
            )}
          </div>

          {account.passes.length > 0 && (
            <div className="admin-stack">
              <h3>{t('admin.detail.passes')}</h3>
              <ul className="admin-breakdown">
                {account.passes.map((p) => (
                  <li key={p.id}>
                    <span>{formatDate(p.purchasedAt, lang)} → {formatDate(p.expiresAt, lang)}{p.refunded ? ` · ${t('admin.detail.refunded')}` : ''}</span>
                    <strong>{t('admin.accounts.minutesValue', { used: p.minutesUsed, allowance: p.minutesTotal })}</strong>
                  </li>
                ))}
              </ul>
            </div>
          )}

          <p className="admin-muted">{t('admin.detail.invoicesNote')}</p>

          <AccountActions key={account.id} account={account} onUnauthorized={onUnauthorized} onChanged={changed} />
        </div>
      )}
    </aside>
  )
}

export default function Accounts({ onUnauthorized }) {
  const { t, i18n } = useTranslation()
  const lang = i18n.language
  const [filters, setFilters] = useState({ q: '', plan: '', status: '' })
  const [search, setSearch] = useState('')
  const [page, setPage] = useState(1)
  const [data, setData] = useState(null)
  const [selected, setSelected] = useState(null)
  const { error, run } = useAdminAction(onUnauthorized)

  const load = useCallback(async () => {
    const result = await run(() => adminFetch('GET', `/accounts${query({ ...filters, page })}`))
    if (result) setData(result)
  }, [filters, page, run])

  useEffect(() => { load() }, [load])

  // Search as you type, after a short pause.
  useEffect(() => {
    const id = window.setTimeout(() => {
      setFilters((current) => (current.q === search.trim() ? current : { ...current, q: search.trim() }))
      setPage(1)
    }, 300)
    return () => window.clearTimeout(id)
  }, [search])

  function setFilter(name, value) {
    setFilters((current) => ({ ...current, [name]: value }))
    setPage(1)
  }

  return (
    <div className={`admin-accounts${selected ? ' has-detail' : ''}`} data-testid="admin-accounts">
      <div className="admin-stack admin-accounts-main">
        <div className="admin-section-head">
          <h2>{t('admin.tabs.accounts')}</h2>
          {data && <span className="admin-muted">{t('admin.accounts.total', { count: data.total })}</span>}
        </div>
        <div className="admin-filters">
          <label className="field admin-filter-search">
            <span className="field-label">{t('admin.accounts.search')}</span>
            <input
              type="search"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder={t('admin.accounts.searchPlaceholder')}
              data-testid="admin-accounts-search"
            />
          </label>
          <label className="field">
            <span className="field-label">{t('admin.accounts.plan')}</span>
            <select value={filters.plan} onChange={(e) => setFilter('plan', e.target.value)} data-testid="admin-accounts-plan">
              <option value="">{t('admin.accounts.any')}</option>
              {PLAN_FILTERS.map((plan) => <option key={plan} value={plan}>{t(`admin.plans.${plan}`)}</option>)}
            </select>
          </label>
          <label className="field">
            <span className="field-label">{t('admin.accounts.status')}</span>
            <select value={filters.status} onChange={(e) => setFilter('status', e.target.value)} data-testid="admin-accounts-status">
              <option value="">{t('admin.accounts.any')}</option>
              {STATUS_FILTERS.map((status) => <option key={status} value={status}>{t(`admin.statuses.${status}`)}</option>)}
            </select>
          </label>
        </div>
        <StatusLine error={error} />
        {data && data.items.length === 0 && <p className="admin-muted">{t('admin.accounts.empty')}</p>}
        {data && data.items.length > 0 && (
          <div className="admin-table-wrap" data-testid="admin-accounts-table">
            <table className="admin-table">
              <thead>
                <tr>
                  <th>{t('admin.accounts.email')}</th>
                  <th>{t('admin.accounts.plan')}</th>
                  <th>{t('admin.accounts.status')}</th>
                  <th>{t('admin.accounts.minutes')}</th>
                  <th>{t('admin.accounts.periodEnd')}</th>
                  <th>{t('admin.accounts.trial')}</th>
                  <th>{t('admin.accounts.nonprofit')}</th>
                  <th>{t('admin.accounts.created')}</th>
                </tr>
              </thead>
              <tbody>
                {data.items.map((row) => (
                  <tr
                    key={row.id}
                    className={selected === row.id ? 'selected' : ''}
                    onClick={() => setSelected(row.id)}
                    data-testid="admin-account-row"
                  >
                    <td>
                      <button
                        type="button"
                        className="admin-link"
                        onClick={(event) => { event.stopPropagation(); setSelected(row.id) }}
                      >
                        {row.email}
                      </button>
                      {!row.verified && <span className="admin-badge muted">{t('admin.accounts.unverified')}</span>}
                    </td>
                    <td><PlanBadge plan={row.planId} /></td>
                    <td><StatusBadge status={row.status} /></td>
                    <td><Minutes used={row.minutesUsed} allowance={row.allowanceMinutes} /></td>
                    <td className="admin-nowrap">{formatDate(row.currentPeriodEnd, lang)}</td>
                    <td className="admin-nowrap">{row.trialMinutesLeft === null ? '–' : formatNumber(row.trialMinutesLeft, lang)}</td>
                    <td>{row.nonprofitStatus === 'none' ? '–' : t(`admin.nonprofitStatuses.${row.nonprofitStatus}`, { defaultValue: row.nonprofitStatus })}</td>
                    <td className="admin-nowrap">{formatDate(row.createdAt, lang)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {data && data.pages > 1 && (
          <div className="admin-pager">
            <button type="button" className="btn sm" disabled={data.page <= 1} onClick={() => setPage(data.page - 1)}>
              {t('admin.accounts.prev')}
            </button>
            <span className="admin-muted">{t('admin.accounts.page', { page: data.page, pages: data.pages })}</span>
            <button type="button" className="btn sm" disabled={data.page >= data.pages} onClick={() => setPage(data.page + 1)}>
              {t('admin.accounts.next')}
            </button>
          </div>
        )}
      </div>
      {selected && (
        <AccountDetail
          hostId={selected}
          onClose={() => setSelected(null)}
          onUnauthorized={onUnauthorized}
          onChanged={load}
        />
      )}
    </div>
  )
}
