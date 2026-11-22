import { useTranslation } from 'react-i18next'
import ComingSoon from './ComingSoon'
import { COMING_SOON_FAQ } from './pricing-format'

const QUESTIONS = ['time', 'enhanced', 'parallel', 'cancel', 'participants', 'audio']

export default function PricingFaq({ dpaUrl }) {
  const { t } = useTranslation()
  return (
    <section className="pricing-faq" aria-labelledby="pricing-faq-title" data-testid="pricing-faq">
      <h2 id="pricing-faq-title" className="pricing-h2">{t('pricing.faq.title')}</h2>
      <div className="pf-list">
        {QUESTIONS.map((id) => (
          <details key={id} className="pf-item" data-testid={`pricing-faq-${id}`}>
            <summary>
              <span>
                {t(`pricing.faq.${id}.q`)}
                {COMING_SOON_FAQ.has(id) && <ComingSoon />}
              </span>
              <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
                <path d="M8 3.5v9M3.5 8h9" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
              </svg>
            </summary>
            <div className="pf-answer">
              {id === 'time' && <p className="pf-lead">{t('pricing.usageExplainer')}</p>}
              <p>{t(`pricing.faq.${id}.a`)}</p>
              {id === 'audio' && (
                <p>
                  <a href="/privacy-policy">{t('pricing.faq.audio.privacy')}</a>
                  {dpaUrl && (
                    <>
                      {' · '}
                      <a href={dpaUrl} target="_blank" rel="noreferrer" data-testid="pricing-dpa">{t('pricing.faq.audio.dpa')}</a>
                    </>
                  )}
                </p>
              )}
            </div>
          </details>
        ))}
      </div>
    </section>
  )
}
