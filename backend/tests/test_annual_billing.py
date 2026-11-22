"""Annual billing (#24, #91): yearly prices, interval checkout, monthly allowance windows."""

import asyncio
import hashlib
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from backend.app import billing
from backend.app.accounts import accounts
from backend.app.plans import PLANS, lookup_key_for, plan_for_lookup_key
from backend.tests.test_stripe_billing import BASE, StripeBillingBase, make_sub

YEAR = timedelta(days=365)


class YearlyCatalogueTests(unittest.TestCase):
    def test_yearly_prices_are_15_to_20_percent_off(self):
        for plan_id, yearly in (("community", 119), ("pro", 389), ("organisation", 1489)):
            plan = PLANS[plan_id]
            self.assertEqual(plan.price_chf_yearly, yearly)
            off = 1 - float(plan.price_chf_yearly) / (12 * float(plan.price_chf))
            self.assertTrue(0.15 <= off <= 0.20, (plan_id, off))
            self.assertEqual(lookup_key_for(plan, "yearly"), f"murmi_{plan_id}_yearly")
        for plan_id in ("free", "event_pass", "partner"):
            self.assertIsNone(PLANS[plan_id].price_chf_yearly)
            self.assertIsNone(lookup_key_for(PLANS[plan_id], "yearly"))

    def test_monthly_and_yearly_prices_resolve_to_the_same_plan(self):
        for plan_id in ("community", "pro", "organisation"):
            for key in (f"murmi_{plan_id}_monthly", f"murmi_{plan_id}_yearly"):
                self.assertEqual(plan_for_lookup_key(key).id, plan_id)
                self.assertEqual(billing.plan_for_lookup(key).id, plan_id)
        self.assertIsNone(billing.plan_for_lookup("murmi_event_pass"))
        self.assertIsNone(billing.plan_for_lookup("murmi_pro_weekly"))

    def test_setup_script_takes_yearly_amounts_from_plans(self):
        from backend.scripts import stripe_setup

        annual = {p["lookup_key"]: p for p in stripe_setup.price_specs(annual=True)}
        self.assertEqual(annual["murmi_community_yearly"]["unit_amount"], 11900)
        self.assertEqual(annual["murmi_pro_yearly"]["unit_amount"], 38900)
        self.assertEqual(annual["murmi_organisation_yearly"]["unit_amount"], 148900)
        for plan_id in ("community", "pro", "organisation"):
            spec = annual[f"murmi_{plan_id}_yearly"]
            self.assertEqual(spec["recurring"], {"interval": "year"})
            self.assertEqual(spec["product"], f"murmi_{plan_id}")
        monthly_only = {p["lookup_key"] for p in stripe_setup.price_specs(annual=False)}
        self.assertFalse(any(k.endswith("_yearly") for k in monthly_only))

    def _setup_client(self, existing_yearly=False):
        from backend.scripts import stripe_setup

        names = dict(stripe_setup.PRODUCTS.values())
        client = mock.MagicMock()
        client.v1.products.retrieve.side_effect = lambda pid: SimpleNamespace(active=True, name=names[pid])

        def list_prices(params):
            key = params["lookup_keys"][0]
            if existing_yearly and key.endswith("_yearly") and params.get("active"):
                return SimpleNamespace(data=[SimpleNamespace(id=f"price_{key}")])
            return SimpleNamespace(data=[])

        client.v1.prices.list.side_effect = list_prices
        client.v1.prices.create.side_effect = lambda params: SimpleNamespace(id=f"price_{params['lookup_key']}")
        client.v1.billing_portal.configurations.list.return_value = SimpleNamespace(data=[])
        client.v1.billing_portal.configurations.create.return_value = SimpleNamespace(id="bpc_1")
        setup = stripe_setup.Setup(client, include_vat=False, base_url=None)
        setup.coupon = lambda: None
        return client, setup

    def test_portal_allows_switching_between_monthly_and_yearly(self):
        client, setup = self._setup_client()
        self.assertEqual(setup.run(annual=True), 0)
        params = client.v1.billing_portal.configurations.create.call_args.kwargs["params"]
        update = params["features"]["subscription_update"]
        products = {p["product"]: set(p["prices"]) for p in update["products"]}
        for plan_id in ("community", "pro", "organisation"):
            self.assertEqual(products[f"murmi_{plan_id}"],
                             {f"price_murmi_{plan_id}_monthly", f"price_murmi_{plan_id}_yearly"})
        conditions = {c["type"] for c in update["schedule_at_period_end"]["conditions"]}
        # Downgrades and yearly -> monthly wait for the period end.
        self.assertEqual(conditions, {"decreasing_item_amount", "shortening_interval"})

    def test_run_without_annual_keeps_existing_yearly_prices_in_portal(self):
        client, setup = self._setup_client(existing_yearly=True)
        self.assertEqual(setup.run(annual=False), 0)
        self.assertFalse(any(
            c.kwargs["params"]["lookup_key"].endswith("_yearly")
            for c in client.v1.prices.create.call_args_list))
        params = client.v1.billing_portal.configurations.create.call_args.kwargs["params"]
        products = {p["product"]: set(p["prices"])
                    for p in params["features"]["subscription_update"]["products"]}
        self.assertIn("price_murmi_pro_yearly", products["murmi_pro"])


class AnnualCheckoutTests(StripeBillingBase):
    def annual_on(self):
        env = mock.patch.dict(os.environ, {"ANNUAL_BILLING_ENABLED": "true"})
        env.start()
        self.addCleanup(env.stop)

    def checkout_interval(self, plan, interval):
        return self.client.post(
            "/api/billing/checkout",
            json={"plan": plan, "interval": interval, "returnTo": "/dashboard"},
            headers={"Origin": BASE},
        )

    def test_plans_endpoint_exposes_yearly_prices(self):
        plans = {p["id"]: p for p in self.client.get("/api/plans").json()["plans"]}
        self.assertEqual(plans["community"]["priceChfYearly"], 119)
        self.assertEqual(plans["pro"]["priceChfYearly"], 389)
        self.assertEqual(plans["organisation"]["priceChfYearly"], 1489)
        self.assertIsNone(plans["free"]["priceChfYearly"])
        self.assertEqual(plans["pro"]["priceChf"], 39)

    def test_yearly_checkout_refused_while_annual_billing_is_off(self):
        self.signup()
        r = self.checkout_interval("pro", "yearly")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["detail"]["code"], "annual_unavailable")
        self.assertEqual(self.gw.checkout_calls, [])

    def test_interval_is_validated(self):
        self.annual_on()
        self.signup()
        for plan, interval in (("pro", "weekly"), ("pro", "year"), ("event_pass", "yearly")):
            r = self.checkout_interval(plan, interval)
            self.assertEqual(r.status_code, 400, (plan, interval))
            self.assertEqual(r.json()["detail"]["code"], "invalid_interval")
        self.assertEqual(self.gw.checkout_calls, [])
        # Omitted interval means monthly (the pre-annual client keeps working).
        self.assertEqual(self.checkout("pro").status_code, 200)
        self.assertEqual(self.gw.checkout_calls[-1]["price_id"], "price_murmi_pro_monthly")

    def test_yearly_checkout_uses_yearly_price_and_its_own_idempotency_key(self):
        self.annual_on()
        host_id = self.signup()
        monthly = self.checkout_interval("pro", "monthly").json()
        yearly = self.checkout_interval("pro", "yearly")
        self.assertEqual(yearly.status_code, 200, yearly.text)
        self.assertNotEqual(monthly["id"], yearly.json()["id"])
        self.assertEqual(self.gw.checkout_calls[0]["price_id"], "price_murmi_pro_monthly")
        call = self.gw.checkout_calls[1]
        self.assertEqual(call["price_id"], "price_murmi_pro_yearly")
        self.assertEqual(call["mode"], "subscription")
        bucket = int(time.time()) // 600
        self.assertEqual(self.gw.checkout_calls[0]["idempotency_key"],
                         hashlib.sha256(f"{host_id}pro{bucket}".encode()).hexdigest())
        self.assertNotEqual(call["idempotency_key"], self.gw.checkout_calls[0]["idempotency_key"])

    def test_yearly_nonprofit_checkout_gets_the_coupon(self):
        self.annual_on()
        host_id = self.signup()
        host = accounts.get(host_id)
        host.nonprofit_status = "approved"
        host.nonprofit_until = datetime.now(timezone.utc) + YEAR
        self.assertEqual(self.checkout_interval("community", "yearly").status_code, 200)
        self.assertEqual(self.gw.checkout_calls[-1]["coupon"], "murmi_nonprofit_50")

    def subscribe_yearly(self, plan="pro", start=None):
        self.annual_on()
        r = self.checkout_interval(plan, "yearly")
        self.assertEqual(r.status_code, 200, r.text)
        cs_id = r.json()["id"]
        start = start or datetime.now(timezone.utc) - timedelta(days=1)
        self.gw.pay_subscription(cs_id, "sub_y", f"murmi_{plan}_yearly", start=start, end=start + YEAR)
        r = self.client.post("/api/billing/confirm", json={"cs": cs_id})
        self.assertEqual(r.status_code, 200, r.text)
        return start

    def test_yearly_subscription_gets_the_plan_and_a_monthly_allowance(self):
        host_id = self.signup()
        start = self.subscribe_yearly("pro")
        me = self.me()
        self.assertEqual(me["planId"], "pro")
        self.assertEqual(me["billingInterval"], "yearly")
        self.assertEqual(me["allowanceMinutes"], 720)  # per month, not per year
        renews = datetime.fromisoformat(me["periodEnd"])
        self.assertAlmostEqual((renews - (start + YEAR)).total_seconds(), 0, delta=2)
        row = accounts.subscriptions[host_id]
        self.assertEqual(row.term_end, (start + YEAR).replace(microsecond=0))
        self.assertEqual(row.period_start, start.replace(microsecond=0))
        self.assertEqual(row.period_end, billing.add_months(start.replace(microsecond=0), 1))

    def test_yearly_allowance_resets_monthly_without_rollover(self):
        host_id = self.signup()
        start = self.subscribe_yearly("community").replace(microsecond=0)
        row = accounts.subscriptions[host_id]
        row.seconds_used = 170 * 60
        now = datetime.now(timezone.utc)
        self.assertEqual(asyncio.run(billing.roll_yearly_windows(now)), 0)
        self.assertEqual(row.seconds_used, 170 * 60)
        # A Stripe update inside the term (same yearly period) never resets usage.
        asyncio.run(billing.apply_stripe_state(host_id, self.gw.retrieve_subscription("sub_y"), now))
        self.assertEqual(row.seconds_used, 170 * 60)
        # The next month opens a fresh 180 min; unused time does not roll over.
        later = row.period_end + timedelta(minutes=1)
        self.assertEqual(asyncio.run(billing.roll_yearly_windows(later)), 1)
        self.assertEqual(row.seconds_used, 0)
        self.assertEqual(row.period_start, billing.add_months(start, 1))
        self.assertEqual(row.period_end, billing.add_months(start, 2))
        self.assertEqual(asyncio.run(billing.roll_yearly_windows(later)), 0)
        # The same update after the roll still leaves the new window alone.
        row.seconds_used = 60
        asyncio.run(billing.apply_stripe_state(host_id, self.gw.retrieve_subscription("sub_y"), later))
        self.assertEqual(row.seconds_used, 60)
        # Past the term end the roll waits for Stripe's renewal (and its paid invoice).
        self.assertEqual(asyncio.run(billing.roll_yearly_windows(start + YEAR + timedelta(days=1))), 0)

    def test_allowance_window_math(self):
        start = datetime(2026, 1, 31, 10, tzinfo=timezone.utc)
        end = start + YEAR
        self.assertEqual(billing.allowance_window(start, end, start + timedelta(days=3)),
                         (start, datetime(2026, 2, 28, 10, tzinfo=timezone.utc)))
        self.assertEqual(billing.allowance_window(start, end, datetime(2026, 3, 30, tzinfo=timezone.utc))[0],
                         datetime(2026, 2, 28, 10, tzinfo=timezone.utc))
        self.assertEqual(billing.allowance_window(start, end, datetime(2026, 3, 31, 11, tzinfo=timezone.utc))[0],
                         datetime(2026, 3, 31, 10, tzinfo=timezone.utc))
        last = billing.allowance_window(start, end, end - timedelta(hours=1))
        self.assertEqual(last[1], end)
        monthly_end = start + timedelta(days=30)
        self.assertEqual(billing.allowance_window(start, monthly_end, start), (start, monthly_end))

    def test_monthly_to_yearly_switch_in_portal_keeps_the_plan(self):
        host_id = self.signup()
        self.subscribe("pro")
        row = accounts.subscriptions[host_id]
        row.seconds_used = 600
        now = datetime.now(timezone.utc)
        sub = make_sub("sub_1", accounts.get(host_id).stripe_customer_id, "murmi_pro_yearly",
                       start=now, end=now + YEAR)
        self.gw.subscriptions["sub_1"] = sub
        asyncio.run(billing.apply_stripe_state(host_id, sub, now))
        self.assertEqual(row.plan_id, "pro")
        self.assertEqual(row.seconds_used, 600)  # a proration invoice opens no new allowance
        self.assertIsNotNone(row.term_end)
        self.assertEqual(self.me()["billingInterval"], "yearly")
        # yearly -> monthly at the term end clears the term
        renewal = now + YEAR
        monthly = make_sub("sub_1", sub["customer"], "murmi_pro_monthly", start=renewal,
                           end=renewal + timedelta(days=30))
        monthly["latest_invoice"] = {"status": "paid", "billing_reason": "subscription_cycle"}
        asyncio.run(billing.apply_stripe_state(host_id, monthly, renewal))
        self.assertIsNone(row.term_end)
        self.assertEqual(row.seconds_used, 0)
        self.assertEqual(row.plan_id, "pro")


if __name__ == "__main__":
    unittest.main()
