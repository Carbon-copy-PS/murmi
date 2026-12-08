import { useTranslation } from 'react-i18next'
import './back-link.css'

// Goes back to the previous Murmi page; falls back to `fallback` when the page
// was opened directly (new tab, bookmark, link from an email).
export default function BackLink({ fallback = '/pricing' }) {
  const { t } = useTranslation()

  function onClick(event) {
    let sameOrigin = false
    try {
      sameOrigin = Boolean(document.referrer) && new URL(document.referrer).origin === window.location.origin
    } catch {
      sameOrigin = false
    }
    if (sameOrigin && window.history.length > 1) {
      event.preventDefault()
      window.history.back()
    }
  }

  return (
    <a className="programme-back" href={fallback} onClick={onClick} data-testid="back-link">
      <span aria-hidden="true">←</span> {t('common.back')}
    </a>
  )
}
