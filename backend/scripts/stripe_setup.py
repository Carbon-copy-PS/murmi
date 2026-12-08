"""Create or verify Murmi's Stripe catalogue. Idempotent: everything is found by a fixed
id (products, coupon), lookup key (prices) or metadata (portal configuration) first.

    cd backend && .venv/bin/python -m scripts.stripe_setup [--annual] [--live]

Reads STRIPE_SECRET_KEY from the repo's .env. Refuses a live key unless --live is given.
Never prints keys.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[2]

# Products: fixed ids make the lookup exact and immediately consistent (no search lag).
PRODUCTS = {
    "community": ("murmi_community", "Murmi Community"),
    "pro": ("murmi_pro", "Murmi Pro"),
    "organisation": ("murmi_organisation", "Murmi Organisation"),
    "event_pass": ("murmi_event_pass", "Murmi Event Pass"),
}
SUBSCRIPTION_PLANS = ("community", "pro", "organisation")
MONTHLY_CHF_CENTS = {"community": 1200, "pro": 3900, "organisation": 14900}
EVENT_PASS_CHF_CENTS = 1900
COUPON_ID = "murmi_nonprofit_50"
# Electronically supplied services; adjust in the Dashboard if your tax advisor says otherwise.
PRODUCT_TAX_CODE = "txcd_10000000"
PORTAL_METADATA = {"murmi_portal": "v1"}
WEBHOOK_EVENTS = (
    "checkout.session.completed",
    "checkout.session.async_payment_succeeded",
    "checkout.session.async_payment_failed",
    "customer.subscription.created",
    "customer.subscription.updated",
    "customer.subscription.deleted",
    "invoice.paid",
    "invoice.payment_failed",
    "charge.refunded",
    "charge.dispute.created",
)


def _plans():
    try:
        from ..app.plans import PLANS  # imported as backend.scripts.stripe_setup
    except ImportError:
        from app.plans import PLANS  # run as `python -m scripts.stripe_setup` from backend/
    return PLANS


def _lookup_key(plan_id: str) -> str:
    return _plans()[plan_id].stripe_lookup_key


def _yearly_lookup_key(plan_id: str) -> str:
    return _plans()[plan_id].stripe_lookup_key_yearly


def yearly_chf_cents(plan_id: str) -> int:
    """From plans.py, the single source of prices (about 17% off twelve months)."""
    return int(_plans()[plan_id].price_chf_yearly * 100)


def price_specs(annual: bool) -> list[dict]:
    specs = [
        {
            "plan": plan,
            "product": PRODUCTS[plan][0],
            "lookup_key": _lookup_key(plan),
            "currency": "chf",
            "unit_amount": MONTHLY_CHF_CENTS[plan],
            "recurring": {"interval": "month"},
        }
        for plan in SUBSCRIPTION_PLANS
    ]
    specs.append({
        "plan": "event_pass",
        "product": PRODUCTS["event_pass"][0],
        "lookup_key": _lookup_key("event_pass"),
        "currency": "chf",
        "unit_amount": EVENT_PASS_CHF_CENTS,
        "recurring": None,
    })
    if annual:
        specs += [
            {
                "plan": plan,
                "product": PRODUCTS[plan][0],
                "lookup_key": _yearly_lookup_key(plan),
                "currency": "chf",
                "unit_amount": yearly_chf_cents(plan),
                "recurring": {"interval": "year"},
            }
            for plan in SUBSCRIPTION_PLANS
        ]
    return specs


class Setup:
    def __init__(self, client, include_vat: bool, base_url: Optional[str]):
        self.client = client
        self.include_vat = include_vat
        self.base_url = base_url
        self.created: list[str] = []
        self.existing: list[str] = []
        self.updated: list[str] = []
        self.problems: list[str] = []

    def _missing(self, exc: Exception) -> bool:
        return getattr(exc, "code", None) == "resource_missing"

    def product(self, product_id: str, name: str) -> None:
        import stripe

        try:
            product = self.client.v1.products.retrieve(product_id)
        except stripe.InvalidRequestError as exc:
            if not self._missing(exc):
                raise
            self.client.v1.products.create(params={
                "id": product_id, "name": name, "tax_code": PRODUCT_TAX_CODE,
                "metadata": {"murmi": "1"},
            })
            self.created.append(f"product {product_id}")
            return
        if not product.active or product.name != name:
            self.client.v1.products.update(product_id, params={"active": True, "name": name})
            self.updated.append(f"product {product_id}")
        else:
            self.existing.append(f"product {product_id}")

    def price(self, spec: dict) -> str:
        found = self.client.v1.prices.list(params={"lookup_keys": [spec["lookup_key"]], "limit": 1})
        if found.data:
            price = found.data[0]
            recurring = price.recurring.interval if price.recurring else None
            wanted = spec["recurring"]["interval"] if spec["recurring"] else None
            if (
                price.currency != spec["currency"]
                or price.unit_amount != spec["unit_amount"]
                or recurring != wanted
                or (price.product if isinstance(price.product, str) else price.product.id) != spec["product"]
            ):
                self.problems.append(
                    f"price {spec['lookup_key']} exists but differs (prices are immutable: "
                    "create a new one with transfer_lookup_key in the Dashboard)"
                )
            elif not price.active:
                self.client.v1.prices.update(price.id, params={"active": True})
                self.updated.append(f"price {spec['lookup_key']}")
            else:
                self.existing.append(f"price {spec['lookup_key']}")
            return price.id
        params: dict[str, Any] = {
            "product": spec["product"],
            "currency": spec["currency"],
            "unit_amount": spec["unit_amount"],
            "lookup_key": spec["lookup_key"],
            "nickname": spec["lookup_key"],
        }
        if self.include_vat:
            # Set once; left unspecified otherwise so it can still be decided later.
            params["tax_behavior"] = "inclusive"
        if spec["recurring"]:
            params["recurring"] = spec["recurring"]
        price = self.client.v1.prices.create(params=params)
        self.created.append(f"price {spec['lookup_key']}")
        return price.id

    def coupon(self) -> None:
        import stripe

        try:
            coupon = self.client.v1.coupons.retrieve(COUPON_ID, params={"expand": ["applies_to"]})
        except stripe.InvalidRequestError as exc:
            if not self._missing(exc):
                raise
            self.client.v1.coupons.create(params={
                "id": COUPON_ID,
                "name": "Nonprofit, school or research: 50% off",
                "percent_off": 50,
                "duration": "repeating",
                "duration_in_months": 12,
                "applies_to": {"products": [PRODUCTS[p][0] for p in SUBSCRIPTION_PLANS]},
            })
            self.created.append(f"coupon {COUPON_ID}")
            return
        products = set((coupon.applies_to.products if coupon.applies_to else []) or [])
        if (
            coupon.percent_off != 50
            or coupon.duration != "repeating"
            or coupon.duration_in_months != 12
            or products != {PRODUCTS[p][0] for p in SUBSCRIPTION_PLANS}
        ):
            self.problems.append(f"coupon {COUPON_ID} exists but differs (coupons are immutable)")
        else:
            self.existing.append(f"coupon {COUPON_ID}")

    def existing_price(self, lookup_key: str) -> Optional[str]:
        found = self.client.v1.prices.list(
            params={"lookup_keys": [lookup_key], "active": True, "limit": 1}
        )
        return found.data[0].id if found.data else None

    def portal(self, plan_prices: dict[str, list[str]]) -> None:
        features = {
            "customer_update": {"enabled": True, "allowed_updates": ["email", "address", "tax_id"]},
            "invoice_history": {"enabled": True},
            "payment_method_update": {"enabled": True},
            "subscription_cancel": {
                "enabled": True,
                "mode": "at_period_end",
                "proration_behavior": "none",
            },
            "subscription_update": {
                "enabled": True,
                "default_allowed_updates": ["price"],
                "products": [
                    {"product": PRODUCTS[p][0], "prices": plan_prices[p]}
                    for p in SUBSCRIPTION_PLANS
                ],
                # Upgrades (and monthly -> yearly): prorated and invoiced at once.
                # Downgrades and yearly -> monthly: at the period end.
                "proration_behavior": "always_invoice",
                "schedule_at_period_end": {"conditions": [
                    {"type": "decreasing_item_amount"},
                    {"type": "shortening_interval"},
                ]},
            },
        }
        params: dict[str, Any] = {
            "features": features,
            "business_profile": {"headline": "Murmi: manage your plan"},
            "metadata": PORTAL_METADATA,
        }
        if self.base_url:
            params["default_return_url"] = f"{self.base_url}/dashboard"
        configs = self.client.v1.billing_portal.configurations.list(
            params={"limit": 100, "expand": ["data.features.subscription_update.products"]}
        )
        for config in (c.to_dict() for c in configs.data):
            if (config.get("metadata") or {}).get("murmi_portal") == PORTAL_METADATA["murmi_portal"]:
                if not self._portal_matches(config, features):
                    update = dict(params)
                    if not config.get("active"):
                        update["active"] = True
                    self.client.v1.billing_portal.configurations.update(config["id"], params=update)
                    self.updated.append(f"portal configuration {config['id']}")
                else:
                    self.existing.append(f"portal configuration {config['id']}")
                return
        config = self.client.v1.billing_portal.configurations.create(params=params)
        self.created.append(f"portal configuration {config.id}")

    @staticmethod
    def _portal_matches(config: dict, features: dict) -> bool:
        f = config.get("features") or {}
        update = f.get("subscription_update") or {}
        cancel = f.get("subscription_cancel") or {}
        products = {
            (p.get("product"), tuple(sorted(p.get("prices") or [])))
            for p in (update.get("products") or [])
        }
        wanted = {
            (p["product"], tuple(sorted(p["prices"])))
            for p in features["subscription_update"]["products"]
        }
        conditions = sorted(
            c.get("type") for c in ((update.get("schedule_at_period_end") or {}).get("conditions") or [])
        )
        wanted_conditions = sorted(
            c["type"] for c in features["subscription_update"]["schedule_at_period_end"]["conditions"]
        )
        return bool(
            config.get("active")
            and update.get("enabled")
            and products == wanted
            and update.get("proration_behavior") == "always_invoice"
            and conditions == wanted_conditions
            and cancel.get("enabled")
            and cancel.get("mode") == "at_period_end"
            and (f.get("payment_method_update") or {}).get("enabled")
            and (f.get("invoice_history") or {}).get("enabled")
        )

    def run(self, annual: bool) -> int:
        for plan in PRODUCTS:
            self.product(*PRODUCTS[plan])
        prices: dict[str, list[str]] = {p: [] for p in SUBSCRIPTION_PLANS}
        for spec in price_specs(annual):
            price_id = self.price(spec)
            if spec["plan"] in SUBSCRIPTION_PLANS:
                prices[spec["plan"]].append(price_id)
        if not annual:
            # Keep yearly prices created by an earlier --annual run switchable in the
            # Portal (customers on them must still be able to change plan).
            for plan in SUBSCRIPTION_PLANS:
                yearly = self.existing_price(_yearly_lookup_key(plan))
                if yearly:
                    prices[plan].append(yearly)
        self.coupon()
        self.portal(prices)
        return 1 if self.problems else 0


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(ROOT / ".env")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--annual", action="store_true", help="also create *_yearly prices")
    parser.add_argument("--live", action="store_true", help="allow a live-mode key")
    args = parser.parse_args(argv)
    _load_env()
    key = os.environ.get("STRIPE_SECRET_KEY", "").strip()
    if not key:
        print("STRIPE_SECRET_KEY is not set", file=sys.stderr)
        return 2
    live = key.startswith(("sk_live_", "rk_live_"))
    if live and not args.live:
        print("Refusing to run against a live-mode key without --live", file=sys.stderr)
        return 2
    import stripe

    client = stripe.StripeClient(key, max_network_retries=2)
    include_vat = os.environ.get("PRICES_INCLUDE_VAT", "").strip().lower() in ("1", "true", "yes", "on")
    base_url = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/") or None
    setup = Setup(client, include_vat, base_url)
    print(f"Stripe catalogue setup ({'LIVE' if live else 'test/sandbox'} mode, API {stripe.api_version})")
    code = setup.run(args.annual)
    for label, items in (("created", setup.created), ("updated", setup.updated), ("exists", setup.existing)):
        for item in items:
            print(f"  {label:8} {item}")
    for problem in setup.problems:
        print(f"  PROBLEM  {problem}")
    print(f"Summary: {len(setup.created)} created, {len(setup.updated)} updated, "
          f"{len(setup.existing)} unchanged, {len(setup.problems)} problems")
    print("\nEnable these webhook events on your endpoint (/api/stripe/webhook):")
    for name in WEBHOOK_EVENTS:
        print(f"  {name}")
    print("\nLocal development (pass the sandbox key: the CLI may be logged into another account):\n"
          "  stripe listen --api-key \"$STRIPE_SECRET_KEY\" --forward-to localhost:8000/api/stripe/webhook\n"
          "  (put the printed whsec_... into STRIPE_WEBHOOK_SECRET)")
    return code


if __name__ == "__main__":
    sys.exit(main())
