"""Single entitlements resolver: AccountState snapshot -> Entitlements."""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from .plans import PLANS, PlanFeatures, get_plan

PAST_DUE_GRACE_DAYS = 7
DEFAULT_GRACE_BUFFER_MINUTES = 20
UNLIMITED = 10_000
_log = logging.getLogger(__name__)
_warned_no_provider = False


def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)
FREE_TRIAL_SECONDS = (PLANS["free"].allowance_minutes or 0) * 60


@dataclass(frozen=True)
class PassState:
    id: str
    expires_at: datetime
    seconds_total: int
    seconds_used: int
    refunded: bool


@dataclass(frozen=True)
class AccountState:
    host_id: str
    email_verified: bool
    plan_id: str
    sub_status: Optional[str]
    period_start: Optional[datetime]
    period_end: Optional[datetime]
    past_due_since: Optional[datetime]
    seconds_used: int
    grace_seconds_used: int
    trial_seconds_used: int
    passes: tuple[PassState, ...]
    nonprofit: bool
    custom_allowance_minutes: Optional[int] = None


@dataclass(frozen=True)
class Entitlements:
    effective_plan_id: str
    features: PlanFeatures
    retention_days: Optional[int]
    max_concurrent_streams: int
    max_cohosts: int
    subscription_seconds_left: int
    trial_seconds_left: int
    pass_seconds_left: int
    grace_seconds_left: int
    ai_allowed: bool
    block_reason: Optional[str]
    past_due: bool
    past_due_days_left: Optional[int]


def billing_enabled() -> bool:
    mode = os.environ.get("BILLING_MODE", "").strip().lower()
    if mode == "on":
        return True
    if mode == "off":
        return False
    return bool(os.environ.get("STRIPE_SECRET_KEY", "").strip())


def retention_enforced() -> bool:
    """Whether expired sessions are deleted. Always with billing on; with billing off only
    when the self-hoster opts in with SESSION_RETENTION_ENFORCED=1."""
    if billing_enabled():
        return True
    flag = os.environ.get("SESSION_RETENTION_ENFORCED", "").strip().lower()
    return flag in ("1", "true", "yes", "on")


def _grace_buffer_seconds() -> int:
    try:
        minutes = float(os.environ.get("GRACE_BUFFER_MINUTES", DEFAULT_GRACE_BUFFER_MINUTES))
    except ValueError:
        minutes = DEFAULT_GRACE_BUFFER_MINUTES
    return int(minutes * 60)


def _pass_left(p: PassState, now: datetime) -> int:
    if p.refunded or _utc(p.expires_at) <= now:
        return 0
    return max(0, p.seconds_total - p.seconds_used)


def entitlements_for(
    state: AccountState, now: datetime, *, session_source: Optional[str] = None
) -> Entitlements:
    now = _utc(now)
    grace_left = max(0, _grace_buffer_seconds() - state.grace_seconds_used)
    past_due = False
    past_due_days_left: Optional[int] = None

    pass_plan = None
    if session_source and session_source.startswith("pass:"):
        pass_id = session_source[len("pass:"):]
        chosen = next((p for p in state.passes if p.id == pass_id), None)
        # A pass session keeps the pass's features for good, also once its minutes or
        # its 30 days are used up: only the AI time stops (pass seconds are then 0 and
        # the account's plan never funds it). A refunded pass grants nothing.
        if chosen is not None and not chosen.refunded:
            pass_plan = get_plan("event_pass")

    if pass_plan is not None:
        plan = pass_plan
        sub_left = trial_left = 0  # pass sessions: only pass seconds count
        pass_left = sum(_pass_left(p, now) for p in state.passes if p.id == pass_id)
    else:
        pass_left = 0
        plan = PLANS["free"]
        candidate = get_plan(state.plan_id)
        if candidate is not None and candidate.billing in ("monthly", "custom"):
            if state.sub_status in ("active", "trialing"):
                plan = candidate
            elif state.sub_status == "past_due":
                since = _utc(state.past_due_since) or now
                remaining = timedelta(days=PAST_DUE_GRACE_DAYS) - (now - since)
                if remaining > timedelta(0):
                    plan = candidate
                    past_due = True
                    past_due_days_left = math.ceil(remaining / timedelta(days=1))
        trial_left = max(0, FREE_TRIAL_SECONDS - state.trial_seconds_used)
        if plan.id == "free":
            sub_left = 0
        else:
            minutes = plan.allowance_minutes
            if minutes is None:
                minutes = state.custom_allowance_minutes or 0
            sub_left = max(0, minutes * 60 - state.seconds_used)

    if not state.email_verified:
        ai_allowed, reason = False, "email_unverified"
    elif sub_left + trial_left + pass_left + grace_left > 0:
        ai_allowed, reason = True, None
    else:
        ai_allowed, reason = False, "allowance_exhausted"

    return Entitlements(
        effective_plan_id=plan.id,
        features=plan.features,
        retention_days=plan.retention_days,
        max_concurrent_streams=plan.max_concurrent_streams,
        max_cohosts=plan.max_cohosts,
        subscription_seconds_left=sub_left,
        trial_seconds_left=trial_left,
        pass_seconds_left=pass_left,
        grace_seconds_left=grace_left,
        ai_allowed=ai_allowed,
        block_reason=reason,
        past_due=past_due,
        past_due_days_left=past_due_days_left,
    )


# --- Session-level resolution -------------------------------------------------

AccountStateProvider = Callable[[str, datetime], Optional[AccountState]]
_account_state_provider: Optional[AccountStateProvider] = None


def set_account_state_provider(fn: Optional[AccountStateProvider]) -> None:
    global _account_state_provider
    _account_state_provider = fn


def _open_entitlements() -> Entitlements:
    features = PlanFeatures(
        **{
            name: True
            for name in PlanFeatures.__dataclass_fields__
            if name != "branding"
        },
        branding="shown",
    )
    return Entitlements(
        effective_plan_id="open",
        features=features,
        retention_days=None,
        max_concurrent_streams=UNLIMITED,
        max_cohosts=UNLIMITED,
        subscription_seconds_left=0,
        trial_seconds_left=0,
        pass_seconds_left=0,
        grace_seconds_left=0,
        ai_allowed=True,
        block_reason=None,
        past_due=False,
        past_due_days_left=None,
    )


def _no_owner_entitlements() -> Entitlements:
    free = PLANS["free"]
    return Entitlements(
        effective_plan_id="free",
        features=free.features,
        retention_days=free.retention_days,
        max_concurrent_streams=free.max_concurrent_streams,
        max_cohosts=free.max_cohosts,
        subscription_seconds_left=0,
        trial_seconds_left=0,
        pass_seconds_left=0,
        grace_seconds_left=0,
        ai_allowed=False,
        block_reason="no_owner",
        past_due=False,
        past_due_days_left=None,
    )


def session_entitlements(session, now: datetime) -> Entitlements:
    if not billing_enabled():
        return _open_entitlements()
    owner = getattr(session, "owner_host_id", None)
    if _account_state_provider is None:
        global _warned_no_provider
        if owner and not _warned_no_provider:
            _warned_no_provider = True
            _log.warning("Billing is on but no account-state provider is registered")
        return _no_owner_entitlements()
    if not owner:
        return _no_owner_entitlements()
    state = _account_state_provider(owner, now)
    if state is None:
        return _no_owner_entitlements()
    return entitlements_for(
        state, now, session_source=getattr(session, "entitlement_source", None)
    )


def retention_expiry(ent: Entitlements, created_at: float) -> Optional[float]:
    if ent.retention_days is None:
        return None
    return created_at + ent.retention_days * 86400
