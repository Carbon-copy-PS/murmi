import { useTranslation } from 'react-i18next'
import { APP_NAME } from '../../constants/app'
import ThemeToggle from '../ThemeToggle'
import './pricing.css'

/** Light/dark-aware top bar for the pricing page and the organiser dashboard. */
export default function SiteHeader({ current, children }) {
  const { t } = useTranslation()
  const links = [
    { id: 'home', href: '/', label: t('nav.home') },
    { id: 'about', href: '/about', label: t('nav.about') },
    { id: 'pricing', href: '/pricing', label: t('nav.pricing') },
  ]
  return (
    <header className="site-header">
      <a className="site-brand" href="/">
        <img src="/favicon.svg" alt="" width={28} height={28} />
        <span>{APP_NAME}</span>
      </a>
      <nav className="site-nav" aria-label={t('nav.label')}>
        {links.map((link) => (
          <a
            key={link.id}
            href={link.href}
            className={`site-nav-link${current === link.id ? ' is-current' : ''}`}
            aria-current={current === link.id ? 'page' : undefined}
          >
            {link.label}
          </a>
        ))}
      </nav>
      <div className="site-actions">
        <ThemeToggle />
        {children ?? (
          <a className="site-cta" href="/?host=1" data-testid="site-host">
            {t('nav.host')}
          </a>
        )}
      </div>
    </header>
  )
}
