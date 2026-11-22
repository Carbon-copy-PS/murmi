"""Stripe entitlement sync: Checkout fulfilment, webhooks, dunning.

Stripe is the source of truth for subscriptions. Every handler re-fetches the
subscription (or checkout session) through `stripe_gateway` instead of trusting the
event payload or event order, so replays and out-of-order delivery converge.

Writers mutate the *live* in-memory rows in place (never replace them) and do all
read-decide-mutate steps without an await in between (single worker, one loop), so a
live recording's debits that land during a database write are never lost. Usage
counters are only zeroed through `ledger.reset_period` (a new paid period or a new
subscription).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

from . import mailer
from .accounts import EventPass, Subscription, accounts
from .entitlements import PAST_DUE_GRACE_DAYS, PassState, billing_enabled, entitlements_for
from .metering import ledger
from .plans import EVENT_PASS_VALID_DAYS, PLANS, get_plan, lookup_key_for, plan_for_lookup_key
from .stripe_gateway import (
    LiveStripeGateway,
    StripeGateway,
    as_id,
    invoice_subscription_id,
    is_missing_error,
    schedule_next_price,
    subscription_lookup_key,
    subscription_period,
    webhook_secret,
)

_log = logging.getLogger(__name__)

SUBSCRIPTION_PLANS = ("community", "pro", "organisation")
CHECKOUT_PLANS = SUBSCRIPTION_PLANS + ("event_pass",)
NONPROFIT_COUPON = "murmi_nonprofit_50"
FINAL_STATUSES = ("canceled", "incomplete_expired")
PASS_VALID_DAYS = EVENT_PASS_VALID_DAYS
RESYNC_AFTER = timedelta(hours=1)
DUNNING_DAYS = (3, 6, 7)
DUNNING_INTERVAL_SECONDS = 3600
CHECKOUT_BUCKET_SECONDS = 600
_SEEN_EVENTS_MAX = 10_000


def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


# --- Gateway ------------------------------------------------------------------

_gateway: Optional[StripeGateway] = None


def get_gateway() -> Optional[StripeGateway]:
    """The configured gateway, built from STRIPE_SECRET_KEY on first use."""
    global _gateway
    if _gateway is None:
        key = os.environ.get("STRIPE_SECRET_KEY", "").strip()
        if key:
            _gateway = LiveStripeGateway(key)
    return _gateway


def set_gateway(gateway: Optional[StripeGateway]) -> None:
    global _gateway
    _gateway = gateway
    accounts.gateway = gateway


def _require_gateway() -> StripeGateway:
    gateway = get_gateway()
    if gateway is None:
        raise RuntimeError("Stripe is not configured")
    return gateway


async def _call(fn, *args, **kwargs):
    """Stripe SDK calls are blocking HTTP: run them off the event loop."""
    return await asyncio.to_thread(fn, *args, **kwargs)


# --- In-memory state (single worker) ------------------------------------------

_seen_events: "OrderedDict[str, None]" = OrderedDict()
_last_synced: dict[str, datetime] = {}
# (host_id, past_due_since iso, day) -> sent. In memory only: no column fits; a restart
# inside a reminder's 24 h window can send that one reminder twice.
_dunning_sent: set[tuple[str, str, int]] = set()
# Duplicate subscriptions already cancelled, and unknown prices already reported (alert once).
_duplicates_handled: set[str] = set()
_unknown_prices_alerted: set[tuple[str, str]] = set()

ActivationHook = Callable[[str], Awaitable[None]]
_activation_hooks: list[ActivationHook] = []


def reset_state() -> None:
    """Forget dedupe/sync/dunning memory (tests)."""
    _seen_events.clear()
    _last_synced.clear()
    _dunning_sent.clear()
    _duplicates_handled.clear()
    _unknown_prices_alerted.clear()
    applications.clear()
    _nonprofit_reminded.clear()


def register_activation_hook(hook: ActivationHook) -> None:
    """main.py registers a hook that resumes the owner's paused sessions and pushes a
    fresh plan_status; billing never imports main."""
    name = getattr(hook, "__qualname__", repr(hook))
    _activation_hooks[:] = [h for h in _activation_hooks if getattr(h, "__qualname__", repr(h)) != name]
    _activation_hooks.append(hook)


async def _after_activation(host_id: str) -> None:
    from .routes_billing import apply_retention_upgrade  # late: routes_billing imports billing

    try:
        await apply_retention_upgrade(host_id)
    except Exception:
        _log.exception("Retention upgrade failed for host %s", host_id)
    for hook in list(_activation_hooks):
        try:
            await hook(host_id)
        except Exception:
            _log.exception("Activation hook failed for host %s", host_id)


# --- Lookups ------------------------------------------------------------------

def plan_for_lookup(lookup_key: Optional[str]):
    """The subscription plan for a monthly or a yearly price: both resolve to one plan."""
    plan = plan_for_lookup_key(lookup_key)
    if plan is not None and plan.id in SUBSCRIPTION_PLANS:
        return plan
    return None


def _plan_for_price(price: Optional[dict]):
    if not price:
        return None
    plan = plan_for_lookup(price.get("lookup_key"))
    if plan is not None:
        return plan
    gateway = get_gateway()
    if gateway is None or not price.get("id"):
        return None
    for plan_id in SUBSCRIPTION_PLANS:
        for interval in ("monthly", "yearly"):
            key = lookup_key_for(PLANS[plan_id], interval)
            if not key:
                continue
            try:
                if gateway.price_id(key) == price["id"]:
                    return PLANS[plan_id]
            except Exception:
                if interval == "yearly":
                    continue  # yearly prices exist only once `stripe_setup --annual` ran
                _log.exception("Price lookup failed for %s", plan_id)
                return None
    return None


def host_for_customer(customer_id: Optional[str]) -> Optional[str]:
    if not customer_id:
        return None
    for host in accounts.hosts.values():
        if host.stripe_customer_id == customer_id and host.deleted_at is None:
            return host.id
    return None


def _resolve_host(customer_id: Optional[str], fallback_host_id: Optional[str] = None) -> Optional[str]:
    """Customer id first (Stripe's object graph); our own host id (client_reference_id or
    metadata) only as a fallback, and never when it belongs to a different customer."""
    host_id = host_for_customer(customer_id)
    if host_id:
        return host_id
    host = accounts.get(fallback_host_id)
    if host is None:
        return None
    if host.stripe_customer_id and customer_id and host.stripe_customer_id != customer_id:
        _log.error("Stripe customer %s does not match host %s", customer_id, host.id)
        return None
    return host.id


def _find_pass(payment_intent_id: str) -> Optional[EventPass]:
    for items in accounts.passes.values():
        for event_pass in items:
            if event_pass.stripe_payment_intent_id == payment_intent_id:
                return event_pass
    return None


def _pass_state(p: EventPass) -> PassState:
    return PassState(id=p.id, expires_at=p.expires_at, seconds_total=p.seconds_total,
                     seconds_used=p.seconds_used, refunded=p.refunded_at is not None)


def _plan_rank(plan_id: Optional[str]) -> int:
    plan = get_plan(plan_id)
    if plan is None or plan.id == "free":
        return 0
    if plan.id == "partner":
        return 10**9  # a manual Partner row always wins
    return plan.allowance_minutes or 0


def _rank(ent) -> int:
    return _plan_rank(ent.effective_plan_id)


def _snapshot(host_id: str, now: datetime):
    state = accounts.state(host_id, now)
    return entitlements_for(state, now) if state is not None else None


def _is_activation(before, after) -> bool:
    if after is None:
        return False
    if before is None:
        return True
    return _rank(after) > _rank(before) or (after.ai_allowed and not before.ai_allowed)


async def _persist_sub(sub: Subscription) -> None:
    # `sub` is the live object: save_subscription keeps it (same identity) in memory.
    await accounts.save_subscription(sub)


async def _persist_host(host) -> None:
    if accounts._persist:
        await accounts.db.save_host(host)


async def set_customer_id(host_id: str, customer_id: str) -> None:
    host = accounts.get(host_id)
    if host is None or host.stripe_customer_id == customer_id:
        return
    host.stripe_customer_id = customer_id  # in place: trial/grace debits stay on this object
    await _persist_host(host)


# --- Entitlement sync ---------------------------------------------------------

def add_months(dt: datetime, months: int) -> datetime:
    """`dt` plus whole calendar months, clamped to the target month's last day."""
    month0 = dt.month - 1 + months
    year, month = dt.year + month0 // 12, month0 % 12 + 1
    days = [31, 29 if (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)) else 28,
            31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1]
    return dt.replace(year=year, month=month, day=min(dt.day, days))


_MONTHLY_TERM_MAX = timedelta(days=32)


def is_long_term(start: Optional[datetime], end: Optional[datetime]) -> bool:
    """A billing term longer than a month (annual billing)."""
    return start is not None and end is not None and end - start > _MONTHLY_TERM_MAX


def allowance_window(
    start: Optional[datetime], end: Optional[datetime], now: datetime
) -> tuple[Optional[datetime], Optional[datetime]]:
    """The allowance period inside a billing term. Allowances reset monthly, so a yearly
    term is cut into calendar months counted from its start (the last one ends with the
    term); a monthly term is its own window."""
    if not is_long_term(start, end):
        return start, end
    start, end, now = _utc(start), _utc(end), _utc(now)
    k = 0
    while True:
        window_end = add_months(start, k + 1)
        if window_end >= end:
            return add_months(start, k), end
        if now < window_end:
            return add_months(start, k), window_end
        k += 1


def _set_term(row: Subscription, start: Optional[datetime], end: Optional[datetime]) -> None:
    """Remember a yearly term on the row (its period_* then hold the monthly window)."""
    if is_long_term(start, end):
        row.term_start, row.term_end = start, end
    else:
        row.term_start = row.term_end = None


def _same_term(row: Subscription, start: datetime, end: datetime) -> bool:
    return _utc(row.term_start) == _utc(start) and _utc(row.term_end) == _utc(end)


def _term_paid(sub: dict, status: str, paid_invoice: Optional[dict]) -> bool:
    """Is the subscription's current term paid for? Its latest invoice (the renewal or
    the switch invoice) must be paid, with no pending update. Invoice billing follows the
    same rule as `_renewal_settled` (the term opens within the payment terms)."""
    if status not in ("active", "trialing") or sub.get("pending_update"):
        return False
    if sub.get("collection_method") == "send_invoice":
        return True
    latest = sub.get("latest_invoice")
    if isinstance(latest, dict) and latest.get("status") == "paid":
        return True
    return paid_invoice is not None and as_id(latest) is not None and as_id(paid_invoice) == as_id(latest)


def _lapsed(sub: Subscription, now: datetime) -> bool:
    since = _utc(sub.past_due_since)
    return since is not None and now - since >= timedelta(days=PAST_DUE_GRACE_DAYS)


async def apply_stripe_state(
    host_id: str, sub: Optional[dict], now: datetime, *, clear_past_due: bool = False,
    paid_invoice: Optional[dict] = None,
) -> None:
    """Idempotent: make the host's subscription row match Stripe's `sub` (a fresh fetch).

    `clear_past_due` is set by invoice.paid: a paid invoice ends a past-due episode.
    `paid_invoice` is that invoice: a paid renewal opens the new allowance period.
    Without it, a row that has been past due for 7+ days (or was disputed) stays on Free
    rules even if Stripe already reports `active` again, until an invoice is paid.
    """
    now = _utc(now)
    host = accounts.get(host_id)
    if host is None:
        _log.warning("Stripe state for unknown host %s ignored", host_id)
        return
    _last_synced[host_id] = now

    if sub is None:
        live = accounts.subscriptions.get(host_id)
        if live is not None and live.status not in FINAL_STATUSES:
            live.status = "canceled"
            live.cancel_at_period_end = False
            await _persist_sub(live)
        return

    stripe_id = sub.get("id")
    if not stripe_id:
        return
    status = sub.get("status") or "incomplete"
    lookup = subscription_lookup_key(sub)
    plan = plan_for_lookup(lookup)
    if plan is None:
        await _unknown_price(host_id, stripe_id, lookup, status, now)
        return
    start, end = subscription_period(sub)
    # Annual billing: the allowance still resets monthly. `start`/`end` stay Stripe's
    # term (renewal detection, scheduled changes); the row's period is the window.
    window_start, window_end = allowance_window(start, end, now)
    cancel = bool(sub.get("cancel_at_period_end")) or sub.get("cancel_at") is not None
    # May need a (cached) price lookup at Stripe: done before reading the live row.
    pending_plan = await _call(_plan_for_price, schedule_next_price(sub, end))
    pending = pending_plan.id if pending_plan is not None and pending_plan.id != plan.id else None
    loser: Optional[str] = None
    period_reset = False
    same_subscription = False

    # --- read-decide-mutate: no await until the persist below ---
    live = accounts.subscriptions.get(host_id)
    before = _snapshot(host_id, now)
    if live is not None and live.stripe_subscription_id == stripe_id:
        same_subscription = True
        if clear_past_due:
            live.past_due_since = None
        if status == "active" and live.status == "past_due" and _lapsed(live, now):
            status = "past_due"  # lapsed or disputed: Free rules until an invoice is paid
        if live.plan_id != "partner":  # a manual Partner row keeps its plan (invoice-billed)
            live.plan_id = _upgrade_guard(live.plan_id, plan.id, status, sub, clear_past_due)
        live.status = status
        live.cancel_at_period_end = cancel
        live.pending_plan_id = pending
        if status == "past_due" and live.past_due_since is None:
            live.past_due_since = now
        if _period_advanced(live, start, end) and _renewal_settled(sub, status, paid_invoice):
            # Monthly reset (unused time does not roll over), from whichever of
            # invoice.paid, subscription.updated or the /me resync sees the new period
            # first; the others find it already open. Done here, with no await since
            # the read, so live debits are only ever zeroed by this one reset.
            ledger.reset_period(host_id, window_start, window_end)
            period_reset = True
        row = live
    elif live is not None and _is_live_row(live):
        if status in FINAL_STATUSES:
            _log.info("Finished subscription %s does not replace live %s", stripe_id, live.stripe_subscription_id)
            return
        # Two open subscriptions (e.g. two Checkout tabs). Keep the higher plan (on a tie
        # the one already on the account, recorded first); cancel the other with a
        # prorated credit. Counters are never reset here: usage carries over.
        higher = _plan_rank(plan.id) > _plan_rank(live.plan_id)
        if higher and status not in ("active", "trialing"):
            _log.warning("Higher duplicate subscription %s is %s; waiting until it is paid", stripe_id, status)
            return
        if higher:
            loser = live.stripe_subscription_id
            live.plan_id = plan.id
            live.status = status
            live.stripe_subscription_id = stripe_id
            live.cancel_at_period_end = cancel
            live.pending_plan_id = pending
            live.past_due_since = None
            if start and end:
                live.period_start, live.period_end = window_start, window_end
            row = live
        else:
            loser = stripe_id
            row = None
    else:
        period_start = window_start or now
        period_end = window_end or now + timedelta(days=30)
        past_due_since = now if status == "past_due" else None
        if live is not None:
            # The previous subscription is finished (or there was none): a new
            # subscription opens a new period, and the counters reset through the ledger.
            live.plan_id = plan.id
            live.status = status
            live.stripe_subscription_id = stripe_id
            live.cancel_at_period_end = cancel
            live.pending_plan_id = pending
            live.past_due_since = past_due_since
            ledger.reset_period(host_id, period_start, period_end)
            row = live
        else:
            row = Subscription(
                host_id=host_id, plan_id=plan.id, status=status,
                period_start=period_start, period_end=period_end,
                stripe_subscription_id=stripe_id, cancel_at_period_end=cancel,
                past_due_since=past_due_since, pending_plan_id=pending,
            )
    if row is not None:
        if start and end and (
            not same_subscription
            or period_reset
            or _same_term(row, start, end)
            or not is_long_term(start, end)
            or _term_paid(sub, status, paid_invoice)
        ):
            # A new yearly term (renewal or Portal switch) is recorded only once it is
            # paid, the same gate as a monthly renewal: until then the hourly roll
            # keeps working inside the old term and never opens unpaid allowance.
            _set_term(row, start, end)
        await _persist_sub(row)
    if loser:
        kept = accounts.subscriptions[host_id].stripe_subscription_id if host_id in accounts.subscriptions else None
        await _cancel_duplicate(host_id, loser, kept)
    if period_reset or _is_activation(before, _snapshot(host_id, now)):
        await _after_activation(host_id)


def _is_live_row(live: Subscription) -> bool:
    """An open row a new Stripe subscription must not silently replace: an open Stripe
    subscription, or an active manual Partner row (no Stripe id, agreed by hand)."""
    if live.status in FINAL_STATUSES:
        return False
    return bool(live.stripe_subscription_id) or live.plan_id == "partner"


def _period_advanced(live: Subscription, start: Optional[datetime], end: Optional[datetime]) -> bool:
    if start is None or end is None:
        return False
    current = _utc(live.period_start)
    return current is None or start > current


_PERIOD_INVOICE_REASONS = ("subscription_cycle", "subscription_create")


def _renewal_settled(sub: dict, status: str, paid_invoice: Optional[dict]) -> bool:
    """May a renewed period's allowance open? Invoice billing (send_invoice) opens it on
    the renewal date, while the invoice is still within its payment terms; card billing
    once the period's invoice is paid (`invoice.paid`, or a paid `latest_invoice`). An
    update (proration) invoice never opens a period."""
    if status not in ("active", "trialing"):
        return False
    if sub.get("collection_method") == "send_invoice":
        return True
    if paid_invoice is not None:
        return paid_invoice.get("billing_reason") in _PERIOD_INVOICE_REASONS
    latest = sub.get("latest_invoice")
    return (isinstance(latest, dict) and latest.get("status") == "paid"
            and latest.get("billing_reason") in _PERIOD_INVOICE_REASONS)


def _upgrade_guard(current: str, new: str, status: str, sub: dict, paid: bool) -> str:
    """An upgrade counts only once it is paid: while the subscription is not active, or
    Stripe holds a `pending_update` (pending_if_incomplete), the current plan stays.
    `paid` is set by invoice.paid. Downgrades and same-plan updates apply as Stripe says."""
    if _plan_rank(new) <= _plan_rank(current):
        return new
    if sub.get("pending_update"):
        return current
    if status in ("active", "trialing") or paid:
        return new
    return current


async def _cancel_duplicate(host_id: str, loser: str, kept: Optional[str]) -> None:
    if loser in _duplicates_handled:
        return
    gateway = get_gateway()
    try:
        if gateway is None:
            raise RuntimeError("no Stripe gateway")
        await _call(gateway.cancel_subscription, loser, prorate=True)
    except Exception:
        _log.exception("Could not cancel duplicate subscription %s for host %s", loser, host_id)
        await _alert_ops(
            "Murmi: duplicate subscription NOT cancelled",
            f"Host {host_id} has two open subscriptions: kept {kept}, failed to cancel {loser}. "
            "Cancel and refund it in the Stripe Dashboard.",
        )
        return
    _duplicates_handled.add(loser)
    await _alert_ops(
        "Murmi: duplicate subscription cancelled",
        f"Host {host_id} had two open subscriptions. Kept {kept}; cancelled {loser} with a "
        "prorated credit (customer balance). Refund the credit in the Dashboard if the "
        "customer asks for cash.",
    )


async def _unknown_price(host_id: str, stripe_id: str, lookup: Optional[str], status: str, now: datetime) -> None:
    """A subscription on a price Murmi does not know: alert ops, but still apply status
    transitions that take access away (final statuses, past due)."""
    _log.error("Subscription %s (host %s) has unknown price lookup key %r", stripe_id, host_id, lookup)
    key = (stripe_id, str(lookup))
    if key not in _unknown_prices_alerted:
        _unknown_prices_alerted.add(key)
        await _alert_ops(
            "Murmi: subscription on an unknown price",
            f"Subscription {stripe_id} of host {host_id} uses price lookup key {lookup!r}, "
            "which no Murmi plan maps to. The plan was left unchanged.",
        )
    live = accounts.subscriptions.get(host_id)
    if live is None or live.stripe_subscription_id != stripe_id:
        return
    if status in FINAL_STATUSES or status in ("past_due", "unpaid"):
        live.status = status
        if status == "past_due" and live.past_due_since is None:
            live.past_due_since = now
        await _persist_sub(live)


async def grant_event_pass(host_id: str, payment_intent_id: str, now: datetime) -> PassState:
    """Idempotent on the payment intent id (in memory, and a unique column in the db)."""
    if not payment_intent_id:
        raise ValueError("payment_intent_id required")
    existing = _find_pass(payment_intent_id)
    if existing is not None:
        return _pass_state(existing)
    now = _utc(now)
    plan = PLANS["event_pass"]
    event_pass = EventPass(
        id="pass_" + hashlib.sha256(payment_intent_id.encode()).hexdigest()[:24],
        host_id=host_id,
        stripe_payment_intent_id=payment_intent_id,
        purchased_at=now,
        expires_at=now + timedelta(days=PASS_VALID_DAYS),
        seconds_total=(plan.allowance_minutes or 0) * 60,
    )
    # Reserve in memory before the await so a concurrent delivery sees it.
    items = accounts.passes.setdefault(host_id, [])
    items.append(event_pass)
    if accounts._persist:
        try:
            # Insert-only: a replay can never reset seconds_used or refunded_at.
            await accounts.db.insert_event_pass(event_pass)
        except Exception:
            items[:] = [p for p in items if p is not event_pass]
            raise
    return _pass_state(event_pass)


async def fulfil_checkout(cs: dict, now: datetime) -> Optional[str]:
    """Apply a (re-fetched) Checkout Session. Returns the host id it was applied to."""
    metadata = cs.get("metadata") or {}
    host_id = _resolve_host(as_id(cs.get("customer")), cs.get("client_reference_id") or metadata.get("host_id"))
    if host_id is None:
        _log.warning("Checkout session %s has no known host; ignored", cs.get("id"))
        return None
    if cs.get("status") != "complete":
        return host_id
    customer = as_id(cs.get("customer"))
    if customer:
        await set_customer_id(host_id, customer)
    gateway = _require_gateway()
    if cs.get("mode") == "subscription":
        sub_id = as_id(cs.get("subscription"))
        if sub_id:
            sub = await _call(gateway.retrieve_subscription, sub_id)
            await apply_stripe_state(host_id, sub, now)
    elif cs.get("mode") == "payment":
        # Async methods (e.g. bank debits) complete as "unpaid"; the pass is granted on
        # checkout.session.async_payment_succeeded.
        if cs.get("payment_status") == "paid" and metadata.get("plan") == "event_pass":
            pi = as_id(cs.get("payment_intent"))
            if pi:
                await grant_event_pass(host_id, pi, now)
    return host_id


# --- Webhooks -----------------------------------------------------------------

async def record_event(event_id: str, event_type: str, now: datetime) -> bool:
    """Insert-first dedupe. False when the event was already recorded."""
    if not event_id:
        return False
    if event_id in _seen_events:
        return False
    _seen_events[event_id] = None
    while len(_seen_events) > _SEEN_EVENTS_MAX:
        _seen_events.popitem(last=False)
    if accounts._persist:
        try:
            inserted = await accounts.db.insert_stripe_event(event_id, event_type, now)
        except Exception:
            _seen_events.pop(event_id, None)
            raise
        if not inserted:
            return False
    return True


async def forget_event(event_id: str) -> None:
    """Undo `record_event` after a failed handler so Stripe's retry is processed."""
    _seen_events.pop(event_id, None)
    if accounts._persist:
        try:
            await accounts.db.delete_stripe_event(event_id)
        except Exception:
            _log.exception("Could not forget Stripe event %s", event_id)


async def handle_event(event: dict) -> None:
    etype = event.get("type") or ""
    obj = (event.get("data") or {}).get("object") or {}
    now = _now()
    gateway = _require_gateway()

    if etype in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        try:
            cs = await _call(gateway.retrieve_checkout, obj.get("id"))
        except Exception as exc:
            if _is_missing(exc):
                _log.warning("Checkout session %s not found at Stripe", obj.get("id"))
                return
            raise
        await fulfil_checkout(cs, now)
    elif etype == "checkout.session.async_payment_failed":
        _log.info("Async payment failed for checkout session %s", obj.get("id"))
    elif etype in ("customer.subscription.created", "customer.subscription.updated",
                   "customer.subscription.deleted"):
        host_id = _resolve_host(as_id(obj.get("customer")), (obj.get("metadata") or {}).get("host_id"))
        if host_id is None:
            _log.warning("Subscription event %s for unknown customer %s", etype, obj.get("customer"))
            return
        sub = await _call(gateway.retrieve_subscription, obj.get("id"))
        await apply_stripe_state(host_id, sub, now)
    elif etype == "invoice.paid":
        await _invoice_paid(gateway, obj, now)
    elif etype == "invoice.payment_failed":
        await _invoice_payment_failed(gateway, obj, now)
    elif etype == "charge.refunded":
        await _charge_refunded(obj, now)
    elif etype == "charge.dispute.created":
        await _dispute_created(gateway, obj, now)
    else:
        _log.debug("Unhandled Stripe event %s", etype)


def _is_missing(exc: Exception) -> bool:
    return is_missing_error(exc)


async def _invoice_paid(gateway: StripeGateway, invoice: dict, now: datetime) -> None:
    sub_id = invoice_subscription_id(invoice)
    if not sub_id:
        return  # not a subscription invoice
    host_id = _resolve_host(as_id(invoice.get("customer")))
    if host_id is None:
        _log.warning("invoice.paid for unknown customer %s", invoice.get("customer"))
        return
    sub = await _call(gateway.retrieve_subscription, sub_id)
    # Clears a past-due episode and, if Stripe already shows the next period, opens it
    # (the monthly reset lives in apply_stripe_state, idempotent per period).
    await apply_stripe_state(host_id, sub, now, clear_past_due=True, paid_invoice=invoice)


async def _invoice_payment_failed(gateway: StripeGateway, invoice: dict, now: datetime) -> None:
    sub_id = invoice_subscription_id(invoice)
    host_id = _resolve_host(as_id(invoice.get("customer")))
    if host_id is None or not sub_id:
        _log.warning("invoice.payment_failed without a known host/subscription (%s)", invoice.get("id"))
        return
    sub = await _call(gateway.retrieve_subscription, sub_id)
    await apply_stripe_state(host_id, sub, now)
    live = accounts.subscriptions.get(host_id)
    if live is None or live.stripe_subscription_id != sub_id:
        return
    if live.status != "past_due":
        return  # e.g. a failed upgrade proration held as pending_update: plan unchanged
    if live.past_due_since is None:
        live.past_due_since = now
        await _persist_sub(live)
    await _send_dunning(host_id, live, 0)


async def _charge_refunded(charge: dict, now: datetime) -> None:
    pi = as_id(charge.get("payment_intent"))
    event_pass = _find_pass(pi) if pi else None
    if event_pass is None:
        _log.info("Refund for charge %s is not an event pass; nothing to void", charge.get("id"))
        return
    if not charge.get("refunded"):
        _log.info("Partial refund on event pass %s; pass kept", event_pass.id)
        return
    if event_pass.refunded_at is None:
        event_pass.refunded_at = now  # remaining seconds are void; finished sessions keep content
        await accounts.save_event_pass(event_pass)


async def _dispute_created(gateway: StripeGateway, dispute: dict, now: datetime) -> None:
    charge_id = as_id(dispute.get("charge"))
    customer = None
    pi = as_id(dispute.get("payment_intent"))
    if charge_id:
        try:
            charge = await _call(gateway.retrieve_charge, charge_id)
            customer = as_id(charge.get("customer"))
            pi = pi or as_id(charge.get("payment_intent"))
        except Exception:
            _log.exception("Could not fetch disputed charge %s", charge_id)
    event_pass = _find_pass(pi) if pi else None
    if event_pass is not None:
        # A disputed Event Pass: void its remaining time; the subscription is unrelated.
        if event_pass.refunded_at is None:
            event_pass.refunded_at = now
            await accounts.save_event_pass(event_pass)
        await _alert_ops(
            "Murmi: Stripe dispute opened (Event Pass)",
            f"Dispute {dispute.get('id')} on charge {charge_id} for Event Pass {event_pass.id} "
            f"(host {event_pass.host_id}). The pass's remaining time is void.",
        )
        return
    host_id = _resolve_host(customer)
    await _alert_ops(
        "Murmi: Stripe dispute opened",
        f"Dispute {dispute.get('id')} on charge {charge_id} (customer {customer}, host {host_id}).\n"
        "The account is on Free rules until an invoice is paid. Review it in the Stripe Dashboard.",
    )
    live = accounts.subscriptions.get(host_id) if host_id else None
    if live is None:
        return
    live.past_due_since = now - timedelta(days=PAST_DUE_GRACE_DAYS)
    if live.status not in FINAL_STATUSES:
        live.status = "past_due"
    await _persist_sub(live)


async def _alert_ops(subject: str, text: str) -> None:
    _log.warning("%s: %s", subject, text)
    to = os.environ.get("OPS_ALERT_EMAIL", "").strip()
    if not to:
        return
    try:
        await mailer.send_mail(to, subject, text)
    except Exception:
        _log.exception("Ops alert mail failed")


# --- Dunning ------------------------------------------------------------------

_DUNNING_MAIL = {
    0: (
        "Your Murmi payment did not go through",
        "We could not collect the payment for your Murmi plan.\n\n"
        "Your plan keeps working for 7 days while we retry. Please update your payment "
        "method in Billing on your Murmi dashboard:\n{link}\n",
    ),
    3: (
        "Reminder: update your Murmi payment method",
        "The payment for your Murmi plan is still outstanding.\n\n"
        "Your plan keeps working for 4 more days. Update your payment method here:\n{link}\n",
    ),
    6: (
        "Last reminder: your Murmi plan pauses tomorrow",
        "The payment for your Murmi plan is still outstanding.\n\n"
        "Tomorrow your account moves to Free rules. Update your payment method here:\n{link}\n",
    ),
    7: (
        "Your Murmi account is now on Free rules",
        "We could not collect the payment for your Murmi plan, so your account is now on "
        "Free rules. Your sessions and their content are kept.\n\n"
        "Update your payment method to restore your plan:\n{link}\n",
    ),
}


async def _send_dunning(host_id: str, sub: Subscription, day: int) -> bool:
    since = _utc(sub.past_due_since)
    host = accounts.get(host_id)
    if since is None or host is None:
        return False
    key = (host_id, since.isoformat(), day)
    if key in _dunning_sent:
        return False
    _dunning_sent.add(key)
    from .accounts import public_base_url

    subject, text = _DUNNING_MAIL[day]
    try:
        await mailer.send_mail(host.email, subject, text.format(link=f"{public_base_url()}/dashboard"))
    except Exception:
        _log.exception("Dunning mail (day %s) to host %s failed", day, host_id)
    return True


async def run_dunning(now: datetime) -> int:
    """Send the day-3/6/7 past-due mails. Each mail is due in a 24 h window starting on
    its day, so an hourly check sends each exactly once (deduped in memory)."""
    now = _utc(now)
    sent = 0
    for host_id, sub in list(accounts.subscriptions.items()):
        since = _utc(sub.past_due_since)
        if sub.status != "past_due" or since is None:
            continue
        elapsed = now - since
        for day in DUNNING_DAYS:
            if timedelta(days=day) <= elapsed < timedelta(days=day + 1):
                if await _send_dunning(host_id, sub, day):
                    sent += 1
    return sent


async def dunning_loop() -> None:
    while True:
        try:
            await run_dunning(_now())
        except Exception:
            _log.exception("Dunning run failed")
        try:
            await run_programme_tasks(_now())
        except Exception:
            _log.exception("Programme tasks failed")
        await asyncio.sleep(DUNNING_INTERVAL_SECONDS)


# --- Resync -------------------------------------------------------------------

def needs_resync(host_id: Optional[str], now: datetime) -> bool:
    if not host_id or not billing_enabled() or get_gateway() is None:
        return False
    sub = accounts.subscriptions.get(host_id)
    if sub is None or not sub.stripe_subscription_id or sub.status in FINAL_STATUSES:
        return False
    last = _last_synced.get(host_id)
    return last is None or now - last > RESYNC_AFTER


def mark_resync(host_id: str, now: datetime) -> None:
    _last_synced[host_id] = now  # set before the fetch: concurrent /me calls fetch once


async def resync(host_id: str) -> None:
    sub_row = accounts.subscriptions.get(host_id)
    gateway = get_gateway()
    if sub_row is None or not sub_row.stripe_subscription_id or gateway is None:
        return
    try:
        sub = await _call(gateway.retrieve_subscription, sub_row.stripe_subscription_id)
        await apply_stripe_state(host_id, sub, _now())
    except Exception:
        _log.exception("Subscription resync failed for host %s", host_id)


# --- Checkout helpers ---------------------------------------------------------

CHECKOUT_EXPIRY_SECONDS = 31 * 60  # Stripe's minimum is 30 min; 1 min of clock slack


def checkout_expires_at(now: datetime) -> int:
    """Deterministic per idempotency bucket (identical params on a double click), and
    always at least 31 minutes from now (at most 41)."""
    bucket = int(now.timestamp()) // CHECKOUT_BUCKET_SECONDS
    return (bucket + 1) * CHECKOUT_BUCKET_SECONDS + CHECKOUT_EXPIRY_SECONDS


def checkout_idempotency_key(host_id: str, plan_id: str, now: datetime, interval: str = "monthly") -> str:
    bucket = int(now.timestamp()) // CHECKOUT_BUCKET_SECONDS
    # Monthly keeps the original key shape; yearly must not reuse a monthly session.
    suffix = "" if interval == "monthly" else interval
    return hashlib.sha256(f"{host_id}{plan_id}{suffix}{bucket}".encode()).hexdigest()


def nonprofit_coupon_for(host, plan_id: str, now: datetime) -> Optional[str]:
    plan = get_plan(plan_id)
    until = _utc(host.nonprofit_until)
    if (
        plan is not None
        and plan.nonprofit_eligible
        and host.nonprofit_status == "approved"
        and until is not None
        and until > now
    ):
        return NONPROFIT_COUPON
    return None


def has_open_subscription(host_id: str) -> bool:
    """An open Stripe subscription, or an active manual Partner row."""
    sub = accounts.subscriptions.get(host_id)
    return sub is not None and _is_live_row(sub)


def prices_include_vat() -> bool:
    return _env_flag("PRICES_INCLUDE_VAT")


def annual_enabled() -> bool:
    return _env_flag("ANNUAL_BILLING_ENABLED")


def webhook_configured() -> bool:
    return bool(webhook_secret())


# --- Nonprofit & research programme, Partner, invoice billing -----------------

NONPROFIT_CATEGORIES = (
    "association", "foundation", "school", "university", "citizen_assembly",
    "participatory_democracy", "research",
)
NONPROFIT_VALID_DAYS = 365
NONPROFIT_REMINDER_DAYS = 30
PARTNER_PERIOD_DAYS = 30


@dataclass
class NonprofitApplication:
    id: str
    host_id: str
    org_name: str
    registry_or_website: str
    intended_use: str
    category: Optional[str]
    created_at: datetime
    status: str = "pending"  # pending|approved|rejected
    reviewed_at: Optional[datetime] = None
    reviewer_note: Optional[str] = None


applications: dict[str, NonprofitApplication] = {}
# (host_id, nonprofit_until iso) -> reminded. In memory, like dunning: a restart inside the
# window can repeat one reminder, which is harmless.
_nonprofit_reminded: set[tuple[str, str]] = set()


async def restore_applications() -> None:
    if not accounts._persist:
        return
    for row in await accounts.db.load_nonprofit_applications():
        applications[row["id"]] = NonprofitApplication(
            id=row["id"], host_id=row["host_id"], org_name=row["org_name"],
            registry_or_website=row["registry_or_website"], intended_use=row["intended_use"],
            category=row.get("category"), created_at=_utc(row["created_at"]),
            status=row.get("status") or "pending", reviewed_at=_utc(row.get("reviewed_at")),
            reviewer_note=row.get("reviewer_note"),
        )


async def _persist_application(application: NonprofitApplication) -> None:
    if accounts._persist:
        await accounts.db.save_nonprofit_application(application)


def open_application(host_id: str) -> Optional[NonprofitApplication]:
    for application in applications.values():
        if application.host_id == host_id and application.status == "pending":
            return application
    return None


def latest_application(host_id: str) -> Optional[NonprofitApplication]:
    mine = [a for a in applications.values() if a.host_id == host_id]
    return max(mine, key=lambda a: a.created_at) if mine else None


def ops_email() -> str:
    return os.environ.get("OPS_ALERT_EMAIL", "").strip()


async def notify_ops(subject: str, text: str) -> None:
    """Mail the ops inbox (best effort; always logged)."""
    _log.info("%s: %s", subject, text)
    to = ops_email()
    if not to:
        return
    try:
        await mailer.send_mail(to, subject, text)
    except Exception:
        _log.exception("Ops mail failed: %s", subject)


async def submit_nonprofit_application(
    host_id: str, org_name: str, registry_or_website: str, intended_use: str, category: str, now: datetime
) -> Optional[NonprofitApplication]:
    """None when an application is already open (one at a time)."""
    host = accounts.get(host_id)
    if host is None:
        return None
    if open_application(host_id) is not None:
        return None
    now = _utc(now)
    application = NonprofitApplication(
        id="npa_" + hashlib.sha256(f"{host_id}{now.isoformat()}{len(applications)}".encode()).hexdigest()[:24],
        host_id=host_id, org_name=org_name, registry_or_website=registry_or_website,
        intended_use=intended_use, category=category, created_at=now,
    )
    applications[application.id] = application  # reserved before the awaits
    if host.nonprofit_status != "approved":  # a re-apply keeps the current discount running
        host.nonprofit_status = "pending"
    try:
        await _persist_application(application)
        await _persist_host(host)
    except Exception:
        applications.pop(application.id, None)
        raise
    from .accounts import public_base_url

    await notify_ops(
        "Murmi: nonprofit application",
        f"{org_name} ({category}) applied for the nonprofit/research discount.\n"
        f"Host: {host.email} ({host_id})\nWebsite or registry: {registry_or_website}\n"
        f"Intended use: {intended_use}\n\nReview: {public_base_url()}/admin",
    )
    return application


async def decide_nonprofit_application(
    application_id: str, approve: bool, note: str, now: datetime
) -> Optional[NonprofitApplication]:
    """Approve (365-day discount, coupon on an eligible live subscription) or reject.
    None for an unknown or already decided application."""
    application = applications.get(application_id)
    if application is None or application.status != "pending":
        return None
    host = accounts.get(application.host_id)
    now = _utc(now)
    application.status = "approved" if approve else "rejected"  # claimed before the awaits
    application.reviewed_at = now
    application.reviewer_note = note or None
    if host is not None:
        if approve:
            host.nonprofit_status = "approved"
            host.nonprofit_until = now + timedelta(days=NONPROFIT_VALID_DAYS)
        elif host.nonprofit_status != "approved":
            host.nonprofit_status = "rejected"
    await _persist_application(application)
    if host is None:
        return application
    await _persist_host(host)
    if approve:
        sub = accounts.subscriptions.get(host.id)
        plan = get_plan(sub.plan_id) if sub else None
        gateway = get_gateway()
        if (sub is not None and sub.stripe_subscription_id and sub.status not in FINAL_STATUSES
                and plan is not None and plan.nonprofit_eligible and gateway is not None):
            try:
                await _call(gateway.apply_coupon, sub.stripe_subscription_id, NONPROFIT_COUPON)
            except Exception:
                _log.exception("Coupon could not be applied to %s", sub.stripe_subscription_id)
                await notify_ops(
                    "Murmi: nonprofit coupon failed",
                    f"Approved {host.email} but the coupon was not applied to "
                    f"{sub.stripe_subscription_id}. Apply {NONPROFIT_COUPON} in the Stripe Dashboard.",
                )
        text = (
            f"Your nonprofit or research application for {application.org_name} was approved.\n\n"
            f"The 50% discount applies to Community, Pro and Organisation until "
            f"{host.nonprofit_until.date().isoformat()}. We will remind you before it ends.\n"
        )
        if application.category == "research":
            text += "Research projects get the discount on the Organisation plan too.\n"
        subject = "Your Murmi nonprofit application was approved"
    else:
        text = (
            f"We could not approve the nonprofit or research application for {application.org_name} "
            "this time.\n"
        )
        subject = "Your Murmi nonprofit application"
    if note:
        text += f"\nNote from the team: {note}\n"
    try:
        await mailer.send_mail(host.email, subject, text)
    except Exception:
        _log.exception("Decision mail to host %s failed", host.id)
    return application


async def run_nonprofit_reminders(now: datetime) -> int:
    """Ask organisers to re-confirm 30 days before the discount ends (once per term)."""
    from .accounts import public_base_url

    now = _utc(now)
    sent = 0
    for host in list(accounts.hosts.values()):
        until = _utc(host.nonprofit_until)
        if host.deleted_at is not None or host.nonprofit_status != "approved" or until is None:
            continue
        if not (timedelta(0) < until - now <= timedelta(days=NONPROFIT_REMINDER_DAYS)):
            continue
        key = (host.id, until.isoformat())
        if key in _nonprofit_reminded:
            continue
        _nonprofit_reminded.add(key)
        try:
            await mailer.send_mail(
                host.email,
                "Your Murmi nonprofit discount ends soon",
                f"Your 50% nonprofit or research discount ends on {until.date().isoformat()}.\n\n"
                "To keep it, please re-confirm your details (the form is prefilled):\n"
                f"{public_base_url()}/nonprofit\n\nNothing is lost if it lapses: your plan and "
                "sessions stay as they are and the regular price applies at the next renewal.\n",
            )
        except Exception:
            _log.exception("Nonprofit reminder to host %s failed", host.id)
        sent += 1
    return sent


class ExistingSubscription(Exception):
    """The account already has an open subscription; the admin must opt in to replace it."""

    def __init__(self, row: Subscription):
        super().__init__(row.stripe_subscription_id or row.plan_id)
        self.row = row

    def payload(self) -> dict:
        return {
            "code": "existing_subscription",
            "subscriptionId": self.row.stripe_subscription_id,
            "planId": self.row.plan_id,
            "status": self.row.status,
        }


class ReplacementFailed(Exception):
    """Admin replace: the old subscription was cancelled, but the new one could not be
    created, so the customer has no subscription. Ops have been alerted."""

    def payload(self) -> dict:
        return {
            "code": "replacement_failed",
            "message": "The previous subscription was cancelled, but the replacement could not "
                       "be created: the customer has no subscription now. Ops have been alerted.",
        }


async def _replacement_failed(host_id: str, old: tuple, target: str, exc: Exception) -> None:
    old_plan, old_id = old
    await _alert_ops(
        "Murmi: replacement failed — customer has no subscription",
        f"Host {host_id}: the previous {old_plan} subscription "
        f"{old_id or '(manual)'} was cancelled, but creating the {target} "
        f"replacement failed ({type(exc).__name__}). The customer has no subscription now; "
        "create it again from /admin or in the Stripe Dashboard.",
    )


def _is_manual_partner(row: Optional[Subscription]) -> bool:
    return (row is not None and row.plan_id == "partner" and not row.stripe_subscription_id
            and row.status not in FINAL_STATUSES)


async def _end_replaced_subscription(host_id: str, row: Subscription, reason: str) -> None:
    """Admin replace: cancel the open Stripe subscription now with a prorated credit
    (raises, changing nothing locally, if Stripe refuses), then close the local row so
    the replacement opens a fresh period instead of being cancelled as a duplicate."""
    old_id = row.stripe_subscription_id
    if old_id:
        await _call(_require_gateway().cancel_subscription, old_id, prorate=True)
        _duplicates_handled.add(old_id)
    live = accounts.subscriptions.get(host_id)
    if live is not None and live.stripe_subscription_id == old_id and live.status not in FINAL_STATUSES:
        live.status = "canceled"
        live.cancel_at_period_end = False
        live.pending_plan_id = None
        await _persist_sub(live)
    await _alert_ops(
        "Murmi: subscription replaced by an admin",
        f"Host {host_id}: {reason}. The previous {row.plan_id} subscription "
        f"{old_id or '(manual, no Stripe subscription)'} was ended"
        + (" with a prorated credit (customer balance); refund it in the Dashboard if the "
           "customer asks for cash." if old_id else "."),
    )


async def create_invoice_subscription(
    host_id: str, plan_id: str, days_until_due: int, now: datetime, *, replace_existing: bool = False
) -> dict:
    """Invoice billing for `organisation` (Stripe price) or `partner` (billed at the
    Organisation price; the row becomes Partner once the custom allowance is set).

    Refuses (ExistingSubscription) when the account already has an open subscription,
    unless `replace_existing`: then the old one is cancelled first (prorated) and ops are
    alerted. A manual Partner row (no Stripe subscription yet) is not a conflict for
    `partner`: the invoice subscription is attached to it."""
    host = accounts.get(host_id)
    if host is None:
        raise LookupError("host")
    gateway = _require_gateway()
    existing = accounts.subscriptions.get(host.id)
    attach = plan_id == "partner" and _is_manual_partner(existing)
    replaced = None
    if existing is not None and _is_live_row(existing) and not attach:
        if not replace_existing:
            raise ExistingSubscription(existing)
        replaced = (existing.plan_id, existing.stripe_subscription_id)
        await _end_replaced_subscription(host.id, existing, f"moved to invoice billing ({plan_id})")
    try:
        return await _create_invoice_subscription(host, gateway, plan_id, days_until_due, now)
    except Exception as exc:
        if replaced is None:
            raise
        await _replacement_failed(host.id, replaced, f"{plan_id} invoice subscription", exc)
        raise ReplacementFailed() from exc


async def _create_invoice_subscription(host, gateway, plan_id: str, days_until_due: int, now: datetime) -> dict:
    customer = await _call(gateway.ensure_customer, host.id, host.email, host.stripe_customer_id)
    await set_customer_id(host.id, customer)
    price_id = await _call(gateway.price_id, PLANS["organisation"].stripe_lookup_key)
    sub = await _call(
        gateway.create_invoice_subscription, customer, price_id, days_until_due,
        {"host_id": host.id, "billing": "invoice", "plan": plan_id},
        coupon=nonprofit_coupon_for(host, plan_id, now),
    )
    row = accounts.subscriptions.get(host.id)
    if plan_id == "partner" and _is_manual_partner(row):
        row.stripe_subscription_id = sub.get("id")  # attach (no await since the check)
    await apply_stripe_state(host.id, sub, now)
    if plan_id == "partner":
        row = accounts.subscriptions.get(host.id)
        if row is not None and row.stripe_subscription_id == sub.get("id"):
            row.plan_id = "partner"
            if not host.custom_allowance_minutes:
                host.custom_allowance_minutes = PLANS["organisation"].allowance_minutes
                await _persist_host(host)
            await _persist_sub(row)
    invoice = sub.get("latest_invoice")
    return {
        "subscriptionId": sub.get("id"),
        "invoiceId": as_id(invoice),
        "invoiceNumber": invoice.get("number") if isinstance(invoice, dict) else None,
        "status": sub.get("status"),
    }


async def set_partner(
    host_id: str, minutes_per_month: int, byok: bool, now: datetime, *, replace_existing: bool = False
) -> Subscription:
    """Manual Partner plan: no Stripe price, status active, a 30-day period that
    `roll_partner_periods` renews (usage resets monthly, nothing rolls over).

    An open non-Partner Stripe subscription (e.g. Pro by card) would keep charging, so
    it is refused (ExistingSubscription) unless `replace_existing`, which cancels it first
    (prorated) and alerts ops. An invoice-billed Partner row is just updated."""
    host = accounts.get(host_id)
    if host is None:
        raise LookupError("host")
    now = _utc(now)
    existing = accounts.subscriptions.get(host_id)
    if (existing is not None and existing.stripe_subscription_id
            and existing.status not in FINAL_STATUSES and existing.plan_id != "partner"):
        if not replace_existing:
            raise ExistingSubscription(existing)
        replaced = (existing.plan_id, existing.stripe_subscription_id)
        await _end_replaced_subscription(host_id, existing, "moved to a manual Partner plan")
        try:
            return await _apply_partner(host, minutes_per_month, byok, now)
        except Exception as exc:
            await _replacement_failed(host_id, replaced, "manual Partner plan", exc)
            raise ReplacementFailed() from exc
    return await _apply_partner(host, minutes_per_month, byok, now)


async def _apply_partner(host, minutes_per_month: int, byok: bool, now: datetime) -> Subscription:
    host_id = host.id
    host.custom_allowance_minutes = int(minutes_per_month)
    host.byok = bool(byok)  # only the flag is stored; key storage comes later
    row = accounts.subscriptions.get(host_id)
    if row is None:
        row = Subscription(
            host_id=host_id, plan_id="partner", status="active",
            period_start=now, period_end=now + timedelta(days=PARTNER_PERIOD_DAYS),
        )
    else:
        if row.status in FINAL_STATUSES:
            # A finished Stripe subscription no longer renews this row (and a resync of
            # it would cancel the Partner plan): it becomes a manual row.
            row.stripe_subscription_id = None
        row.plan_id = "partner"
        row.status = "active"
        row.past_due_since = None
        row.cancel_at_period_end = False
        row.pending_plan_id = None
    await _persist_host(host)
    await _persist_sub(row)
    await _after_activation(host_id)
    return row


async def roll_partner_periods(now: datetime) -> int:
    """Open the next 30-day period for Partner rows whose period ended and that no
    Stripe subscription renews."""
    now = _utc(now)
    rolled = 0
    for host_id, row in list(accounts.subscriptions.items()):
        if row.plan_id != "partner" or row.stripe_subscription_id or row.status != "active":
            continue
        end = _utc(row.period_end)
        if end is not None and end > now:
            continue
        ledger.reset_period(host_id, now, now + timedelta(days=PARTNER_PERIOD_DAYS))
        await _persist_sub(row)
        rolled += 1
    return rolled


async def roll_yearly_windows(now: datetime) -> int:
    """Open the next monthly allowance window of yearly subscriptions (unused time does
    not roll over). Stripe renews the term itself; a window never passes the term end."""
    now = _utc(now)
    rolled = 0
    for host_id, row in list(accounts.subscriptions.items()):
        if row.term_start is None or row.term_end is None or not row.stripe_subscription_id:
            continue
        if row.status not in ("active", "trialing") or now >= _utc(row.term_end):
            continue
        current_end = _utc(row.period_end)
        if current_end is not None and now < current_end:
            continue  # the current window (possibly the pre-switch month) is still open
        start, end = allowance_window(row.term_start, row.term_end, now)
        if start is None:
            continue
        if current_end is not None and start < current_end:
            # After a paid Portal monthly -> yearly switch the old month ends inside the
            # term's first window: open the partial window from the old month's end to
            # the term's next monthly boundary, so allowances still reset monthly.
            start = current_end
        ledger.reset_period(host_id, start, end)
        await _persist_sub(row)
        await _after_activation(host_id)
        rolled += 1
    return rolled


async def run_programme_tasks(now: datetime) -> None:
    for task in (run_nonprofit_reminders, roll_partner_periods, roll_yearly_windows):
        try:  # one failing task must not delay the others (monthly resets)
            await task(now)
        except Exception:
            _log.exception("Programme task %s failed", task.__name__)
