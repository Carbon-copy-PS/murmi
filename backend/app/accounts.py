"""Organiser accounts: signup, login, email verification, password reset, deletion.

`AccountDirectory` owns hosts, their subscription row and event passes in memory
(single backend worker) with write-through to Postgres when `db.enabled`.
It is the account-state provider for `entitlements.session_entitlements`.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import secrets
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Literal, Optional

import httpx

from . import mailer
from .entitlements import (
    FREE_TRIAL_SECONDS,
    AccountState,
    PassState,
    billing_enabled,
    session_entitlements,
    set_account_state_provider,
)
from .plans import features_payload, get_plan

_log = logging.getLogger(__name__)

COOKIE_NAME = "murmi_host"
COOKIE_MAX_AGE_SECONDS = 30 * 24 * 3600
_DEV_SECRET = "murmi-dev-host-secret"

VERIFY_TOKEN_TTL = timedelta(hours=48)
RESET_TOKEN_TTL = timedelta(hours=1)
SIGNUPS_PER_IP_PER_DAY = 5


def email_verification_required() -> bool:
    """EMAIL_VERIFICATION_REQUIRED=false skips the confirm-your-email step (temporary,
    until outgoing mail is configured). Any other value, or unset, keeps it required."""
    raw = os.environ.get("EMAIL_VERIFICATION_REQUIRED", "").strip().lower()
    return raw not in ("0", "false", "off", "no")


def signups_per_ip_per_day() -> int:
    """Sign-ups allowed per network per 24 h. SIGNUPS_PER_IP_PER_DAY overrides the
    default (useful for local QA); invalid or non-positive values fall back to 5."""
    raw = os.environ.get("SIGNUPS_PER_IP_PER_DAY", "").strip()
    try:
        value = int(raw) if raw else SIGNUPS_PER_IP_PER_DAY
    except ValueError:
        return SIGNUPS_PER_IP_PER_DAY
    return value if value > 0 else SIGNUPS_PER_IP_PER_DAY
LOGIN_FAILURES_MAX = 10
LOGIN_FAILURE_WINDOW = timedelta(minutes=15)
MAILS_PER_HOUR = 3
PASSWORD_MIN = 8
PASSWORD_MAX = 1024
TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
_DELETED_CANON_PREFIX = "h:"
_PBKDF2_ROUNDS = 120_000


class AccountError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# --- Data ---------------------------------------------------------------------

@dataclass
class Host:
    id: str
    email: str
    password_hash: str
    created_at: datetime
    canonical_email: str = ""
    email_verified_at: Optional[datetime] = None
    stripe_customer_id: Optional[str] = None
    nonprofit_status: str = "none"
    nonprofit_until: Optional[datetime] = None
    trial_seconds_used: int = 0
    # Grace for accounts without a subscription row (Free); paid rows keep it on the row.
    grace_seconds_used: int = 0
    brand_logo_url: Optional[str] = None
    deleted_at: Optional[datetime] = None
    signup_ip_hash: Optional[str] = None
    password_changed_at: Optional[datetime] = None
    custom_allowance_minutes: Optional[int] = None  # Partner plan, set by an admin
    byok: bool = False


@dataclass
class Subscription:
    host_id: str
    plan_id: str
    status: str
    period_start: datetime
    period_end: datetime
    stripe_subscription_id: Optional[str] = None
    cancel_at_period_end: bool = False
    seconds_used: int = 0
    grace_seconds_used: int = 0
    past_due_since: Optional[datetime] = None
    pending_plan_id: Optional[str] = None
    # Yearly billing term (None when billed monthly). period_* is then the monthly
    # allowance window inside it.
    term_start: Optional[datetime] = None
    term_end: Optional[datetime] = None


@dataclass
class EventPass:
    id: str
    host_id: str
    stripe_payment_intent_id: str
    purchased_at: datetime
    expires_at: datetime
    seconds_total: int
    seconds_used: int = 0
    refunded_at: Optional[datetime] = None


@dataclass
class AuthToken:
    token_hash: str
    host_id: str
    purpose: str
    expires_at: datetime
    used_at: Optional[datetime] = None


# --- Helpers ------------------------------------------------------------------

def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _secret_str() -> str:
    return os.environ.get("HOST_AUTH_SECRET", "").strip() or _DEV_SECRET


def _secret() -> bytes:
    return _secret_str().encode("utf-8")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ROUNDS)
    return f"pbkdf2${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_hex, digest_hex = stored.split("$", 2)
        if scheme != "pbkdf2":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), _PBKDF2_ROUNDS
        )
        return hmac.compare_digest(digest, bytes.fromhex(digest_hex))
    except Exception:
        return False


_dummy_hash: Optional[str] = None


def _dummy_password_hash() -> str:
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password(secrets.token_hex(16))
    return _dummy_hash


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def valid_email(email: str) -> bool:
    if not email or len(email) > 320 or " " in email:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in email):
        return False
    local, sep, domain = email.partition("@")
    return bool(
        sep and local and domain and "." in domain and "/" not in email and "@" not in domain
    )


def canonical_email(email: str) -> str:
    normalized = normalize_email(email)
    local, sep, domain = normalized.rpartition("@")
    if not sep:
        return normalized
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local = local.replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


def _deleted_canonical(canonical: str) -> str:
    digest = hmac.new(_secret(), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{_DELETED_CANON_PREFIX}{digest}"


def hash_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def ip_hash(ip: Optional[str]) -> str:
    return hashlib.sha256(f"{ip or 'unknown'}{_secret_str()}".encode("utf-8")).hexdigest()


def _now_ms() -> int:
    return int(time.time() * 1000)


def sign_host_token(host_id: str, issued_ms: int | None = None) -> str:
    """Cookie value `host_id.issued_ms.sig`; the issue time has millisecond precision."""
    issued = int(issued_ms if issued_ms is not None else _now_ms())
    payload = f"{host_id}.{issued}"
    sig = hmac.new(_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _parse_host_token(token: str | None, now_ms: int | None = None) -> Optional[tuple[str, int]]:
    """Returns (host_id, issued_ms) for a valid, unexpired cookie."""
    if not token or token.count(".") != 2:
        return None
    host_id, issued_s, sig = token.split(".")
    payload = f"{host_id}.{issued_s}"
    expected = hmac.new(_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    try:
        issued = int(issued_s)
    except ValueError:
        return None
    if issued < 100_000_000_000:  # pre-ms cookies carried whole seconds
        issued *= 1000
    current = int(now_ms if now_ms is not None else _now_ms())
    if issued > current + 60_000 or current - issued > COOKIE_MAX_AGE_SECONDS * 1000:
        return None
    if not host_id:
        return None
    return host_id, issued


def _ms(dt: datetime) -> int:
    return int(_utc(dt).timestamp() * 1000)


def read_host_token(token: str | None, now_ms: int | None = None) -> str | None:
    parsed = _parse_host_token(token, now_ms)
    return parsed[0] if parsed else None


def public_base_url() -> str:
    return (os.environ.get("PUBLIC_BASE_URL", "").strip() or "http://localhost:5173").rstrip("/")


async def verify_turnstile(token: str | None, remote_ip: str | None) -> bool:
    """True when TURNSTILE_SECRET_KEY is empty (dev). Fails closed on any error."""
    secret = os.environ.get("TURNSTILE_SECRET_KEY", "").strip()
    if not secret:
        return True
    if not token or len(token) > 2048:
        return False
    data = {"secret": secret, "response": token}
    if remote_ip:
        data["remoteip"] = remote_ip
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(TURNSTILE_VERIFY_URL, data=data)
        return bool(response.json().get("success"))
    except Exception as exc:
        _log.warning("Turnstile verification failed: %s", exc)
        return False


def _check_password(password: str) -> None:
    if not password or len(password) < PASSWORD_MIN:
        raise AccountError("weak_password")
    if len(password) > PASSWORD_MAX:
        raise AccountError("password_too_long")


def _row_get(row, name, default=None):
    if isinstance(row, dict):
        return row.get(name, default)
    return getattr(row, name, default)


def _paid_row_is_valid(sub: Subscription) -> bool:
    """v1-migrated or unpaid rows are ignored: the effective plan is then Free (no row)."""
    plan = get_plan(sub.plan_id)
    if plan is None:
        return False
    if plan.billing == "monthly":
        return bool(sub.stripe_subscription_id)
    return plan.billing == "custom"


# --- Directory ----------------------------------------------------------------

class AccountDirectory:
    def __init__(self, db=None, gateway=None):
        self.db = db
        self.gateway = gateway  # StripeGateway (Task 9); needs cancel_subscription(sub_id)
        self._init_state()

    def _init_state(self) -> None:
        self.hosts: dict[str, Host] = {}
        self.by_email: dict[str, str] = {}
        self.subscriptions: dict[str, Subscription] = {}
        self.passes: dict[str, list[EventPass]] = {}
        self.tokens: dict[str, AuthToken] = {}
        self._login_failures: dict[str, list[datetime]] = {}
        self._mail_log: dict[tuple[str, str], list[datetime]] = {}
        # email -> ip digest for signups between check and commit
        self._pending_signups: dict[str, str] = {}
        # host id -> canonical email for verifications between check and commit
        self._pending_verifications: dict[str, str] = {}
        self.clock = lambda: datetime.now(timezone.utc)

    def reset(self) -> None:
        """Clear all in-memory state (tests). Keeps the db binding; drops the gateway."""
        self.gateway = None
        self._init_state()

    def attach_db(self, db) -> None:
        self.db = db

    def _now(self) -> datetime:
        return _utc(self.clock())

    @property
    def _persist(self) -> bool:
        return bool(self.db is not None and getattr(self.db, "enabled", False))

    # --- lookup ---

    def get(self, host_id: str | None) -> Host | None:
        host = self.hosts.get(host_id) if host_id else None
        if host is None or host.deleted_at is not None:
            return None
        return host

    def subscription(self, host_id: str | None) -> Subscription | None:
        return self.subscriptions.get(host_id) if host_id else None

    def host_id_from_cookie(self, token: str | None) -> str | None:
        parsed = _parse_host_token(token)
        if not parsed:
            return None
        host_id, issued = parsed
        host = self.get(host_id)
        if host is None:
            return None
        # A cookie issued at or before the last password change/deletion is dead.
        if host.password_changed_at is not None and issued <= _ms(host.password_changed_at):
            return None
        return host_id

    def cookie_for(self, host_id: str) -> str:
        """Signed cookie strictly newer than the host's last password change."""
        issued = _now_ms()
        host = self.hosts.get(host_id)
        if host is not None and host.password_changed_at is not None:
            issued = max(issued, _ms(host.password_changed_at) + 1)
        return sign_host_token(host_id, issued)

    # --- persistence ---

    async def _commit_host(self, host: Host) -> None:
        if self._persist:
            await self.db.save_host(host)
        self.hosts[host.id] = host

    async def save_subscription(self, sub: Subscription) -> None:
        if self._persist:
            await self.db.save_subscription(sub)
        if _paid_row_is_valid(sub):
            self.subscriptions[sub.host_id] = sub
        else:
            self.subscriptions.pop(sub.host_id, None)

    async def save_event_pass(self, event_pass: EventPass) -> None:
        if self._persist:
            await self.db.save_event_pass(event_pass)
        items = self.passes.setdefault(event_pass.host_id, [])
        items[:] = [p for p in items if p.id != event_pass.id] + [event_pass]

    async def restore(self) -> None:
        self._init_state()
        if not self._persist:
            return
        state = await self.db.load_accounts()
        now = self._now()
        for row in state.get("hosts") or []:
            host = Host(
                id=_row_get(row, "id"),
                email=_row_get(row, "email"),
                password_hash=_row_get(row, "password_hash") or "",
                created_at=_utc(_row_get(row, "created_at")),
                canonical_email=_row_get(row, "canonical_email") or canonical_email(_row_get(row, "email")),
                email_verified_at=_utc(_row_get(row, "email_verified_at")),
                stripe_customer_id=_row_get(row, "stripe_customer_id"),
                nonprofit_status=_row_get(row, "nonprofit_status") or "none",
                nonprofit_until=_utc(_row_get(row, "nonprofit_until")),
                trial_seconds_used=int(_row_get(row, "trial_seconds_used") or 0),
                grace_seconds_used=int(_row_get(row, "grace_seconds_used") or 0),
                brand_logo_url=_row_get(row, "brand_logo_url"),
                deleted_at=_utc(_row_get(row, "deleted_at")),
                signup_ip_hash=_row_get(row, "signup_ip_hash"),
                password_changed_at=_utc(_row_get(row, "password_changed_at")),
                custom_allowance_minutes=_row_get(row, "custom_allowance_minutes"),
                byok=bool(_row_get(row, "byok")),
            )
            self.hosts[host.id] = host
            if host.deleted_at is None:
                self.by_email[normalize_email(host.email)] = host.id
        for row in state.get("subscriptions") or []:
            sub = Subscription(
                host_id=_row_get(row, "host_id"),
                plan_id=_row_get(row, "plan_id"),
                status=_row_get(row, "status") or "active",
                period_start=_utc(_row_get(row, "period_start")),
                period_end=_utc(_row_get(row, "period_end")),
                stripe_subscription_id=_row_get(row, "stripe_subscription_id"),
                cancel_at_period_end=bool(_row_get(row, "cancel_at_period_end")),
                seconds_used=int(_row_get(row, "seconds_used") or 0),
                grace_seconds_used=int(_row_get(row, "grace_seconds_used") or 0),
                past_due_since=_utc(_row_get(row, "past_due_since")),
                pending_plan_id=_row_get(row, "pending_plan_id"),
                term_start=_utc(_row_get(row, "term_start")),
                term_end=_utc(_row_get(row, "term_end")),
            )
            if sub.host_id in self.hosts and _paid_row_is_valid(sub):
                self.subscriptions[sub.host_id] = sub
        for row in state.get("passes") or []:
            event_pass = EventPass(
                id=_row_get(row, "id"),
                host_id=_row_get(row, "host_id"),
                stripe_payment_intent_id=_row_get(row, "stripe_payment_intent_id"),
                purchased_at=_utc(_row_get(row, "purchased_at")),
                expires_at=_utc(_row_get(row, "expires_at")),
                seconds_total=int(_row_get(row, "seconds_total") or 0),
                seconds_used=int(_row_get(row, "seconds_used") or 0),
                refunded_at=_utc(_row_get(row, "refunded_at")),
            )
            self.passes.setdefault(event_pass.host_id, []).append(event_pass)
        for row in state.get("tokens") or []:
            token = AuthToken(
                token_hash=_row_get(row, "token_hash"),
                host_id=_row_get(row, "host_id"),
                purpose=_row_get(row, "purpose"),
                expires_at=_utc(_row_get(row, "expires_at")),
                used_at=_utc(_row_get(row, "used_at")),
            )
            if token.used_at is None and token.expires_at > now:
                self.tokens[token.token_hash] = token

    # --- rate limits (in memory; single worker) ---

    @staticmethod
    def _recent(log: list[datetime], since: datetime) -> list[datetime]:
        return [t for t in log if t > since]

    def _take_mail_slot(self, host_id: str, purpose: str, now: datetime) -> bool:
        key = (host_id, purpose)
        recent = self._recent(self._mail_log.get(key, []), now - timedelta(hours=1))
        if len(recent) >= MAILS_PER_HOUR:
            self._mail_log[key] = recent
            return False
        recent.append(now)
        self._mail_log[key] = recent
        return True

    def _login_blocked(self, email: str, now: datetime) -> bool:
        if len(self._login_failures) > 10_000:
            cutoff = now - LOGIN_FAILURE_WINDOW
            self._login_failures = {
                k: v for k, v in self._login_failures.items() if any(t > cutoff for t in v)
            }
        recent = self._recent(self._login_failures.get(email, []), now - LOGIN_FAILURE_WINDOW)
        self._login_failures[email] = recent
        if not recent:
            self._login_failures.pop(email, None)
        return len(recent) >= LOGIN_FAILURES_MAX

    def _note_login_failure(self, email: str, now: datetime) -> None:
        self._login_failures.setdefault(email, []).append(now)

    def _trial_claimed(self, canonical: str, exclude_id: str) -> bool:
        """True when another *verified* account (live or deleted) shares the canonical email."""
        hashed = _deleted_canonical(canonical)
        if any(c == canonical for hid, c in self._pending_verifications.items() if hid != exclude_id):
            return True
        return any(
            h.id != exclude_id
            and h.email_verified_at is not None
            and h.canonical_email in (canonical, hashed)
            for h in self.hosts.values()
        )

    async def _commit_verified(self, host: Host, now: datetime) -> Host:
        """Mark verified and decide the one free trial now. Check and reservation run
        without an await in between, so two aliases verifying at once cannot both win."""
        if host.email_verified_at is not None:
            await self._commit_host(host)
            return host
        canonical = host.canonical_email or canonical_email(host.email)
        trial = host.trial_seconds_used
        if self._trial_claimed(canonical, host.id):
            trial = max(trial, FREE_TRIAL_SECONDS)
        verified = replace(host, email_verified_at=now, trial_seconds_used=trial)
        self._pending_verifications[host.id] = canonical
        try:
            await self._commit_host(verified)
        finally:
            self._pending_verifications.pop(host.id, None)
        return verified

    def _signups_from(self, ip_digest: str, now: datetime) -> int:
        since = now - timedelta(hours=24)
        pending = sum(1 for ip in self._pending_signups.values() if ip == ip_digest)
        return pending + sum(
            1 for h in self.hosts.values()
            if h.signup_ip_hash == ip_digest and h.created_at and _utc(h.created_at) > since
        )

    # --- mail ---

    async def _send(self, to: str, subject: str, text: str) -> None:
        try:
            await mailer.send_mail(to, subject, text)
        except Exception as exc:
            _log.error("Mail to organiser failed: %s", exc)

    async def send_verification(self, host: Host) -> None:
        token = await self.issue_token(host.id, "verify")
        link = f"{public_base_url()}/verify?token={token}"
        await self._send(
            host.email,
            "Confirm your email for Murmi",
            "Welcome to Murmi.\n\n"
            f"Confirm your email address to start using AI-powered discussion time:\n{link}\n\n"
            "The link is valid for 48 hours. If you did not sign up, you can ignore this email.",
        )

    async def resend_verification(self, host_id: str) -> bool:
        host = self.get(host_id)
        if host is None:
            raise AccountError("auth_required")
        if host.email_verified_at is not None:
            return False
        if not self._take_mail_slot(host.id, "verify", self._now()):
            raise AccountError("too_many_requests")
        await self.send_verification(host)
        return True

    async def request_password_reset(self, email: str) -> None:
        """Never reveals whether the email exists; silently rate-limited per account."""
        host = self.get(self.by_email.get(normalize_email(email)))
        if host is None:
            return
        if not self._take_mail_slot(host.id, "reset", self._now()):
            return
        token = await self.issue_token(host.id, "reset")
        link = f"{public_base_url()}/reset?token={token}"
        await self._send(
            host.email,
            "Reset your Murmi password",
            "Someone asked to reset the password for your Murmi account.\n\n"
            f"Choose a new password here:\n{link}\n\n"
            "The link is valid for 1 hour. If this was not you, ignore this email; "
            "your password stays the same.",
        )

    # --- account lifecycle ---

    async def signup(
        self, email: str, password: str, *, turnstile_token: str | None, ip: str | None
    ) -> Host:
        normalized = normalize_email(email)
        if not valid_email(normalized):
            raise AccountError("invalid_email")
        _check_password(password)
        if not await verify_turnstile(turnstile_token, ip):
            raise AccountError("captcha_failed")
        ip_digest = ip_hash(ip)
        if self._signups_from(ip_digest, self._now()) >= signups_per_ip_per_day():
            raise AccountError("signup_throttled")
        if normalized in self.by_email:
            raise AccountError("email_taken")
        password_hash = await asyncio.to_thread(hash_password, password)
        # Checks and reservation run without an await in between (single worker, one loop),
        # so concurrent signups cannot both pass the email, trial or IP checks.
        now = self._now()
        if self._signups_from(ip_digest, now) >= signups_per_ip_per_day():
            raise AccountError("signup_throttled")
        if normalized in self.by_email or normalized in self._pending_signups:
            raise AccountError("email_taken")
        canonical = canonical_email(normalized)
        host = Host(
            id=uuid.uuid4().hex,
            email=normalized,
            password_hash=password_hash,
            created_at=now,
            canonical_email=canonical,
            signup_ip_hash=ip_digest,  # the trial is decided at verification
        )
        self._pending_signups[normalized] = ip_digest
        try:
            await self._commit_host(host)
            self.by_email[normalized] = host.id
        finally:
            self._pending_signups.pop(normalized, None)
        if email_verification_required():
            await self.send_verification(host)
        else:
            # Verification switched off: treat the address as confirmed now. The trial is
            # still decided here, once per canonical email, as at normal verification.
            host = await self._commit_verified(host, self._now())
        return host

    async def auto_verify_if_optional(self, host_id: str | None) -> None:
        """While verification is switched off, confirm accounts that signed up while it
        was on, so they are not left stuck on the check-your-email step."""
        if email_verification_required() or not host_id:
            return
        host = self.get(host_id)
        if host is not None and host.email_verified_at is None and host.deleted_at is None:
            await self._commit_verified(host, self._now())

    async def authenticate(self, email: str, password: str) -> Host:
        normalized = normalize_email(email)
        now = self._now()
        if self._login_blocked(normalized, now):
            raise AccountError("too_many_attempts")
        host = self.get(self.by_email.get(normalized))
        candidate = (password or "")[:PASSWORD_MAX + 1]
        stored = host.password_hash if host else _dummy_password_hash()
        ok = await asyncio.to_thread(verify_password, candidate, stored)
        if host is None or not ok:
            self._note_login_failure(normalized, now)
            raise AccountError("invalid_credentials")
        self._login_failures.pop(normalized, None)
        return host

    async def issue_token(self, host_id: str, purpose: Literal["verify", "reset"]) -> str:
        if purpose not in ("verify", "reset"):
            raise ValueError(purpose)
        if self.get(host_id) is None:
            raise AccountError("auth_required")
        now = self._now()
        if purpose == "reset":
            await self._invalidate_tokens(host_id, "reset", now)
        token = secrets.token_urlsafe(32)
        ttl = VERIFY_TOKEN_TTL if purpose == "verify" else RESET_TOKEN_TTL
        record = AuthToken(hash_token(token), host_id, purpose, now + ttl)
        if self._persist:
            await self.db.insert_auth_token(record.token_hash, host_id, purpose, record.expires_at)
        self.tokens[record.token_hash] = record
        return token

    async def _invalidate_tokens(self, host_id: str, purpose: str | None, now: datetime) -> None:
        hashes = [
            h for h, t in self.tokens.items()
            if t.host_id == host_id and t.used_at is None and (purpose is None or t.purpose == purpose)
        ]
        for h in hashes:
            self.tokens[h].used_at = now
        if hashes and self._persist:
            await self.db.mark_auth_tokens_used(hashes, now)

    async def _consume_token(self, token: str, purpose: str) -> Host:
        now = self._now()
        digest = hash_token(token)
        record = self.tokens.get(digest)
        if record is None or record.purpose != purpose or record.used_at is not None:
            raise AccountError("invalid_token")
        host = self.get(record.host_id)
        if host is None:
            raise AccountError("invalid_token")
        if _utc(record.expires_at) <= now:
            raise AccountError("token_expired")
        record.used_at = now  # check-and-set without an await in between: single use
        if self._persist:
            await self.db.mark_auth_tokens_used([digest], now)
        return host

    async def verify_email(self, token: str) -> Host:
        host = await self._consume_token(token, "verify")
        if host.email_verified_at is None:
            host = await self._commit_verified(host, self._now())
        return host

    async def reset_password(self, token: str, new_password: str) -> Host:
        _check_password(new_password)
        host = await self._consume_token(token, "reset")
        now = self._now()
        password_hash = await asyncio.to_thread(hash_password, new_password)
        host = replace(host, password_hash=password_hash, password_changed_at=now)
        # The reset link proved mailbox control, so it also verifies the email.
        host = await self._commit_verified(host, now)
        await self._invalidate_tokens(host.id, "reset", now)
        self._login_failures.pop(normalize_email(host.email), None)
        return host

    async def delete_account(self, host_id: str) -> None:
        host = self.get(host_id)
        if host is None:
            raise AccountError("auth_required")
        now = self._now()
        sub = self.subscriptions.get(host_id)
        if sub and sub.stripe_subscription_id and sub.status not in ("canceled", "incomplete_expired"):
            if self.gateway is None:
                raise AccountError("billing_unavailable")
            await asyncio.to_thread(self.gateway.cancel_subscription, sub.stripe_subscription_id)
            await self.save_subscription(replace(sub, status="canceled", cancel_at_period_end=False))
        anonymised = replace(
            host,
            email=f"deleted-{host.id}@deleted.invalid",
            canonical_email=_deleted_canonical(host.canonical_email or canonical_email(host.email)),
            password_hash="!",
            brand_logo_url=None,
            deleted_at=now,
            password_changed_at=now,
        )
        await self._commit_host(anonymised)
        self.by_email.pop(normalize_email(host.email), None)
        await self._invalidate_tokens(host.id, None, now)
        self._login_failures.pop(normalize_email(host.email), None)
        for key in [k for k in self._mail_log if k[0] == host.id]:
            self._mail_log.pop(key, None)

    # --- entitlements ---

    def state(self, host_id: str, now: datetime) -> Optional[AccountState]:
        host = self.get(host_id)
        if host is None:
            return None
        now = _utc(now)
        sub = self.subscriptions.get(host_id)
        passes = tuple(
            PassState(
                id=p.id,
                expires_at=p.expires_at,
                seconds_total=p.seconds_total,
                seconds_used=p.seconds_used,
                refunded=p.refunded_at is not None,
            )
            for p in self.passes.get(host_id, [])
        )
        nonprofit_until = _utc(host.nonprofit_until)
        return AccountState(
            host_id=host.id,
            email_verified=host.email_verified_at is not None,
            plan_id=sub.plan_id if sub else "free",
            sub_status=sub.status if sub else None,
            period_start=sub.period_start if sub else None,
            period_end=sub.period_end if sub else None,
            past_due_since=sub.past_due_since if sub else None,
            seconds_used=sub.seconds_used if sub else 0,
            grace_seconds_used=sub.grace_seconds_used if sub else host.grace_seconds_used,
            trial_seconds_used=host.trial_seconds_used,
            passes=passes,
            nonprofit=host.nonprofit_status == "approved"
            and (nonprofit_until is None or nonprofit_until > now),
            custom_allowance_minutes=host.custom_allowance_minutes,
        )

    # --- metering (called by metering.Ledger; counters live here, not in the ledger) ---

    def apply_debit(
        self,
        host_id: str,
        *,
        subscription: int = 0,
        trial: int = 0,
        grace: int = 0,
        pass_id: Optional[str] = None,
        pass_seconds: int = 0,
    ) -> None:
        """Add already-decided debits to the live in-memory objects (persisted by
        `persist_counters`). Grace goes where `state()` reads it: the subscription row
        when there is one, else the host."""
        host = self.hosts.get(host_id)
        if host is None:
            return
        sub = self.subscriptions.get(host_id)
        if subscription and sub is not None:
            sub.seconds_used += int(subscription)
        if trial:
            host.trial_seconds_used += int(trial)
        if grace:
            if sub is not None:
                sub.grace_seconds_used += int(grace)
            else:
                host.grace_seconds_used += int(grace)
        if pass_seconds and pass_id:
            for event_pass in self.passes.get(host_id, []):
                if event_pass.id == pass_id:
                    event_pass.seconds_used += int(pass_seconds)
                    break

    def reset_period(self, host_id: str, period_start: datetime, period_end: datetime) -> None:
        sub = self.subscriptions.get(host_id)
        if sub is None:
            return
        sub.period_start = _utc(period_start)
        sub.period_end = _utc(period_end)
        sub.seconds_used = 0
        sub.grace_seconds_used = 0

    async def persist_counters(self, host_id: str, db) -> None:
        """Write the host, its subscription row and its passes (usage counters) to `db`."""
        host = self.hosts.get(host_id)
        if host is None:
            return
        await db.save_host(host)
        sub = self.subscriptions.get(host_id)
        if sub is not None:
            await db.save_subscription(sub)
        for event_pass in list(self.passes.get(host_id, [])):
            await db.save_event_pass(event_pass)

    @staticmethod
    def _allowance_view(host: Host, sub: Optional[Subscription], plan_id: str) -> dict:
        """This period's allowance and use, in minutes (the free trial counts once)."""
        if plan_id == "free" or sub is None:
            return {
                "allowanceMinutes": FREE_TRIAL_SECONDS // 60,
                "minutesUsed": min(host.trial_seconds_used, FREE_TRIAL_SECONDS) // 60,
            }
        plan = get_plan(plan_id)
        minutes = plan.allowance_minutes if plan else None
        if minutes is None:
            minutes = host.custom_allowance_minutes or 0
        return {"allowanceMinutes": minutes, "minutesUsed": sub.seconds_used // 60}

    def account_payload(self, host_id: str | None, now: datetime | None = None) -> dict:
        mode = "on" if billing_enabled() else "off"
        host = self.get(host_id)
        if host is None:
            return {"authenticated": False, "billingMode": mode}
        now = _utc(now) if now else self._now()
        ent = session_entitlements(SimpleNamespace(owner_host_id=host.id, entitlement_source=None), now)
        plan = get_plan(ent.effective_plan_id)
        sub = self.subscriptions.get(host.id)
        passes = []
        pass_seconds = 0
        for p in self.passes.get(host.id, []):
            if p.refunded_at is not None or _utc(p.expires_at) <= now:
                continue
            pass_seconds += max(0, p.seconds_total - p.seconds_used)
            passes.append({
                "id": p.id,
                "expiresAt": _utc(p.expires_at).isoformat(),
                "minutesLeft": max(0, p.seconds_total - p.seconds_used) // 60,
            })
        return {
            "authenticated": True,
            "hostId": host.id,
            "email": host.email,
            "emailVerified": host.email_verified_at is not None,
            "billingMode": mode,
            "planId": ent.effective_plan_id,
            "planName": plan.name if plan else None,
            "subscriptionStatus": sub.status if sub else None,
            "cancelAtPeriodEnd": bool(sub.cancel_at_period_end) if sub else False,
            "pendingPlanId": sub.pending_plan_id if sub else None,
            # Renewal date: the end of a yearly term, else of the monthly period.
            "periodEnd": _utc(sub.term_end or sub.period_end).isoformat() if sub and sub.period_end else None,
            "billingInterval": ("yearly" if sub.term_end else "monthly") if sub and sub.stripe_subscription_id else None,
            "pastDue": ent.past_due,
            "pastDueDaysLeft": ent.past_due_days_left,
            "minutesLeft": (ent.subscription_seconds_left + ent.trial_seconds_left) // 60,
            **self._allowance_view(host, sub, ent.effective_plan_id),
            "trialMinutesLeft": ent.trial_seconds_left // 60,
            # Account view: every valid pass (Entitlements counts a pass only in its session).
            "passMinutesLeft": pass_seconds // 60,
            "graceMinutesLeft": ent.grace_seconds_left // 60,
            "aiAllowed": ent.ai_allowed,
            "blockReason": ent.block_reason,
            "features": features_payload(ent.features),
            "retentionDays": ent.retention_days,
            "maxConcurrentStreams": ent.max_concurrent_streams,
            "maxCohosts": ent.max_cohosts,
            "nonprofitStatus": host.nonprofit_status,
            "passes": passes,
        }


accounts = AccountDirectory()
set_account_state_provider(accounts.state)
