# Murmi

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

A web app for collaborative sense-making in live rooms. A host records the conversation; Murmi transcribes it, extracts claims, and lets everyone vote agree or disagree anonymously.

The hosted product at [murmi.org](https://murmi.org) is operated by [Carbon Copy Association](https://carbon-copy.org). This repository is the source code you can run yourself.

## Why?

- Spoken workshops produce insight that disappears when the meeting ends.
- Live captions are not enough: groups need the *claims* people are actually making.
- Anonymous votes show where a room agrees, disagrees, or is split — without putting anyone on the spot.
- Common-ground drafts and end-of-session reports turn a discussion into something the group can take away.

## Research origins

Murmi grew out of research led by Joshua C. Yang at the Computational Social Science Lab, ETH Zurich. The research team developed the original concept and continues to guide the platform’s research direction.

## Prerequisites

- **Python 3.10+**
- **Node.js 18+** (20 is what CI uses)
- **OpenAI API key** (optional) — realtime captions, final transcription, and claim extraction. Leave the placeholder in `.env` to run in mock mode.
- **PostgreSQL** (optional) — leave `POSTGRES_HOST` empty for in-memory sessions that reset on restart.

## Install and quick start

```bash
cp .env.example .env
# Edit .env and add your OPENAI_API_KEY if you want live transcription

./start.sh
```

This installs dependencies, starts the FastAPI backend on port 8000 and the Vite frontend on port 5173, and opens the browser. The terminal also prints a LAN URL so phones on the same Wi-Fi can join.

### How a session works

1. One person creates a session (optionally with a topic). Others join with a 6-character code.
2. The session creator is the **host recorder** — only that browser opens the microphone.
3. Everyone else follows captions and votes. They do not send audio.
4. AI extracts claims from completed speaker turns.
5. When enough claims accumulate (5 per round by default), the group votes agree/disagree. Votes are anonymous.
6. The cycle repeats. Earlier claims stay votable.
7. The host can generate a common-ground mediation statement and a session report.

UI languages: English, German, French, Italian, and Traditional Chinese. Transcription can follow a per-speaker language preference or auto-detect.

### Testing without an API key

1. Run `./start.sh` with `.env` left as `OPENAI_API_KEY=your-key-here`.
2. Create a session in the browser.
3. Inject mock transcript entries:

```bash
curl -X POST http://localhost:8000/api/sessions/YOUR_CODE/mock
```

Run this a few times. Mock transcript lines and statements appear automatically.

## Configuration

Copy [`.env.example`](.env.example) to `.env`. Never commit `.env`.

| Variable | Purpose |
| --- | --- |
| `OPENAI_API_KEY` | Required for live transcription and claim extraction. Placeholder enables mock mode. |
| `OPENAI_REALTIME_TRANSCRIPTION_MODEL` | Realtime caption model (default `gpt-4o-transcribe`). |
| `OPENAI_FINAL_TRANSCRIPTION_MODEL` | Final-pass transcription model. |
| `POSTGRES_HOST` | Empty = in-memory. Set to `localhost` (or your host) to persist sessions. |
| `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | Database connection. Defaults are local-dev only. |
| `SESSION_TTL_HOURS` | With billing off and `SESSION_RETENTION_ENFORCED=1`: how long a new session and its content live before deletion (default 48). Ignored otherwise. |
| `SESSION_RETENTION_ENFORCED` | Billing off only. Empty (default) = sessions are never deleted. `1` = delete sessions once their stored expiry passes. With billing on, retention is always enforced (see below). |
| `SESSION_PURGE_INTERVAL_MINUTES` | How often expired sessions are swept. |
| `BILLING_MODE` | `off` keeps the open self-host behaviour: no account needed, every feature, no metering. `on` enables organiser accounts, plans and metering (needs Postgres, one backend worker). When unset, billing is on if and only if `STRIPE_SECRET_KEY` is set. |
| `STRIPE_SECRET_KEY` | Stripe API key (`sk_...` placeholder here; keep the real one in `.env`). Setting it turns billing on unless `BILLING_MODE=off`. |
| `STRIPE_WEBHOOK_SECRET` | Signing secret (`whsec_...`) of the webhook endpoint `/api/stripe/webhook`. Without it the endpoint refuses every event. |
| `PUBLIC_BASE_URL` | Public origin of the app (for example `https://murmi.example.org`). Used for Checkout and portal return URLs and links in mails. Required whenever admin or billing is configured, unless `MURMI_LOCAL_DEV=1`. |
| `MURMI_LOCAL_DEV` | `1` on a developer machine only: lets admin or billing start without `PUBLIC_BASE_URL` and treats the server as local (no Secure admin cookie, debit test tool on, warnings instead of refusals). A live Stripe key still counts as public. Never set it on a server. |
| `ADMIN_EMAIL` | Email of the one admin account that signs in at `/admin` (compared case-insensitively). |
| `ADMIN_PASSWORD_HASH` | Preferred in production: the admin password as a `pbkdf2$...` hash (see `.env.example` for the one-line command). When set, `ADMIN_PASSWORD` is ignored. |
| `ADMIN_PASSWORD` | Plaintext admin password, for local use. A public deployment refuses to start when it is shorter than 16 characters. Changing it signs the admin out everywhere. |
| `ADMIN_TOKEN` | Optional. `Authorization: Bearer` secret for scripts calling `/api/admin/*`. Empty = no Bearer access. With neither this nor `ADMIN_EMAIL` and a password, every `/api/admin/*` route answers 404. |
| `TURNSTILE_SECRET_KEY` | Cloudflare Turnstile secret for sign-up and the partner form. Empty skips the check (development only). |
| `BILLING_ALLOW_INSECURE_DEV` | `1` lets a non-local **test** deployment start with billing on while Turnstile, SMTP, the webhook secret or `PUBLIC_BASE_URL` are missing (warnings only). Never with a live Stripe key, and never without a real `HOST_AUTH_SECRET`. |

With admin or billing configured, startup refuses an empty `PUBLIC_BASE_URL` unless `MURMI_LOCAL_DEV=1`. With billing on, a public deployment (a non-localhost `PUBLIC_BASE_URL`, or any live Stripe key) refuses to start unless `PUBLIC_BASE_URL`, `TURNSTILE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `SMTP_HOST` and a non-default `HOST_AUTH_SECRET` are all set. Local development on localhost with a test key starts with warnings. `EMAIL_VERIFICATION_REQUIRED=false` temporarily skips email confirmation (for example until SMTP is configured); keep it on in production.

**Retention:** with billing on, each session is deleted with all its content (transcript, cards, votes, participants, results and reports) when its plan's retention ends: Free 48 hours and Community 90 days after creation. Pro, Organisation, Partner and Event Pass sessions are never deleted. An upgrade extends retention; a downgrade or lapse never shortens it. Sessions that are live or recording are skipped until they end. The first start with enforcement gives every existing session a fresh countdown from that moment, so nothing is deleted on deploy; older sessions with no owner account are kept indefinitely.

**Self-hosting:** set `BILLING_MODE=off` (or leave `STRIPE_SECRET_KEY` empty) to run Murmi exactly as before: no sign-in for hosts, all features, any model, no usage limits, and no automatic deletion unless you set `SESSION_RETENTION_ENFORCED=1`. Billing details for operators are in [`docs/billing-runbook.md`](docs/billing-runbook.md).

Production microphone access on phones needs HTTPS. After deploying the backend (see [`deploy.sh`](deploy.sh)), run [`setup-https.sh`](setup-https.sh) with your domain.

## Architecture

```text
Host browser  --audio-->  FastAPI + WebSockets  --OpenAI-->  captions + claims
Other browsers <----------------- votes, tallies, reports ----------------
```

- **Frontend:** React 18 + Vite (`frontend/`).
- **Backend:** FastAPI (`backend/app/`). Host-only audio; non-host recording frames are ignored.
- **Persistence:** optional Postgres via SQLAlchemy async; otherwise in-memory.
- **Analysis:** claim extraction, Pol.is-inspired opinion clustering, common-ground drafts, HTML reports.
- **Offline analysis scripts:** [`data-analysis/`](data-analysis/) converts session exports and builds aggregate reports. Raw session files and generated reports are gitignored.

Live captions are intentionally tentative. Each completed speech item is buffered and run through a final transcription pass before it is stored and used for claims.

## What works today

- Multi-device join via session code
- Host-only live audio, realtime captions, and final transcription
- Per-speaker language preference
- AI claim extraction and anonymous agree/disagree voting
- Common-ground mediator (opinion clusters + a shared draft)
- Session reports and opinion-landscape analysis
- Optional Postgres persistence and session TTL
- Mock mode without an API key
- Deploy helpers (`deploy.sh`, `setup-https.sh`, PM2 `ecosystem.config.js`)

## Troubleshooting

- **No captions / no claims:** confirm `OPENAI_API_KEY` is set, or use the mock `curl` endpoint above.
- **Mic button missing on a phone:** use HTTPS (or `localhost`). Browsers block `getUserMedia` on insecure origins.
- **Phones cannot join:** use the LAN URL printed by `start.sh`, and allow port 5173 (dev) or 8000 (production build served by the backend).
- **Sessions vanish after restart:** set `POSTGRES_HOST` and run Postgres; in-memory mode is the default.
- **Do not commit** `.env`, `data-analysis/sessions/`, or `data-analysis/reports/`. They can contain secrets or participant data.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, tests, and the pull-request process. Please read the [Code of Conduct](CODE_OF_CONDUCT.md).

## Security

Report vulnerabilities privately. Do not file public issues for security problems. See [SECURITY.md](SECURITY.md).

## License

MIT. See [LICENSE](LICENSE). Copyright 2026 Carbon Copy Association.
