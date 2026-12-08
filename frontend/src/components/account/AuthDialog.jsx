import { useEffect } from 'react'
import { useTranslation } from 'react-i18next'

/** The landing page's night-glass modal, without the Host/Join switch. */
export default function AuthDialog({ title, lead, onClose, children, testId = 'auth-dialog' }) {
  const { t } = useTranslation()

  useEffect(() => {
    const prev = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    const onKey = (event) => {
      if (event.key === 'Escape') onClose?.()
    }
    document.addEventListener('keydown', onKey)
    return () => {
      document.body.style.overflow = prev
      document.removeEventListener('keydown', onKey)
    }
  }, [onClose])

  return (
    // No backdrop-click close (keeps typed input); the close button and Escape close it.
    <div className="modal-backdrop" data-testid={testId}>
      <div
        className="modal auth-modal gate host"
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-labelledby="auth-dialog-title"
      >
        <div className="gate-aurora" aria-hidden="true" />
        <span className="gate-handle" aria-hidden="true" />
        <div className="gate-top gate-top-end">
          <button type="button" className="auth-modal-close" onClick={onClose} aria-label={t('common.close')}>
            <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">
              <path d="M6 6l12 12M18 6L6 18" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
            </svg>
          </button>
        </div>
        <div className="auth-modal-body">
          <header className="gate-head">
            <h2 id="auth-dialog-title" className="auth-modal-title">{title}</h2>
            {lead && <p className="auth-modal-lead">{lead}</p>}
          </header>
          {children}
        </div>
      </div>
    </div>
  )
}
