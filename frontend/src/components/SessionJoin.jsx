import { useState, useEffect } from 'react'
import { useTranslation } from 'react-i18next'
import { APP_NAME } from '../constants/app'
import { LANGUAGE_SHOWCASE } from '../constants/languages'
import { clearSession, getSavedName, saveName, saveSession } from '../identity'
import { fetchMe } from '../utils/billing-api'
import PreStartWarning from './billing/PreStartWarning'
import UpgradeDialog from './billing/UpgradeDialog'
import { LOW_TIME_MINUTES, formatDate, formatTimeLeft } from './billing/billing-ui'
import AuthForm, { CheckEmail } from './account/AuthForm'
import LanguageSelect from './language-select'
import ProductScreensCarousel from './product-screens-carousel'
import { apiUrl } from '../utils/api-origin'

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
  // Organiser account (/api/auth/me); null while the host flow is loading it.
  const [account, setAccount] = useState(null)
  const [authInitial, setAuthInitial] = useState('signup')
  const [language, setLanguage] = useState('en')
  const [topic, setTopic] = useState('')
  const [voteType, setVoteType] = useState('likert')
  // Billing on: which allowance funds the new session ('plan' or an Event Pass id).
  const [source, setSource] = useState('plan')
  const [lowTimeAck, setLowTimeAck] = useState(false)
  // A session created with little or no time: { payload, minutes, aiAvailable }.
  const [createdWarning, setCreatedWarning] = useState(null)
  const [upgradeOpen, setUpgradeOpen] = useState(false)

  useEffect(() => {
    const params = new URLSearchParams(window.location.search)
    const shared = params.get('code')
    if (shared) {
      setCode(shared.trim().toUpperCase().replace(/[^A-Z0-9]/g, '').slice(0, 6))
      setMode('join')
      return
    }
    if (params.get('host') === '1') {
      // From /verify (or a "Host a session" link elsewhere): open the host flow directly.
      if (params.get('verified') === '1') setAuthInitial('login')
      window.history?.replaceState?.(null, '', window.location.pathname)
      openHost()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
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

  const joinPayload = (sessionId, wantsHost = false) => {
    saveName(name.trim())
    return {
      sessionId,
      userName: name.trim(),
      userLanguage: wantsHost ? language : null,
      wantsHost,
    }
  }

  const switchMode = (next) => {
    setMode(next)
    setErrors({})
  }

  const closeModal = () => switchMode(null)

  // Always re-read the account, so confirming the email in another tab is picked up here.
  async function openHost() {
    setErrors({})
    setAccount(null)
    setLowTimeAck(false)
    setCreatedWarning(null)
    setMode('host')
    setAccount(await fetchMe())
  }

  const billingOn = account?.billingMode === 'on' && account?.authenticated
  const passes = billingOn ? account.passes || [] : []
  useEffect(() => {
    // Default to an Event Pass when the plan has little time left.
    const list = account?.passes || []
    if (!list.length) {
      setSource('plan')
      return
    }
    const best = [...list].sort((a, b) => b.minutesLeft - a.minutesLeft)[0]
    setSource(Number(account.minutesLeft || 0) < LOW_TIME_MINUTES ? best.id : 'plan')
  }, [account])
  const chosenPass = passes.find((p) => p.id === source) || null
  const sourceMinutes = chosenPass ? chosenPass.minutesLeft : Number(account?.minutesLeft || 0)
  const showLowTime = billingOn && account.emailVerified && !lowTimeAck && !createdWarning
    && sourceMinutes < LOW_TIME_MINUTES

  function hostView() {
    if (!account) return 'loading'
    if (account.billingMode !== 'on') return 'create'
    if (!account.authenticated) return 'auth'
    if (!account.emailVerified) return 'verify'
    return 'create'
  }

  async function handleCreate(acknowledged = false) {
    const nameError = validateName()
    if (nameError) return setErrors({ name: nameError })
    setErrors({})
    setLoading(true)
    try {
      const body = { topic: topic.trim() || null, voteType, language }
      if (chosenPass) body.usePassId = chosenPass.id
      const res = await fetch(apiUrl('/api/sessions'), {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      const data = await res.json().catch(() => ({}))
      if (res.status === 401) {
        setAccount({ authenticated: false, billingMode: 'on' })
        return
      }
      if (res.status === 403 && data.detail?.code === 'email_unverified') {
        setAccount(await fetchMe())
        return
      }
      if (!res.ok) throw new Error()
      const payload = joinPayload(data.sessionId, true)
      if (!lowTimeAck && !acknowledged && (data.shortTimeWarning || data.aiAvailable === false)) {
        // The organiser had not seen a warning yet: show it before entering the room.
        setCreatedWarning({ payload, minutes: data.remainingMinutes ?? 0, aiAvailable: data.aiAvailable !== false })
        return
      }
      onJoin(payload)
    } catch {
      setErrors({ form: 'Could not create session. Try again.' })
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
      const res = await fetch(apiUrl(`/api/sessions/${code.trim().toUpperCase()}`), { credentials: 'include' })
      if (!res.ok) return setErrors({ code: 'No session found with that code' })
      onJoin(joinPayload(code.trim().toUpperCase()))
    } catch {
      setErrors({ form: 'Could not reach the server. Try again.' })
    } finally {
      setLoading(false)
    }
  }

  const view = hostView()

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
            <a className="ls-nav-link" href="/pricing">{t('nav.pricing')}</a>
            <a className="ls-nav-link" href="/about">About</a>
          </div>
          <div className="ls-nav-actions">
            <a className="ls-nav-link ls-nav-about-compact" href="/pricing">{t('nav.pricing')}</a>
            <a className="ls-nav-link ls-nav-about-compact ls-nav-compact-about" href="/about">About</a>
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
            <p className="ls-hero-pricing" data-testid="hero-pricing-line">
              <a href="/pricing">{t('home.pricingLine')}</a>
            </p>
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
          <a className="ls-footer-link" href="/pricing">{t('nav.pricing')}</a>
          <a className="ls-footer-link" href="/about">About</a>
          <a className="ls-footer-link" href="/privacy-policy">Privacy Policy</a>
          <a className="ls-footer-link" href="/terms-and-conditions">Terms of Service</a>
        </nav>
      </footer>

      {(mode === 'join' || mode === 'host') && (
        // No backdrop-click close: a stray click would discard what the user typed.
        // The close button still closes it.
        <div className="modal-backdrop" data-testid="auth-modal">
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
                  onClick={openHost}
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
                  {mode === 'join'
                    ? 'Join a session'
                    : view === 'verify' ? t('auth.checkEmailTitle') : 'Host a session'}
                </h2>
                {view !== 'verify' && (
                  <p className="auth-modal-lead">
                    {mode === 'join' && 'Enter the 6-character code from your host to jump in.'}
                    {mode === 'host' && view === 'auth' && t('host.authLead')}
                    {mode === 'host' && (view === 'create' || view === 'loading') && t('host.createLead')}
                  </p>
                )}
              </header>

            {mode === 'host' && view === 'loading' && (
              <p className="ls-host-loading" role="status" data-testid="host-loading">{t('host.checking')}</p>
            )}

            {mode === 'host' && view === 'auth' && (
              <AuthForm initialMode={authInitial} onAuthenticated={setAccount} />
            )}

            {mode === 'host' && view === 'verify' && (
              <CheckEmail
                account={account}
                onVerified={setAccount}
                onSignedOut={() => setAccount({ authenticated: false, billingMode: 'on' })}
              />
            )}

            {mode === 'host' && view === 'create' && (
              <form
                className="auth-form"
                data-testid="create-form"
                noValidate
                onSubmit={(e) => {
                  e.preventDefault()
                  handleCreate(showLowTime)
                }}
              >
                <div className="auth-form-fields">
                <label className="field">
                  <span className="field-label">Your name <Req /></span>
                  <input
                    type="text"
                    value={name}
                    onChange={(e) => { setName(e.target.value); clearError('name') }}
                    placeholder="e.g. Alex"
                    autoFocus
                    aria-invalid={!!errors.name}
                    className={errors.name ? 'invalid' : ''}
                    data-testid="host-name"
                  />
                  {errors.name && <span className="field-error" data-testid="error-name">{errors.name}</span>}
                </label>

                <label className="field">
                  <span className="field-label">Topic <span className="field-optional">(optional)</span></span>
                  <input
                    type="text"
                    value={topic}
                    onChange={(e) => setTopic(e.target.value)}
                    placeholder="What is the group discussing?"
                    data-testid="host-topic"
                  />
                </label>

                <label className="field">
                  <span className="field-label">Spoken language</span>
                  <LanguageSelect value={language} onChange={setLanguage} data-testid="host-language" singleLine />
                </label>

                <div className="field">
                  <span className="field-label">Vote scale</span>
                  <div className="vote-type-seg auth-vote-type" role="group" aria-label="Vote scale">
                    <button
                      type="button"
                      className={`vote-type-opt ${voteType === 'binary' ? 'on' : ''}`}
                      onClick={() => setVoteType('binary')}
                      aria-pressed={voteType === 'binary'}
                      data-testid="create-vote-type-binary"
                    >
                      Agree / Disagree
                    </button>
                    <button
                      type="button"
                      className={`vote-type-opt ${voteType === 'likert' ? 'on' : ''}`}
                      onClick={() => setVoteType('likert')}
                      aria-pressed={voteType === 'likert'}
                      data-testid="create-vote-type-likert"
                    >
                      Likert (5-point)
                    </button>
                  </div>
                  <span className="field-hint">Locked once recording starts.</span>
                </div>

                {passes.length > 0 && (
                  <fieldset className="field create-source" data-testid="create-source">
                    <legend className="field-label">{t('billing.create.source')}</legend>
                    <label>
                      <input type="radio" name="source" checked={source === 'plan'} onChange={() => setSource('plan')} />
                      {t('billing.create.sourcePlan', { left: formatTimeLeft(account.minutesLeft, t) })}
                    </label>
                    {passes.map((p) => (
                      <label key={p.id}>
                        <input type="radio" name="source" checked={source === p.id} onChange={() => setSource(p.id)} />
                        {t('billing.create.sourcePass', {
                          left: formatTimeLeft(p.minutesLeft, t),
                          date: formatDate(p.expiresAt, 'en'),
                        })}
                      </label>
                    ))}
                  </fieldset>
                )}
                {showLowTime && (
                  <PreStartWarning
                    minutesLeft={sourceMinutes}
                    aiAvailable={sourceMinutes > 0}
                    busy={loading}
                    onContinue={() => {
                      setLowTimeAck(true)
                      handleCreate(true)
                    }}
                    onUpgrade={() => setUpgradeOpen(true)}
                  />
                )}
                {createdWarning && (
                  <PreStartWarning
                    minutesLeft={createdWarning.minutes}
                    aiAvailable={createdWarning.aiAvailable}
                    onContinue={() => onJoin(createdWarning.payload)}
                    onUpgrade={() => {
                      // Checkout returns to "/" and the saved session reopens this room.
                      saveSession(createdWarning.payload)
                      setUpgradeOpen(true)
                    }}
                  />
                )}
                {account?.authenticated && (
                  <p className="authf-hint" data-testid="host-signed-in">
                    {t('host.signedInAs', { email: account.email })}{' '}
                    <a href="/dashboard">{t('host.dashboard')}</a>
                  </p>
                )}
                {errors.form && <p className="auth-form-error" data-testid="form-error">{errors.form}</p>}
                </div>
                <div className="auth-form-footer">
                  <button type="submit" className="btn primary auth-submit" disabled={loading || Boolean(createdWarning)} data-testid="create-submit">
                    {loading ? 'Creating…' : 'Create session'}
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
      {upgradeOpen && billingOn && (
        <UpgradeDialog
          reason="low"
          currentPlanId={account.planId}
          returnTo="/"
          onClose={() => {
            setUpgradeOpen(false)
            // Not upgrading after all: the new room is opened with "Continue anyway" instead.
            if (createdWarning) clearSession()
          }}
        />
      )}
    </div>
  )
}
