import { useTranslation } from 'react-i18next'
import { formatCountdown, formatTimeLeft } from './billing-ui'
import './billing.css'

/**
 * Non-modal billing notices for the billing owner only:
 * - `warn80`: quiet and dismissible, once per allowance period.
 * - `grace`: over the allowance while recording, with the local mm:ss countdown.
 * - `paused`: AI paused, voting and existing cards keep working.
 */
export default function HostBillingBanner({ kind, minutesLeft, graceSecondsLeft, onUpgrade, onDismiss }) {
  const { t } = useTranslation()
  if (!kind) return null

  if (kind === 'warn80') {
    return (
      <div className="billing-banner is-quiet" role="status" data-testid="billing-banner-warn80">
        <p className="billing-banner-text">
          {t('billing.banner.warn80', { left: formatTimeLeft(minutesLeft, t) })}
        </p>
        <div className="billing-banner-actions">
          <button type="button" className="billing-link" onClick={onUpgrade} data-testid="billing-banner-upgrade">
            {t('billing.upgrade.cta')}
          </button>
          <button
            type="button"
            className="billing-dismiss"
            onClick={onDismiss}
            aria-label={t('billing.banner.dismiss')}
            title={t('billing.banner.dismiss')}
            data-testid="billing-banner-dismiss"
          >
            <svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true">
              <path d="M6 6l12 12M18 6L6 18" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
            </svg>
          </button>
        </div>
      </div>
    )
  }

  if (kind === 'grace') {
    return (
      <div className="billing-banner is-grace" role="status" data-testid="billing-banner-grace">
        <p className="billing-banner-text">
          {t('billing.banner.grace')}
        </p>
        <div className="billing-banner-actions">
          <span className="billing-countdown" aria-label={t('billing.banner.graceLeft', { time: formatCountdown(graceSecondsLeft) })} data-testid="grace-countdown">
            {formatCountdown(graceSecondsLeft)}
          </span>
          <button type="button" className="billing-link" onClick={onUpgrade} data-testid="billing-banner-upgrade">
            {t('billing.upgrade.cta')}
          </button>
        </div>
      </div>
    )
  }

  return (
    <div className="billing-banner is-paused" role="status" data-testid="billing-banner-paused">
      <p className="billing-banner-text">{t('billing.banner.paused')}</p>
      <div className="billing-banner-actions">
        <button type="button" className="billing-link" onClick={onUpgrade} data-testid="billing-banner-upgrade">
          {t('billing.upgrade.cta')}
        </button>
      </div>
    </div>
  )
}
