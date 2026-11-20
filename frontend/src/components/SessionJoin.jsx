import { useState, useEffect } from 'react'
import { useTranslation } from 'react-i18next'
import { APP_NAME } from '../constants/app'
import { LANGUAGE_SHOWCASE } from '../constants/languages'
import { getSavedName, saveName } from '../identity'
import ProductScreensCarousel from './product-screens-carousel'

function MurmiMark({ className = 'ls-brand-mark' }) {
  return (
    <img
      className={className}
      src="/favicon.svg"
      alt=""
      width={32}
      height={32}
      decoding="async"
    />
  )
}

function scrollToSection(event, id) {
  event.preventDefault()
  const el = document.getElementById(id)
  if (!el) return
  const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches
  el.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'start' })
  if (window.history?.replaceState) {
    window.history.replaceState(null, '', `#${id}`)
  }
}

function LanguageShowcase() {
  return (
    <section className="ls-lang-showcase" data-testid="language-showcase">
      <div className="ls-lang-showcase-head">
        <span className="ls-kicker">Languages</span>
        <h2 className="ls-h2">Built for Europe — and beyond</h2>
        <p className="ls-lead compact">
          Every EU official language, plus Chinese. Participants choose their spoken language; the conversation stays with them.
        </p>
      </div>
      <div className="ls-lang-grid">
        {LANGUAGE_SHOWCASE.map((lang) => (
          <span key={lang.code} className="ls-lang-chip" title={lang.label} data-testid={`lang-chip-${lang.code}`}>
            <span className="ls-lang-flag" aria-hidden="true">{lang.flag}</span>
            <span className="ls-lang-name">{lang.native}</span>
          </span>
        ))}
      </div>
    </section>
  )
}

const Req = () => <span className="req" aria-hidden="true">*</span>

function HostChevron() {
  return (
    <span className="ls-btn-chevron" aria-hidden="true">
      <svg viewBox="0 0 24 24" width="14" height="14">
        <path d="M9 6l6 6-6 6" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" />
      </svg>
    </span>
  )
}

const STEPS = [
  {
    num: '01',
    title: 'Host a session',
    text: 'Pick a plan, share a code, and invite the group. People joining with the code do not need an account.',
  },
  {
    num: '02',
    title: 'Speak & participate',
    text: 'As people contribute, Murmi turns the discussion into clear claims everyone can engage with.',
  },
  {
    num: '03',
    title: 'Vote together',
    text: 'Everyone can react to claims anonymously, in real time — so quieter voices count too.',
  },
  {
    num: '04',
    title: 'Decide with clarity',
    text: 'From messy talk to shared understanding — structure better conversations and move toward decisions.',
  },
]

const FEATURES = [
  {
    icon: '◎',
    title: 'Focus the discussion',
    text: 'Keeps the group on claims that matter, so workshops and meetings move toward decisions instead of drift.',
  },
  {
    icon: '◇',
    title: 'Include overlooked voices',
    text: 'Brings quieter themes and perspectives into the decision, so the whole group can weigh in fairly.',
  },
  {
    icon: '☰',
    title: 'Fair, anonymous voting',
    text: 'Opinion clusters and vote patterns show where people align or diverge — without singling anyone out.',
  },
  {
    icon: '◌',
    title: 'Multilingual',
    text: 'All 24 EU official languages plus Chinese — or auto-detect. Each participant picks their own.',
  },
  {
    icon: '✦',
    title: 'AI common ground',
    text: 'A mediator that drafts a shared statement bridging opposing clusters, inspired by Pol.is and the Habermas Machine.',
  },
  {
    icon: '▦',
    title: 'Opinion map',
    text: 'A live map groups people by how they vote, so the shape of disagreement becomes something you can work with.',
  },
]

export default function SessionJoin({ onJoin }) {
  const { t } = useTranslation()
  const [mode, setMode] = useState(null)
  const [name, setName] = useState(getSavedName)
  const [code, setCode] = useState('')
  const [errors, setErrors] = useState({})
  const [loading, setLoading] = useState(false)
  const [authMode, setAuthMode] = useState('signup')
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)

  useEffect(() => {
    const params = new URLSearchParams(window.location.search)
    const shared = params.get('code')
    if (shared) {
      setCode(shared.trim().toUpperCase().replace(/[^A-Z0-9]/g, '').slice(0, 6))
      setMode('join')
      return
    }
    if (params.get('host') === '1') setMode('host')
  }, [])

  useEffect(() => {
    if (!mode) return undefined
    const prev = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    function syncViewport() {
      const height = window.visualViewport?.height || window.innerHeight
      document.documentElement.style.setProperty('--vvh', `${height}px`)
    }
    function onFocusIn(e) {
      const target = e.target
      if (!(target instanceof HTMLElement)) return
      if (!target.closest('.auth-modal')) return
      requestAnimationFrame(() => {
        target.scrollIntoView({ block: 'center', inline: 'nearest' })
      })
    }
    syncViewport()
    window.visualViewport?.addEventListener('resize', syncViewport)
    window.visualViewport?.addEventListener('scroll', syncViewport)
    window.addEventListener('resize', syncViewport)
    document.addEventListener('focusin', onFocusIn)
    return () => {
      document.body.style.overflow = prev
      document.documentElement.style.removeProperty('--vvh')
      window.visualViewport?.removeEventListener('resize', syncViewport)
      window.visualViewport?.removeEventListener('scroll', syncViewport)
      window.removeEventListener('resize', syncViewport)
      document.removeEventListener('focusin', onFocusIn)
    }
  }, [mode])

  const clearError = (key) =>
    setErrors((prev) => (prev[key] ? { ...prev, [key]: undefined } : prev))

  const validateName = () => {
    const value = name.trim()
    if (!value) return 'Please enter your name'
    if (value.length < 2) return 'Name is too short'
    return ''
  }

  const validateCode = () => {
    const value = code.trim()
    if (!value) return 'Enter the session code'
    if (value.length !== 6) return 'Code must be 6 characters'
    return ''
  }

  const joinPayload = (sessionId) => {
    saveName(name.trim())
    return {
      sessionId,
      userName: name.trim(),
      userLanguage: null,
      wantsHost: false,
    }
  }

  const switchMode = (next) => {
    setMode(next)
    setErrors({})
  }

  const closeModal = () => switchMode(null)

  async function openHost() {
    setErrors({})
    try {
      const res = await fetch('/api/auth/me')
      const data = await res.json()
      if (data?.authenticated) {
        window.location.assign('/dashboard')
        return
      }
    } catch {
      /* show the sign-in form */
    }
    setMode('host')
  }

  async function handleAuth(event) {
    event.preventDefault()
    setErrors({})
    setLoading(true)
    try {
      const res = await fetch(authMode === 'login' ? '/api/auth/login' : '/api/auth/signup', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email, password }),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        setErrors({ form: t(`plans.errors.${data.detail?.code || 'auth_failed'}`) })
        return
      }
      window.location.assign('/dashboard')
    } catch {
      setErrors({ form: t('plans.errors.network') })
    } finally {
      setLoading(false)
    }
  }

  async function handleJoin() {
    const nextErrors = {}
    const codeError = validateCode()
    const nameError = validateName()
    if (codeError) nextErrors.code = codeError
    if (nameError) nextErrors.name = nameError
    if (Object.keys(nextErrors).length) return setErrors(nextErrors)
    setErrors({})
    setLoading(true)
    try {
      const res = await fetch(`/api/sessions/${code.trim().toUpperCase()}`)
      if (!res.ok) return setErrors({ code: 'No session found with that code' })
      onJoin(joinPayload(code.trim().toUpperCase()))
    } catch {
      setErrors({ form: 'Could not reach the server. Try again.' })
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="ls murmi-land" data-testid="landing">
      <div className="ls-topfold">
        <nav className="ls-nav">
          <a className="ls-brand" href="#top" onClick={(e) => scrollToSection(e, 'top')}>
            <MurmiMark />
            <span className="ls-brand-name">{APP_NAME}</span>
          </a>
          <div className="ls-nav-center">
            <a className="ls-nav-link" href="#how" onClick={(e) => scrollToSection(e, 'how')}>How it works</a>
            <a className="ls-nav-link" href="#in-action" onClick={(e) => scrollToSection(e, 'in-action')}>In action</a>
            <a className="ls-nav-link" href="#features" onClick={(e) => scrollToSection(e, 'features')}>Why Murmi</a>
            <a className="ls-nav-link" href="#together" onClick={(e) => scrollToSection(e, 'together')}>Use cases</a>
            <a className="ls-nav-link" href="/about">About</a>
          </div>
          <div className="ls-nav-actions">
            <a className="ls-nav-link ls-nav-about-compact" href="/about">About</a>
            <button type="button" className="ls-btn nav-join" onClick={() => switchMode('join')} data-testid="nav-join">
              Join
            </button>
            <button type="button" className="ls-btn nav-host" onClick={openHost} data-testid="nav-host">
              <span>Host a session</span>
              <span className="ls-nav-host-arrow" aria-hidden="true">
                <svg viewBox="0 0 24 24" width="12" height="12">
                  <path d="M9 6l6 6-6 6" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" />
                </svg>
              </span>
            </button>
          </div>
        </nav>

        <header className="ls-hero" id="top">
          <div className="ls-hero-scrim" aria-hidden="true" />
          <div className="ls-hero-copy">
            <p className="ls-hero-brand">{APP_NAME}</p>
            <h1 className="ls-h1">
              Better group<br />
              decisions at the speed<br />
              of conversation.
            </h1>
            <p className="ls-hero-lead">
              Spin up a session, invite the room, and move from messy talk to shared understanding.
            </p>
            <div className="ls-cta-row">
              <button type="button" className="ls-btn host-pill lg" onClick={openHost} data-testid="hero-host">
                <span>Host a Session</span>
                <HostChevron />
              </button>
              <button type="button" className="ls-btn ghost" onClick={() => switchMode('join')} data-testid="hero-join">
                Join with a code
              </button>
            </div>
          </div>
          <div className="ls-hero-visual" aria-hidden="true">
            <img
              className="ls-hero-art"
              src="/brand/hero-gathering.jpg"
              alt=""
              width={1920}
              height={1080}
            />
          </div>
        </header>
      </div>

      <div className="ls-sheet">
      <section className="ls-section ls-section-split" id="how">
        <div className="ls-section-media">
          <img src="/brand/section-together.jpg" alt="" width={1672} height={941} />
        </div>
        <div className="ls-section-copy">
          <span className="ls-kicker">How it works</span>
          <h2 className="ls-h2">From messy talks to shared understanding.</h2>
          <p className="ls-lead compact">Groups go beyond opinions to decisions they can stand behind together.</p>
          <div className="ls-steps">
            {STEPS.map((s) => (
              <article className="ls-step" key={s.num}>
                <div className="ls-step-top">
                  <span className="ls-step-num">{s.num}</span>
                </div>
                <h3 className="ls-step-title">{s.title}</h3>
                <p className="ls-step-text">{s.text}</p>
              </article>
            ))}
          </div>
        </div>
      </section>

      <ProductScreensCarousel />

      <section className="ls-section" id="features">
        <div className="ls-section-head">
          <span className="ls-kicker">Why {APP_NAME}?</span>
          <h2 className="ls-h2">Think better together</h2>
          <p className="ls-lead compact">
            {APP_NAME} doesn&apos;t replace people. It helps everyone join the decision and reach shared understanding.
          </p>
        </div>
        <div className="ls-features">
          {FEATURES.map((f) => (
            <article className="ls-feature" key={f.title}>
              <span className="ls-feature-icon" aria-hidden="true">{f.icon}</span>
              <h3 className="ls-feature-title">{f.title}</h3>
              <p className="ls-feature-text">{f.text}</p>
            </article>
          ))}
        </div>
      </section>

      <section className="ls-section ls-audiences" id="together">
        <div className="ls-section-head">
          <span className="ls-kicker">Who it&apos;s for</span>
          <h2 className="ls-h2">Built for groups that decide together</h2>
        </div>
        <div className="ls-audience-grid">
          <article className="ls-audience">
            <h3>Teams & Workshops</h3>
            <p>Make meetings more productive and decisions stronger.</p>
          </article>
          <article className="ls-audience">
            <h3>Public Civic Engagement</h3>
            <p>Involve more people, more fairly, with greater transparency.</p>
          </article>
          <article className="ls-audience">
            <h3>Organizations & Leaders</h3>
            <p>Understand your stakeholders and lead with confidence.</p>
          </article>
        </div>
      </section>

      <LanguageShowcase />
      </div>

      <section className="ls-final">
        <div className="ls-final-bg" aria-hidden="true">
          <img src="/brand/cta-invite.jpg" alt="" width={2172} height={724} />
        </div>
        <div className="ls-final-scrim" aria-hidden="true" />
        <div className="ls-final-inner">
          <h2 className="ls-h2">Ready to think better together?</h2>
          <p className="ls-lead">Host a session with a plan. Anyone with the code can join.</p>
          <div className="ls-cta-row center">
            <button type="button" className="ls-btn host-pill lg" onClick={openHost} data-testid="final-host">
              <span>Host a session</span>
              <HostChevron />
            </button>
            <button type="button" className="ls-btn join lg" onClick={() => switchMode('join')} data-testid="final-join">
              Join with a code
            </button>
          </div>
        </div>
      </section>

      <footer className="ls-footer">
        <div className="ls-footer-brand">
          <a className="ls-brand" href="#top" onClick={(e) => scrollToSection(e, 'top')}>
            <MurmiMark />
            <span className="ls-brand-name">{APP_NAME}</span>
          </a>
          <span className="ls-foot-note">
            Born in the Swiss Alps — built with collective intelligence.
          </span>
        </div>
        <nav className="ls-footer-nav" aria-label="Footer">
          <a className="ls-footer-link" href="#how" onClick={(e) => scrollToSection(e, 'how')}>How it works</a>
          <a className="ls-footer-link" href="#in-action" onClick={(e) => scrollToSection(e, 'in-action')}>In action</a>
          <a className="ls-footer-link" href="#features" onClick={(e) => scrollToSection(e, 'features')}>Why Murmi</a>
          <a className="ls-footer-link" href="#together" onClick={(e) => scrollToSection(e, 'together')}>Use cases</a>
          <a className="ls-footer-link" href="/about">About</a>
          <a className="ls-footer-link" href="/privacy-policy">Privacy Policy</a>
          <a className="ls-footer-link" href="/terms-and-conditions">Terms of Service</a>
        </nav>
      </footer>

      {(mode === 'join' || mode === 'host') && (
        <div className="modal-backdrop" onClick={closeModal} data-testid="auth-modal">
          <div
            className={`modal auth-modal gate ${mode === 'host' ? 'host' : 'join'}`}
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-modal="true"
            aria-labelledby="auth-modal-title"
          >
            <div className="gate-aurora" aria-hidden="true" />
            <span className="gate-handle" aria-hidden="true" />

            <div className="gate-top">
              <div className="gate-switch" role="tablist" aria-label="Session mode">
                <span className="gate-thumb" aria-hidden="true" />
                <button
                  type="button"
                  role="tab"
                  aria-selected={mode === 'host'}
                  className={`auth-modal-tab${mode === 'host' ? ' active' : ''}`}
                  onClick={() => switchMode('host')}
                  data-testid="auth-tab-host"
                >
                  Host
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={mode === 'join'}
                  className={`auth-modal-tab${mode === 'join' ? ' active' : ''}`}
                  onClick={() => switchMode('join')}
                  data-testid="auth-tab-join"
                >
                  Join
                </button>
              </div>
              <button type="button" className="auth-modal-close" onClick={closeModal} aria-label="Close" data-testid="modal-close">
                <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">
                  <path d="M6 6l12 12M18 6L6 18" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
                </svg>
              </button>
            </div>

            <div className="auth-modal-body">
              <header className="gate-head">
                <h2 id="auth-modal-title" className="auth-modal-title">
                  {mode === 'host' ? 'Host a session' : 'Join a session'}
                </h2>
                <p className="auth-modal-lead">
                  {mode === 'host'
                    ? t('plans.authLead')
                    : 'Enter the 6-character code from your host to jump in.'}
                </p>
              </header>

            {mode === 'host' && (
              <form className="auth-form" data-testid="host-auth-form" noValidate onSubmit={handleAuth}>
                <div className="auth-form-fields">
                  <div className="auth-mode-switch" role="tablist" aria-label={t('plans.account')}>
                    <button
                      type="button"
                      className={authMode === 'signup' ? 'on' : ''}
                      onClick={() => { setAuthMode('signup'); setErrors({}) }}
                      data-testid="host-signup-tab"
                    >
                      {t('plans.signup')}
                    </button>
                    <button
                      type="button"
                      className={authMode === 'login' ? 'on' : ''}
                      onClick={() => { setAuthMode('login'); setErrors({}) }}
                      data-testid="host-login-tab"
                    >
                      {t('plans.login')}
                    </button>
                  </div>
                  <label className="field">
                    <span className="field-label">{t('plans.email')}</span>
                    <input
                      type="email"
                      value={email}
                      onChange={(e) => setEmail(e.target.value)}
                      autoComplete="email"
                      required
                      data-testid="host-email"
                    />
                  </label>
                  <div className="field">
                    <label className="field-label" htmlFor="host-password">{t('plans.password')}</label>
                    <span className="auth-password">
                      <input
                        id="host-password"
                        type={showPassword ? 'text' : 'password'}
                        value={password}
                        onChange={(e) => setPassword(e.target.value)}
                        autoComplete={authMode === 'login' ? 'current-password' : 'new-password'}
                        minLength={8}
                        required
                        data-testid="host-password"
                      />
                      <button
                        type="button"
                        className="auth-password-toggle"
                        onClick={() => setShowPassword((open) => !open)}
                        aria-label={showPassword ? t('plans.hidePassword') : t('plans.showPassword')}
                        aria-pressed={showPassword}
                        data-testid="host-password-toggle"
                      >
                        {showPassword ? (
                          <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true">
                            <path d="M3 3l18 18M10.6 10.7a2 2 0 002.8 2.8" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
                            <path d="M9.9 5.2A10.7 10.7 0 0112 5c5 0 9.3 3.1 11 7a11.8 11.8 0 01-4.2 5.1M6.1 6.7A11.6 11.6 0 001 12c1.7 3.9 6 7 11 7 1.3 0 2.5-.2 3.6-.6" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
                          </svg>
                        ) : (
                          <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true">
                            <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z" fill="none" stroke="currentColor" strokeWidth="1.8" />
                            <circle cx="12" cy="12" r="3" fill="none" stroke="currentColor" strokeWidth="1.8" />
                          </svg>
                        )}
                      </button>
                    </span>
                  </div>
                  {errors.form && <p className="auth-form-error" data-testid="form-error">{errors.form}</p>}
                </div>
                <div className="auth-form-footer">
                  <button type="submit" className="btn primary auth-submit" disabled={loading} data-testid="host-auth-submit">
                    {loading ? t('plans.working') : (authMode === 'login' ? t('plans.login') : t('plans.signup'))}
                  </button>
                </div>
              </form>
            )}

            {mode === 'join' && (
              <form
                className="auth-form"
                data-testid="join-form"
                noValidate
                onSubmit={(e) => {
                  e.preventDefault()
                  handleJoin()
                }}
              >
                <div className="auth-form-fields">
                <label className="field auth-code-field">
                  <span className="field-label">Session code <Req /></span>
                  <input
                    type="text"
                    value={code}
                    onChange={(e) => {
                      setCode(e.target.value.toUpperCase().replace(/[^A-Z0-9]/g, ''))
                      clearError('code')
                    }}
                    placeholder="ABC123"
                    maxLength={6}
                    autoFocus
                    autoComplete="off"
                    inputMode="text"
                    aria-invalid={!!errors.code}
                    className={`auth-code-input${errors.code ? ' invalid' : ''}`}
                    data-testid="join-code"
                  />
                  {errors.code && <span className="field-error" data-testid="error-code">{errors.code}</span>}
                </label>

                <label className="field">
                  <span className="field-label">Your name <Req /></span>
                  <input
                    type="text"
                    value={name}
                    onChange={(e) => { setName(e.target.value); clearError('name') }}
                    placeholder="e.g. Alex"
                    aria-invalid={!!errors.name}
                    className={errors.name ? 'invalid' : ''}
                    data-testid="join-name"
                  />
                  {errors.name && <span className="field-error" data-testid="error-name">{errors.name}</span>}
                </label>
                {errors.form && <p className="auth-form-error" data-testid="form-error">{errors.form}</p>}
                </div>
                <div className="auth-form-footer">
                  <button type="submit" className="btn primary auth-submit" disabled={loading} data-testid="join-submit">
                    {loading ? 'Joining…' : 'Join session'}
                  </button>
                </div>
              </form>
            )}
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
