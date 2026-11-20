import { APP_NAME } from '../../constants/app'

/** Centred single-card layout for the /verify and /reset pages. */
export default function AccountShell({ children, testId }) {
  return (
    <main className="account-page" data-testid={testId}>
      <a className="account-brand" href="/">
        <img src="/favicon.svg" alt="" width={28} height={28} />
        <span>{APP_NAME}</span>
      </a>
      <section className="account-card">{children}</section>
    </main>
  )
}
