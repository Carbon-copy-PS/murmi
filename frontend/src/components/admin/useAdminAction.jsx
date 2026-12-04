import { useCallback, useState } from 'react'
import { useTranslation } from 'react-i18next'

// Status line for admin actions: error text, success text, and the 401 hand-off.
export default function useAdminAction(onUnauthorized) {
  const { t } = useTranslation()
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')

  const fail = useCallback(
    (err) => {
      if (err.status === 401) {
        onUnauthorized()
        return
      }
      setMessage('')
      setError(t(`admin.errors.${err.message}`, { defaultValue: t('admin.errors.failed') }))
    },
    [onUnauthorized, t],
  )

  const run = useCallback(
    async (action, successText) => {
      setError('')
      setMessage('')
      try {
        const data = await action()
        if (successText) setMessage(successText(data))
        return data
      } catch (err) {
        fail(err)
        return null
      }
    },
    [fail],
  )

  const clear = useCallback(() => {
    setError('')
    setMessage('')
  }, [])

  return { error, message, setMessage, setError, fail, run, clear }
}

export function StatusLine({ error, message }) {
  return (
    <>
      {error && <p className="admin-alert" role="alert" data-testid="admin-error">{error}</p>}
      {message && <p className="admin-success" role="status" data-testid="admin-message">{message}</p>}
    </>
  )
}
