import { useEffect } from 'react'
import { useTranslation } from 'react-i18next'
import { formatTimeLeft } from './billing-ui'
import './billing.css'

/**
 * Low-time notice before a session or the first recording starts. It never blocks:
 * "Continue anyway" goes on (voting always works), "Upgrade" opens the plans.
 * `modal` renders it as a dialog (room); otherwise inline (create form).
 */
export default function PreStartWarning({ minutesLeft, aiAvailable = true, modal = false, busy = false, onContinue, onUpgrade, onClose }) {
  const { t } = useTranslation()
  const none = !aiAvailable || Number(minutesLeft || 0) <= 0

  useEffect(() => {
    if (!modal || !onClose) return undefined
    const onKey = (e) => e.key === 'Escape' && onClose()
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [modal, onClose])

  const body = (
    <>
      <h3 className={modal ? 'modal-title' : 'prestart-title'} id="prestart-title">
        {none ? t('billing.prestart.titleNone') : t('billing.prestart.title')}
      </h3>
      <p className={modal ? 'modal-sub' : 'prestart-text'}>
        {none
          ? t('billing.prestart.none')
          : t('billing.prestart.low', { left: formatTimeLeft(minutesLeft, t) })}
      </p>
      <div className="prestart-actions">
        <button type="button" className="btn" onClick={onContinue} disabled={busy} data-testid="prestart-continue">
          {t('billing.prestart.continue')}
        </button>
        <button type="button" className="btn primary" onClick={onUpgrade} disabled={busy} data-testid="prestart-upgrade">
          {t('billing.upgrade.cta')}
        </button>
      </div>
    </>
  )

  if (!modal) {
    return <div className="prestart" role="status" data-testid="prestart-warning">{body}</div>
  }
  return (
    <div className="modal-backdrop" onClick={onClose} data-testid="prestart-backdrop">
      <div
        className="modal prestart-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="prestart-title"
        onClick={(e) => e.stopPropagation()}
        data-testid="prestart-warning"
      >
        {body}
      </div>
    </div>
  )
}
