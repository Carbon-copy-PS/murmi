import { useTranslation } from 'react-i18next'

export const PAGE_SIZES = [10, 25, 50, 100]

// Server-side pager: `data` is the endpoint's { total, page, pageSize, pages }.
export default function Pager({ data, onPage, onPageSize, testId }) {
  const { t } = useTranslation()
  if (!data || !data.total) return null
  const from = (data.page - 1) * data.pageSize + 1
  const to = Math.min(data.total, data.page * data.pageSize)
  return (
    <div className="admin-pager" data-testid={testId}>
      <span className="admin-muted admin-pager-range">
        {t('admin.pager.range', { from, to, total: data.total })}
      </span>
      <div className="admin-pager-controls">
        <label className="admin-pager-size">
          <span className="admin-muted">{t('admin.pager.perPage')}</span>
          <select value={data.pageSize} onChange={(event) => onPageSize(Number(event.target.value))}>
            {PAGE_SIZES.map((size) => <option key={size} value={size}>{size}</option>)}
          </select>
        </label>
        <button type="button" className="btn sm" disabled={data.page <= 1} onClick={() => onPage(data.page - 1)}>
          {t('admin.accounts.prev')}
        </button>
        <span className="admin-muted admin-nowrap">{t('admin.accounts.page', { page: data.page, pages: data.pages })}</span>
        <button type="button" className="btn sm" disabled={data.page >= data.pages} onClick={() => onPage(data.page + 1)}>
          {t('admin.accounts.next')}
        </button>
      </div>
    </div>
  )
}
