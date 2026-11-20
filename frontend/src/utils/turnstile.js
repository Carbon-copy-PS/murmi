// Cloudflare Turnstile, loaded lazily and only by forms that need it.
const TURNSTILE_ORIGIN = 'https://challenges.cloudflare.com'
const TURNSTILE_SRC = `${TURNSTILE_ORIGIN}/turnstile/v0/api.js?render=explicit`

export function preconnectTurnstile() {
  if (document.querySelector(`link[rel="preconnect"][href="${TURNSTILE_ORIGIN}"]`)) return
  const link = document.createElement('link')
  link.rel = 'preconnect'
  link.href = TURNSTILE_ORIGIN
  document.head.appendChild(link)
}

export function loadTurnstile() {
  if (window.turnstile) return Promise.resolve(window.turnstile)
  return new Promise((resolve, reject) => {
    let script = document.querySelector(`script[src="${TURNSTILE_SRC}"]`)
    if (!script) {
      script = document.createElement('script')
      script.src = TURNSTILE_SRC
      script.async = true
      document.head.appendChild(script)
    }
    script.addEventListener('load', () => resolve(window.turnstile))
    script.addEventListener('error', reject)
  })
}
