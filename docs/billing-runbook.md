# Billing runbook

Operational notes for Murmi's Stripe billing. Everything here is done by an operator; none of it is exposed to participants.

## Environment

| Name | Purpose |
| --- | --- |
| `BILLING_MODE` | `off` keeps the open self-host behaviour (no accounts, all features, no metering). `on` requires Postgres and a single backend worker. When unset, billing is on if and only if `STRIPE_SECRET_KEY` is set. |
| `STRIPE_SECRET_KEY`, `STRIPE_PUBLISHABLE_KEY`, `STRIPE_WEBHOOK_SECRET` | Stripe access. With `BILLING_MODE` unset, an empty secret key means billing off. |
| `PUBLIC_BASE_URL` | Return URLs for Checkout and the portal, and links in mails. |
| `ADMIN_TOKEN` | Bearer secret for `/api/admin/*` and the `/admin` page (shown there as "Admin key"). When empty, every `/api/admin/*` route answers 404. Use a long random value. |
| `OPS_ALERT_EMAIL` | Inbox for nonprofit applications, partner enquiries, disputes and failed coupon applications. |
| `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET_KEY` | Cloudflare Turnstile for signup and the partner form. Empty site key means no widget; empty secret key means the backend skips the check (dev only). |

## Stripe catalogue: `stripe_setup`

Creates (or verifies) products, prices, the `murmi_nonprofit_50` coupon (50 %, 12 months) and the customer portal configuration. It is idempotent and never prints keys.

```
cd backend && .venv/bin/python -m scripts.stripe_setup [--annual] [--live]
```

It refuses a live key unless `--live` is passed. Prices are immutable in Stripe: if one exists but differs, the script reports it; create the replacement in the Dashboard with `transfer_lookup_key`. Run it once per Stripe account (sandbox, then live) and whenever the catalogue changes.

## Local development: `stripe listen`

Forward webhooks to the dev backend and copy the printed signing secret into `.env` as `STRIPE_WEBHOOK_SECRET`:

```
stripe listen --forward-to localhost:8000/api/stripe/webhook
```

Restart the backend after changing `.env`. Trigger test events with `stripe trigger invoice.paid` or by completing a test Checkout (card `4242 4242 4242 4242`). Events are deduplicated by id, so replaying is safe.

## Nonprofit and research programme

1. An organiser applies at `/nonprofit` (signed in). One application can be open at a time. Ops gets a mail at `OPS_ALERT_EMAIL`. The organiser is told applications are reviewed manually within a few working days.
2. Open `/admin`, type the admin key (kept in the tab's sessionStorage only) and review the pending list. Check the registry entry or website matches the organisation and the intended use is non-commercial.
3. **Approve** sets `nonprofit_until` to now + 365 days, applies the `murmi_nonprofit_50` coupon to an existing Community, Pro or Organisation subscription, and mails the organiser. Later checkouts carry the coupon automatically while `nonprofit_until` is in the future. Research applications are approved for Organisation at the same nonprofit price. The Event Pass is never discounted.
4. **Reject** mails the organiser with your note. They can apply again.
5. 30 days before `nonprofit_until` the organiser gets one reminder with a link to the prefilled form. If they do not re-confirm, the coupon simply runs out (`duration_in_months=12`); the plan and sessions are untouched and the regular price applies at the next renewal.

If a coupon could not be applied at Stripe, ops receives a mail; apply `murmi_nonprofit_50` to the subscription in the Dashboard.

## Invoice billing (organisations that pay by bank transfer)

Murmi's own invoices come from Stripe; Stripe does not issue Swiss QR-bills. The QR-bill is issued from the accounting tool against the Stripe invoice number.

1. Make sure the organiser has a Murmi account (they sign up and verify their email). Copy their host id (`hostId` in `/api/auth/me`, or the Host column of the application).
2. On `/admin`, "Invoice subscription": enter the host id, plan (`organisation`, or `partner`) and days until due (30). This creates a Stripe subscription with `collection_method=send_invoice` at the Organisation price. Stripe emails the invoice every period; the plan is active straight away on invoice terms.
3. Note the invoice id (`in_...`) and number shown. In the accounting tool, create the QR-bill for that amount and reference the Stripe invoice number, and send it to the customer.
4. When the transfer arrives, enter the invoice id under "Mark an invoice as paid" (or `POST /api/admin/invoice/{id}/mark-paid`). This calls `invoice.pay(paid_out_of_band=True)`. The `invoice.paid` webhook then renews the period and resets the monthly allowance.
5. An unpaid invoice follows Stripe's normal past-due path: the plan keeps working for the 7-day grace period, then moves to Free rules until an invoice is paid.

Using `partner` bills the Organisation price and sets the plan to Partner with the Organisation allowance (3000 minutes) unless a custom allowance is already set; adjust it with the partner form below.

## Partner setup

Partner has no Stripe price: it is agreed individually.

1. On `/admin`, "Partner plan": host id, minutes per month, and whether the partner brings their own AI key (only the flag is stored for now; key storage comes later).
2. This sets the host's plan to `partner` with `custom_allowance_minutes`, status active. Without a Stripe subscription the row has a 30-day period that a background task renews; usage resets to zero at each renewal and nothing rolls over.
3. If the partner pays by invoice, create the invoice subscription as above (plan `partner`) and keep tracking payment with mark-paid.

Partner enquiries arrive at `OPS_ALERT_EMAIL` from `POST /api/partner/contact` (Turnstile-protected, no account needed, 5 per hour per address).

## Admin API reference

All calls need `Authorization: Bearer $ADMIN_TOKEN`; a wrong value is 401, an empty `ADMIN_TOKEN` is 404.

- `GET /api/admin/nonprofit`
- `POST /api/admin/nonprofit/{id}/decision` `{approve, note}`
- `POST /api/admin/invoice-subscription` `{hostId, plan, daysUntilDue}`
- `POST /api/admin/invoice/{id}/mark-paid`
- `POST /api/admin/partner` `{hostId, minutesPerMonth, byok}`
- `POST /api/admin/debit` `{hostId, seconds}` (manual QA only, see below)

## Manual QA: using up discussion time (`/api/admin/debit`)

To test the usage meter, the 80 % banner, grace and the paused state without recording hours of audio, debit an organiser's discussion time directly. This is for local or sandbox QA only; never call it on production accounts.

```
curl -s -X POST localhost:8000/api/admin/debit \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"hostId": "<host id>", "seconds": 600}'
```

- `seconds` is 1 to 1,000,000 of billed discussion time. The reply has `mode`, `status` (`ok`, `warn_80`, `grace_started`, `grace`, `paused`), `minutesLeft` and `graceSecondsLeft`.
- **With a live stream** (the organiser's most recent session that is recording): the seconds go through the metering ledger as if that much audio had arrived (Enhanced analysis is not doubled here). The owner's room reacts exactly as in real use: `billing_state warn_80` when 80 % is crossed, `billing_state grace` with the countdown at 100 %, and once grace is used up the microphone stops, AI pauses (`ai_status` for co-hosts, `recording_stopped` for everyone) and the owner gets `plan_limit`.
- **Without a live stream** (`mode: "account"`): the account counters are debited directly with the same split (pass is never touched; plan or trial, then grace). Every open room of that organiser gets a fresh `plan_status` and a `billing_state`. A stream that starts afterwards sees the new balance.
- A recording that sends no audio for `STREAM_IDLE_TIMEOUT_SECONDS` (default 120) loses its stream; to test grace, start the microphone and debit within that time.
- The UTC-day spend estimate and the per-account daily cap only count stream debits.
- Undo by resetting the period (`invoice.paid`) or by editing the counters in Postgres; there is no credit endpoint.

## Retention: Free 48 h is recorded, not enforced

Each session gets `expires_at` from the owner's plan at creation (Free 48 h, Community 90 days, Pro and Organisation unlimited, Event Pass sessions unlimited), and upgrades extend it, never shorten it. Nothing deletes data when it passes: `purge_expired` (database) and `purge_expired_sessions` (memory) are deliberate no-ops, so a lapsed or cancelled plan never causes data loss. If deletion is introduced later it must be a separate, announced change.

## Scenario suite and sandbox checks

`backend/tests/test_billing_scenarios.py` walks the seven end-to-end stories (trial abuse, upgrade mid-session, cancel at period end, failed payment grace, limit-grace-pause-upgrade, return after checkout, participants never see billing) with a fake Stripe gateway and a frozen clock. Run it with the rest: `backend/.venv/bin/python -m unittest discover -s backend/tests -t .`.

Before going live, repeat against the Stripe sandbox with `stripe listen` running: card `4242 4242 4242 4242` succeeds, `4000 0000 0000 9995` declines (Checkout shows the error, the account stays unchanged), `4000 0025 0000 3155` asks for 3-D Secure, then use the portal to upgrade, downgrade, cancel and change the payment method, run `stripe trigger invoice.payment_failed`, and buy and refund an Event Pass from the Dashboard. The webhook secret printed by `stripe listen` must be the one in `STRIPE_WEBHOOK_SECRET`, otherwise every event is answered 400.
