"""The only module that talks to Stripe.

`LiveStripeGateway` wraps `stripe.StripeClient` (SDK pinned in requirements.txt, API
version pinned by the SDK). Everything it returns is a plain dict, so billing.py and the
tests never depend on SDK object types. The accessor helpers below read the
2025-03-31.basil+ locations first and fall back to the older ones, because webhook
payloads are rendered in the account's API version, which can differ from the SDK's.
"""

from __future__ import annotations

import hashlib
import logging
import os
from datetime import datetime, timezone
from typing import Any, Literal, Optional, Protocol

import stripe

_log = logging.getLogger(__name__)

PORTAL_METADATA_KEY = "murmi_portal"
PORTAL_METADATA_VALUE = "v1"
# Tags Murmi's Checkout Sessions in the Dashboard (fixed 8-letter suffix).
INTEGRATION_IDENTIFIER = "murmi-plans-checkout-qhzvtkpw"


class StripeGateway(Protocol):
    def price_id(self, lookup_key: str) -> str: ...

    def ensure_customer(self, host_id: str, email: str, existing: Optional[str]) -> str: ...

    def create_checkout(
        self, *, customer: str, mode: Literal["subscription", "payment"], price_id: str,
        host_id: str, success_url: str, cancel_url: str, coupon: Optional[str],
        idempotency_key: str, automatic_tax: bool = False, expires_at: Optional[int] = None,
    ) -> tuple[str, str]: ...

    def expire_open_checkouts(self, customer: str, keep: str) -> list[str]: ...

    def retrieve_checkout(self, cs_id: str) -> dict: ...

    def retrieve_subscription(self, sub_id: str) -> dict: ...

    def retrieve_charge(self, charge_id: str) -> dict: ...

    def create_portal(self, customer: str, return_url: str) -> str: ...

    def apply_coupon(self, sub_id: str, coupon: str) -> None: ...

    def cancel_subscription(self, sub_id: str, prorate: bool = False) -> None: ...

    def create_invoice_subscription(
        self, customer: str, price_id: str, days_until_due: int, metadata: dict,
        coupon: Optional[str] = None,
    ) -> dict: ...

    def pay_invoice_out_of_band(self, invoice_id: str) -> dict: ...

    def construct_event(self, payload: bytes, sig: str) -> dict: ...


# --- Accessors (new API location first, then the pre-basil one) ---------------

def as_id(value: Any) -> Optional[str]:
    """An expandable field: either an id string or an expanded object."""
    if value is None:
        return None
    if isinstance(value, str):
        return value or None
    if isinstance(value, dict):
        return value.get("id")
    return None


def _ts(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError):
        return None


def subscription_item(sub: dict) -> dict:
    data = ((sub or {}).get("items") or {}).get("data") or []
    return data[0] if data else {}


def subscription_period(sub: dict) -> tuple[Optional[datetime], Optional[datetime]]:
    """(current_period_start, current_period_end). Since 2025-03-31.basil these live on
    the subscription item; older versions put them on the subscription."""
    item = subscription_item(sub)
    start = _ts(item.get("current_period_start"))
    end = _ts(item.get("current_period_end"))
    if start is None:
        start = _ts((sub or {}).get("current_period_start"))
    if end is None:
        end = _ts((sub or {}).get("current_period_end"))
    return start, end


def subscription_price(sub: dict) -> dict:
    item = subscription_item(sub)
    price = item.get("price") or item.get("plan") or {}
    return price if isinstance(price, dict) else {"id": price}


def subscription_lookup_key(sub: dict) -> Optional[str]:
    return subscription_price(sub).get("lookup_key")


def invoice_subscription_id(invoice: dict) -> Optional[str]:
    """`invoice.parent.subscription_details.subscription` (basil+), else `invoice.subscription`."""
    invoice = invoice or {}
    parent = invoice.get("parent") or {}
    details = parent.get("subscription_details") or {}
    sub_id = as_id(details.get("subscription"))
    if sub_id:
        return sub_id
    return as_id(invoice.get("subscription"))


def schedule_next_price(sub: dict, period_end: Optional[datetime]) -> Optional[dict]:
    """The price of the subscription schedule's next phase (a downgrade booked for the
    period end), as {"id": ..., "lookup_key": ...?}. None without an expanded schedule."""
    schedule = (sub or {}).get("schedule")
    if not isinstance(schedule, dict):
        return None
    boundary = int(period_end.timestamp()) if period_end else None
    phases = sorted(schedule.get("phases") or [], key=lambda p: p.get("start_date") or 0)
    for phase in phases:
        start = phase.get("start_date")
        if boundary is None or start is None or start < boundary:
            continue
        items = phase.get("items") or []
        if not items:
            return None
        price = items[0].get("price")
        if isinstance(price, dict):
            return {"id": price.get("id"), "lookup_key": price.get("lookup_key")}
        return {"id": price, "lookup_key": None}
    return None


def is_missing_error(exc: BaseException) -> bool:
    """Only Stripe's own "no such object" error counts as missing."""
    return isinstance(exc, stripe.InvalidRequestError) and getattr(exc, "code", None) == "resource_missing"


# --- Live gateway -------------------------------------------------------------

def _plain(obj: Any) -> dict:
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    return obj.to_dict()


def webhook_secret() -> str:
    return os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()


class LiveStripeGateway:
    def __init__(self, secret_key: str, client: Optional[stripe.StripeClient] = None):
        self.client = client or stripe.StripeClient(secret_key, max_network_retries=2)
        self._prices: dict[str, str] = {}
        self._portal_config: Optional[str] = None

    def price_id(self, lookup_key: str) -> str:
        cached = self._prices.get(lookup_key)
        if cached:
            return cached
        prices = self.client.v1.prices.list(
            params={"lookup_keys": [lookup_key], "active": True, "limit": 1}
        )
        if not prices.data:
            raise LookupError(f"No active Stripe price with lookup key {lookup_key!r}; run scripts.stripe_setup")
        self._prices[lookup_key] = prices.data[0].id
        return prices.data[0].id

    def ensure_customer(self, host_id: str, email: str, existing: Optional[str]) -> str:
        if existing:
            return existing
        customer = self.client.v1.customers.create(
            params={"email": email, "metadata": {"host_id": host_id}},
            options={"idempotency_key": f"murmi-customer-{host_id}"},
        )
        return customer.id

    def create_checkout(
        self, *, customer: str, mode: Literal["subscription", "payment"], price_id: str,
        host_id: str, success_url: str, cancel_url: str, coupon: Optional[str],
        idempotency_key: str, automatic_tax: bool = False, expires_at: Optional[int] = None,
    ) -> tuple[str, str]:
        plan = "event_pass" if mode == "payment" else None
        metadata = {"host_id": host_id}
        params: dict[str, Any] = {
            "mode": mode,
            "customer": customer,
            "client_reference_id": host_id,
            "line_items": [{"price": price_id, "quantity": 1}],
            "success_url": success_url,
            "cancel_url": cancel_url,
            "billing_address_collection": "auto",
            "metadata": {**metadata, **({"plan": plan} if plan else {})},
            "integration_identifier": INTEGRATION_IDENTIFIER,
            # Prices are CHF everywhere: no Adaptive Pricing conversion to the buyer's local currency.
            "adaptive_pricing": {"enabled": False},
            # No payment_method_types: Dashboard settings decide (cards, wallets, Link, TWINT).
        }
        if expires_at:
            params["expires_at"] = int(expires_at)
        if coupon:
            params["discounts"] = [{"coupon": coupon}]
        else:
            params["allow_promotion_codes"] = False
        if automatic_tax:
            params["automatic_tax"] = {"enabled": True}
            params["customer_update"] = {"address": "auto", "name": "auto"}
        if mode == "subscription":
            params["subscription_data"] = {"metadata": metadata}
        else:
            params["payment_intent_data"] = {"metadata": {**metadata, "plan": "event_pass"}}
        try:
            session = self.client.v1.checkout.sessions.create(
                params=params, options={"idempotency_key": idempotency_key}
            )
        except stripe.IdempotencyError:
            # Same key, different parameters (e.g. another returnTo within the bucket).
            digest = hashlib.sha256(repr(sorted(params.items())).encode()).hexdigest()[:16]
            session = self.client.v1.checkout.sessions.create(
                params=params, options={"idempotency_key": f"{idempotency_key}-{digest}"}
            )
        return session.id, session.url

    def expire_open_checkouts(self, customer: str, keep: str) -> list[str]:
        """Expire the customer's other open subscription-mode Checkout Sessions, so two
        tabs can never both create a subscription."""
        expired = []
        sessions = self.client.v1.checkout.sessions.list(
            params={"customer": customer, "status": "open", "limit": 100}
        )
        for cs in sessions.data:
            if cs.id == keep or cs.mode != "subscription":
                continue
            try:
                self.client.v1.checkout.sessions.expire(cs.id)
                expired.append(cs.id)
            except stripe.InvalidRequestError as exc:  # completed meanwhile: the webhook handles it
                _log.warning("Could not expire checkout session %s: %s", cs.id, exc.code)
        return expired

    def retrieve_checkout(self, cs_id: str) -> dict:
        return _plain(self.client.v1.checkout.sessions.retrieve(cs_id))

    def retrieve_subscription(self, sub_id: str) -> dict:
        # latest_invoice: a card renewal opens the new allowance period once it is paid.
        return _plain(self.client.v1.subscriptions.retrieve(
            sub_id, params={"expand": ["schedule", "latest_invoice"]}))

    def retrieve_charge(self, charge_id: str) -> dict:
        return _plain(self.client.v1.charges.retrieve(charge_id))

    def _portal_configuration(self) -> Optional[str]:
        if self._portal_config:
            return self._portal_config
        configs = self.client.v1.billing_portal.configurations.list(params={"active": True, "limit": 100})
        for config in (_plain(c) for c in configs.data):
            if (config.get("metadata") or {}).get(PORTAL_METADATA_KEY) == PORTAL_METADATA_VALUE:
                self._portal_config = config["id"]
                return config["id"]
        _log.warning("No Murmi portal configuration found; using the account default (run scripts.stripe_setup)")
        return None

    def create_portal(self, customer: str, return_url: str) -> str:
        params: dict[str, Any] = {"customer": customer, "return_url": return_url}
        config = self._portal_configuration()
        if config:
            params["configuration"] = config
        return self.client.v1.billing_portal.sessions.create(params=params).url

    def apply_coupon(self, sub_id: str, coupon: str) -> None:
        # Every server-side subscription update uses pending_if_incomplete: if it ever
        # needs a payment that fails, Stripe keeps the old state instead of applying it.
        self.client.v1.subscriptions.update(sub_id, params={
            "discounts": [{"coupon": coupon}], "payment_behavior": "pending_if_incomplete",
        })

    def create_invoice_subscription(
        self, customer: str, price_id: str, days_until_due: int, metadata: dict,
        coupon: Optional[str] = None,
    ) -> dict:
        """Invoice billing (no card): Stripe emails an invoice each period, due in
        `days_until_due` days. Swiss QR-bills are issued outside Stripe (see the runbook).
        `coupon` is the nonprofit discount, as Checkout applies it."""
        params: dict[str, Any] = {
            "customer": customer,
            "items": [{"price": price_id}],
            "collection_method": "send_invoice",
            "days_until_due": int(days_until_due),
            "metadata": dict(metadata),
            "expand": ["latest_invoice"],
        }
        if coupon:
            params["discounts"] = [{"coupon": coupon}]
        return _plain(self.client.v1.subscriptions.create(params=params))

    def pay_invoice_out_of_band(self, invoice_id: str) -> dict:
        return _plain(self.client.v1.invoices.pay(invoice_id, params={"paid_out_of_band": True}))

    def cancel_subscription(self, sub_id: str, prorate: bool = False) -> None:
        """Cancel now. With `prorate`, Stripe issues a final invoice crediting the unused
        time (`prorate` + `invoice_now`); the credit goes to the customer's balance and
        is applied to their next invoice. Stripe has no cash refund on cancel, so ops
        are alerted and can refund the credit by hand."""
        params = {"prorate": True, "invoice_now": True} if prorate else None
        try:
            self.client.v1.subscriptions.cancel(sub_id, params=params)
        except stripe.InvalidRequestError as exc:
            if getattr(exc, "code", None) == "resource_missing":
                _log.warning("Subscription %s not found at Stripe while cancelling", sub_id)
                return
            raise

    def construct_event(self, payload: bytes, sig: str) -> dict:
        secret = webhook_secret()
        if not secret:
            raise ValueError("STRIPE_WEBHOOK_SECRET is not set")
        return stripe.Webhook.construct_event(payload, sig, secret).to_dict()
