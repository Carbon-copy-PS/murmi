"""Host accounts and static plan activation. No payment provider is called."""

from __future__ import annotations

import hashlib
import hmac
import math
import os
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from .plans import (
    AUDIO_TOKENS_PER_MINUTE,
    AUDIO_TOKENS_PER_SECOND,
    Plan,
    features_payload,
    get_plan,
    plan_public,
)


COOKIE_NAME = "murmi_host"
COOKIE_MAX_AGE_SECONDS = 30 * 24 * 3600
_DEV_SECRET = "murmi-dev-host-secret"


# v1 bridge (removed when Task 3 replaces HostDirectory): v2 plans are minutes-based,
# so the legacy token limit is derived from the allowance and the period is fixed.
_FREE_PERIOD_DAYS = 36500  # Free allowance is lifetime, not monthly
_PAID_PERIOD_DAYS = 30
_UNLIMITED_TOKENS = 2_000_000_000


def _token_limit(plan: Plan) -> int:
    if plan.allowance_minutes is None:
        return _UNLIMITED_TOKENS
    return int(plan.allowance_minutes * AUDIO_TOKENS_PER_MINUTE)


def _period_days(plan: Plan) -> int:
    return _FREE_PERIOD_DAYS if plan.billing == "free" else _PAID_PERIOD_DAYS


class BillingError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class Host:
    id: str
    email: str
    password_hash: str
    created_at: datetime
    trial_used: bool = False


@dataclass
class Subscription:
    host_id: str
    plan_id: str
    status: str
    period_start: datetime
    period_end: datetime
    tokens_used: int
    tokens_limit: int


@dataclass
class UsageEvent:
    id: str
    host_id: str
    session_id: Optional[str]
    kind: str
    tokens: int
    created_at: datetime


def _now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now


def _secret() -> bytes:
    raw = os.environ.get("HOST_AUTH_SECRET", "").strip() or _DEV_SECRET
    return raw.encode("utf-8")


_PBKDF2_ROUNDS = 120_000


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, _PBKDF2_ROUNDS
    )
    return f"pbkdf2${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_hex, digest_hex = stored.split("$", 2)
        if scheme != "pbkdf2":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            _PBKDF2_ROUNDS,
        )
        return hmac.compare_digest(digest, bytes.fromhex(digest_hex))
    except Exception:
        return False


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def valid_email(email: str) -> bool:
    if not email or len(email) > 320 or " " in email:
        return False
    local, sep, domain = email.partition("@")
    return bool(sep and local and domain and "." in domain and "/" not in email)


def sign_host_token(host_id: str, now: float | None = None) -> str:
    issued = int(now if now is not None else datetime.now(timezone.utc).timestamp())
    payload = f"{host_id}.{issued}"
    sig = hmac.new(_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def read_host_token(token: str | None, now: float | None = None) -> str | None:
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
    current = int(now if now is not None else datetime.now(timezone.utc).timestamp())
    if issued > current + 60 or current - issued > COOKIE_MAX_AGE_SECONDS:
        return None
    if not host_id:
        return None
    return host_id


def days_remaining(period_end: datetime, now: datetime) -> int:
    seconds = (_now(period_end) - _now(now)).total_seconds()
    if seconds <= 0:
        return 0
    return int(math.ceil(seconds / 86400))


def access_block(
    *,
    period_end: datetime | None,
    tokens_used: int,
    tokens_limit: int,
    now: datetime | None = None,
    has_subscription: bool = True,
) -> str | None:
    if not has_subscription or period_end is None:
        return "no_plan"
    current = _now(now)
    if current >= _now(period_end):
        return "period_ended"
    if tokens_used >= tokens_limit:
        return "tokens_exhausted"
    return None


class HostDirectory:
    def __init__(self):
        self.hosts: dict[str, Host] = {}
        self.by_email: dict[str, str] = {}
        self.subscriptions: dict[str, Subscription] = {}
        self.usage: list[UsageEvent] = []
        self._remainder: dict[str, float] = {}
        self._pending: dict[tuple[str, str, str], int] = {}

    def reset(self) -> None:
        self.__init__()

    def get(self, host_id: str | None) -> Host | None:
        if not host_id:
            return None
        return self.hosts.get(host_id)

    def subscription(self, host_id: str | None) -> Subscription | None:
        if not host_id:
            return None
        return self.subscriptions.get(host_id)

    def plan_for(self, host_id: str | None) -> Plan | None:
        sub = self.subscription(host_id)
        if not sub:
            return None
        return get_plan(sub.plan_id)

    def host_id_from_cookie(self, token: str | None) -> str | None:
        host_id = read_host_token(token)
        if not host_id or host_id not in self.hosts:
            return None
        return host_id

    def signup(self, email: str, password: str, now: datetime | None = None) -> Host:
        normalized = normalize_email(email)
        if not valid_email(normalized):
            raise BillingError("invalid_email")
        if not password or len(password) < 8:
            raise BillingError("weak_password")
        if normalized in self.by_email:
            raise BillingError("email_taken")
        host = Host(
            id=uuid.uuid4().hex,
            email=normalized,
            password_hash=hash_password(password),
            created_at=_now(now),
            trial_used=False,
        )
        self.hosts[host.id] = host
        self.by_email[normalized] = host.id
        return host

    def authenticate(self, email: str, password: str) -> Host:
        normalized = normalize_email(email)
        host_id = self.by_email.get(normalized)
        host = self.hosts.get(host_id) if host_id else None
        if not host or not verify_password(password or "", host.password_hash):
            raise BillingError("invalid_credentials")
        return host

    def activate(self, host_id: str, plan_id: str, now: datetime | None = None) -> Subscription:
        host = self.hosts.get(host_id)
        if not host:
            raise BillingError("unknown_host")
        plan = get_plan(plan_id)
        if not plan:
            raise BillingError("unknown_plan")
        if plan.id == "free" and host.trial_used:
            raise BillingError("trial_used")
        current = _now(now)
        if plan.id == "free":
            host.trial_used = True
        sub = Subscription(
            host_id=host.id,
            plan_id=plan.id,
            status="active",
            period_start=current,
            period_end=current + timedelta(days=_period_days(plan)),
            tokens_used=0,
            tokens_limit=_token_limit(plan),
        )
        self.subscriptions[host.id] = sub
        self._remainder.pop(host.id, None)
        return sub

    def access_block(self, host_id: str, now: datetime | None = None) -> str | None:
        sub = self.subscriptions.get(host_id)
        if not sub:
            return "no_plan"
        return access_block(
            period_end=sub.period_end,
            tokens_used=sub.tokens_used,
            tokens_limit=sub.tokens_limit,
            now=now,
            has_subscription=True,
        )

    def consume_tokens(
        self,
        host_id: str,
        tokens: int,
        session_id: str | None,
        kind: str,
        now: datetime | None = None,
    ) -> str | None:
        blocked = self.access_block(host_id, now)
        if blocked:
            return blocked
        amount = int(tokens or 0)
        if amount <= 0:
            return None
        sub = self.subscriptions[host_id]
        sub.tokens_used += amount
        key = (host_id, session_id or "", kind or "llm")
        self._pending[key] = self._pending.get(key, 0) + amount
        return self.access_block(host_id, now)

    def consume_audio_seconds(
        self,
        host_id: str,
        seconds: float,
        session_id: str | None,
        now: datetime | None = None,
    ) -> str | None:
        blocked = self.access_block(host_id, now)
        if blocked:
            return blocked
        if seconds <= 0:
            return None
        raw = self._remainder.get(host_id, 0.0) + (seconds * AUDIO_TOKENS_PER_SECOND)
        whole = int(raw)
        self._remainder[host_id] = raw - whole
        if whole <= 0:
            return None
        return self.consume_tokens(host_id, whole, session_id, "audio", now)

    def drain_usage(self, host_id: str | None = None) -> list[UsageEvent]:
        events: list[UsageEvent] = []
        keys = [
            key for key in self._pending
            if host_id is None or key[0] == host_id
        ]
        created = datetime.now(timezone.utc)
        for key in keys:
            tokens = self._pending.pop(key, 0)
            if tokens <= 0:
                continue
            host, session_id, kind = key
            event = UsageEvent(
                id=uuid.uuid4().hex,
                host_id=host,
                session_id=session_id or None,
                kind=kind,
                tokens=tokens,
                created_at=created,
            )
            self.usage.append(event)
            events.append(event)
        return events

    def restore(self, state: dict) -> None:
        self.reset()
        for row in state.get("hosts") or []:
            host = Host(
                id=row["id"],
                email=row["email"],
                password_hash=row["password_hash"],
                created_at=_now(row["created_at"]),
                trial_used=bool(row.get("trial_used")),
            )
            self.hosts[host.id] = host
            self.by_email[host.email] = host.id
        for row in state.get("subscriptions") or []:
            sub = Subscription(
                host_id=row["host_id"],
                plan_id=row["plan_id"],
                status=row.get("status") or "active",
                period_start=_now(row["period_start"]),
                period_end=_now(row["period_end"]),
                tokens_used=int(row.get("tokens_used") or 0),
                tokens_limit=int(row.get("tokens_limit") or 0),
            )
            self.subscriptions[sub.host_id] = sub

    def account_payload(self, host_id: str, now: datetime | None = None) -> dict:
        host = self.hosts.get(host_id)
        if not host:
            return {"authenticated": False}
        current = _now(now)
        sub = self.subscriptions.get(host_id)
        plan = get_plan(sub.plan_id) if sub else None
        block = self.access_block(host_id, current)
        payload = {
            "authenticated": True,
            "hostId": host.id,
            "email": host.email,
            "trialUsed": host.trial_used,
            "planId": plan.id if plan else None,
            "planName": plan.name if plan else None,
            "priceChf": plan_public(plan)["priceChf"] if plan else None,
            "allowanceMinutes": plan.allowance_minutes if plan else None,
            "tokensUsed": sub.tokens_used if sub else 0,
            "tokensLimit": sub.tokens_limit if sub else 0,
            "periodStart": sub.period_start.isoformat() if sub else None,
            "periodEnd": sub.period_end.isoformat() if sub else None,
            "daysLeft": days_remaining(sub.period_end, current) if sub else 0,
            "accessBlock": block,
            "features": features_payload(plan.features) if plan else None,
        }
        return payload


directory = HostDirectory()


# v1 feature names the v2 brief makes available on every plan.
_UNIVERSAL_FEATURES = frozenset({
    "common_ground",
    "common_ground_policy",
    "recommendations",
    "recommendations_repeat",
    "report_finalize",
    "report_regenerate",
    "public_results",
    "basic_export",
})
_RENAMED_FEATURES = {"common_ground_instructions": "custom_cg_instructions"}


def allows_feature(session, feature: str) -> bool:
    """Legacy sessions with no owner keep every feature. Owned sessions follow the plan."""
    owner = getattr(session, "owner_host_id", None) if session is not None else None
    if not owner:
        return True
    if feature in _UNIVERSAL_FEATURES:
        return True
    plan = directory.plan_for(owner)
    if plan is None:
        return False
    feature = _RENAMED_FEATURES.get(feature, feature)
    return bool(getattr(plan.features, feature, False))


def session_access_block(session, now: datetime | None = None) -> str | None:
    owner = getattr(session, "owner_host_id", None) if session is not None else None
    if not owner:
        return None
    return directory.access_block(owner, now)
