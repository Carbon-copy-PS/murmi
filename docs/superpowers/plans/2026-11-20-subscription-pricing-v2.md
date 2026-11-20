# Murmi Subscriptions & Pricing v2 — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the staged v1 token/USD billing scaffolding with the v2 model: verified organiser accounts, per-audio-stream minute metering, CHF plans (Free / Community / Pro / Organisation / Event Pass / Partner) sold through Stripe Checkout + Customer Portal. The plan also covers the pricing page, the in-room upgrade flow with a grace buffer, and the plan-gated Pro and Organisation features.

**Architecture:** Server-side **entitlements** are computed from one place, `backend/app/entitlements.py`. They combine the plan, subscription status, event passes and nonprofit status into a frozen `Entitlements` object. Every gate (WebSocket handlers, REST routes, retention) reads from it. **Metering** counts the seconds of PCM audio that are actually forwarded to the transcription provider, per stream. It debits a ledger in the order event pass → subscription allowance → free trial. **Stripe** sits behind a thin `stripe_gateway.py` so tests inject a fake. Webhooks plus a synchronous confirm-on-return write the same idempotent `apply_stripe_state()`. `BILLING_MODE=off` keeps today's open, account-free behaviour for self-hosters and tests.

**Tech Stack:** FastAPI + SQLAlchemy async (Postgres), `stripe` Python SDK, Cloudflare Turnstile, SMTP (stdlib `smtplib` via `asyncio.to_thread`), React 18 + Vite, i18next (en/de/fr/it/zh), `unittest` + FastAPI `TestClient`.

**Spec:** `docs/superpowers/specs/2026-11-20-murmi-pricing-brief-v2.pdf` (Murmi — Subscription & Pricing Brief v2, Nov 20 2026)

**Starting point:** On branch `dev`, the following work is **staged, not committed**: `billing.py`, `plans.py`, `test_billing.py`, `host-dashboard.jsx`, `plan-picker.jsx`, plus edits to `main.py`, `db.py`, `session.py` and `analysis.py`. That code is v1: tokens, USD, a 14-day trial, participant caps and feature-locked common ground. Task 0 commits it as a baseline so the v2 diff is reviewable. Later tasks rewrite it in place rather than layering on top.

---

## Decisions on the brief's open questions (defaults — all env-configurable)

| Open question | Default chosen | Where it lives |
|---|---|---|
| Grace buffer: 20 min or a share? | **20 min**, once per billing period per account; only reachable while a recording that started with time left is live | `GRACE_BUFFER_MINUTES=20` |
| Community presenter mode? | **Yes** (as in the feature table) | `plans.py` feature flag |
| Standard / Enhanced models, multiplier | Standard `gpt-4o-mini`; Enhanced `ANALYSIS_MODEL_ENHANCED` (default `gpt-4.1-mini`, must pass the eval tool before enabling); multiplier **2.0** | `ANALYSIS_MODEL_STANDARD`, `ANALYSIS_MODEL_ENHANCED`, `ENHANCED_MULTIPLIER` |
| VAT / prices incl. VAT | Not registered: prices shown as plain CHF; `PRICES_INCLUDE_VAT=false` adds no VAT copy. When true, the copy says "incl. VAT" and Stripe Tax is switched on in the Dashboard (no code change) | env + i18n |
| Partner day rate / minimum | Not shown anywhere; Partner card is "Contact us" | — |
| DPA / where audio is processed | FAQ text states OpenAI (US) as subprocessor; DPA is a static PDF link for Organisation, configured by `DPA_URL` | env + FAQ i18n |
| Failed payment "fall back to Free retention rules without deleting data" | After the 7-day grace the account is treated as Free for **new** sessions and AI time. **Existing sessions keep their current expiry and are never shortened or purged because of a lapse.** | `entitlements.py` |
| Event Pass "for one event" | A pass backs any sessions the organiser opts in during its 30 days until its 180 min are used; those sessions get Pro features and unlimited retention permanently | `entitlements.py` |
| Annual billing | Built behind `ANNUAL_BILLING_ENABLED=false`; toggle hidden while false | env |

These are defaults so the build is not blocked. Each one is a single constant or env var, so Carbon Copy can change it without a code change.

## Global Constraints

- Currency **CHF** everywhere (Stripe prices, UI, emails). No USD remains. `price_usd` is renamed to `price_chf`.
- Prices: Free 0 · Community 12/mo · Pro 39/mo · Organisation 149/mo · Event Pass 19 one-time · Partner "Contact us".
- Allowances: Free **30 min once per verified organiser** (lifetime, not monthly) · Community **180 min/mo** · Pro **720 min/mo** · Organisation **3000 min/mo** · Event Pass **180 min, valid 30 days**.
- Retention: Free **48 h** · Community **90 days** · Pro **unlimited** · Organisation **unlimited + archive** · Event-Pass sessions **unlimited**.
- **Participant numbers are never capped.** Delete `max_participants`, `room_has_capacity` and the `room_full` path.
- Paid allowances reset monthly; **unused time does not roll over**. **No automatic overage charges.**
- Nonprofit/research discount **50%** on Community, Pro, Organisation only (never Event Pass). Applied as a Stripe coupon, renewed yearly.
- One unit is shown to organisers: **minutes of "AI-powered discussion time"**. The word "token" must never appear in UI or i18n strings.
- Exact copy (all 5 locales, English verbatim):
  - usage explainer: "You use discussion time while Murmi is listening. Each room counts separately."
  - nonprofit line: "Nonprofit, school or research project? Get 50% off."
  - homepage line: "Start free. Upgrade as your conversations grow."
- **Participants never see payment prompts, limits, banners, prices or plan names.** Only the session's billing owner sees billing UI.
- At 80% used, show a quiet banner to the host only. At 100% during live recording, allow up to 20 min of grace; after that AI processing pauses while voting and existing cards keep working.
- Metering and every allowance check run server-side; client numbers are informational.
- On-demand synthesis (common ground, report narrative, recommendations) is unmetered but rate-limited per session.
- `BILLING_MODE=off` (default when `STRIPE_SECRET_KEY` is empty) must keep current behaviour: no account needed, all features, no metering. Self-hosters can use any model.
- `BILLING_MODE=on` requires Postgres (`POSTGRES_HOST` set); otherwise startup fails with a clear error.
- Single backend worker (PM2 runs one uvicorn). The in-memory ledger depends on this; startup asserts `WEB_CONCURRENCY` is unset or `1`.
- Secrets only in `.env` (gitignored). `.env.example` lists names with placeholder values only.

## Review Focus

1. **Webhook arrives late, twice, or out of order** (e.g. `subscription.updated` before `checkout.session.completed`). Expected: the organiser who returns from Checkout is upgraded immediately (confirm-on-return), duplicates are no-ops, and the final state always equals Stripe's current subscription object. → tests in Task 9.
2. **Allowance runs out mid-recording, then host stops/starts the mic to farm grace.** Expected: grace is granted at most once per period per account, a new recording with 0 min left and grace spent is refused before it starts, and participants see no change except captions stopping. → tests in Task 5.
3. **Organiser has two rooms recording at once on Community/Pro.** Expected: the second `set_recording true` is refused (`concurrent_streams`); on Organisation both run and both are debited separately. → test in Task 5.
4. **Payment fails and the 7-day grace ends while the organiser has a 60-day-old Community session.** Expected: that session is not deleted or shortened, new sessions get 48 h, and AI time falls back to whatever is left of the free trial. → test in Task 3.
5. **Organiser upgrades from inside a live room and returns.** Expected: they land back in the same room as host, the allowance is active without a reload loop, and the paused-AI state clears so the mic can restart. → test in Task 9 (confirm endpoint) and manual check in Task 12.

---

## File Structure

**Backend — create**
- `backend/app/plans.py` (rewrite) — static v2 catalogue: `Plan`, `PlanFeatures`, ids `free|community|pro|organisation|event_pass|partner`, allowances, retention, lookup keys.
- `backend/app/accounts.py` — organiser accounts: signup, login, email verification, password reset, Turnstile check, signup throttling, canonical email, account deletion. (Replaces the account half of `billing.py`.)
- `backend/app/entitlements.py` — `Entitlements` dataclass + `entitlements_for(account, now)` + `session_entitlements(session, now)`; the only place plan rules are decided.
- `backend/app/metering.py` — `Ledger`: per-stream second counting, debit order, enhanced multiplier, grace state, concurrency caps, period resets, spend alerts.
- `backend/app/stripe_gateway.py` — the only module importing `stripe`; `StripeGateway` protocol + `RealStripeGateway` + `FakeStripeGateway` (tests).
- `backend/app/billing.py` (rewrite) — checkout, portal, confirm, webhook handling, `apply_stripe_state()`, nonprofit coupon application, admin actions.
- `backend/app/mailer.py` — `send_mail(to, subject, text)`; logs to console when `SMTP_HOST` empty.
- `backend/app/routes_billing.py` — FastAPI `APIRouter` for `/api/auth/*`, `/api/billing/*`, `/api/stripe/webhook`, `/api/nonprofit/*`, `/api/partner/contact`, `/api/admin/*`, `/api/account/*`. Keeps `main.py` from growing.
- `backend/scripts/stripe_setup.py` — idempotent creation of products, prices (lookup keys), coupon and portal configuration in the sandbox.
- `backend/tools/usage_report.py` — Phase 1 economics: per-session minutes, tokens, model and estimated CHF cost from `usage_events`.
- `backend/tools/benchmark_extraction.py` — replays a transcript fixture at 15/60/120 min through claim extraction with a chosen model; prints tokens, cost and claim count.
- Tests: `backend/tests/test_plans.py`, `test_accounts.py`, `test_entitlements.py`, `test_metering.py`, `test_stripe_billing.py`, `test_billing_ws.py`, `test_retention.py`, `test_pro_features.py`, `test_org_features.py`. Delete `test_billing.py`; its still-valid cases move into these files.

**Backend — modify**
- `backend/app/db.py` — new tables/columns (Task 2); remove `tokens_*`.
- `backend/app/session.py` — `owner_account_id`, `entitlement_source`, `analysis_quality`, `transcription_model`, `ai_paused`, `room_group_id`, `branding`; drop capacity code.
- `backend/app/analysis.py` — model chosen per call from a contextvar set by session quality; usage records `model`.
- `backend/app/main.py` — mount router; replace v1 gates with entitlements; metering hook in `audio_frame`/`audio_chunk`/`set_recording`; retention on create/upgrade; rate limits.
- `backend/requirements.txt` — add `stripe` (pin to the newest release at install time, e.g. `stripe==<x.y.z>`).
- `.env.example` — new variables (Task 1).

**Frontend — create**
- `frontend/src/components/pricing/index.jsx` (`/pricing`), `pricing/PlanCard.jsx`, `pricing/ComparisonTable.jsx`, `pricing/Faq.jsx`, `pricing/plan-catalogue.js` (fetches `/api/plans`).
- `frontend/src/components/account/` — `AuthForm.jsx` (sign up / in / reset, Turnstile), `VerifyEmail.jsx` (`/verify`), `ResetPassword.jsx` (`/reset`), `NonprofitForm.jsx` (`/nonprofit`), `PartnerContact.jsx`.
- `frontend/src/components/billing/` — `UsageMeter.jsx`, `HostBillingBanner.jsx` (80% / grace / paused), `UpgradeDialog.jsx`, `PreStartWarning.jsx`.
- `frontend/src/utils/billing-api.js` — fetch wrappers for all billing routes.

**Frontend — modify**
- `main.jsx` (routes `/pricing`, `/verify`, `/reset`, `/nonprofit`, `/dashboard`, `/admin`), `SessionJoin.jsx` (Pricing nav + homepage line + sign-in before hosting), `session-room.jsx` (billing banners for owner only), `host-dashboard.jsx` (rewrite), delete `plan-picker.jsx`, `settings-panel/index.jsx` (analysis quality, transcription model, branding), `final-report/*` (branding, exports), i18n `*.json`.

---

## Phase 0 — Baseline

### Task 0: Commit the staged v1 scaffolding as a baseline

**Files:** none new.

- [ ] **Step 1:** Run `cd backend && .venv/bin/python -m unittest discover -s tests -t .. -v`. Expected: all pass (record any failure in the commit message rather than fixing it here).
- [ ] **Step 2:** Run `cd frontend && npm run build`. Expected: build succeeds.
- [ ] **Step 3:** Commit:
```bash
git commit -m "chore: baseline v1 host accounts and token billing scaffolding"
```

---

## Phase 1 — Economics (instrumentation, ships first, needed by Phase 2 numbers)

### Task 1: Usage telemetry + benchmark tools + env surface

**Files:**
- Modify: `backend/app/analysis.py` (usage bucket records `(model, prompt_tokens, completion_tokens)` not just totals)
- Create: `backend/tools/usage_report.py`, `backend/tools/benchmark_extraction.py`, `backend/tests/fixtures/transcript_120min.json` (synthetic, ~240 turns generated from existing mock lines in `main.py` mock endpoint)
- Modify: `.env.example`
- Test: `backend/tests/test_usage_telemetry.py`

**Interfaces:**
- Produces: `analysis.begin_usage() -> Token`, `analysis.end_usage(token) -> list[LlmUsage]` where `LlmUsage = (model: str, prompt_tokens: int, completion_tokens: int)`; `COST_TABLE: dict[str, tuple[float, float]]` (USD per 1M in/out) in `backend/app/plans.py`; `estimate_cost_chf(usages: list[LlmUsage], audio_seconds: float, transcription_model: str) -> float`.

- [ ] **Step 1: Failing test** `test_end_usage_returns_per_model_rows` — a fake response with `usage.prompt_tokens=100, completion_tokens=20` under model `gpt-4o-mini` yields `[("gpt-4o-mini", 100, 20)]`. Also `test_estimate_cost_for_one_hour_audio_only` — `estimate_cost_chf([], 3600, "gpt-4o-transcribe")` is between `0.30` and `0.40` (CHF; $0.006/min × 60 with `USD_TO_CHF=0.9`).
- [ ] **Step 2:** Run `python -m unittest backend.tests.test_usage_telemetry -v` → FAIL.
- [ ] **Step 3:** Implement. `usage_report.py` CLI: `python -m backend.tools.usage_report --since 2026-11-01` prints one row per session: `session_id, owner, stream_minutes, billed_minutes, llm_tokens_by_model, est_cost_chf`. `benchmark_extraction.py --minutes 15|60|120 --model <id>` replays the fixture through `extract_statements` in 20-second windows and prints call count, total tokens, est cost, claim count. It exits with an error unless `OPENAI_API_KEY` is real.
- [ ] **Step 4:** Add to `.env.example`, with comments: `BILLING_MODE`, `STRIPE_SECRET_KEY`, `STRIPE_PUBLISHABLE_KEY`, `STRIPE_WEBHOOK_SECRET`, `PUBLIC_BASE_URL`, `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET_KEY`, `SMTP_HOST/PORT/USER/PASSWORD/FROM`, `ADMIN_TOKEN`, `OPS_ALERT_EMAIL`, `GRACE_BUFFER_MINUTES=20`, `ENHANCED_MULTIPLIER=2.0`, `ANALYSIS_MODEL_STANDARD=gpt-4o-mini`, `ANALYSIS_MODEL_ENHANCED=gpt-4.1-mini`, `ENHANCED_ANALYSIS_ENABLED=false`, `TRANSCRIPTION_MODELS=gpt-4o-transcribe,gpt-4o-mini-transcribe`, `DAILY_AI_SPEND_ALERT_CHF=50`, `DAILY_AI_SPEND_HARD_LIMIT_CHF=200`, `ACCOUNT_DAILY_MINUTES_CAP=600`, `ANNUAL_BILLING_ENABLED=false`, `PRICES_INCLUDE_VAT=false`, `DPA_URL=`, `USD_TO_CHF=0.9`. `HOST_AUTH_SECRET` already exists.
- [ ] **Step 5:** Tests pass; commit `feat(economics): per-model usage telemetry and benchmark tools`.

> Phase 1 benchmarking runs (15/60/120 min, Enhanced candidates) are an **ops activity** done with these tools once a real key is in place. The results feed `ENHANCED_MULTIPLIER` and the allowance constants. No code is blocked on them.

---

## Phase 2 — Accounts and metering

### Task 2: Plan catalogue v2 + schema migration

**Files:**
- Rewrite: `backend/app/plans.py`
- Modify: `backend/app/db.py`
- Test: `backend/tests/test_plans.py`

**Interfaces — Produces:**
```python
PlanId = Literal["free","community","pro","organisation","event_pass","partner"]
@dataclass(frozen=True)
class PlanFeatures:
    custom_cg_instructions: bool; pdf_export: bool; data_export: bool
    presenter_mode: bool; cohosts: bool; facilitator_review: bool; templates: bool
    branding: Literal["shown","removed","own_logo"]
    team_workspace: bool; parallel_rooms: bool; workshop_structure: bool
    research_export: bool; audit_log: bool; invoice_billing: bool; priority_support: bool
    enhanced_analysis: bool; transcription_model_choice: bool; byok: bool
@dataclass(frozen=True)
class Plan:
    id: PlanId; name: str; price_chf: Decimal | None; billing: Literal["free","monthly","one_time","custom"]
    allowance_minutes: int | None   # None = custom (partner)
    retention_days: int | None      # None = unlimited
    archive: bool; max_concurrent_streams: int; max_cohosts: int
    stripe_lookup_key: str | None; nonprofit_eligible: bool; recommended: bool
    features: PlanFeatures
PLANS: dict[str, Plan]; PUBLIC_PLAN_ORDER = ("free","community","pro","organisation")
def get_plan(plan_id: str | None) -> Plan | None
def plan_public(plan: Plan) -> dict   # camelCase, no stripe ids, minutes not tokens
def pcm16_seconds(pcm: bytes, sample_rate: int = 24000) -> float   # kept
```
Values (from spec): retention_days free=2 (48 h), community=90, pro/org/event_pass/partner=None. max_concurrent_streams free=1, community=1, pro=1, event_pass=1, organisation=10, partner=10. max_cohosts free=0, community=0, pro=4, event_pass=4, organisation=10, partner=10. stripe_lookup_key: `murmi_community_monthly`, `murmi_pro_monthly`, `murmi_organisation_monthly`, `murmi_event_pass`. Feature booleans follow the brief's "Features by plan" table and "Model choice" table exactly. Event Pass = Pro features. Partner = Organisation features + `byok=True`.

DB (in `db.py` `init()` with `ADD COLUMN IF NOT EXISTS` / `CREATE TABLE IF NOT EXISTS`, the established pattern):
- `hosts` → add `email_verified_at timestamptz null`, `canonical_email varchar(320) index`, `stripe_customer_id varchar(64) unique null`, `nonprofit_status varchar(16) default 'none'` (`none|pending|approved|rejected`), `nonprofit_until timestamptz null`, `trial_seconds_used int default 0`, `brand_logo_url text null`, `deleted_at timestamptz null`, `signup_ip_hash varchar(64) null`.
- `subscriptions` → replace `tokens_used/tokens_limit` with `stripe_subscription_id varchar(64) unique null`, `status varchar(24)` (`active|trialing|past_due|canceled|incomplete|unpaid`), `cancel_at_period_end bool`, `seconds_used int`, `grace_seconds_used int`, `past_due_since timestamptz null`, `pending_plan_id varchar(32) null`. Migration: `UPDATE subscriptions SET plan_id='free' WHERE plan_id IN ('trial','circle','commons') AND stripe_subscription_id IS NULL`.
- new `event_passes(id, host_id, stripe_payment_intent_id unique, purchased_at, expires_at, seconds_total, seconds_used, refunded_at null)`.
- new `stripe_events(id varchar primary key, type, received_at)` — webhook idempotency.
- new `nonprofit_applications(id, host_id, org_name, registry_or_website, intended_use, category, status, created_at, reviewed_at, reviewer_note)`.
- new `auth_tokens(token_hash primary key, host_id, purpose ('verify'|'reset'), expires_at, used_at)`.
- `usage_events` → add `stream_id varchar(64)`, `seconds_raw float`, `seconds_billed float`, `model varchar(64)`, `prompt_tokens int`, `completion_tokens int`, `source varchar(16)` (`subscription|trial|pass|grace|unmetered`).
- `sessions` → rename usage of `owner_host_id` stays; add `entitlement_source varchar(64)` (`plan` or `pass:<id>`), `analysis_quality varchar(16) default 'standard'`, `transcription_model varchar(64) null`, `ai_paused bool default false`, `room_group_id varchar(12) null`, `archived_at timestamptz null`, `template_id varchar(64) null`.
- new `session_templates(id, host_id, workspace_id null, name, config jsonb, created_at)`; `workspaces(id, name, owner_host_id, created_at)`; `workspace_members(workspace_id, host_id, role, invited_email, joined_at)`; `audit_events(id, session_id, actor, kind, payload jsonb, created_at)`.

- [ ] **Step 1: Failing tests** in `test_plans.py`:
  - `test_public_order_and_prices` — `[p.id for p in public]==["free","community","pro","organisation"]`, prices `0,12,39,149` CHF, `community.recommended is True`.
  - `test_allowances_minutes` — 30, 180, 720, 3000; event_pass 180.
  - `test_participants_never_capped` — `Plan` has no `max_participants` attribute; `plan_public()` has no `maxParticipants` key.
  - `test_feature_matrix_matches_brief` — table-driven over every row of the brief's two tables (e.g. `presenter_mode` free False / community True; `data_export` community False / pro True; `branding` = shown, shown, removed, own_logo; `byok` only partner; `enhanced_analysis` pro/org/partner).
  - `test_no_token_words_in_public_payload` — `"token"` not in `json.dumps(plan_public(p)).lower()` for every plan.
  - `test_nonprofit_eligibility` — community/pro/organisation True; free/event_pass/partner False.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement `plans.py`; add the tables/columns in `db.py`. Remove `room_has_capacity` and `host_seat_available` from `session.py`, and the `room_full` branch in `main.py`.
- [ ] **Step 4:** Tests pass. Then run the server against local Postgres (`./start.sh`) twice, to show the migration is idempotent on an existing DB. Expected: no errors in the log.
- [ ] **Step 5:** Commit `feat(plans): v2 CHF plan catalogue and billing schema`.

### Task 3: Entitlements resolver

**Files:** Create `backend/app/entitlements.py`; Test `backend/tests/test_entitlements.py`

**Interfaces:**
- Consumes: `plans.get_plan`, `Plan`, `PlanFeatures`.
- Produces:
```python
@dataclass(frozen=True)
class AccountState:   # plain snapshot, built by accounts/billing from DB rows
    host_id: str; email_verified: bool; plan_id: str; sub_status: str | None
    period_start: datetime | None; period_end: datetime | None
    past_due_since: datetime | None; seconds_used: int; grace_seconds_used: int
    trial_seconds_used: int; passes: tuple[PassState, ...]; nonprofit: bool
@dataclass(frozen=True)
class PassState: id: str; expires_at: datetime; seconds_total: int; seconds_used: int; refunded: bool
@dataclass(frozen=True)
class Entitlements:
    effective_plan_id: str; features: PlanFeatures; retention_days: int | None
    max_concurrent_streams: int; max_cohosts: int
    subscription_seconds_left: int; trial_seconds_left: int; pass_seconds_left: int
    grace_seconds_left: int; ai_allowed: bool; block_reason: str | None
    past_due: bool; past_due_days_left: int | None
def entitlements_for(state: AccountState, now: datetime, *, session_source: str | None = None) -> Entitlements
def session_entitlements(session, now: datetime) -> Entitlements   # BILLING_MODE=off or ownerless+off → all-features "open" entitlements
def retention_expiry(ent: Entitlements, created_at: float) -> float | None   # used by Task 7
PAST_DUE_GRACE_DAYS = 7
```
Rules (the decisions above, encoded once):
- `email_verified False` → `ai_allowed False, block_reason "email_unverified"`.
- Paid sub `active|trialing` → plan features. `past_due` within 7 days of `past_due_since` → still plan features, `past_due True`. Past 7 days, or `canceled|unpaid|incomplete_expired`, or no sub → `effective_plan_id "free"`.
- `session_source = "pass:<id>"` with that pass valid (not expired, not refunded, seconds left) → Pro features, retention None, and only pass seconds count as available.
- Seconds left = `allowance*60 - seconds_used` (floored at 0) for subs; trial = `1800 - trial_seconds_used`; passes = sum over valid passes.
- `ai_allowed` = any applicable seconds left > 0 OR grace left > 0. `block_reason` ∈ `{"email_unverified","allowance_exhausted",None}`.
- Global kill switch is not here (see metering).

- [ ] **Step 1: Failing tests:**
  - `test_unverified_email_blocks_ai`
  - `test_free_has_30_minutes_once` — trial_seconds_used=1800 → `trial_seconds_left==0` and still 0 after a month passes.
  - `test_community_full_allowance` — 10800 s left at seconds_used=0.
  - `test_past_due_keeps_plan_for_7_days_then_free` — at day 6.9 plan `pro`, `past_due_days_left==1`; at day 7.01 `effective_plan_id=="free"`, `retention_days==2`.
  - `test_canceled_falls_back_to_free_without_touching_sessions` — returns free entitlements. (Retention for existing sessions is covered in Task 7.)
  - `test_event_pass_session_gets_pro_features` — `features.cohosts True`, `retention_days None`.
  - `test_expired_or_refunded_pass_gives_nothing`.
  - `test_unused_time_does_not_roll_over` — a state built for the new period has `seconds_used=0` and left equals exactly one allowance (enforced by the reset in Task 9; asserted here on the resolver input).
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** PASS.
- [ ] **Step 5:** Commit `feat(billing): single entitlements resolver`.

### Task 4: Organiser accounts — verification, Turnstile, abuse checks, reset, deletion

**Files:** Create `backend/app/accounts.py`, `backend/app/mailer.py`, `backend/app/routes_billing.py` (auth part); Modify `backend/app/main.py` (mount router, startup checks); Test `backend/tests/test_accounts.py`

**Interfaces — Produces:**
```python
class AccountError(Exception): code: str
async def verify_turnstile(token: str | None, remote_ip: str | None) -> bool  # True when TURNSTILE_SECRET_KEY empty (dev)
def canonical_email(email: str) -> str   # lowercases; for gmail/googlemail strips dots and +suffix; others strip +suffix
class AccountDirectory:   # replaces HostDirectory's account half; in-memory cache + db write-through
    async def signup(email, password, *, turnstile_token, ip) -> Host
    async def authenticate(email, password) -> Host
    async def issue_token(host_id, purpose: Literal["verify","reset"]) -> str   # 32-byte urlsafe; stores sha256; verify 48h, reset 1h
    async def verify_email(token) -> Host
    async def reset_password(token, new_password) -> Host
    async def delete_account(host_id) -> None
    def state(host_id, now) -> AccountState
accounts: AccountDirectory
```
Routes: `POST /api/auth/signup {email,password,turnstileToken}`; `POST /api/auth/login`; `POST /api/auth/logout`; `GET /api/auth/me`; `POST /api/auth/verify {token}`; `POST /api/auth/resend-verification` (max 3/hour/account); `POST /api/auth/forgot {email}` (always 200, no account enumeration); `POST /api/auth/reset {token,password}`; `DELETE /api/account` (cancels Stripe sub immediately via gateway, marks `deleted_at`, anonymises email, keeps sessions until their expiry).

Abuse rules (light, privacy-conscious): Turnstile on signup. The trial is keyed on `canonical_email`: a second account with the same canonical email gets `trial_seconds_used=1800` at creation. At most 5 signups per `sha256(ip + HOST_AUTH_SECRET)` per 24 h; the hash is stored, never the raw IP. No card, no phone. Login: at most 10 failed attempts per email per 15 min (`429 too_many_attempts`). Password ≥ 8 chars.

Startup (`lifespan`): if `BILLING_MODE=on` and `not db.enabled` → raise `RuntimeError("BILLING_MODE=on requires Postgres")`. If `HOST_AUTH_SECRET` is `change-me`/empty while `PUBLIC_BASE_URL` starts with `https://` → refuse to start. `WEB_CONCURRENCY` > 1 → refuse.

- [ ] **Step 1: Failing tests** (TestClient, `BILLING_MODE=on`, fake db adapter with an in-memory dict):
  - `test_signup_sends_verification_and_session_create_requires_verified` — signup → mailer outbox has a link with `/verify?token=`; `POST /api/sessions` → 403 `email_unverified`; after verify → 200.
  - `test_turnstile_failure_rejected` — with secret set and verifier patched to False → 400 `captcha_failed`.
  - `test_plus_alias_gets_no_second_trial` — `a+1@gmail.com` after `a@gmail.com` → `/api/auth/me` `trialMinutesLeft == 0`, signup still succeeds.
  - `test_ip_signup_throttle` — 6th signup same IP in 24 h → 429 `signup_throttled`.
  - `test_forgot_password_does_not_enumerate` — unknown email → 200, no mail sent.
  - `test_reset_token_single_use_and_expires`.
  - `test_delete_account_cancels_subscription` — fake gateway records `cancel_subscription(id)`.
  - `test_billing_off_needs_no_account` — `BILLING_MODE=off`: `POST /api/sessions` without cookie → 200 (today's behaviour).
- [ ] **Step 2:** FAIL. **Step 3:** Implement; `mailer.send_mail` uses `smtplib.SMTP_SSL`/`starttls` in `asyncio.to_thread`. With no `SMTP_HOST` it prints the mail to stdout, which is how local dev reads verification links. **Step 4:** PASS.
- [ ] **Step 5:** Commit `feat(accounts): verified organiser accounts with trial protection`.

### Task 5: Per-stream metering, grace buffer, caps and spend alerts

**Files:** Create `backend/app/metering.py`; Modify `backend/app/main.py` (`audio_frame`, `audio_chunk`, `set_recording`, disconnect cleanup, periodic flush task); Test `backend/tests/test_metering.py`, `backend/tests/test_billing_ws.py`

**Interfaces:**
- Consumes: `entitlements_for`, `AccountState`, `accounts.state()`.
- Produces:
```python
@dataclass
class DebitResult:
    status: Literal["ok","warn_80","grace_started","grace","paused","blocked"]
    seconds_left: int; grace_seconds_left: int
class Ledger:
    def start_stream(session_id, stream_id, host_id, *, source: str, quality: str, now) -> str | None   # None=ok else reason: "allowance_exhausted"|"concurrent_streams"|"email_unverified"|"daily_cap"|"global_spend_limit"|"no_owner"
    def debit(stream_id, raw_seconds: float, now) -> DebitResult
    def end_stream(stream_id) -> None
    def active_streams(host_id) -> int
    def reset_period(host_id, period_start, period_end) -> None   # seconds_used=0, grace_seconds_used=0
    async def flush(db) -> None   # writes sub/pass/trial counters + usage_events; called every 15 s and on end_stream
ledger: Ledger
```
Rules:
- Stream = one `(session_id, recorder participant)` recording. The stream id is `f"{session_id}:{participant_id}:{started_at}"`. Two rooms are two streams; each counts separately.
- `billed = raw_seconds * (ENHANCED_MULTIPLIER if quality=="enhanced" else 1)`.
- Debit order: for a `pass:<id>` session, the pass only. Otherwise subscription allowance, then free trial.
- When the applicable balance hits 0 **during** a live stream: status `grace_started`. Up to `GRACE_BUFFER_MINUTES*60` seconds per account per period are then absorbed (`source="grace"`, cost not charged). Then `paused`. `start_stream` with 0 left → `allowance_exhausted` (no grace for new recordings).
- `seconds` are measured from the PCM length of frames **actually forwarded** to the realtime provider. A frame that cannot be decoded is dropped and not forwarded. A stream that sends faster than real time is still billed by audio duration, because that is what the provider bills.
- `warn_80` is emitted once per period when used ≥ 80% of the allowance.
- Hard caps: `max_concurrent_streams` from entitlements; `ACCOUNT_DAILY_MINUTES_CAP` per account per UTC day (backstop against runaway cost even on Organisation). Global estimated spend today ≥ `DAILY_AI_SPEND_HARD_LIMIT_CHF` → `global_spend_limit` for every new stream. Crossing `DAILY_AI_SPEND_ALERT_CHF`, or one account using > 50% of the daily cap within 1 h, sends one ops email to `OPS_ALERT_EMAIL` (deduped per day).
- Crash safety: counters are flushed every 15 s and on stop, so a crash loses at most 15 s of debit (in the customer's favour). `end_stream` is idempotent and runs on recorder disconnect, `set_recording false`, session delete and server shutdown.
- `BILLING_MODE=off` or a session with no owner in off mode → `start_stream` returns None and `debit` returns `ok` without counting.
- `BILLING_MODE=on` and an ownerless legacy session → `no_owner`: AI is not allowed, voting is unaffected.

main.py wiring:
- `set_recording true` → `ledger.start_stream`; on a reason, send the host-only `plan_limit {code}` and do not start. `set_recording false` → `end_stream`.
- `audio_frame` → `debit` before forwarding. On `grace_started`/`grace`, send host-only `billing_state` with a countdown. On `paused`: `sessions.set_recording False`, close realtime, set `session.ai_paused=True`, broadcast the existing neutral `recording_stopped` to everyone, and send the host-only `plan_limit {code:"ai_paused"}`. Voting, results and cards keep working.
- `run_analysis`/`run_turn_analysis` skip when `session.ai_paused`; transcript already captured is still processed. Synthesis (common ground / report / recommendations) **stays available**: it is unmetered and rate-limited (Task 8).
- Remove `charge_llm` billing; LLM usage goes to telemetry only (`source="unmetered"`).
- Billing messages (`plan_status`, `plan_usage`, `billing_state`, `plan_limit`) go **only to sockets whose cookie account == session owner** (`billingOwner`). Co-hosts receive only `{"type":"ai_status","paused":bool}` with no price, plan or limit data. Plain participants receive nothing new.

- [ ] **Step 1: Failing tests** (`test_metering.py`, pure unit with frozen clock):
  - `test_one_minute_on_one_stream_debits_60_seconds`
  - `test_two_rooms_one_hour_use_two_hours` — two streams × 3600 s on Organisation → seconds_used 7200.
  - `test_enhanced_counts_double`
  - `test_order_pass_then_subscription_then_trial` (non-pass session never touches pass; pass session never touches sub)
  - `test_warn_80_emitted_once`
  - `test_grace_then_paused_after_20_minutes` — Community at 10790 used, debit 10 s → `grace_started`; 1200 s more → `paused`; grace_seconds_used == 1200 and cost not added to `seconds_used` beyond allowance.
  - `test_grace_only_once_per_period` — stop, start → `start_stream` returns `allowance_exhausted`.
  - `test_concurrent_stream_cap_community` → second start `concurrent_streams`; Organisation allows 2.
  - `test_daily_cap_and_global_spend_limit_block_new_streams` and `test_spend_alert_sent_once_per_day`.
  - `test_end_stream_idempotent_and_flush_persists`.
  - `test_billing_off_never_counts`.
- [ ] **Step 2:** `test_billing_ws.py` (TestClient WebSocket):
  - `test_participant_never_receives_billing_messages` — participant socket collects 50 messages through a grace→pause cycle; none has a type in `{"plan_status","plan_usage","billing_state","plan_limit"}` and none contains `"CHF"` or `"minutes"`.
  - `test_cohost_gets_neutral_ai_status_only`.
  - `test_voting_continues_after_pause` — after pause, a participant `vote` on an existing statement is accepted and results update.
  - `test_ownerless_session_cannot_record_when_billing_on`.
- [ ] **Step 3:** Run → FAIL. **Step 4:** Implement. **Step 5:** PASS (full suite).
- [ ] **Step 6:** Commit `feat(metering): per-stream AI time with grace buffer and hard caps`.

### Task 6: Session ownership & host rights tied to the account

**Files:** Modify `backend/app/main.py` (`create_session`, WebSocket join), `backend/app/session.py`; Test `backend/tests/test_billing_ws.py` (extend)

**Interfaces:**
- Produces: `POST /api/sessions` body adds `usePassId: str | None`, `analysisQuality: "standard"|"enhanced"`, `templateId: str | None`. The response adds `remainingMinutes` and `shortTimeWarning: bool` (true when applicable minutes left < 15 or < `expectedMinutes` if supplied). `GET /api/account/sessions` lists the owner's sessions (history): `id, topic, createdAt, expiresAt, archived, billedMinutes, statementCount, participantCount`.

Rules:
- `owner_host_id` is set from the verified cookie account, and host rights come from the account. The owner joining from any browser while signed in becomes host. A browser that merely holds the session code never does. Existing `client_id` host persistence is kept for co-hosts only.
- `usePassId` is accepted only when the pass belongs to the account and is valid. It sets `entitlement_source="pass:<id>"`.
- `analysisQuality="enhanced"` is accepted only if `features.enhanced_analysis` and `ENHANCED_ANALYSIS_ENABLED`; otherwise it is coerced to `standard` and the response has `analysisQualityApplied: "standard"`.
- Free accounts with no trial left may still create sessions for voting with manual cards (no AI). The response returns `aiAvailable: false`, so the UI can steer them to pricing *before* the room starts.

- [ ] **Step 1: Failing tests:** `test_owner_is_host_from_second_browser`, `test_code_holder_without_account_is_not_host_when_billing_on`, `test_pass_session_source_and_foreign_pass_rejected`, `test_enhanced_coerced_on_community`, `test_create_returns_short_time_warning`, `test_session_history_lists_only_own_sessions`.
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** Commit `feat(sessions): account-owned sessions and pre-start time warning`.

### Task 7: Plan-driven retention (never deleting on lapse)

**Files:** Modify `backend/app/session.py` (create), `backend/app/db.py` (`purge_expired`, new `extend_owner_sessions`), `backend/app/billing.py` hook; Test `backend/tests/test_retention.py`

**Interfaces:**
- Produces: `retention_expiry(entitlements, created_at: float) -> float | None` (None = never) in `entitlements.py`; `db.extend_owner_sessions(host_id, retention_days: int | None) -> int` (only ever **extends** `expires_at`, never shortens); `db.archive_session(session_id)` / `unarchive` for Organisation ("archive" = hidden from the active list, kept forever).

Rules: on creation, `expires_at` follows the effective plan (Free 48 h, Community 90 d, Pro/Org/pass unlimited → `NEVER_EXPIRES_SECONDS`, already used in `db.py`). On upgrade (Task 9 `apply_stripe_state`), existing owned sessions are extended to the new retention. On downgrade, cancellation or payment lapse nothing changes for existing sessions. `BILLING_MODE=off` keeps `SESSION_TTL_HOURS`.

- [ ] **Step 1: Failing tests:** `test_free_session_expires_in_48h`, `test_community_session_expires_in_90d`, `test_pro_session_never_expires`, `test_upgrade_extends_existing_sessions`, `test_lapse_does_not_shorten_or_purge` (Community 60-day-old session survives `purge_expired` after the account becomes free), `test_pass_session_unlimited`.
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** Commit `feat(retention): plan-based retention that never shrinks`.

### Task 8: Feature gates + synthesis rate limits (replace v1 gates)

**Files:** Modify `backend/app/main.py` (every `allows_feature`/`reject_feature` call site), `backend/app/billing.py` (remove `allows_feature`, `session_access_block`); Test `backend/tests/test_billing_ws.py` (extend)

**Interfaces:**
- Consumes: `session_entitlements(session, now) -> Entitlements` (Task 3).
- Produces: `require_feature(websocket, session, feature: str) -> bool` (sends host-only `plan_limit {code:"feature_locked", feature}` when False); `SynthesisRateLimiter.allow(session_id, kind: Literal["common_ground","report","recommendations"], now) -> bool` with limits **1 per 30 s and 30 per session per kind** (constants in `metering.py`).

Mapping per the brief (all plans, so the v1 locks are removed): common ground, policy mode, recommendations (repeatable), report finalize/regenerate and public results are available on every plan. Gated: `set_common_ground_instructions` → `custom_cg_instructions`; `set_host` → `cohosts` and `max_cohosts`; `set_recorder` to a non-owner (mic handover) → `cohosts`; `set_voting_lifetime` → no plan cap (v1 cap removed). Exports and presenter mode are gated in Task 13.

- [ ] **Step 1: Failing tests:** `test_free_can_generate_common_ground_and_report`, `test_free_cannot_set_custom_instructions`, `test_community_cannot_add_cohost_pro_can_up_to_4`, `test_synthesis_rate_limited` (second common-ground request within 30 s → `rate_limited`, sent to host only), `test_billing_off_all_features`.
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** Commit `feat(billing): v2 feature gates and synthesis rate limits`.

---

## Phase 3 — Payments (Stripe)

### Task 9: Stripe catalogue, Checkout, confirm-on-return, Portal, webhooks

**Files:** Create `backend/app/stripe_gateway.py`, `backend/scripts/stripe_setup.py`; Rewrite `backend/app/billing.py`; Extend `routes_billing.py`; Modify `backend/requirements.txt`; Test `backend/tests/test_stripe_billing.py`

**Interfaces:**
```python
class StripeGateway(Protocol):
    def price_id(self, lookup_key: str) -> str                      # cached
    def ensure_customer(self, host_id: str, email: str, existing: str | None) -> str
    def create_checkout(self, *, customer: str, mode: Literal["subscription","payment"], price_id: str,
                        host_id: str, success_url: str, cancel_url: str, coupon: str | None,
                        idempotency_key: str) -> tuple[str, str]   # (checkout_session_id, url)
    def retrieve_checkout(self, cs_id: str) -> dict
    def retrieve_subscription(self, sub_id: str) -> dict
    def create_portal(self, customer: str, return_url: str) -> str
    def apply_coupon(self, sub_id: str, coupon: str) -> None
    def cancel_subscription(self, sub_id: str) -> None
    def construct_event(self, payload: bytes, sig: str) -> dict     # raises on bad signature
async def apply_stripe_state(host_id: str, sub: dict | None, now: datetime) -> None   # idempotent, single writer
async def grant_event_pass(host_id: str, payment_intent_id: str, now: datetime) -> PassState  # idempotent on PI id
async def handle_event(event: dict) -> None
```
Routes:
- `GET /api/billing/config` → `{publishableKey, annualEnabled, pricesIncludeVat}`.
- `POST /api/billing/checkout {plan: "community"|"pro"|"organisation"|"event_pass", returnTo: str}`. Requires a verified account. `returnTo` must be a same-origin relative path (reject `//`, schemes, CR/LF) else `/dashboard`. `success_url = PUBLIC_BASE_URL + returnTo + "?checkout=success&cs={CHECKOUT_SESSION_ID}"`. `cancel_url` uses `?checkout=cancel`. For a subscription plan while the account already has a non-canceled Stripe subscription → **409 `use_portal`** with `{portalUrl}` (prevents double subscriptions). The nonprofit coupon is applied automatically when `nonprofit_status=="approved"` and `nonprofit_until > now` and the plan is eligible. Idempotency key = `sha256(host_id+plan+10-minute bucket)` (double clicks reuse one session). Checkout options: `allow_promotion_codes=false`, `automatic_tax` only when `PRICES_INCLUDE_VAT`, `billing_address_collection="auto"`, payment methods from Dashboard (cards, Apple Pay/Google Pay, Link, TWINT where available = "express methods").
- `POST /api/billing/confirm {cs}` → retrieve the checkout session; verify `client_reference_id == host_id` and `status == "complete"`; then `apply_stripe_state`/`grant_event_pass`; return `/api/auth/me` payload. This makes "access activates automatically" independent of webhook latency.
- `POST /api/billing/portal {returnTo}` → portal URL.
- `POST /api/stripe/webhook` → verify signature (400 on failure); dedupe by `stripe_events.id` (insert-first; on conflict return 200); dispatch.

Webhook handling — always **re-fetch** the subscription from Stripe instead of trusting event order:
- `checkout.session.completed` → subscription mode: `apply_stripe_state(retrieve_subscription)`; payment mode: `grant_event_pass` (only when `payment_status=="paid"`; async methods wait for `checkout.session.async_payment_succeeded`).
- `customer.subscription.created|updated|deleted` → `apply_stripe_state`.
- `invoice.paid` with `billing_reason in ("subscription_cycle","subscription_create")` → `ledger.reset_period` for the new period (this is the monthly reset; no rollover). Clear `past_due_since`.
- `invoice.payment_failed` → set `past_due_since` if empty; email the organiser (day 0). A daily task sends reminders on day 3 and day 6 and the "now on Free rules" email on day 7.
- `charge.refunded` for an event-pass payment intent → mark pass `refunded_at` (remaining seconds void; finished sessions keep their content).
- `charge.dispute.created` → set `past_due_since=now-7d` (immediate fall back to Free rules) and alert ops.
- Unknown customer / no `host_id` in metadata → log and 200 (never 500, or Stripe retries forever).

`apply_stripe_state` rules: map the price `lookup_key` to a plan id. **Upgrade** (higher allowance) takes effect at once: the allowance becomes the new plan's, `seconds_used` is kept, and Stripe prorates the money. Retention is extended (Task 7). **Downgrade** is configured in the Portal as "at period end", so `pending_plan_id` is shown in the UI and applied on the period-change event. `cancel_at_period_end` keeps access until `period_end`. `deleted` → status canceled → Free rules. A live recording is never stopped by a plan change; the new limits apply at the next debit.

`scripts/stripe_setup.py` (idempotent, by lookup key/metadata): Products "Murmi Community/Pro/Organisation" with monthly CHF prices 1200/3900/14900 (lookup keys above). "Murmi Event Pass" one-time CHF 1900. Annual prices are created only with `--annual` (≈17% off: 11900/38900/148900 per year, lookup `*_yearly`). Coupon `murmi_nonprofit_50` (`percent_off=50, duration="repeating", duration_in_months=12, applies_to` the 3 subscription products). Customer Portal configuration: allow switching between the 3 monthly prices (downgrades at period end, upgrades prorated immediately), cancel at period end, update payment method, invoice history. Prints the webhook events to enable. Run once against the sandbox:
```bash
cd backend && .venv/bin/python -m scripts.stripe_setup
```
Local webhooks:
```bash
stripe listen --forward-to localhost:8000/api/stripe/webhook
```
(Put the printed `whsec_…` into `STRIPE_WEBHOOK_SECRET`.)

- [ ] **Step 1: Failing tests** (all with `FakeStripeGateway`):
  - `test_checkout_requires_verified_account`
  - `test_checkout_rejects_open_redirect_returnTo` (`//evil.com`, `https://evil.com`, `/\nx`)
  - `test_second_subscription_checkout_returns_use_portal`
  - `test_event_pass_checkout_allowed_alongside_subscription`
  - `test_nonprofit_coupon_applied_only_when_approved_and_eligible` (not for event_pass)
  - `test_confirm_activates_before_webhook` then `test_late_webhook_is_noop`
  - `test_confirm_rejects_foreign_checkout_session`
  - `test_duplicate_event_processed_once`
  - `test_out_of_order_updated_before_completed_converges` — final state equals the fake's current subscription.
  - `test_invalid_signature_400`
  - `test_invoice_paid_cycle_resets_usage_no_rollover`
  - `test_payment_failed_sets_past_due_once_and_reminders_on_day_3_and_6`
  - `test_upgrade_mid_period_keeps_used_and_raises_limit`
  - `test_downgrade_pending_until_period_end`
  - `test_subscription_deleted_falls_back_to_free`
  - `test_pass_refund_voids_remaining_seconds`
  - `test_async_payment_pass_granted_only_on_success`
  - `test_unknown_customer_webhook_returns_200`
- [ ] **Step 2:** FAIL. **Step 3:** Implement. **Step 4:** PASS.
- [ ] **Step 5: Sandbox check.** Run `stripe_setup` against "Murmi - sandbox". In the Dashboard, confirm 4 products, the coupon and the portal config. With `stripe listen` running, buy Community with test card `4242 4242 4242 4242`. Expected: `/api/auth/me` shows `planId: "community"`, `minutesLeft: 180`. Then `stripe trigger invoice.payment_failed`. Expected: a past-due banner payload.
- [ ] **Step 6:** Commit `feat(payments): Stripe checkout, portal, webhooks and entitlement sync`.

### Task 10: Nonprofit & research programme, invoice billing, Partner contact, admin

**Files:** Extend `routes_billing.py`, `billing.py`; Create `frontend/src/components/account/NonprofitForm.jsx`, `PartnerContact.jsx`, `frontend/src/components/admin/index.jsx` (`/admin`); Test `backend/tests/test_stripe_billing.py` (extend)

**Interfaces:**
- `POST /api/nonprofit/apply {orgName, registryOrWebsite, intendedUse, category: "association"|"foundation"|"school"|"university"|"citizen_assembly"|"participatory_democracy"|"research"}` → creates a pending application (one open at a time), emails ops, and returns `{status:"pending"}`. Copy: "reviewed manually within a few working days".
- `GET /api/admin/nonprofit` / `POST /api/admin/nonprofit/{id}/decision {approve: bool, note}`. Admin auth is header `Authorization: Bearer $ADMIN_TOKEN`, compared in constant time; 404 when `ADMIN_TOKEN` is empty. Approve sets `nonprofit_until=now+365d`, applies the coupon to an existing eligible subscription and emails the organiser. Research applications are approved for Organisation at the nonprofit price (same coupon).
- Yearly renewal: a daily task emails the organiser 30 days before `nonprofit_until` asking them to re-confirm (re-apply form prefilled). At expiry the coupon simply runs out (`duration_in_months=12`); no state is lost.
- `POST /api/admin/invoice-subscription {hostId, plan: "organisation"|"partner", daysUntilDue: 30}` → creates a Stripe subscription with `collection_method="send_invoice"`. **QR-bill:** Stripe does not issue Swiss QR-bills. The runbook (`docs/billing-runbook.md`, written in this task) documents issuing the QR-bill from the accounting tool against the Stripe invoice number and marking it paid via `POST /api/admin/invoice/{id}/mark-paid` (calls `invoice.pay(paid_out_of_band=True)`).
- `POST /api/admin/partner {hostId, minutesPerMonth, byok: bool}` → sets plan `partner` with a custom allowance (manual, no Stripe price).
- `POST /api/partner/contact {name, org, email, message, interest: "protocol"|"sponsored_feature"|"facilitation"|"self_hosting"|"sla"|"ai_hours"}` → emails ops; Turnstile-protected; no account needed.

- [ ] **Step 1: Failing tests:** `test_nonprofit_apply_once_pending`, `test_admin_requires_token_and_404_when_unset`, `test_approve_applies_coupon_to_existing_sub_and_sets_until`, `test_renewal_reminder_30_days_before`, `test_invoice_subscription_uses_send_invoice`, `test_partner_custom_allowance`, `test_partner_contact_requires_turnstile`.
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** Commit `feat(billing): nonprofit programme, invoice billing, partner contact, admin`.

---

## Phase 4 — UX

### Task 11: Pricing page, navigation, homepage line, sign-in flow

**Files:** Create `frontend/src/components/pricing/*`, `account/AuthForm.jsx`, `account/VerifyEmail.jsx`, `account/ResetPassword.jsx`, `utils/billing-api.js`; Modify `main.jsx`, `SessionJoin.jsx`, `about/AboutPage.jsx` (nav), i18n ×5; delete `plan-picker.jsx`.

Requirements (from the brief, all must be present):
- `/pricing` uses a Linear-style clean card layout in Murmi branding (existing CSS tokens in `index.css`, light/dark).
- Four cards: Free, Community (badge **Recommended**), Pro, Organisation. Each shows price CHF/month, "AI-powered discussion time" minutes/hours, who it's for, the top 4 features and a CTA. CTAs: Free → sign up; paid → checkout (sign-in first if needed, then continue); for a current plan → "Manage" (portal).
- An Event Pass strip and a Partner card ("Contact us" → `PartnerContact`) sit below the cards.
- Monthly prices. The monthly/yearly toggle renders only when `annualEnabled`.
- An expandable comparison table renders every row of the brief's feature and model-choice tables from `/api/plans` features.
- The nonprofit line goes under the cards (exact copy) → `/nonprofit`.
- FAQ: what counts as discussion time (includes the exact one-sentence explainer), Enhanced analysis, parallel rooms, cancelling, free participation, where audio is processed (+ DPA link when `DPA_URL`).
- No "token" anywhere. Copy notes that prices are provisional only if Carbon Copy wants it (off by default).
- "Pricing" goes into the main navigation (SessionJoin header, About page header, dashboard header). Homepage keeps "Host a session" as the primary CTA and adds the line "Start free. Upgrade as your conversations grow." linking to `/pricing`.
- Hosting requires sign-in when `billingMode=="on"`. The Turnstile widget appears on sign-up only. After signup the verify screen offers "resend". The `/verify?token=` page verifies and continues to create the session. **Target: new organiser to hosting a free session in under two minutes.** Steps: email+password → verification link → "Host a session" → room; nothing else is asked. Joiners never see auth: joining by code is unchanged.
- `<link rel=preconnect>` and lazy-load the Turnstile script only on the sign-up form.

- [ ] **Step 1:** Add i18n keys for all copy in `en.json`, then translate into de/fr/it/zh, keeping the exact English strings in `en.json`. Check:
```bash
cd frontend && node -e "const l=['en','de','fr','it','zh'].map(c=>require('./src/i18n/locales/'+c+'.json'));const k=o=>Object.entries(o).flatMap(([a,v])=>typeof v==='object'?k(v).map(x=>a+'.'+x):[a]);const base=new Set(k(l[0]));l.slice(1).forEach((x,i)=>{const s=new Set(k(x));const miss=[...base].filter(y=>!s.has(y));if(miss.length){console.log('missing',i,miss.slice(0,5));process.exit(1)}});console.log('ok')"
```
Expected: `ok`. Also `grep -ri token src/i18n/locales | grep -vi "csrf"` → no matches.
- [ ] **Step 2:** Implement the components and routes. Run `npm run build` → success.
- [ ] **Step 3: Browser check** (`./start.sh`, in-app browser):
  - `/pricing` at desktop and 375 px shows 4 cards, Recommended on Community, the Event Pass strip, the Partner card, the comparison table expanding, and the FAQ.
  - Time a fresh sign-up → verify (link from the backend console) → host. Expected: under 2 minutes.
- [ ] **Step 4:** Commit `feat(ui): pricing page, nav link, organiser sign-in flow`.

### Task 12: In-room usage indicator, warnings, grace, upgrade-and-return

**Files:** Create `billing/UsageMeter.jsx`, `billing/HostBillingBanner.jsx`, `billing/UpgradeDialog.jsx`, `billing/PreStartWarning.jsx`; Modify `session-room.jsx`, `utils/room-socket.js`, `App.jsx`, `host-dashboard.jsx` (rewrite).

Behaviour (billing owner only; `billingOwner` flag from `plan_status`):
1. **Always visible remaining time**: a compact `UsageMeter` in the host toolbar ("2 h 14 min left", with a tooltip carrying the exact explainer sentence). Pass sessions show pass minutes; past-due shows days left.
2. **Before a session starts:** the create-session form and the first mic start show `PreStartWarning` when `shortTimeWarning` or `aiAvailable:false`, with "Continue anyway" and "Upgrade" (never blocking voting-only use).
3. **80%:** a quiet, dismissible banner (once per period, remembered in localStorage).
4. **Grace:** a non-modal banner with a mm:ss countdown: "You're over your discussion time. Murmi will keep listening for up to 20 more minutes so you can finish."
5. **Paused:** `UpgradeDialog` with the plans that fit (Community/Pro/Organisation + Event Pass) and a "Keep voting without AI" option. Upgrade → checkout with `returnTo="/"`. The saved session in `identity.js` reopens the same room. On `?checkout=success&cs=` the app calls `/api/billing/confirm`, strips the query with `history.replaceState`, re-sends `plan_status`, clears `ai_paused` server-side (new endpoint behaviour: `apply_stripe_state` clears `ai_paused` on the owner's live sessions), and shows "Discussion time added — you can restart the microphone." `?checkout=cancel` → toast only.
6. A **plan change never interrupts a live room**: no reloads and no socket reconnects are needed.
7. Co-hosts see only "AI paused" with no price. Participants see nothing new (the existing "recording stopped" state).
8. **Dashboard** (`/dashboard`): plan, minutes left/used this period, period end, pending downgrade, past-due notice with a "Update payment method" (portal) button, event passes with expiry, nonprofit status, session history (Task 6 API) with open/archive, "Manage billing" (portal), "Delete account".

- [ ] **Step 1:** Implement. `npm run build` → success.
- [ ] **Step 2: Browser check** against the sandbox (mock mode + `curl .../mock/auto` to generate audio-free usage is not enough; use a debug-only `POST /api/admin/debit {hostId, seconds}`, available only when `ADMIN_TOKEN` is set, to move the meter):
  - At 79% → no banner; at 81% → quiet banner (host tab only; participant tab unchanged).
  - At 100% while recording → grace countdown.
  - After 20 min (debit) → paused dialog. The participant tab can still vote.
  - Upgrade with 4242 → back in the same room, meter updated, mic restarts.
- [ ] **Step 3:** Commit `feat(ui): usage meter, grace banner and upgrade-and-return flow`.

### Task 13: Pro features — exports, presenter mode, co-hosts & mic handover, facilitator review, templates, branding, analysis quality, transcription model

Each sub-feature is gated by `require_feature` (Task 8) and in the UI by `features.*`. Existing partial code is extended, not rewritten.

**Files:** Modify `main.py`, `session.py`, `analysis.py`, `reporting.py`, `final-report/*`, `settings-panel/index.jsx`, `StatementsPanel.jsx`, `ParticipantsPanel.jsx`; Create `frontend/src/components/presenter/index.jsx` (`/present/:sessionId`), `backend/app/exports.py`; Test `backend/tests/test_pro_features.py`

**Interfaces:**
- `GET /api/sessions/{id}/export/{fmt}` with `fmt ∈ pdf|txt|json|csv`; owner or co-host cookie/client check. `pdf` needs `pdf_export` (Community+); `txt|json|csv` need `data_export` (Pro+). CSV = one row per (statement, vote) with anonymised participant ids. The PDF reuses the existing HTML report rendered client-side via `window.print()` with print CSS ("Partial" today becomes a complete print stylesheet). The server just authorises and returns HTML with `?print=1`.
- Presenter mode (`presenter_mode`, Community+): `/present/:sessionId?k=<presenterKey>`. This is a read-only big-screen view (current card, live tallies, opinion groups, QR to join). The key is issued by the host via the `get_presenter_link` WS message.
- Co-hosts (`cohosts`, Pro+, ≤ `max_cohosts`): existing `set_host`; co-hosts can control rounds and reports. Mic handover = `set_recorder` to a co-host. Metering still debits the **owner's** account (the stream belongs to the session).
- Facilitator review (`facilitator_review`, Pro+): session flag `review_mode`. When on, AI-extracted cards enter `pending` and are not voteable until a host approves or edits them. This reuses the existing `approve_statement`/`reject_statement`/`edit_statement`; a host "review queue" UI goes in `StatementsPanel`.
- Templates (`templates`, Pro+): `POST/GET/DELETE /api/templates` saves `{topic, vote_type, language, common_ground_mode, instructions, review_mode, analysis_quality}`; `templateId` on create applies it.
- Branding: report footer shows "Made with Murmi" for `shown`, nothing for `removed`. For `own_logo` it shows the organisation logo from `brand_logo_url` (upload: PNG/SVG ≤ 200 KB via `POST /api/account/logo`, stored in DB as a data URL; SVG sanitised by rejecting `<script`/`on*=`).
- Analysis quality (`enhanced_analysis`): the settings panel shows a "Standard / Enhanced (counts 2×)" segmented control per session, never a model name. `analysis.py` reads the model from contextvar `analysis_model` set per session from `ANALYSIS_MODEL_STANDARD|ENHANCED`. Switching mid-recording takes effect at the next debit. Enabled only when `ENHANCED_ANALYSIS_ENABLED=true`, which is set after the model passes `backend/tools/benchmark_extraction.py` and the existing prompt tests.
- Transcription model choice (`transcription_model_choice`): a dropdown from `TRANSCRIPTION_MODELS` with friendly labels ("Default", "Dialect-friendly") passed to `RealtimeTranscriptionSession` and final transcription.

- [ ] **Step 1: Failing tests:**
  - `test_pdf_export_community_yes_free_no`
  - `test_data_export_pro_only_and_csv_anonymised`
  - `test_participant_cannot_export`
  - `test_presenter_link_requires_key_and_community`
  - `test_cohost_mic_handover_debits_owner`
  - `test_review_mode_holds_ai_cards_until_approved`
  - `test_template_roundtrip_and_apply`
  - `test_branding_variants_in_report_html`
  - `test_logo_upload_rejects_script_svg_and_oversize`
  - `test_enhanced_uses_enhanced_model_and_double_debit`
  - `test_transcription_model_must_be_in_allowlist`
- [ ] **Step 2–4:** FAIL → implement → PASS; `npm run build`.
- [ ] **Step 5:** Commit per sub-feature (`feat(pro): …`). Seven commits are fine within this task.

### Task 14: Organisation & Partner features — workspaces, parallel rooms + cross-room synthesis, workshop structure & consent, research export & audit log, BYOK, priority support

**Files:** Create `backend/app/workspaces.py`, `backend/app/rooms.py`, `backend/app/audit.py`, `backend/app/byok.py`; Modify `main.py`, `analysis.py`, `realtime_transcription.py`, `host-dashboard.jsx`, `session-room.jsx`; Test `backend/tests/test_org_features.py`; add `cryptography` to requirements (BYOK at-rest encryption).

**Interfaces:**
- Workspaces (`team_workspace`): `POST /api/workspaces`, invite by email (`/api/workspaces/{id}/invite` → mail with a token), roles `owner|organiser`. Seats are capped at `max_hosts` = 10 for Organisation. **The allowance is shared**: all members' streams debit the workspace owner's subscription. Members can create sessions owned by the workspace (`owner_host_id` = workspace owner, `created_by` = member).
- Parallel rooms (`parallel_rooms`): `POST /api/sessions/{id}/breakouts {count: 2..10}` creates child sessions with `room_group_id=parent`. Each child has its own code and recorder and is metered as its own stream (respects `max_concurrent_streams`). `POST /api/room-groups/{id}/synthesis` runs common-ground over the union of statements and votes across rooms (unmetered, rate-limited).
- Workshop structure (`workshop_structure`): modules per REQUIREMENTS.md "Workshop / Module" primitives, limited here to an ordered list of modules (title, prompt, duration) the host advances through. Plus a consent form (text + required checkbox) shown to participants before joining, with an anonymous consent timestamp per client id.
- Research export (`research_export`): `GET /api/sessions/{id}/export/polis` returns Polis-compatible `comments.csv`, `votes.csv` and `participants-votes.csv` in a zip.
- Audit log (`audit_log`): `audit.record(session_id, actor, kind, payload)` on host actions (approve/edit/delete card, set_host, recording start/stop, export, settings). `GET /api/sessions/{id}/audit` (Organisation only).
- Invoice/QR-bill and DPA: Task 10 plus the `DPA_URL` link on dashboard and pricing for Organisation.
- Priority support: the dashboard shows a "Priority support" contact (mailto `SUPPORT_PRIORITY_EMAIL`) for Organisation/Partner only.
- BYOK (`byok`, Partner only): `PUT /api/account/ai-provider {provider: "openai"|"azure_openai"|"openai_compatible", apiKey, baseUrl?, deployment?}`. The key is encrypted with Fernet (`BYOK_ENCRYPTION_KEY`), never returned (masked `sk-…abcd`), and validated with a 1-token call before saving. When set, analysis and transcription use the account's client and metering records `source="byok"` (time is still counted for display, never blocks).

- [ ] **Step 1: Failing tests:**
  - `test_workspace_members_share_owner_allowance`
  - `test_workspace_seat_cap_10`
  - `test_breakouts_are_separate_streams_and_count_separately`
  - `test_breakouts_blocked_below_organisation`
  - `test_cross_room_synthesis_merges_rooms`
  - `test_consent_required_before_join_when_enabled`
  - `test_polis_export_shape`
  - `test_audit_records_host_actions_org_only`
  - `test_byok_key_encrypted_masked_and_used`
  - `test_byok_partner_only`
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** Commit per sub-feature (`feat(org): …`).

> Tasks 13 and 14 are large and independent of each other. They can be executed as separate follow-up plans if the core (Tasks 0–12) should ship first. Each sub-feature already has its gate and tests defined here, so nothing is lost by splitting.

---

## Phase 5 — End-to-end testing and launch checklist

### Task 15: Scenario suite + docs

**Files:** Create `backend/tests/test_billing_scenarios.py`, `docs/billing-runbook.md` (extended), update `README.md` (Configuration table, self-hosting note: `BILLING_MODE=off`).

- [ ] **Step 1: Scenario tests** (TestClient + FakeStripeGateway + frozen clock), one per brief Phase 5 item:
  - `test_trial_abuse_alias_ip_and_resignup` — three alias sign-ups get one trial in total; the 6th from the same IP is throttled.
  - `test_upgrade_mid_live_session_no_interrupt` — recording continues across `apply_stripe_state`.
  - `test_cancel_at_period_end_keeps_access_then_free`.
  - `test_failed_payment_7_day_grace_then_free_no_data_loss`.
  - `test_limit_grace_pause_then_upgrade_resume` — the full flow ending in `ai_paused False` and a new stream allowed.
  - `test_return_to_active_session_after_checkout` — the confirm endpoint plus the owner reconnecting as host.
  - `test_participants_never_see_billing_end_to_end`.
- [ ] **Step 2:** Run the full suite: `cd backend && .venv/bin/python -m unittest discover -s tests -t .. -v` → all pass; `node --test backend/app/report-opinion-analysis.test.mjs` → pass; `cd frontend && npm run build` → success.
- [ ] **Step 3: Manual sandbox pass** (in-app browser + `stripe listen`): card 4242 success; 4000 0000 0000 9995 decline (Checkout shows the error, nothing changes); 4000 0025 0000 3155 3-D Secure; Portal upgrade, downgrade, cancel and payment-method change; `stripe trigger invoice.payment_failed`; event-pass purchase and refund from the Dashboard.
- [ ] **Step 4:** Commit `test(billing): end-to-end scenarios and runbook`.

**Success criteria (from the brief), each verified by:**
| Criterion | Verified by |
|---|---|
| New organiser hosts a free session in < 2 min | Task 11 Step 3 timing |
| Upgrade + pay < 1 min, access activates automatically | Task 9 confirm endpoint + Task 12 Step 2 |
| Organisers always see remaining time | Task 12 UsageMeter + dashboard |
| Participants never pay, register or see billing | Task 5 WS test + Task 15 scenario |
| AI usage metered per stream and capped reliably | Task 5 tests |
| Every plan meets margin under benchmarked usage | Task 1 tools + ops benchmark (Phase 1) |

---

## Edge-case catalogue (where each is handled)

| Case | Handling | Task |
|---|---|---|
| Webhook lost / Stripe outage at checkout return | `confirm` endpoint pulls state; `/api/auth/me` re-syncs from Stripe if the sub was last synced > 1 h ago and status is non-final | 9 |
| Duplicate / out-of-order webhooks | `stripe_events` dedupe + re-fetch subscription | 9 |
| Webhook for unknown customer | 200 + log | 9 |
| Double-click "Upgrade" | Idempotency key per 10-min bucket | 9 |
| Already subscribed, buys another plan | 409 `use_portal` | 9 |
| Open redirect via `returnTo` | Same-origin path validation | 9 |
| 3-D Secure / async payment methods | Pass granted only on `paid` / `async_payment_succeeded` | 9 |
| Card declined at renewal | 7-day past-due grace, reminders day 0/3/6, Free rules day 7, no data deletion | 3, 7, 9 |
| Chargeback | Immediate Free rules + ops alert | 9 |
| Event pass refund | Remaining seconds voided, content kept | 9 |
| Event pass expires mid-recording | Treated as exhausted → grace → pause | 5 |
| Allowance runs out mid-recording | 20-min grace once per period, then AI pause; voting continues | 5 |
| Stop/start mic to farm grace | `start_stream` refuses when 0 left | 5 |
| Two rooms at once | Concurrency cap by plan; both counted on Organisation | 5 |
| Runaway cost / bug / abuse | Per-account daily cap, global hard limit, ops alerts | 5 |
| Server crash mid-recording | Flush every 15 s; at most 15 s unbilled | 5 |
| Recorder disconnects | `end_stream` on disconnect | 5 |
| Fake / oversized audio frames | Billed by decoded PCM actually forwarded; undecodable frames dropped | 5 |
| Unverified email | No AI processing; voting-only sessions allowed | 3, 4 |
| Trial re-signups (aliases, IP) | Canonical email + IP-hash throttle + Turnstile | 4 |
| Password forgotten / account enumeration | Reset tokens, uniform responses, login throttling | 4 |
| Account deletion with active subscription | Cancel in Stripe first, then soft-delete | 4 |
| Downgrade while sessions exist | Downgrade at period end; existing session retention never shortened | 7, 9 |
| Upgrade while live | Applied at next debit, no interruption, `ai_paused` cleared | 9, 12 |
| Legacy ownerless sessions | Billing on: no AI, voting works. Billing off: unchanged | 5 |
| Postgres missing with billing on | Startup refuses | 4 |
| Multiple workers | Startup refuses | 4 |
| Self-hosting | `BILLING_MODE=off` = today's behaviour | 4, 5, 8 |
| Enhanced model not yet evaluated | `ENHANCED_ANALYSIS_ENABLED=false` hides the option | 13 |
| Co-host sees billing | Co-hosts get only the neutral `ai_status` | 5 |
| BYOK key invalid / leaked | Validated on save, encrypted at rest, masked | 14 |
| Nonprofit discount expiry | 12-month coupon + reminder 30 days before | 10 |

## Requirements traceability (every brief item → task)

| Brief item | Task |
|---|---|
| Participants always free, no account | 4 (joiners unchanged), 5, 15 |
| Prices CHF, 4 cards + Event Pass + Partner, Community Recommended | 2, 11 |
| Prices provisional until Phase 1 | 1 (constants single-sourced in `plans.py`) |
| Free 30 min once per verified organiser | 2, 3, 4 |
| Allowances reset monthly, no rollover, no overage | 3, 9 (`invoice.paid` reset), 5 (pause, never charge) |
| Nonprofit 50% on Community/Pro/Org; eligibility; manual form; coupon renewed yearly; research licence; pricing line | 2, 9, 10, 11 |
| Annual billing ~15–20% once validated | 9 (`--annual`), 11 (toggle behind flag) |
| Prices incl. VAT once registered | 9 (`automatic_tax` flag), 11 |
| Event Pass = Pro features for one event, 3 h, 30 days, unlimited retention | 2, 3, 6, 7, 9 |
| Feature table rows (captions … priority support) | 2 (flags), 8, 13, 14, 10 (DPA/invoice) |
| Participant numbers never capped | 2 |
| Retention 48 h / 90 d / unlimited / unlimited+archive | 7 |
| Organiser account & session history | 4, 6, 12 |
| Enhanced analysis 2×, quality setting not model picker, eval before ship | 1, 5, 13 |
| Transcription model choice Pro+ | 13 |
| BYOK / provider Partner | 14 |
| AI time = recording minutes per stream; rooms count separately; voting/reports free | 5 |
| Synthesis unmetered but rate-limited | 8 |
| Server-side metering per session and organiser | 5 |
| One-sentence explainer on usage indicator and pricing | 11, 12 |
| Cost model / margin / 120-min benchmark | 1 |
| Partner card, contact, covered services | 10, 11 |
| /pricing layout, nav, toggle, matrix, nonprofit line, plain words, FAQ | 11 |
| Homepage CTA + line | 11 |
| Upgrade flow steps 1–6 | 4, 6, 12, 5, 9 |
| Participants never see billing | 5, 15 |
| Email sign-in, verification before AI | 4 |
| Sessions linked to account, host rights by account | 6 |
| Stripe Checkout + Portal, monthly subs, one-time pass, express methods, self-service changes | 9 |
| Invoice / QR-bill for Organisation & Partner | 10 |
| Verified webhooks, server-side allowances | 9 |
| Failed payments 7-day grace + reminders → Free rules, no deletion | 3, 7, 9 |
| Trial protection: once, no card/phone, Turnstile, light checks, hard caps, spend alerts | 4, 5 |
| Phases 1–5 | Phase sections above |
| Success criteria | Task 15 table |
| Open questions | "Decisions" table (defaults, env-configurable) |
