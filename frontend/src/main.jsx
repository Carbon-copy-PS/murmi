import React, { useEffect } from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import PublicResults from './components/public-results'
import LegalPage from './components/legal/LegalPage'
import AboutPage from './components/about/AboutPage'
import HostDashboard from './components/host-dashboard'
import NonprofitForm from './components/account/NonprofitForm'
import { PartnerPage } from './components/account/PartnerContact'
import AdminPage from './components/admin'
import PricingPage from './components/pricing/PricingPage'
import VerifyEmail from './components/account/VerifyEmail'
import ResetPassword from './components/account/ResetPassword'
import CheckoutReturn from './components/billing/CheckoutReturn'
import './index.css'
import './i18n'
import { initTheme } from './theme'

initTheme()

const path = window.location.pathname.replace(/\/+$/, '') || '/'
const publicMatch = path.match(/^\/r\/([^/]+)$/)

const LEGAL_ROUTES = {
  '/privacy-policy': 'privacy',
  '/terms-and-conditions': 'terms',
  // legacy short paths
  '/privacy': 'privacy',
  '/terms': 'terms',
}

const LEGAL_CANONICAL = {
  privacy: '/privacy-policy',
  terms: '/terms-and-conditions',
}

const legalDoc = LEGAL_ROUTES[path] || null

if (path === '/about') {
  document.title = 'About Murmi — Built from real conversations'
  document.querySelector('meta[name="description"]')?.setAttribute(
    'content',
    'Murmi grew from public deliberation in Taiwan and Switzerland, helping groups turn real conversations into shared understanding.',
  )
}

if (legalDoc && path !== LEGAL_CANONICAL[legalDoc] && window.history?.replaceState) {
  window.history.replaceState(null, '', LEGAL_CANONICAL[legalDoc])
}

function Root() {
  useEffect(() => {
    function syncViewport() {
      const height = window.visualViewport?.height || window.innerHeight
      document.documentElement.style.setProperty('--vvh', `${height}px`)
    }
    syncViewport()
    window.visualViewport?.addEventListener('resize', syncViewport)
    window.visualViewport?.addEventListener('scroll', syncViewport)
    window.addEventListener('resize', syncViewport)
    return () => {
      window.visualViewport?.removeEventListener('resize', syncViewport)
      window.visualViewport?.removeEventListener('scroll', syncViewport)
      window.removeEventListener('resize', syncViewport)
    }
  }, [])

  return (
    <>
      <Page />
      <CheckoutReturn />
    </>
  )
}

function Page() {
  if (publicMatch) {
    return <PublicResults publicId={decodeURIComponent(publicMatch[1])} />
  }
  if (path === '/about') {
    return <AboutPage />
  }
  if (path === '/dashboard') {
    return <HostDashboard />
  }
  if (path === '/nonprofit') {
    return <NonprofitForm />
  }
  if (path === '/partner') {
    return <PartnerPage />
  }
  if (path === '/pricing') {
    return <PricingPage />
  }
  if (path === '/verify') {
    return <VerifyEmail />
  }
  if (path === '/reset') {
    return <ResetPassword />
  }
  if (path === '/admin') {
    return <AdminPage />
  }
  if (legalDoc) {
    return <LegalPage doc={legalDoc} />
  }
  return <App />
}

ReactDOM.createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <Root />
  </React.StrictMode>
)
