# Billing runbook

Operational notes for Murmi's Stripe billing. Everything here is done by an operator; none of it is exposed to participants.

## Environment

| Name | Purpose |
| --- | --- |
| `BILLING_MODE` | `off` keeps the open self-host behaviour (no accounts, all features, no metering). `on` requires Postgres and a single backend worker. When unset, billing is on if and only if `STRIPE_SECRET_KEY` is set. |
| `STRIPE_SECRET_KEY`, `STRIPE_PUBLISHABLE_KEY`, `STRIPE_WEBHOOK_SECRET` | Stripe access. With `BILLING_MODE` unset, an empty secret key means billing off. |
| `PUBLIC_BASE_URL` | Return URLs for Checkout and the portal, and links in mails, so it is the frontend's origin (`https://murmi.org` with split hosting, not `https://api.murmi.org`). Also decides whether this is a public deployment. Required when admin or billing is configured, unless `MURMI_LOCAL_DEV=1`. |
| `CORS_ALLOW_ORIGINS` | Split hosting: the exact frontend origins allowed to call the API with cookies, comma-separated (`https://murmi.org,https://www.murmi.org`). The `PUBLIC_BASE_URL` origin (plus `www.` for a bare domain) is always allowed too, and startup logs the list (`CORS: credentialed requests allowed from ...`). Both empty = same-origin only (local dev, single server). Entries must be https on a public deployment. Allows the `Content-Type` and `X-Murmi-Admin` headers. Not needed for the Stripe webhook. |
| `MURMI_LOCAL_DEV` | `1` marks a developer machine: admin or billing may start without `PUBLIC_BASE_URL`, and the server counts as local (no Secure admin cookie, the debit tool and Tools tab on, warnings instead of refusals). A live Stripe key still counts as public. Never set it on a server. |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD_HASH` (or `ADMIN_PASSWORD`) | The admin account that signs in at `/admin`. See "Admin" below. |
| `ADMIN_TOKEN` | Optional Bearer secret for scripts calling `/api/admin/*` (formerly typed into `/admin` as the "admin key"; the page no longer uses it). Empty = no Bearer access. With neither this nor an admin email and password, every `/api/admin/*` route answers 404. |
| `OPS_ALERT_EMAIL` | Inbox for nonprofit applications, partner enquiries, disputes and failed coupon applications. |
| `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET_KEY` | Cloudflare Turnstile for signup and the partner form. Empty site key means no widget; empty secret key means the backend skips the check (dev only). |
| `TURNSTILE_OPTIONAL` | `1` lets a public deployment run billing without the sign-up bot check (startup prints a warning instead of refusing). For a test-mode soft launch only; set the Turnstile keys before taking real payments. |
| `SMTP_HOST` (+ `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`) | Transactional mail. Empty means mails (including verification and password-reset links) are printed to stdout: dev only. |
| `EMAIL_VERIFICATION_REQUIRED` | Default on. `false` skips the confirm-your-email step: new organisers are verified at sign-up (the free trial is still once per canonical email), and accounts stuck unverified are confirmed at their next sign-in. Temporary only, until SMTP is set up; the brief requires verification, and startup prints a warning while it is off. |
| `HOST_AUTH_SECRET` | Signs login cookies. Must be a long random value; `change-me`, empty and the built-in dev secret are refused on a public deployment. |
| `ACCOUNT_DAILY_MINUTES_CAP` | Runaway backstop, per parallel room the plan allows (default 600: 600 min/day for one-room plans, 6000 for Organisation and Partner). Counts raw audio minutes, so Enhanced does not count double. At the cap new recordings are refused; live ones continue (still bounded by the allowance and grace) until twice the cap. Ops get a mail when one account uses more than half of the per-room value within an hour. |
| `ANNUAL_BILLING_ENABLED` | `true` shows the monthly/yearly toggle on the pricing page and lets Checkout sell the yearly prices (CHF 119 / 389 / 1489, about 17 % off). Run `stripe_setup --annual` on that Stripe account first. A yearly term still resets the allowance every calendar month from its start; unused time does not roll over. |
| `DPA_URL` | Link to the data processing agreement, shown in the pricing FAQ and on the Organisation and Partner dashboard. Empty hides the link. |
| `SUPPORT_PRIORITY_EMAIL` | Priority support address shown to Organisation and Partner organisers on the dashboard. Empty hides it. |
| `BILLING_ALLOW_INSECURE_DEV` | `1` lets a non-local test deployment start without Turnstile, SMTP, the webhook secret or `PUBLIC_BASE_URL` (warnings only). It never waives `HOST_AUTH_SECRET` and never applies with a live Stripe key. |

## Production launch

With billing on, startup refuses to run on a public deployment unless the billing secrets are set. "Public" means the effective public host (the host of `PUBLIC_BASE_URL`; `localhost` when it is unset) is not `localhost`/`127.0.0.1`/`::1`/`*.localhost`, **or** `STRIPE_SECRET_KEY` is a live key (`sk_live_`/`rk_live_`), whatever `PUBLIC_BASE_URL` says. Local development on localhost with a test key starts with a warning per missing item.

Go-live checklist (each one is checked at startup):

1. `PUBLIC_BASE_URL=https://<your domain>` (the frontend origin, `https://murmi.org` for murmi.org), and `MURMI_LOCAL_DEV` unset. With admin or billing configured, an empty `PUBLIC_BASE_URL` is refused unless `MURMI_LOCAL_DEV=1`, so a missing variable can no longer make a server count as local.
2. `HOST_AUTH_SECRET`: a long random value (for example `openssl rand -hex 32`). Changing it later signs everyone out.
3. `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET_KEY` for the production domain.
4. `SMTP_HOST` (and port, user, password, from), so verification and reset links are mailed, not logged.
5. `STRIPE_WEBHOOK_SECRET` of the production endpoint (next item).

Also before launch (not checked by startup):

- Create the production webhook endpoint on the API host, `https://api.murmi.org/api/stripe/webhook` for murmi.org (`https://<domain>/api/stripe/webhook` on a single server), in the live Dashboard with these events: `checkout.session.completed`, `checkout.session.async_payment_succeeded`, `checkout.session.async_payment_failed`, `customer.subscription.created`, `customer.subscription.updated`, `customer.subscription.deleted`, `invoice.paid`, `invoice.payment_failed`, `charge.refunded`, `charge.dispute.created`.
- Run `stripe_setup --live` once (add `--annual` when yearly billing is sold), set `ADMIN_EMAIL` with `ADMIN_PASSWORD_HASH` (see "Admin") and `OPS_ALERT_EMAIL`. `ADMIN_TOKEN` only if a script needs the admin API.
- Set `DPA_URL` (the published data processing agreement) and `SUPPORT_PRIORITY_EMAIL` (the priority support inbox); both are promised to Organisation customers.
- Enable express payment methods in the live Dashboard (see below).

### Split hosting (murmi.org)

murmi.org runs the frontend on AWS Amplify (`https://murmi.org`) and the backend on EC2 (`https://api.murmi.org`). Billing needs, on top of the checklist above:

- Backend `.env`: `PUBLIC_BASE_URL=https://murmi.org` and `CORS_ALLOW_ORIGINS=https://murmi.org,https://www.murmi.org`. `PUBLIC_BASE_URL` alone already allows `https://murmi.org` and `https://www.murmi.org`, so a forgotten `CORS_ALLOW_ORIGINS` does not break the site; list any other frontend origin (for example a staging host) there. Check the `CORS:` line in the backend log after a restart.
- Amplify build environment: `VITE_API_ORIGIN=https://api.murmi.org`. Every API call and the room WebSocket go there, with `credentials: 'include'`.
- Stripe webhook: `https://api.murmi.org/api/stripe/webhook`. Checkout and portal return to `https://murmi.org/...`, where the page calls `https://api.murmi.org/api/billing/confirm`.
- Cookies are set by `api.murmi.org` (host-only). `murmi.org` and `api.murmi.org` are the same site, so the host cookie (`SameSite=Lax`) and the admin cookie (`SameSite=Strict`, path `/api/admin`) are still sent on those cross-origin requests. Both are `Secure` on every public deployment, decided from configuration rather than `X-Forwarded-Proto`. `ecosystem.config.js` pins `--proxy-headers --forwarded-allow-ips 127.0.0.1` for the client address (see "Reverse proxy" below).
- `api.murmi.org` is only reached for `/api`, `/ws`, `/r` (proxied by Amplify for link previews) and `/assets`.

### Express payment methods (Dashboard settings)

Checkout sets no `payment_method_types`, so the methods enabled in the Dashboard apply (dynamic payment methods). In the live Dashboard, under Settings > Payments > Payment methods (for the Checkout configuration):

- **Cards**: on.
- **Apple Pay**: on. Stripe-hosted Checkout needs no domain verification for it.
- **Google Pay**: on.
- **Link**: on.
- **TWINT**: turn on if the account offers it for CHF (Swiss account, CHF). TWINT is a one-off payment method: it is offered for the Event Pass, not for recurring subscriptions, so subscription Checkouts still show cards and wallets.
- Stripe hides methods that do not fit a given Checkout (currency, one-time vs subscription) automatically.

Check the result with a test Checkout in each mode (subscription and one-time) on a phone and a desktop browser: the wallets appear only on supported devices and browsers.

**Adaptive Pricing is disabled in code.** Checkout Sessions are created with `adaptive_pricing.enabled=false` (`stripe_gateway.py`), so every customer pays in CHF; the Dashboard Adaptive Pricing setting does not change that. Do not re-enable it per session: Murmi's prices, allowances and invoices assume CHF.

## Stripe catalogue: `stripe_setup`

Creates (or verifies) products, prices, the `murmi_nonprofit_50` coupon (50 %, 12 months) and the customer portal configuration. It is idempotent and never prints keys.

`--annual` also creates the yearly prices (`murmi_<plan>_yearly`, amounts from `plans.py`). The portal configuration then lists each plan's monthly and yearly price: switching to a higher amount or to yearly is prorated at once; downgrades and yearly to monthly happen at the period end. A later run without `--annual` keeps existing yearly prices in the portal. Both price ids of a plan resolve to the same plan and entitlements.

```
cd backend && .venv/bin/python -m scripts.stripe_setup [--annual] [--live]
```

It refuses a live key unless `--live` is passed. Prices are immutable in Stripe: if one exists but differs, the script reports it; create the replacement in the Dashboard with `transfer_lookup_key`. Run it once per Stripe account (sandbox, then live) and whenever the catalogue changes.

## Local development: `stripe listen`

Forward webhooks to the dev backend and copy the printed signing secret into `.env` as `STRIPE_WEBHOOK_SECRET`. Always pass the Murmi sandbox key with `--api-key`: the Stripe CLI may be logged into a different account (`stripe login` is per machine), and then it forwards that account's events with a different signing secret, so every webhook is answered 400.

```
stripe listen --api-key "$STRIPE_SECRET_KEY" --forward-to localhost:8000/api/stripe/webhook
```

Use the same `--api-key` for `stripe trigger ...`. Load the key into the shell from `.env` without echoing it (for example `set -a; . ./.env; set +a`).

Restart the backend after changing `.env`. Trigger test events with `stripe trigger invoice.paid` or by completing a test Checkout (card `4242 4242 4242 4242`). Events are deduplicated by id, so replaying is safe.

## Nonprofit and research programme

1. An organiser applies at `/nonprofit` (signed in). One application can be open at a time. Ops gets a mail at `OPS_ALERT_EMAIL`. The organiser is told applications are reviewed manually within a few working days.
2. Sign in at `/admin`, open "Nonprofit applications" and review the pending list. Check the registry entry or website matches the organisation and the intended use is non-commercial.
3. **Approve** sets `nonprofit_until` to now + 365 days, applies the `murmi_nonprofit_50` coupon to an existing Community, Pro or Organisation subscription, and mails the organiser. Later checkouts carry the coupon automatically while `nonprofit_until` is in the future. Research applications are approved for Organisation at the same nonprofit price. The Event Pass is never discounted.
4. **Reject** mails the organiser with your note. They can apply again.
5. 30 days before `nonprofit_until` the organiser gets one reminder with a link to the prefilled form. If they do not re-confirm, the coupon simply runs out (`duration_in_months=12`); the plan and sessions are untouched and the regular price applies at the next renewal.

If a coupon could not be applied at Stripe, ops receives a mail; apply `murmi_nonprofit_50` to the subscription in the Dashboard.

## Invoice billing (organisations that pay by bank transfer)

Murmi's own invoices come from Stripe; Stripe does not issue Swiss QR-bills. The QR-bill is issued from the accounting tool against the Stripe invoice number.

1. Make sure the organiser has a Murmi account (they sign up and verify their email). Copy their host id (`hostId` in `/api/auth/me`, or the Host column of the application).
2. On `/admin`, "Accounts": open the organiser's account, then "Invoice subscription": choose the plan (`organisation`, or `partner`) and days until due (30). This creates a Stripe subscription with `collection_method=send_invoice` at the Organisation price. Stripe emails the invoice every period; the plan is active straight away on invoice terms.
   - If the account already has an open subscription (for example Organisation by card), the call answers 409 `existing_subscription` with its id and plan, and nothing is created at Stripe. To move the customer to invoice billing, repeat it with `"replaceExisting": true`: the old subscription is cancelled first with a prorated credit (refund it in the Dashboard if they want cash), ops get a mail, and the new subscription starts a fresh period. A manual Partner row (Partner plan without a Stripe subscription) is not a conflict for plan `partner`: the invoice subscription is attached to it.
3. Note the invoice id (`in_...`) and number shown. In the accounting tool, create the QR-bill for that amount and reference the Stripe invoice number, and send it to the customer.
4. When the transfer arrives, enter the invoice id under "Mark an invoice as paid" (or `POST /api/admin/invoice/{id}/mark-paid`). This calls `invoice.pay(paid_out_of_band=True)`. Payment does not affect the allowance: for invoice billing the monthly allowance resets on the renewal date, when Stripe opens the new period (`customer.subscription.updated`, or the hourly resync when the organiser loads the app), while that period's invoice is within its payment terms. Card subscriptions reset once the renewal invoice is paid. Each period resets once, whichever event arrives first.
5. An unpaid invoice follows Stripe's normal past-due path: the plan keeps working for the 7-day grace period, then moves to Free rules until an invoice is paid.

Using `partner` bills the Organisation price and sets the plan to Partner with the Organisation allowance (3000 minutes) unless a custom allowance is already set; adjust it with the partner form below.

## Partner setup

Partner has no Stripe price: it is agreed individually.

1. On `/admin`, "Accounts": open the account, then "Partner plan": minutes per month and whether the partner brings their own AI key (only the flag is stored for now; key storage comes later).
2. This sets the host's plan to `partner` with `custom_allowance_minutes`, status active. Without a Stripe subscription the row has a 30-day period that a background task renews; usage resets to zero at each renewal and nothing rolls over.
   - If the account has an open non-Partner Stripe subscription (for example Pro by card), the call answers 409 `existing_subscription` instead of leaving Stripe charging it. Repeat with `"replaceExisting": true` to cancel it first (prorated credit, ops mail). Adjusting the minutes of an existing Partner, invoice-billed or not, is never a conflict.
   - A Partner cannot start a Checkout subscription (409 `existing_subscription`); an Event Pass is still possible.
3. If the partner pays by invoice, create the invoice subscription as above (plan `partner`) and keep tracking payment with mark-paid.

Partner enquiries arrive at `OPS_ALERT_EMAIL` from `POST /api/partner/contact` (Turnstile-protected, no account needed, 5 per hour per address).

## Admin

### Signing in

`/admin` signs in with `ADMIN_EMAIL` and the admin password. A successful sign-in sets the `murmi_admin` cookie: httpOnly, `SameSite=Strict`, path `/api/admin`, valid 8 hours, and `Secure` over https and on every public deployment (decided from `PUBLIC_BASE_URL` and the Stripe key, not from the request's `Host`). Its key is derived from `HOST_AUTH_SECRET`, so changing that secret also signs the admin out. With split hosting the cookie belongs to `api.murmi.org`; the page at `https://murmi.org/admin` sends it because that origin is listed in `CORS_ALLOW_ORIGINS`.

- Wrong email or password gives the same 401. After 5 failures from one address within 15 minutes, sign-in answers 429 until the window passes. Attempts are counted before the password check, so parallel requests cannot slip past the limit. IPv6 addresses count per /64. Failures are logged with the address, never the password.
- Across all addresses, more than 50 failures in 15 minutes switches sign-in to a queue of one attempt every 3 seconds (attempts that would wait more than 30 seconds get 429). This slows a distributed attack without locking the admin out; `Authorization: Bearer $ADMIN_TOKEN` is never slowed and is the break-glass way in.
- Wrong Bearer tokens are throttled per address in the same way (5 per 15 minutes), in a bucket of their own, so failed sign-ins never block the Bearer token. The throttle table holds at most 20,000 addresses (least recently failed dropped first) and expired entries are dropped incrementally.
- "Sign out" revokes every admin cookie issued so far, in every browser (the logout time is stored as `admin_session_epoch` in `maintenance_markers`).
- With the cookie, every state-changing call must also send `X-Murmi-Admin: 1`; the page does this.
- The dashboard has Overview (accounts by plan and status, paying subscriptions, estimated MRR at list price with yearly ÷ 12 and the nonprofit discount, minutes used, trials, passes, sessions created, live rooms), Accounts (search, filters, detail with the Partner, invoice and mark-paid actions), Nonprofit applications and, off public deployments only, Tools (the debit test tool). Partner enquiries are only emailed to `OPS_ALERT_EMAIL`; they are not stored, so the dashboard does not list them.

### Reverse proxy: client addresses and https

The per-address limit only works if the backend sees the real client address. Uvicorn takes it from `X-Forwarded-For` when the request comes from a trusted proxy (`FORWARDED_ALLOW_IPS`, default `127.0.0.1`; the app never parses the header itself, since clients can forge it). In nginx:

```
proxy_set_header Host $host;
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
```

If the proxy is not on the same machine, start uvicorn with `--forwarded-allow-ips <proxy address>` (or set `FORWARDED_ALLOW_IPS`). Without this, every visitor shares the proxy's address, and five wrong passwords from anyone throttle sign-in for everyone (use the Bearer token meanwhile). The backend logs a warning once when admin sign-in arrives from a loopback address on a public deployment.

### Setting and rotating the password

In production, store a hash rather than the plaintext:

```
cd backend && .venv/bin/python -c "import getpass; from app.accounts import hash_password; print(hash_password(getpass.getpass()))"
```

Put the output in `ADMIN_PASSWORD_HASH` (it wins over `ADMIN_PASSWORD`) and restart. To rotate, set a new hash or password and restart: every outstanding admin cookie stops working at once, because the cookie signature covers the configured email and password. Generate the password (for example `python3 -c "import secrets; print(secrets.token_urlsafe(24))"`) rather than choosing one. On a public deployment, startup refuses a plaintext `ADMIN_PASSWORD` shorter than 16 characters, a malformed hash, a default `HOST_AUTH_SECRET` while admin sign-in is configured, and an `ADMIN_TOKEN` shorter than 32 characters; locally these are warnings.

### Scripts: `ADMIN_TOKEN`

`ADMIN_TOKEN` is optional; on a public deployment it must be at least 32 characters with at least 16 distinct ones (`openssl rand -hex 32`). When set, `Authorization: Bearer $ADMIN_TOKEN` works on every `/api/admin/*` route without the cookie or the `X-Murmi-Admin` header; a wrong value is 401. Leave it empty unless a script needs it.

## Admin API reference

Every call needs the admin cookie (plus `X-Murmi-Admin: 1` on POST) or `Authorization: Bearer $ADMIN_TOKEN`. Unauthenticated is 401; with nothing configured, 404.

- `POST /api/admin/login` `{email, password}`, `POST /api/admin/logout`, `GET /api/admin/me` (`{email, via, devTools}`)
- `GET /api/admin/overview`
- `GET /api/admin/accounts?q=&plan=&status=&page=&pageSize=` (`status=none` for accounts without a subscription; 25 per page, at most 100)
- `GET /api/admin/accounts/{id}` (subscription and Stripe ids, passes, applications, recent sessions, usage of the last 30 days by source; invoices stay in Stripe)
- `GET /api/admin/nonprofit` (pending; `?status=all` adds decided ones)

- `POST /api/admin/nonprofit/{id}/decision` `{approve, note}`
- `POST /api/admin/invoice-subscription` `{hostId, plan, daysUntilDue, replaceExisting?}` (409 `existing_subscription` when an open subscription exists and `replaceExisting` is not true)
- `POST /api/admin/invoice/{id}/mark-paid`
- `POST /api/admin/partner` `{hostId, minutesPerMonth, byok, replaceExisting?}` (same 409 for an open non-Partner Stripe subscription)
- `POST /api/admin/debit` `{hostId, seconds}` (manual QA only, see below; 404 on a public deployment)

## Manual QA: using up discussion time (`/api/admin/debit`)

To test the usage meter, the 80 % banner, grace and the paused state without recording hours of audio, debit an organiser's discussion time directly. This is for local or sandbox QA only: on a public deployment the route answers 404 and the Tools tab is hidden.

```
curl -s -X POST localhost:8000/api/admin/debit \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"hostId": "<host id>", "seconds": 600}'
```

- `seconds` is 1 to 1,000,000 of billed discussion time. The reply has `mode`, `status` (`ok`, `warn_80`, `grace_started`, `grace`, `paused`), `minutesLeft` and `graceSecondsLeft`.
- **With a live stream** (the organiser's most recent session that is recording): the seconds go through the metering ledger as if that much audio had arrived (Enhanced analysis is not doubled here). The owner's room reacts exactly as in real use: `billing_state warn_80` when 80 % is crossed, `billing_state grace` with the countdown at 100 %, and once grace is used up the microphone stops, AI pauses (`ai_status` for co-hosts, `recording_stopped` for everyone) and the owner gets `plan_limit`.
- **Without a live stream** (`mode: "account"`): the account counters are debited directly with the same split (pass is never touched; plan or trial, then grace). Every open room of that organiser gets a fresh `plan_status` and a `billing_state`. A stream that starts afterwards sees the new balance.
- A recording that sends no audio for `STREAM_IDLE_TIMEOUT_SECONDS` (default 120) loses its stream; to test grace, start the microphone and debit within that time.
- The UTC-day spend estimate and the per-account daily cap only count stream debits (raw audio seconds).
- Undo by resetting the period (`invoice.paid`) or by editing the counters in Postgres; there is no credit endpoint.

## Exports and public results by plan

With billing on, the room's exports follow the plan matrix: the results PDF from Community, and CSV, JSON, raw votes and the transcript download (text and the original-transcript JSON) from Pro and Organisation (an Event Pass session counts as Pro). Participants never get them. With billing off, everything stays available to everyone, as before.

The public report PDF (`/api/public/results/{id}/report.pdf`, the download on a published `/r/` page) is **not** gated by plan, on purpose: Murmi charges for hosting and processing, not for access to collective understanding, so published results and their PDF stay free on every plan.

On-demand synthesis (common ground, recommendations, report) is rate limited per session (1 per 30 seconds per kind, 30 per session) only with billing on. With billing off there is no limit. The room shows the wait time when a request is refused.

## Retention: enforced deletion

Each session gets `expires_at` from the owner's plan at creation (Free 48 h, Community 90 days, Pro, Organisation and Partner unlimited, Event Pass sessions unlimited). Upgrades extend it (`extend_owner_sessions`); nothing ever lowers it, so a downgrade, cancellation or payment lapse never brings deletion closer for sessions created under the higher plan.

- **Purge:** `purge_expired_sessions` (in `main.py`) runs every `SESSION_PURGE_INTERVAL_MINUTES` (default 15). It lists sessions past `expires_at` in batches of 200, skips any session that has someone connected or a microphone recording, and re-checks each one against the owner's current plan: Event Pass sessions and owners now on an unlimited plan get their expiry raised instead (a safety net for a missed upgrade hook). The rest are deleted in one transaction per batch with all child rows: transcript entries, statements, votes, participants, common-ground runs, report snapshots and audit events. The in-memory copy is dropped. Usage events are kept (billing records without content). Only the count is logged.
- **Fresh countdown on first enforcement:** at startup, before sessions are loaded, `grandfather_retention` runs once. Every session whose expiry is past or within its window gets `expires_at = max(current, now + retention)`: 48 h for sessions created under the 48-hour rule, 90 days for other finite expiries. Sessions with no owner account (written before organiser accounts, under the old self-host TTL) are kept instead: their expiry is set to never. It records the marker `retention_grandfather_v1` in the `maintenance_markers` table in the same transaction, so a second start changes nothing. If the step fails, the purge stays off until a later start succeeds. To check: `SELECT * FROM maintenance_markers;`.
- **Billing off:** no deletion and no countdown step (no marker is written, so turning billing on later still runs it). A self-hoster can opt in with `SESSION_RETENTION_ENFORCED=1`: new sessions then expire `SESSION_TTL_HOURS` (default 48) after creation, and the same purge and one-time countdown apply.

## Scenario suite and sandbox checks

`backend/tests/test_billing_scenarios.py` walks the seven end-to-end stories (trial abuse, upgrade mid-session, cancel at period end, failed payment grace, limit-grace-pause-upgrade, return after checkout, participants never see billing) with a fake Stripe gateway and a frozen clock. Run it with the rest: `backend/.venv/bin/python -m unittest discover -s backend/tests -t .`.

Before going live, repeat against the Stripe sandbox with `stripe listen --api-key ...` running: card `4242 4242 4242 4242` succeeds, `4000 0000 0000 9995` declines (Checkout shows the error, the account stays unchanged), `4000 0025 0000 3155` asks for 3-D Secure, then use the portal to upgrade, downgrade, cancel and change the payment method, run `stripe trigger invoice.payment_failed`, and buy and refund an Event Pass from the Dashboard. The webhook secret printed by `stripe listen` must be the one in `STRIPE_WEBHOOK_SECRET`, otherwise every event is answered 400.
