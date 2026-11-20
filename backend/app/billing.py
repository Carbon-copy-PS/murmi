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
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

from . import mailer
from .accounts import EventPass, Subscription, accounts
from .entitlements import PAST_DUE_GRACE_DAYS, PassState, billing_enabled, entitlements_for
from .metering import ledger
from .plans import PLANS, get_plan
from .stripe_gateway import (
    LiveStripeGateway,
    StripeGateway,
    as_id,
    invoice_subscription_id,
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
PASS_VALID_DAYS = 30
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

ActivationHook = Callable[[str], Awaitable[None]]
_activation_hooks: list[ActivationHook] = []


def reset_state() -> None:
    """Forget dedupe/sync/dunning memory (tests)."""
    _seen_events.clear()
    _last_synced.clear()
    _dunning_sent.clear()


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
    if not lookup_key:
        return None
    for plan in PLANS.values():
        if plan.stripe_lookup_key == lookup_key and plan.id in SUBSCRIPTION_PLANS:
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
        try:
            if gateway.price_id(PLANS[plan_id].stripe_lookup_key) == price["id"]:
                return PLANS[plan_id]
        except Exception:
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


def _rank(ent) -> int:
    plan = get_plan(ent.effective_plan_id)
    if plan is None or plan.id == "free":
        return 0
    return plan.allowance_minutes or 0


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

def _lapsed(sub: Subscription, now: datetime) -> bool:
    since = _utc(sub.past_due_since)
    return since is not None and now - since >= timedelta(days=PAST_DUE_GRACE_DAYS)


async def apply_stripe_state(
    host_id: str, sub: Optional[dict], now: datetime, *, clear_past_due: bool = False
) -> None:
    """Idempotent: make the host's subscription row match Stripe's `sub` (a fresh fetch).

    `clear_past_due` is set by invoice.paid: a paid invoice ends a past-due episode.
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
    plan = plan_for_lookup(subscription_lookup_key(sub))
    if not stripe_id or plan is None:
        _log.warning("Subscription %s has no known Murmi price; ignored", stripe_id)
        return
    status = sub.get("status") or "incomplete"
    start, end = subscription_period(sub)
    cancel = bool(sub.get("cancel_at_period_end")) or sub.get("cancel_at") is not None
    # May need a (cached) price lookup at Stripe: done before reading the live row.
    pending_plan = await _call(_plan_for_price, schedule_next_price(sub, end))
    pending = pending_plan.id if pending_plan is not None and pending_plan.id != plan.id else None

    # --- read-decide-mutate: no await until the persist below ---
    live = accounts.subscriptions.get(host_id)
    before = _snapshot(host_id, now)
    if live is not None and live.stripe_subscription_id == stripe_id:
        if clear_past_due:
            live.past_due_since = None
        if status == "active" and live.status == "past_due" and _lapsed(live, now):
            status = "past_due"  # lapsed or disputed: Free rules until an invoice is paid
        live.plan_id = plan.id
        live.status = status
        live.cancel_at_period_end = cancel
        live.pending_plan_id = pending
        if status == "past_due" and live.past_due_since is None:
            live.past_due_since = now
        row = live
    else:
        if (
            live is not None
            and live.stripe_subscription_id
            and live.status not in FINAL_STATUSES
            and status in FINAL_STATUSES
        ):
            _log.info("Finished subscription %s does not replace live %s", stripe_id, live.stripe_subscription_id)
            return
        period_start = start or now
        period_end = end or now + timedelta(days=30)
        past_due_since = now if status == "past_due" else None
        if live is not None:
            # A different (new) subscription on the existing live row: new period, so the
            # counters reset through the ledger (the only place that zeroes them).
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
    await _persist_sub(row)
    if _is_activation(before, _snapshot(host_id, now)):
        await _after_activation(host_id)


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
            await accounts.db.save_event_pass(event_pass)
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
    return getattr(exc, "code", None) == "resource_missing" or isinstance(exc, KeyError)


async def _invoice_paid(gateway: StripeGateway, invoice: dict, now: datetime) -> None:
    sub_id = invoice_subscription_id(invoice)
    if not sub_id:
        return  # not a subscription invoice
    host_id = _resolve_host(as_id(invoice.get("customer")))
    if host_id is None:
        _log.warning("invoice.paid for unknown customer %s", invoice.get("customer"))
        return
    sub = await _call(gateway.retrieve_subscription, sub_id)
    await apply_stripe_state(host_id, sub, now, clear_past_due=True)
    live = accounts.subscriptions.get(host_id)
    if live is None or live.stripe_subscription_id != sub_id:
        return
    if invoice.get("billing_reason") not in ("subscription_cycle", "subscription_create"):
        return
    start, end = subscription_period(sub)
    if start is None or end is None:
        return
    current = _utc(live.period_start)
    if current is not None and start <= current:
        return  # this period was already opened (by checkout/confirm or an earlier delivery)
    ledger.reset_period(host_id, start, end)  # monthly reset: unused time does not roll over
    await _persist_sub(live)
    await _after_activation(host_id)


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
    if charge_id:
        try:
            charge = await _call(gateway.retrieve_charge, charge_id)
            customer = as_id(charge.get("customer"))
        except Exception:
            _log.exception("Could not fetch disputed charge %s", charge_id)
    host_id = _resolve_host(customer)
    if host_id is None:
        pi = as_id(dispute.get("payment_intent"))
        event_pass = _find_pass(pi) if pi else None
        host_id = event_pass.host_id if event_pass else None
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

def checkout_idempotency_key(host_id: str, plan_id: str, now: datetime) -> str:
    bucket = int(now.timestamp()) // CHECKOUT_BUCKET_SECONDS
    return hashlib.sha256(f"{host_id}{plan_id}{bucket}".encode()).hexdigest()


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
    sub = accounts.subscriptions.get(host_id)
    return bool(sub and sub.stripe_subscription_id and sub.status not in FINAL_STATUSES)


def prices_include_vat() -> bool:
    return _env_flag("PRICES_INCLUDE_VAT")


def annual_enabled() -> bool:
    return _env_flag("ANNUAL_BILLING_ENABLED")


def webhook_configured() -> bool:
    return bool(webhook_secret())
