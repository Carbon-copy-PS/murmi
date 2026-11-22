import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import ComingSoon from './ComingSoon'
import { COMING_SOON_ROWS, formatDuration, retentionLabel } from './pricing-format'

const all = () => true

// Every row of the brief's feature and model-choice tables, read from /api/plans features.
const GROUPS = [
  {
    id: 'core',
    rows: [
      { id: 'discussionTime', value: (plan, t) => discussionTime(plan, t) },
      { id: 'participants', value: (plan, t) => t('pricing.compare.values.unlimited') },
      { id: 'captions', value: all },
      { id: 'opinionGroups', value: all },
      { id: 'uiLanguages', value: all },
      { id: 'customCg', value: (plan) => plan.features.customCgInstructions },
      { id: 'retention', value: (plan, t) => retentionLabel(plan, t) },
      { id: 'history', value: all },
    ],
  },
  {
    id: 'hosting',
    rows: [
      { id: 'pdfExport', value: (plan) => plan.features.pdfExport },
      { id: 'dataExport', value: (plan) => plan.features.dataExport },
      { id: 'presenter', value: (plan) => plan.features.presenterMode },
      { id: 'cohosts', value: (plan) => plan.features.cohosts },
      { id: 'review', value: (plan) => plan.features.facilitatorReview },
      { id: 'templates', value: (plan) => plan.features.templates },
      { id: 'branding', value: (plan, t) => t(`pricing.compare.values.branding_${plan.features.branding}`) },
    ],
  },
  {
    id: 'teams',
    rows: [
      { id: 'workspace', value: (plan) => plan.features.teamWorkspace },
      { id: 'parallelRooms', value: (plan) => plan.features.parallelRooms },
      { id: 'workshop', value: (plan) => plan.features.workshopStructure },
      { id: 'research', value: (plan) => plan.features.researchExport && plan.features.auditLog },
      { id: 'invoice', value: (plan) => plan.features.invoiceBilling },
      { id: 'support', value: (plan) => plan.features.prioritySupport },
    ],
  },
  {
    id: 'analysis',
    rows: [
      { id: 'standard', value: all },
      { id: 'enhanced', value: (plan) => plan.features.enhancedAnalysis },
      { id: 'transcription', value: (plan) => plan.features.transcriptionModelChoice },
      { id: 'byok', value: (plan) => plan.features.byok },
    ],
  },
]

function discussionTime(plan, t) {
  const amount = formatDuration(plan.allowanceMinutes, t)
  return plan.billing === 'free'
    ? t('pricing.compare.values.once', { amount })
    : t('pricing.compare.values.perMonth', { amount })
}

function Cell({ value, t }) {
  if (value === true) {
    return (
      <span className="pc-yes">
        <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
          <path d="M3.5 8.5l3 3 6-7" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
        </svg>
        <span className="sr-only">{t('pricing.compare.included')}</span>
      </span>
    )
  }
  if (!value) {
    return (
      <span className="pc-no">
        <span aria-hidden="true">–</span>
        <span className="sr-only">{t('pricing.compare.notIncluded')}</span>
      </span>
    )
  }
  return <span className="pc-text">{value}</span>
}

export default function ComparisonTable({ plans }) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)

  return (
    <section className="pricing-compare" aria-labelledby="pricing-compare-title" data-testid="pricing-compare">
      <div className="pricing-section-head">
        <h2 id="pricing-compare-title" className="pricing-h2">{t('pricing.compare.title')}</h2>
        <button
          type="button"
          className="pricing-toggle-btn"
          aria-expanded={open}
          aria-controls="pricing-compare-table"
          onClick={() => setOpen((value) => !value)}
          data-testid="pricing-compare-toggle"
        >
          {open ? t('pricing.compare.hide') : t('pricing.compare.show')}
          <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" className={open ? 'is-open' : ''}>
            <path d="M4 6l4 4 4-4" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
          </svg>
        </button>
      </div>
      {open && (
        <div className="pc-scroll" id="pricing-compare-table" data-testid="pricing-compare-table">
          <table className="pc-table">
            <thead>
              <tr>
                <th scope="col" className="pc-feature">
                  <span className="sr-only">{t('pricing.compare.feature')}</span>
                </th>
                {plans.map((plan) => (
                  <th scope="col" key={plan.id}>{t(`pricing.plans.${plan.id}.name`)}</th>
                ))}
              </tr>
            </thead>
            {GROUPS.map((group) => (
              <tbody key={group.id}>
                <tr className="pc-group">
                  <th scope="colgroup" colSpan={plans.length + 1}>{t(`pricing.compare.groups.${group.id}`)}</th>
                </tr>
                {group.rows.map((row) => (
                  <tr key={row.id} data-testid={`pc-row-${row.id}`}>
                    <th scope="row" className="pc-feature">
                      {t(`pricing.compare.rows.${row.id}`)}
                      {COMING_SOON_ROWS.has(row.id) && <ComingSoon />}
                    </th>
                    {plans.map((plan) => (
                      <td key={plan.id}>
                        <Cell value={row.value(plan, t)} t={t} />
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            ))}
          </table>
        </div>
      )}
    </section>
  )
}
