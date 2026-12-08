import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { confirmCheckout } from '../../utils/billing-api'
import { getSavedSession } from '../../identity'
import { announceAccount } from './billing-ui'
import './billing.css'

const CONFIRMED_PREFIX = 'murmi.checkoutConfirmed.'

function alreadyConfirmed(cs) {
  try {
    return sessionStorage.getItem(CONFIRMED_PREFIX + cs) === '1'
  } catch {
    return false
  }
}

function markConfirmed(cs) {
  try {
    sessionStorage.setItem(CONFIRMED_PREFIX + cs, '1')
  } catch {
    /* storage unavailable: the query is stripped anyway, so this never loops */
  }
}

function stripCheckoutQuery() {
  const url = new URL(window.location.href)
  url.searchParams.delete('checkout')
  url.searchParams.delete('cs')
  const search = url.searchParams.toString()
  window.history?.replaceState?.(window.history.state, '', `${url.pathname}${search ? `?${search}` : ''}${url.hash}`)
}

// Read once per page load (StrictMode runs effects twice; the sessionStorage marker and
// this module flag keep the confirm call to one).
let handled = false

/**
 * Back from Stripe Checkout (`?checkout=success&cs=…` or `?checkout=cancel`) on any page:
 * confirm the purchase, strip the query and show a toast. A saved room session reopens
 * as usual; the server pushes the owner a fresh plan_status when the plan activates.
 */
export default function CheckoutReturn() {
  const { t } = useTranslation()
  const [toast, setToast] = useState(null)

  useEffect(() => {
    if (handled) return
    const params = new URLSearchParams(window.location.search)
    const state = params.get('checkout')
    if (!state) return
    handled = true
    const cs = params.get('cs') || ''
    stripCheckoutQuery()
    if (state === 'cancel') {
      setToast({ tone: 'info', text: t('billing.checkout.cancelled') })
      return
    }
    if (state !== 'success' || !cs || alreadyConfirmed(cs)) return
    markConfirmed(cs)
    const inRoom = window.location.pathname === '/' && Boolean(getSavedSession())
    confirmCheckout(cs).then((res) => {
      if (res.ok) {
        announceAccount(res.data)
        setToast({ tone: 'success', text: inRoom ? t('billing.checkout.successRoom') : t('billing.checkout.success') })
      } else {
        setToast({ tone: 'info', text: t('billing.checkout.pending') })
      }
    })
  }, [t])

  useEffect(() => {
    if (!toast) return undefined
    const timer = setTimeout(() => setToast(null), 9000)
    return () => clearTimeout(timer)
  }, [toast])

  if (!toast) return null
  return (
    <div className={`billing-toast is-${toast.tone}`} role="status" aria-live="polite" data-testid="checkout-toast">
      <span>{toast.text}</span>
      <button type="button" className="billing-dismiss" onClick={() => setToast(null)} aria-label={t('common.close')}>
        <svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true">
          <path d="M6 6l12 12M18 6L6 18" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
        </svg>
      </button>
    </div>
  )
}
