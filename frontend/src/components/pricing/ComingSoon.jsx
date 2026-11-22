import { useTranslation } from 'react-i18next'

/** Small badge for advertised features that are not built yet. */
export default function ComingSoon() {
  const { t } = useTranslation()
  return <span className="pp-soon" data-testid="coming-soon">{t('pricing.comingSoon')}</span>
}
