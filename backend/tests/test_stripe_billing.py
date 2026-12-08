import os

os.environ["POSTGRES_HOST"] = ""
os.environ["HOST_AUTH_SECRET"] = "test-secret"

import asyncio
import copy
import hashlib
import hmac
import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from fastapi.testclient import TestClient

# PUBLIC_BASE_URL is a public https host here, so the host cookie is Secure (as in
# production): the client must speak https for the cookie to come back.
HTTPS_CLIENT = "https://testserver"

import stripe

from backend.app import admin_auth, billing, mailer
from backend.app.accounts import Subscription, accounts
from backend.app.entitlements import set_account_state_provider
from backend.app.main import app, sessions
from backend.app.metering import ledger

WEBHOOK_SECRET = "whsec_test_secret"
BASE = "https://murmi.test"
DAY = timedelta(days=1)


def _ts(dt: datetime) -> int:
    return int(dt.timestamp())


def make_sub(sub_id, customer, lookup, *, status="active", start=None, end=None,
             cancel_at_period_end=False, schedule=None, host_id=None):
    """A Stripe subscription dict in the 2025-03-31.basil+ shape (period on the item)."""
    start = start or datetime.now(timezone.utc) - DAY
    end = end or start + timedelta(days=30)
    return {
        "id": sub_id,
        "object": "subscription",
        "customer": customer,
        "status": status,
        "cancel_at_period_end": cancel_at_period_end,
        "cancel_at": None,
        "metadata": {"host_id": host_id} if host_id else {},
        "schedule": schedule,
        "items": {"data": [{
            "id": f"si_{sub_id}",
            "current_period_start": _ts(start),
            "current_period_end": _ts(end),
            "price": {"id": f"price_{lookup}", "lookup_key": lookup},
        }]},
    }


class FakeStripeGateway:
    """Holds subscriptions and checkout sessions in dicts; signatures are verified for real."""

    def __init__(self):
        self.subscriptions = {}
        self.checkouts = {}
        self.charges = {}
        self.checkout_calls = []
        self.by_key = {}
        self.coupons = []
        self.cancelled = []
        self.cancel_calls = []
        self.portals = []
        self.customers_created = []
        self.invoice_subscriptions = []
        self.paid_invoices = []

    def price_id(self, lookup_key):
        return f"price_{lookup_key}"

    def ensure_customer(self, host_id, email, existing):
        if existing:
            return existing
        self.customers_created.append(host_id)
        return f"cus_{host_id}"

    def create_checkout(self, *, customer, mode, price_id, host_id, success_url, cancel_url,
                        coupon, idempotency_key, automatic_tax=False, expires_at=None):
        call = dict(customer=customer, mode=mode, price_id=price_id, host_id=host_id,
                    success_url=success_url, cancel_url=cancel_url, coupon=coupon,
                    idempotency_key=idempotency_key, automatic_tax=automatic_tax,
                    expires_at=expires_at)
        self.checkout_calls.append(call)
        if idempotency_key in self.by_key:
            cs = self.checkouts[self.by_key[idempotency_key]]
            return cs["id"], cs["url"]
        cs_id = f"cs_test_{len(self.checkouts) + 1}"
        plan = price_id[len("price_murmi_"):].rsplit("_", 1)[0] if mode == "subscription" else "event_pass"
        self.checkouts[cs_id] = {
            "id": cs_id,
            "object": "checkout.session",
            "url": f"https://checkout.stripe.test/{cs_id}",
            "client_reference_id": host_id,
            "customer": customer,
            "mode": mode,
            "status": "open",
            "payment_status": "unpaid",
            "subscription": None,
            "payment_intent": None,
            "metadata": {"host_id": host_id, "plan": plan},
        }
        self.by_key[idempotency_key] = cs_id
        return cs_id, self.checkouts[cs_id]["url"]

    def expire_open_checkouts(self, customer, keep):
        expired = []
        for cs in self.checkouts.values():
            if (cs["customer"] == customer and cs["status"] == "open"
                    and cs["mode"] == "subscription" and cs["id"] != keep):
                cs["status"] = "expired"
                cs["url"] = None
                expired.append(cs["id"])
        return expired

    @staticmethod
    def _missing(kind, obj_id):
        return stripe.InvalidRequestError(f"No such {kind}: '{obj_id}'", "id", code="resource_missing")

    def retrieve_checkout(self, cs_id):
        if cs_id not in self.checkouts:
            raise self._missing("checkout.session", cs_id)
        return copy.deepcopy(self.checkouts[cs_id])

    def retrieve_subscription(self, sub_id):
        if sub_id not in self.subscriptions:
            raise self._missing("subscription", sub_id)
        return copy.deepcopy(self.subscriptions[sub_id])

    def retrieve_charge(self, charge_id):
        return copy.deepcopy(self.charges[charge_id])

    def create_portal(self, customer, return_url):
        self.portals.append((customer, return_url))
        return f"https://billing.stripe.test/p/{customer}"

    def apply_coupon(self, sub_id, coupon):
        self.coupons.append((sub_id, coupon))

    def cancel_subscription(self, sub_id, prorate=False):
        self.cancelled.append(sub_id)
        self.cancel_calls.append((sub_id, prorate))

    def create_invoice_subscription(self, customer, price_id, days_until_due, metadata, coupon=None):
        self.invoice_subscriptions.append(dict(customer=customer, price_id=price_id,
                                               days_until_due=days_until_due, metadata=metadata,
                                               coupon=coupon))
        sub_id = f"sub_inv_{len(self.invoice_subscriptions)}"
        lookup = price_id[len("price_"):]
        sub = make_sub(sub_id, customer, lookup, host_id=metadata.get("host_id"))
        sub["collection_method"] = "send_invoice"
        sub["latest_invoice"] = {"id": f"in_{sub_id}", "number": "MURMI-0001"}
        self.subscriptions[sub_id] = sub
        return copy.deepcopy(sub)

    def pay_invoice_out_of_band(self, invoice_id):
        self.paid_invoices.append(invoice_id)
        return {"id": invoice_id, "status": "paid"}

    def construct_event(self, payload, sig):
        return stripe.Webhook.construct_event(payload, sig, WEBHOOK_SECRET).to_dict()

    # --- test helpers: what Stripe does when the customer pays ---

    def pay_subscription(self, cs_id, sub_id, lookup, **kw):
        cs = self.checkouts[cs_id]
        self.subscriptions[sub_id] = make_sub(sub_id, cs["customer"], lookup, **kw)
        cs.update(status="complete", payment_status="paid", subscription=sub_id)
        return self.subscriptions[sub_id]

    def pay_once(self, cs_id, pi_id, payment_status="paid"):
        cs = self.checkouts[cs_id]
        cs.update(status="complete", payment_status=payment_status, payment_intent=pi_id)
        return cs


def sign(payload: bytes, secret=WEBHOOK_SECRET, ts=None) -> str:
    ts = int(ts or time.time())
    mac = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


_event_counter = [0]


def event(etype, obj, event_id=None):
    _event_counter[0] += 1
    return {
        "id": event_id or f"evt_{_event_counter[0]}_{time.time_ns()}",
        "object": "event",
        "type": etype,
        "api_version": "2026-11-18.endive",
        "livemode": False,
        "created": int(time.time()),
        "data": {"object": obj},
    }


class StripeBillingBase(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {
            "BILLING_MODE": "on",
            "TURNSTILE_SECRET_KEY": "",
            "STRIPE_WEBHOOK_SECRET": WEBHOOK_SECRET,
            "STRIPE_PUBLISHABLE_KEY": "pk_test_123",
            "PUBLIC_BASE_URL": BASE,
            "PRICES_INCLUDE_VAT": "false",
            "ANNUAL_BILLING_ENABLED": "false",
            # Admin sign-in stays off unless a test turns it on (.env may configure it).
            "ADMIN_EMAIL": "",
            "ADMIN_PASSWORD": "",
            "ADMIN_PASSWORD_HASH": "",
        })
        env.start()
        self.addCleanup(env.stop)
        self.mail = mock.AsyncMock()
        sender = mock.patch.object(mailer, "send_mail", self.mail)
        sender.start()
        self.addCleanup(sender.stop)
        accounts.reset()
        self.addCleanup(accounts.reset)
        admin_auth.reset_state()  # Bearer failures are throttled per address
        self.addCleanup(admin_auth.reset_state)
        ledger.reset()
        set_account_state_provider(accounts.state)
        billing.reset_state()
        self.addCleanup(billing.reset_state)
        self.gw = FakeStripeGateway()
        billing.set_gateway(self.gw)
        self.addCleanup(billing.set_gateway, None)
        sessions.sessions.clear()
        self.addCleanup(sessions.sessions.clear)
        self.client = TestClient(app, base_url=HTTPS_CLIENT)

    # --- helpers ---

    def signup(self, email="owner@example.com", verify=True, client=None):
        client = client or self.client
        r = client.post("/api/auth/signup",
                        json={"email": email, "password": "password123", "turnstileToken": "t"})
        self.assertEqual(r.status_code, 200, r.text)
        host_id = r.json()["hostId"]
        if verify:
            token = asyncio.run(accounts.issue_token(host_id, "verify"))
            asyncio.run(accounts.verify_email(token))
        return host_id

    def me(self, client=None):
        return (client or self.client).get("/api/auth/me").json()

    def checkout(self, plan="community", return_to="/dashboard", client=None):
        return (client or self.client).post(
            "/api/billing/checkout", json={"plan": plan, "returnTo": return_to},
            headers={"Origin": BASE},
        )

    def subscribe(self, plan="community", sub_id="sub_1", **kw):
        r = self.checkout(plan)
        self.assertEqual(r.status_code, 200, r.text)
        cs_id = r.json()["id"]
        self.gw.pay_subscription(cs_id, sub_id, f"murmi_{plan}_monthly", **kw)
        r = self.client.post("/api/billing/confirm", json={"cs": cs_id})
        self.assertEqual(r.status_code, 200, r.text)
        return cs_id

    def post_event(self, evt, secret=WEBHOOK_SECRET):
        payload = json.dumps(evt).encode()
        return self.client.post(
            "/api/stripe/webhook", content=payload,
            headers={"Stripe-Signature": sign(payload, secret), "Content-Type": "application/json"},
        )


class CheckoutTests(StripeBillingBase):
    def test_checkout_requires_verified_account(self):
        anon = TestClient(app, base_url=HTTPS_CLIENT)
        r = anon.post("/api/billing/checkout", json={"plan": "community", "returnTo": "/dashboard"})
        self.assertEqual(r.status_code, 401)
        self.signup(verify=False)
        r = self.checkout("community")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["detail"]["code"], "email_unverified")
        self.assertEqual(self.gw.checkout_calls, [])

    def test_checkout_rejects_open_redirect_returnTo(self):
        self.signup()
        for bad in ("//evil.com", "https://evil.com", "/\nx", "/\\evil.com", "evil.com", ""):
            r = self.checkout("event_pass", return_to=bad)
            self.assertEqual(r.status_code, 200, r.text)
            call = self.gw.checkout_calls[-1]
            self.assertEqual(
                call["success_url"],
                BASE + "/dashboard?checkout=success&cs={CHECKOUT_SESSION_ID}", bad)
            self.assertEqual(call["cancel_url"], BASE + "/dashboard?checkout=cancel", bad)
        r = self.checkout("event_pass", return_to="/sessions/abc")
        call = self.gw.checkout_calls[-1]
        self.assertEqual(call["success_url"],
                         BASE + "/sessions/abc?checkout=success&cs={CHECKOUT_SESSION_ID}")

    def test_checkout_unknown_plan_rejected(self):
        self.signup()
        for plan in ("free", "partner", "nope"):
            self.assertEqual(self.checkout(plan).status_code, 400)

    def test_checkout_without_public_base_url_returns_503_unless_local_origin(self):
        self.signup()
        with mock.patch.dict(os.environ, {"PUBLIC_BASE_URL": ""}):
            r = self.client.post("/api/billing/checkout",
                                 json={"plan": "community", "returnTo": "/dashboard"},
                                 headers={"Origin": "https://evil.example"})
            self.assertEqual(r.status_code, 503)
            self.assertEqual(r.json()["detail"]["code"], "billing_not_configured")
            r = self.client.post("/api/billing/checkout",
                                 json={"plan": "community", "returnTo": "/dashboard"},
                                 headers={"Origin": "http://localhost:5173"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(self.gw.checkout_calls[-1]["success_url"].startswith(
                "http://localhost:5173/dashboard?checkout=success"))

    def test_checkout_without_gateway_returns_503(self):
        self.signup()
        billing.set_gateway(None)
        with mock.patch.object(billing, "get_gateway", return_value=None):
            r = self.checkout("community")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["detail"]["code"], "billing_not_configured")

    def test_double_click_reuses_checkout_session(self):
        self.signup()
        a = self.checkout("community").json()
        b = self.checkout("community").json()
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(len(self.gw.customers_created), 1)
        host_id = accounts.by_email["owner@example.com"]
        bucket = int(time.time()) // 600
        expected = hashlib.sha256(f"{host_id}community{bucket}".encode()).hexdigest()
        self.assertEqual(self.gw.checkout_calls[0]["idempotency_key"], expected)

    def test_second_subscription_checkout_returns_use_portal(self):
        self.signup()
        self.subscribe("community")
        r = self.checkout("pro")
        self.assertEqual(r.status_code, 409)
        detail = r.json()["detail"]
        self.assertEqual(detail["code"], "use_portal")
        self.assertTrue(detail["portalUrl"].startswith("https://billing.stripe.test/p/"))
        self.assertEqual(len([c for c in self.gw.checkout_calls if c["mode"] == "subscription"]), 1)

    def test_event_pass_checkout_allowed_alongside_subscription(self):
        self.signup()
        self.subscribe("community")
        r = self.checkout("event_pass")
        self.assertEqual(r.status_code, 200, r.text)
        call = self.gw.checkout_calls[-1]
        self.assertEqual(call["mode"], "payment")
        self.assertEqual(call["price_id"], "price_murmi_event_pass")

    def test_nonprofit_coupon_applied_only_when_approved_and_eligible(self):
        host_id = self.signup()
        host = accounts.hosts[host_id]
        now = datetime.now(timezone.utc)

        self.checkout("community")
        self.assertIsNone(self.gw.checkout_calls[-1]["coupon"])

        host.nonprofit_status = "approved"
        host.nonprofit_until = now + timedelta(days=200)
        self.checkout("pro")
        self.assertEqual(self.gw.checkout_calls[-1]["coupon"], "murmi_nonprofit_50")
        self.checkout("event_pass")
        self.assertIsNone(self.gw.checkout_calls[-1]["coupon"])

        host.nonprofit_until = now - DAY
        self.checkout("organisation")
        self.assertIsNone(self.gw.checkout_calls[-1]["coupon"])

        host.nonprofit_status = "pending"
        host.nonprofit_until = now + timedelta(days=200)
        self.checkout("community")
        self.assertIsNone(self.gw.checkout_calls[-1]["coupon"])

    def test_config_endpoint(self):
        os.environ.pop("TURNSTILE_SITE_KEY", None)
        r = self.client.get("/api/billing/config")
        with mock.patch.dict(os.environ, {"DPA_URL": "", "SUPPORT_PRIORITY_EMAIL": ""}):
            r = self.client.get("/api/billing/config")
        self.assertEqual(r.json(), {"publishableKey": "pk_test_123", "annualEnabled": False,
                                    "pricesIncludeVat": False, "turnstileSiteKey": "",
                                    "dpaUrl": "", "supportPriorityEmail": ""})

    def test_portal_returns_url(self):
        self.signup()
        self.assertEqual(self.client.post("/api/billing/portal", json={"returnTo": "/x"}).status_code, 409)
        self.subscribe("community")
        r = self.client.post("/api/billing/portal", json={"returnTo": "//evil.com"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["url"].startswith("https://billing.stripe.test/p/cus_"))
        self.assertEqual(self.gw.portals[-1][1], BASE + "/dashboard")


class ConfirmTests(StripeBillingBase):
    def test_confirm_activates_before_webhook(self):
        self.signup()
        self.subscribe("community")
        me = self.me()
        self.assertEqual(me["planId"], "community")
        self.assertGreaterEqual(me["minutesLeft"], 180)
        self.assertEqual(me["subscriptionStatus"], "active")

    def test_late_webhook_is_noop(self):
        host_id = self.signup()
        cs_id = self.subscribe("community")
        accounts.apply_debit(host_id, subscription=600)
        before = self.me()
        cs = self.gw.retrieve_checkout(cs_id)
        r = self.post_event(event("checkout.session.completed", cs))
        self.assertEqual(r.status_code, 200, r.text)
        r = self.post_event(event("customer.subscription.created", self.gw.subscriptions["sub_1"]))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.me(), before)
        self.assertEqual(accounts.subscriptions[host_id].seconds_used, 600)

    def test_confirm_rejects_foreign_checkout_session(self):
        self.signup()
        r = self.checkout("community")
        cs_id = r.json()["id"]
        self.gw.pay_subscription(cs_id, "sub_1", "murmi_community_monthly")
        other = TestClient(app, base_url=HTTPS_CLIENT)
        self.signup(email="other@example.com", client=other)
        r = other.post("/api/billing/confirm", json={"cs": cs_id})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.me(other)["planId"], "free")
        self.assertEqual(self.me()["planId"], "free")

    def test_confirm_open_session_does_not_activate(self):
        self.signup()
        cs_id = self.checkout("community").json()["id"]
        r = self.client.post("/api/billing/confirm", json={"cs": cs_id})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.me()["planId"], "free")

    def test_activation_resumes_paused_sessions_and_extends_retention(self):
        self.signup()
        r = self.client.post("/api/sessions", json={"topic": "T"})
        self.assertEqual(r.status_code, 200, r.text)
        session = sessions.get(r.json()["sessionId"])
        self.assertAlmostEqual(session.expires_at - session.created_at, 48 * 3600, delta=5)
        session.ai_paused = True
        self.subscribe("community")
        self.assertFalse(session.ai_paused)
        self.assertAlmostEqual(session.expires_at - session.created_at, 90 * 86400, delta=5)

    def test_event_pass_confirm_grants_once(self):
        self.signup()
        cs_id = self.checkout("event_pass").json()["id"]
        self.gw.pay_once(cs_id, "pi_1")
        for _ in range(2):
            r = self.client.post("/api/billing/confirm", json={"cs": cs_id})
            self.assertEqual(r.status_code, 200, r.text)
        self.post_event(event("checkout.session.completed", self.gw.retrieve_checkout(cs_id)))
        me = self.me()
        self.assertEqual(me["passMinutesLeft"], 180)
        self.assertEqual(len(me["passes"]), 1)
        host_id = me["hostId"]
        p = accounts.passes[host_id][0]
        self.assertEqual(p.expires_at - p.purchased_at, timedelta(days=30))


class WebhookTests(StripeBillingBase):
    def test_invalid_signature_400(self):
        evt = event("customer.subscription.updated", {"id": "sub_x", "customer": "cus_x"})
        r = self.post_event(evt, secret="whsec_wrong")
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/stripe/webhook", content=json.dumps(evt).encode())
        self.assertEqual(r.status_code, 400)
        payload = json.dumps(evt).encode()
        tampered = payload.replace(b"sub_x", b"sub_y")
        r = self.client.post("/api/stripe/webhook", content=tampered,
                             headers={"Stripe-Signature": sign(payload)})
        self.assertEqual(r.status_code, 400)

    def test_webhook_without_secret_returns_503(self):
        with mock.patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": ""}):
            r = self.post_event(event("invoice.paid", {"id": "in_1"}))
        self.assertEqual(r.status_code, 503)

    def test_duplicate_event_processed_once(self):
        self.signup()
        self.subscribe("community")
        evt = event("customer.subscription.updated", self.gw.subscriptions["sub_1"], event_id="evt_dup")
        with mock.patch.object(billing, "handle_event", mock.AsyncMock()) as handler:
            self.assertEqual(self.post_event(evt).status_code, 200)
            self.assertEqual(self.post_event(evt).status_code, 200)
        self.assertEqual(handler.await_count, 1)

    def test_failed_handler_is_retried(self):
        evt = event("customer.subscription.updated", {"id": "sub_x", "customer": "cus_x"}, "evt_retry")
        with mock.patch.object(billing, "handle_event", mock.AsyncMock(side_effect=RuntimeError("x"))):
            self.assertEqual(self.post_event(evt).status_code, 500)
        with mock.patch.object(billing, "handle_event", mock.AsyncMock()) as handler:
            self.assertEqual(self.post_event(evt).status_code, 200)
        self.assertEqual(handler.await_count, 1)

    def test_out_of_order_updated_before_completed_converges(self):
        host_id = self.signup()
        cs_id = self.checkout("community").json()["id"]
        stale = self.gw.pay_subscription(cs_id, "sub_1", "murmi_community_monthly")
        stale = copy.deepcopy(stale)
        # Stripe's current state: already upgraded to Pro with a later period.
        start = datetime.now(timezone.utc).replace(microsecond=0)
        current = make_sub("sub_1", f"cus_{host_id}", "murmi_pro_monthly", start=start,
                           end=start + timedelta(days=30))
        self.gw.subscriptions["sub_1"] = current
        self.assertEqual(self.post_event(event("customer.subscription.updated", stale)).status_code, 200)
        cs = self.gw.retrieve_checkout(cs_id)
        self.assertEqual(self.post_event(event("checkout.session.completed", cs)).status_code, 200)
        self.assertEqual(self.post_event(event("customer.subscription.created", stale)).status_code, 200)
        sub = accounts.subscriptions[host_id]
        self.assertEqual(sub.plan_id, "pro")
        self.assertEqual(sub.status, "active")
        self.assertEqual(sub.stripe_subscription_id, "sub_1")
        self.assertEqual(sub.period_end, start + timedelta(days=30))
        self.assertEqual(self.me()["planId"], "pro")

    def test_invoice_paid_cycle_resets_usage_no_rollover(self):
        host_id = self.signup()
        start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=29)
        self.subscribe("community", start=start, end=start + timedelta(days=30))
        accounts.apply_debit(host_id, subscription=170 * 60, grace=60)
        self.assertEqual(self.me()["minutesLeft"], 10 + 30)
        new_start = start + timedelta(days=30)
        self.gw.subscriptions["sub_1"] = make_sub(
            "sub_1", f"cus_{host_id}", "murmi_community_monthly",
            start=new_start, end=new_start + timedelta(days=30))
        invoice = {
            "id": "in_1", "object": "invoice", "customer": f"cus_{host_id}",
            "billing_reason": "subscription_cycle",
            "parent": {"type": "subscription_details",
                       "subscription_details": {"subscription": "sub_1"}},
        }
        self.assertEqual(self.post_event(event("invoice.paid", invoice)).status_code, 200)
        sub = accounts.subscriptions[host_id]
        self.assertEqual(sub.seconds_used, 0)
        self.assertEqual(sub.grace_seconds_used, 0)
        self.assertEqual(sub.period_start, new_start)
        self.assertEqual(self.me()["minutesLeft"], 180 + 30)  # 10 unused minutes do not roll over
        # Replaying the same period (another invoice.paid) does not reset again.
        accounts.apply_debit(host_id, subscription=60)
        self.assertEqual(self.post_event(event("invoice.paid", invoice)).status_code, 200)
        self.assertEqual(accounts.subscriptions[host_id].seconds_used, 60)

    def test_invoice_paid_create_does_not_wipe_usage_after_confirm(self):
        host_id = self.signup()
        self.subscribe("community")
        accounts.apply_debit(host_id, subscription=120)
        invoice = {
            "id": "in_0", "object": "invoice", "customer": f"cus_{host_id}",
            "billing_reason": "subscription_create",
            "subscription": "sub_1",  # pre-basil location
        }
        self.assertEqual(self.post_event(event("invoice.paid", invoice)).status_code, 200)
        self.assertEqual(accounts.subscriptions[host_id].seconds_used, 120)

    def test_payment_failed_sets_past_due_once_and_reminders_on_day_3_and_6(self):
        host_id = self.signup()
        self.subscribe("community")
        self.gw.subscriptions["sub_1"]["status"] = "past_due"
        invoice = {
            "id": "in_2", "object": "invoice", "customer": f"cus_{host_id}",
            "billing_reason": "subscription_cycle",
            "parent": {"type": "subscription_details",
                       "subscription_details": {"subscription": "sub_1"}},
        }
        self.mail.reset_mock()
        self.assertEqual(self.post_event(event("invoice.payment_failed", invoice)).status_code, 200)
        since = accounts.subscriptions[host_id].past_due_since
        self.assertIsNotNone(since)
        self.assertEqual(self.mail.await_count, 1)
        self.assertEqual(self.post_event(event("invoice.payment_failed", invoice)).status_code, 200)
        self.assertEqual(accounts.subscriptions[host_id].past_due_since, since)
        self.assertEqual(self.mail.await_count, 1)
        me = self.me()
        self.assertTrue(me["pastDue"])
        self.assertEqual(me["planId"], "community")

        asyncio.run(billing.run_dunning(since + timedelta(days=1)))
        self.assertEqual(self.mail.await_count, 1)
        asyncio.run(billing.run_dunning(since + timedelta(days=3, hours=1)))
        self.assertEqual(self.mail.await_count, 2)
        asyncio.run(billing.run_dunning(since + timedelta(days=3, hours=2)))
        self.assertEqual(self.mail.await_count, 2)
        asyncio.run(billing.run_dunning(since + timedelta(days=6, hours=1)))
        self.assertEqual(self.mail.await_count, 3)
        asyncio.run(billing.run_dunning(since + timedelta(days=7, hours=1)))
        self.assertEqual(self.mail.await_count, 4)
        self.assertIn("Free", self.mail.await_args.args[1] + self.mail.await_args.args[2])
        asyncio.run(billing.run_dunning(since + timedelta(days=7, hours=5)))
        self.assertEqual(self.mail.await_count, 4)
        for call in self.mail.await_args_list:
            self.assertEqual(call.args[0], "owner@example.com")
            self.assertNotIn("token", (call.args[1] + call.args[2]).lower())

    def test_upgrade_mid_period_keeps_used_and_raises_limit(self):
        host_id = self.signup()
        self.subscribe("community")
        accounts.apply_debit(host_id, subscription=100 * 60)
        sub = self.gw.subscriptions["sub_1"]
        sub["items"]["data"][0]["price"] = {"id": "price_murmi_pro_monthly",
                                            "lookup_key": "murmi_pro_monthly"}
        self.assertEqual(self.post_event(event("customer.subscription.updated", sub)).status_code, 200)
        me = self.me()
        self.assertEqual(me["planId"], "pro")
        self.assertEqual(accounts.subscriptions[host_id].seconds_used, 100 * 60)
        self.assertEqual(me["minutesLeft"], 720 - 100 + 30)

    def test_apply_stripe_state_keeps_live_counters_during_await(self):
        host_id = self.signup()
        self.subscribe("community")
        accounts.apply_debit(host_id, subscription=300, grace=30)

        class RacingDb:
            enabled = True

            async def save_subscription(self, sub):
                await asyncio.sleep(0)
                accounts.apply_debit(host_id, subscription=45)  # a live stream debits meanwhile

            async def save_host(self, host):
                pass

        sub = self.gw.retrieve_subscription("sub_1")
        sub["cancel_at_period_end"] = True
        with mock.patch.object(accounts, "db", RacingDb()):
            asyncio.run(billing.apply_stripe_state(host_id, sub, datetime.now(timezone.utc)))
        row = accounts.subscriptions[host_id]
        self.assertTrue(row.cancel_at_period_end)
        self.assertEqual(row.seconds_used, 345)
        self.assertEqual(row.grace_seconds_used, 30)

    def test_downgrade_pending_until_period_end(self):
        host_id = self.signup()
        start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=10)
        end = start + timedelta(days=30)
        self.subscribe("pro", start=start, end=end)
        accounts.apply_debit(host_id, subscription=60 * 60)
        sub = self.gw.subscriptions["sub_1"]
        sub["schedule"] = {"id": "sub_sched_1", "phases": [
            {"start_date": _ts(start), "end_date": _ts(end),
             "items": [{"price": "price_murmi_pro_monthly"}]},
            {"start_date": _ts(end), "end_date": None,
             "items": [{"price": "price_murmi_community_monthly"}]},
        ]}
        self.assertEqual(self.post_event(event("customer.subscription.updated", sub)).status_code, 200)
        me = self.me()
        self.assertEqual(me["planId"], "pro")
        self.assertEqual(me["pendingPlanId"], "community")
        self.assertEqual(accounts.subscriptions[host_id].seconds_used, 3600)
        # Period end: Stripe moves the item to Community and opens a new period.
        self.gw.subscriptions["sub_1"] = make_sub(
            "sub_1", f"cus_{host_id}", "murmi_community_monthly", start=end,
            end=end + timedelta(days=30))
        self.post_event(event("customer.subscription.updated", self.gw.subscriptions["sub_1"]))
        self.post_event(event("invoice.paid", {
            "id": "in_3", "customer": f"cus_{host_id}", "billing_reason": "subscription_cycle",
            "parent": {"subscription_details": {"subscription": "sub_1"}}}))
        me = self.me()
        self.assertEqual(me["planId"], "community")
        self.assertIsNone(me["pendingPlanId"])
        self.assertEqual(accounts.subscriptions[host_id].seconds_used, 0)

    def test_cancel_at_period_end_keeps_access(self):
        host_id = self.signup()
        self.subscribe("community")
        sub = self.gw.subscriptions["sub_1"]
        sub["cancel_at_period_end"] = True
        self.post_event(event("customer.subscription.updated", sub))
        me = self.me()
        self.assertEqual(me["planId"], "community")
        self.assertTrue(me["cancelAtPeriodEnd"])

    def test_subscription_deleted_falls_back_to_free(self):
        host_id = self.signup()
        self.subscribe("community")
        self.gw.subscriptions["sub_1"]["status"] = "canceled"
        r = self.post_event(event("customer.subscription.deleted", self.gw.subscriptions["sub_1"]))
        self.assertEqual(r.status_code, 200)
        me = self.me()
        self.assertEqual(me["planId"], "free")
        self.assertEqual(me["subscriptionStatus"], "canceled")
        # A new subscription is allowed again after cancellation.
        self.assertEqual(self.checkout("pro").status_code, 200)

    def test_resubscribe_starts_fresh_period(self):
        host_id = self.signup()
        self.subscribe("community")
        accounts.apply_debit(host_id, subscription=180 * 60)
        self.gw.subscriptions["sub_1"]["status"] = "canceled"
        self.post_event(event("customer.subscription.deleted", self.gw.subscriptions["sub_1"]))
        self.subscribe("pro", sub_id="sub_2")
        row = accounts.subscriptions[host_id]
        self.assertEqual(row.stripe_subscription_id, "sub_2")
        self.assertEqual(row.seconds_used, 0)
        # A late event for the old subscription does not replace the new one.
        self.post_event(event("customer.subscription.deleted", self.gw.subscriptions["sub_1"]))
        self.assertEqual(self.me()["planId"], "pro")

    def test_pass_refund_voids_remaining_seconds(self):
        host_id = self.signup()
        cs_id = self.checkout("event_pass").json()["id"]
        self.gw.pay_once(cs_id, "pi_9")
        self.post_event(event("checkout.session.completed", self.gw.retrieve_checkout(cs_id)))
        self.assertEqual(self.me()["passMinutesLeft"], 180)
        charge = {"id": "ch_9", "object": "charge", "payment_intent": "pi_9",
                  "customer": f"cus_{host_id}", "refunded": True}
        self.assertEqual(self.post_event(event("charge.refunded", charge)).status_code, 200)
        self.assertEqual(self.me()["passMinutesLeft"], 0)
        self.assertIsNotNone(accounts.passes[host_id][0].refunded_at)

    def test_async_payment_pass_granted_only_on_success(self):
        host_id = self.signup()
        cs_id = self.checkout("event_pass").json()["id"]
        self.gw.pay_once(cs_id, "pi_async", payment_status="unpaid")
        self.post_event(event("checkout.session.completed", self.gw.retrieve_checkout(cs_id)))
        self.assertEqual(self.me()["passMinutesLeft"], 0)
        r = self.client.post("/api/billing/confirm", json={"cs": cs_id})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.me()["passMinutesLeft"], 0)
        self.post_event(event("checkout.session.async_payment_failed", self.gw.retrieve_checkout(cs_id)))
        self.assertEqual(self.me()["passMinutesLeft"], 0)
        self.gw.checkouts[cs_id]["payment_status"] = "paid"
        self.post_event(event("checkout.session.async_payment_succeeded",
                              self.gw.retrieve_checkout(cs_id)))
        self.assertEqual(self.me()["passMinutesLeft"], 180)

    def test_unknown_customer_webhook_returns_200(self):
        self.gw.subscriptions["sub_ghost"] = make_sub("sub_ghost", "cus_ghost", "murmi_pro_monthly")
        for evt in (
            event("customer.subscription.updated", self.gw.subscriptions["sub_ghost"]),
            event("invoice.paid", {"id": "in_g", "customer": "cus_ghost",
                                   "billing_reason": "subscription_cycle",
                                   "parent": {"subscription_details": {"subscription": "sub_ghost"}}}),
            event("invoice.payment_failed", {"id": "in_g", "customer": "cus_ghost",
                                             "parent": {"subscription_details": {"subscription": "sub_ghost"}}}),
            event("charge.refunded", {"id": "ch_g", "payment_intent": "pi_g", "refunded": True}),
            event("checkout.session.completed", {"id": "cs_missing"}),
            event("some.unknown.event", {"id": "x"}),
        ):
            r = self.post_event(evt)
            self.assertEqual(r.status_code, 200, (evt["type"], r.text))

    def test_dispute_falls_back_to_free_and_alerts_ops(self):
        host_id = self.signup()
        self.subscribe("community")
        self.gw.charges["ch_d"] = {"id": "ch_d", "customer": f"cus_{host_id}", "payment_intent": "pi_d"}
        with mock.patch.dict(os.environ, {"OPS_ALERT_EMAIL": "ops@murmi.test"}):
            r = self.post_event(event("charge.dispute.created",
                                      {"id": "dp_1", "charge": "ch_d", "payment_intent": "pi_d"}))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.me()["planId"], "free")
        self.assertIn("ops@murmi.test", [c.args[0] for c in self.mail.await_args_list])
        # A later re-sync that still says "active" does not restore access before a paid invoice.
        self.post_event(event("customer.subscription.updated", self.gw.subscriptions["sub_1"]))
        self.assertEqual(self.me()["planId"], "free")


class FixRound1Tests(StripeBillingBase):
    """Review fix round 1: double subscriptions, failed upgrades, minors."""

    def _event_sub(self, sub_id, etype="customer.subscription.updated"):
        r = self.post_event(event(etype, self.gw.subscriptions[sub_id]))
        self.assertEqual(r.status_code, 200, r.text)

    def test_two_active_subscriptions_keep_higher_cancel_lower_without_reset(self):
        host_id = self.signup()
        self.subscribe("community", sub_id="sub_1")
        accounts.apply_debit(host_id, subscription=600, grace=30)
        self.mail.reset_mock()
        with mock.patch.dict(os.environ, {"OPS_ALERT_EMAIL": "ops@murmi.test"}):
            self.gw.subscriptions["sub_2"] = make_sub("sub_2", f"cus_{host_id}", "murmi_pro_monthly")
            self._event_sub("sub_2", "customer.subscription.created")
            row = accounts.subscriptions[host_id]
            self.assertEqual((row.stripe_subscription_id, row.plan_id), ("sub_2", "pro"))
            self.assertEqual((row.seconds_used, row.grace_seconds_used), (600, 30))
            self.assertIn(("sub_1", True), self.gw.cancel_calls)
            self.assertIn("ops@murmi.test", [c.args[0] for c in self.mail.await_args_list])
            # Events keep alternating (sub_1 still reported active): no flip, no reset.
            for sub_id in ("sub_1", "sub_2", "sub_1", "sub_2"):
                accounts.apply_debit(host_id, subscription=10)
                self._event_sub(sub_id)
                row = accounts.subscriptions[host_id]
                self.assertEqual((row.stripe_subscription_id, row.plan_id), ("sub_2", "pro"))
            self.assertEqual(row.seconds_used, 640)
            self.assertNotIn("sub_2", self.gw.cancelled)
            # The loser finally reports canceled: still no change.
            self.gw.subscriptions["sub_1"]["status"] = "canceled"
            self._event_sub("sub_1", "customer.subscription.deleted")
            self.assertEqual(accounts.subscriptions[host_id].stripe_subscription_id, "sub_2")
            self.assertEqual(accounts.subscriptions[host_id].seconds_used, 640)
        self.assertEqual(self.me()["planId"], "pro")

    def test_two_active_subscriptions_tie_keeps_existing(self):
        host_id = self.signup()
        self.subscribe("community", sub_id="sub_1")
        accounts.apply_debit(host_id, subscription=120)
        self.gw.subscriptions["sub_2"] = make_sub("sub_2", f"cus_{host_id}", "murmi_community_monthly")
        self._event_sub("sub_2", "customer.subscription.created")
        row = accounts.subscriptions[host_id]
        self.assertEqual(row.stripe_subscription_id, "sub_1")
        self.assertEqual(row.seconds_used, 120)
        self.assertEqual(self.gw.cancel_calls, [("sub_2", True)])
        self.assertNotIn("sub_1", self.gw.cancelled)

    def test_second_checkout_expires_first_open_session(self):
        self.signup()
        first = self.checkout("community").json()["id"]
        again = self.checkout("community").json()["id"]  # double click: same session, kept open
        self.assertEqual(first, again)
        self.assertEqual(self.gw.checkouts[first]["status"], "open")
        self.assertEqual(self.gw.checkout_calls[0]["expires_at"], self.gw.checkout_calls[1]["expires_at"])
        second = self.checkout("pro").json()["id"]
        self.assertNotEqual(first, second)
        self.assertEqual(self.gw.checkouts[first]["status"], "expired")
        self.assertEqual(self.gw.checkouts[second]["status"], "open")
        now = int(time.time())
        for call in self.gw.checkout_calls:
            self.assertGreaterEqual(call["expires_at"], now + 30 * 60)
            self.assertLessEqual(call["expires_at"], now + 45 * 60)
        # An event pass checkout never expires an open subscription checkout.
        self.checkout("event_pass")
        self.assertEqual(self.gw.checkouts[second]["status"], "open")

    def test_failed_upgrade_keeps_plan_until_invoice_paid(self):
        host_id = self.signup()
        self.subscribe("community")
        accounts.apply_debit(host_id, subscription=300)
        sub = self.gw.subscriptions["sub_1"]
        sub["items"]["data"][0]["price"] = {"id": "price_murmi_pro_monthly",
                                            "lookup_key": "murmi_pro_monthly"}
        sub["status"] = "past_due"  # allow_incomplete: item moved, proration unpaid
        self._event_sub("sub_1")
        self.assertEqual(accounts.subscriptions[host_id].plan_id, "community")
        sub["status"] = "active"
        sub["pending_update"] = {"subscription_items": [{"price": "price_murmi_pro_monthly"}]}
        self._event_sub("sub_1")
        self.assertEqual(self.me()["planId"], "community")
        # The proration invoice is paid: the upgrade applies, usage kept.
        sub["pending_update"] = None
        r = self.post_event(event("invoice.paid", {
            "id": "in_up", "customer": f"cus_{host_id}", "billing_reason": "subscription_update",
            "parent": {"subscription_details": {"subscription": "sub_1"}}}))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.me()["planId"], "pro")
        self.assertEqual(accounts.subscriptions[host_id].seconds_used, 300)

    def test_pending_update_with_old_price_stays_on_old_plan(self):
        host_id = self.signup()
        self.subscribe("community")
        self.gw.subscriptions["sub_1"]["pending_update"] = {"expires_at": 1}
        self._event_sub("sub_1")
        self.assertEqual(self.me()["planId"], "community")

    def test_invoice_paid_subscription_update_mid_period_keeps_usage(self):
        host_id = self.signup()
        self.subscribe("community")
        accounts.apply_debit(host_id, subscription=900)
        # Even if Stripe reports a later period start, an update invoice never resets usage.
        sub = self.gw.subscriptions["sub_1"]
        sub["items"]["data"][0]["current_period_start"] += 3600
        r = self.post_event(event("invoice.paid", {
            "id": "in_mid", "customer": f"cus_{host_id}", "billing_reason": "subscription_update",
            "parent": {"subscription_details": {"subscription": "sub_1"}}}))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(accounts.subscriptions[host_id].seconds_used, 900)

    def test_payment_failed_while_active_does_not_mark_past_due(self):
        host_id = self.signup()
        self.subscribe("community")
        self.mail.reset_mock()
        r = self.post_event(event("invoice.payment_failed", {
            "id": "in_f", "customer": f"cus_{host_id}", "billing_reason": "subscription_update",
            "parent": {"subscription_details": {"subscription": "sub_1"}}}))
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(accounts.subscriptions[host_id].past_due_since)
        self.assertEqual(self.mail.await_count, 0)
        self.assertFalse(self.me()["pastDue"])

    def test_dispute_on_event_pass_voids_pass_not_subscription(self):
        host_id = self.signup()
        self.subscribe("community")
        cs_id = self.checkout("event_pass").json()["id"]
        self.gw.pay_once(cs_id, "pi_pass")
        self.client.post("/api/billing/confirm", json={"cs": cs_id})
        self.gw.charges["ch_p"] = {"id": "ch_p", "customer": f"cus_{host_id}", "payment_intent": "pi_pass"}
        r = self.post_event(event("charge.dispute.created",
                                  {"id": "dp_2", "charge": "ch_p", "payment_intent": "pi_pass"}))
        self.assertEqual(r.status_code, 200)
        self.assertIsNotNone(accounts.passes[host_id][0].refunded_at)
        me = self.me()
        self.assertEqual(me["passMinutesLeft"], 0)
        self.assertEqual(me["planId"], "community")
        self.assertIsNone(accounts.subscriptions[host_id].past_due_since)

    def test_unknown_price_alerts_ops_but_applies_final_and_past_due(self):
        host_id = self.signup()
        self.subscribe("community")
        sub = self.gw.subscriptions["sub_1"]
        sub["items"]["data"][0]["price"] = {"id": "price_weird", "lookup_key": "weird_key"}
        sub["status"] = "past_due"
        self.mail.reset_mock()
        with mock.patch.dict(os.environ, {"OPS_ALERT_EMAIL": "ops@murmi.test"}), \
                self.assertLogs("backend.app.billing", level="ERROR"):
            self._event_sub("sub_1")
        row = accounts.subscriptions[host_id]
        self.assertEqual((row.plan_id, row.status), ("community", "past_due"))
        self.assertIsNotNone(row.past_due_since)
        self.assertIn("ops@murmi.test", [c.args[0] for c in self.mail.await_args_list])
        sub["status"] = "canceled"
        self._event_sub("sub_1", "customer.subscription.deleted")
        self.assertEqual(accounts.subscriptions[host_id].status, "canceled")
        self.assertEqual(self.me()["planId"], "free")

    def test_only_resource_missing_counts_as_missing(self):
        self.signup()
        r = self.client.post("/api/billing/confirm", json={"cs": "cs_nope"})
        self.assertEqual(r.status_code, 404)
        with mock.patch.object(self.gw, "retrieve_checkout", side_effect=KeyError("boom")):
            r = self.client.post("/api/billing/confirm", json={"cs": "cs_nope"})
            self.assertEqual(r.status_code, 502)
            r = self.post_event(event("checkout.session.completed", {"id": "cs_nope"}))
            self.assertEqual(r.status_code, 500)  # not swallowed: Stripe retries

    def test_event_pass_db_insert_never_overwrites(self):
        host_id = self.signup()
        calls = []

        class InsertDb:
            enabled = True

            async def insert_event_pass(self, p):
                calls.append(("insert", p.stripe_payment_intent_id))
                return True

            async def save_event_pass(self, p):
                calls.append(("save", p.stripe_payment_intent_id))

        with mock.patch.object(accounts, "db", InsertDb()):
            asyncio.run(billing.grant_event_pass(host_id, "pi_db", datetime.now(timezone.utc)))
            asyncio.run(billing.grant_event_pass(host_id, "pi_db", datetime.now(timezone.utc)))
        self.assertEqual(calls, [("insert", "pi_db")])


class ResyncTests(StripeBillingBase):
    def test_me_resyncs_stale_subscription_in_background(self):
        host_id = self.signup()
        self.subscribe("community")
        self.gw.subscriptions["sub_1"]["status"] = "canceled"
        self.me()  # synced just now by confirm: no refetch
        self.assertEqual(accounts.subscriptions[host_id].status, "active")
        billing._last_synced[host_id] = datetime.now(timezone.utc) - timedelta(hours=2)
        self.me()  # schedules the refetch (runs after the response)
        self.assertEqual(accounts.subscriptions[host_id].status, "canceled")
        self.assertEqual(self.me()["planId"], "free")


class GatewayHelperTests(unittest.TestCase):
    def test_period_and_invoice_accessors_read_new_then_old_location(self):
        from backend.app.stripe_gateway import invoice_subscription_id, subscription_period

        new = make_sub("sub_n", "cus", "murmi_pro_monthly",
                       start=datetime(2026, 1, 1, tzinfo=timezone.utc),
                       end=datetime(2026, 2, 1, tzinfo=timezone.utc))
        self.assertEqual(subscription_period(new),
                         (datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 2, 1, tzinfo=timezone.utc)))
        old = {"id": "sub_o", "current_period_start": 1767225600, "current_period_end": 1769904000,
               "items": {"data": [{"price": {"lookup_key": "x"}}]}}
        self.assertEqual(subscription_period(old)[0], datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(invoice_subscription_id(
            {"parent": {"subscription_details": {"subscription": "sub_a"}}}), "sub_a")
        self.assertEqual(invoice_subscription_id({"subscription": "sub_b"}), "sub_b")
        self.assertEqual(invoice_subscription_id({"subscription": {"id": "sub_c"}}), "sub_c")
        self.assertIsNone(invoice_subscription_id({"parent": None}))


class LiveGatewayTests(unittest.TestCase):
    """LiveStripeGateway against a mocked StripeClient returning real SDK objects."""

    def test_portal_configuration_found_by_metadata_on_sdk_objects(self):
        from types import SimpleNamespace

        from backend.app.stripe_gateway import LiveStripeGateway

        client = mock.MagicMock()
        configs = [
            stripe.StripeObject.construct_from({"id": "bpc_other", "metadata": {}}, "k"),
            stripe.StripeObject.construct_from({"id": "bpc_murmi", "metadata": {"murmi_portal": "v1"}}, "k"),
        ]
        client.v1.billing_portal.configurations.list.return_value = SimpleNamespace(data=configs)
        client.v1.billing_portal.sessions.create.return_value = SimpleNamespace(url="https://portal")
        gw = LiveStripeGateway("sk_test_x", client=client)
        self.assertEqual(gw.create_portal("cus_1", "https://murmi.test/dashboard"), "https://portal")
        params = client.v1.billing_portal.sessions.create.call_args.kwargs["params"]
        self.assertEqual(params["configuration"], "bpc_murmi")

    def test_checkout_params_and_construct_event(self):
        from types import SimpleNamespace

        from backend.app.stripe_gateway import LiveStripeGateway

        client = mock.MagicMock()
        client.v1.checkout.sessions.create.return_value = SimpleNamespace(id="cs_1", url="https://co")
        gw = LiveStripeGateway("sk_test_x", client=client)
        gw.create_checkout(customer="cus_1", mode="subscription", price_id="price_1", host_id="h1",
                           success_url="s", cancel_url="c", coupon="murmi_nonprofit_50",
                           idempotency_key="k1")
        call = client.v1.checkout.sessions.create.call_args.kwargs
        params = call["params"]
        self.assertEqual(call["options"], {"idempotency_key": "k1"})
        self.assertEqual(params["client_reference_id"], "h1")
        self.assertEqual(params["discounts"], [{"coupon": "murmi_nonprofit_50"}])
        self.assertNotIn("allow_promotion_codes", params)
        self.assertNotIn("payment_method_types", params)
        self.assertNotIn("automatic_tax", params)
        self.assertEqual(params["billing_address_collection"], "auto")
        gw.create_checkout(customer="cus_1", mode="payment", price_id="price_2", host_id="h1",
                           success_url="s", cancel_url="c", coupon=None, idempotency_key="k2",
                           automatic_tax=True)
        params = client.v1.checkout.sessions.create.call_args.kwargs["params"]
        self.assertIs(params["allow_promotion_codes"], False)
        self.assertEqual(params["automatic_tax"], {"enabled": True})
        self.assertEqual(params["payment_intent_data"]["metadata"]["plan"], "event_pass")

        gw.apply_coupon("sub_1", "murmi_nonprofit_50")
        update = client.v1.subscriptions.update.call_args
        self.assertEqual(update.kwargs["params"]["payment_behavior"], "pending_if_incomplete")
        gw.cancel_subscription("sub_1", prorate=True)
        self.assertEqual(client.v1.subscriptions.cancel.call_args.kwargs["params"],
                         {"prorate": True, "invoice_now": True})
        client.v1.checkout.sessions.list.return_value = SimpleNamespace(data=[
            SimpleNamespace(id="cs_keep", mode="subscription"),
            SimpleNamespace(id="cs_old", mode="subscription"),
            SimpleNamespace(id="cs_pass", mode="payment"),
        ])
        self.assertEqual(gw.expire_open_checkouts("cus_1", "cs_keep"), ["cs_old"])
        client.v1.checkout.sessions.expire.assert_called_once_with("cs_old")

        payload = json.dumps(event("invoice.paid", {"id": "in_1"}, "evt_live")).encode()
        with mock.patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": WEBHOOK_SECRET}):
            self.assertEqual(gw.construct_event(payload, sign(payload))["id"], "evt_live")
            with self.assertRaises(Exception):
                gw.construct_event(payload, sign(payload, "whsec_other"))
        with mock.patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": ""}):
            with self.assertRaises(Exception):
                gw.construct_event(payload, sign(payload))


class StripeSetupScriptTests(unittest.TestCase):
    def test_catalogue_matches_plans(self):
        from backend.scripts import stripe_setup

        keys = {p["lookup_key"]: p for p in stripe_setup.price_specs(annual=False)}
        self.assertEqual(keys["murmi_community_monthly"]["unit_amount"], 1200)
        self.assertEqual(keys["murmi_pro_monthly"]["unit_amount"], 3900)
        self.assertEqual(keys["murmi_organisation_monthly"]["unit_amount"], 14900)
        self.assertEqual(keys["murmi_event_pass"]["unit_amount"], 1900)
        self.assertIsNone(keys["murmi_event_pass"]["recurring"])
        self.assertTrue(all(p["currency"] == "chf" for p in keys.values()))
        annual = {p["lookup_key"]: p for p in stripe_setup.price_specs(annual=True)}
        self.assertEqual(annual["murmi_pro_yearly"]["unit_amount"], 38900)
        self.assertEqual(annual["murmi_pro_yearly"]["recurring"], {"interval": "year"})


ADMIN = {"Authorization": "Bearer admin-secret"}
APPLICATION = {"orgName": "Citizens Assembly Bern", "registryOrWebsite": "https://example.org",
               "intendedUse": "Neighbourhood deliberation", "category": "citizen_assembly"}


class ProgrammeTests(StripeBillingBase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"ADMIN_TOKEN": "admin-secret", "OPS_ALERT_EMAIL": "ops@murmi.test"})
        env.start()
        self.addCleanup(env.stop)

    def apply(self, **over):
        return self.client.post("/api/nonprofit/apply", json={**APPLICATION, **over})

    def test_nonprofit_apply_once_pending(self):
        anon = TestClient(app, base_url=HTTPS_CLIENT)
        self.assertEqual(anon.post("/api/nonprofit/apply", json=APPLICATION).status_code, 401)
        host_id = self.signup()
        self.assertEqual(self.apply(category="hobby").status_code, 400)
        r = self.apply()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"status": "pending"})
        self.assertEqual(accounts.get(host_id).nonprofit_status, "pending")
        self.assertTrue(any(c.args[0] == "ops@murmi.test" for c in self.mail.await_args_list))
        r = self.apply()
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["detail"]["code"], "application_pending")
        self.assertEqual(len(billing.applications), 1)

    def test_admin_requires_token_and_404_when_unset(self):
        with mock.patch.dict(os.environ, {"ADMIN_TOKEN": ""}):
            for method, path in (("get", "/api/admin/nonprofit"),
                                 ("post", "/api/admin/nonprofit/x/decision"),
                                 ("post", "/api/admin/partner"),
                                 ("post", "/api/admin/invoice-subscription"),
                                 ("post", "/api/admin/invoice/in_1/mark-paid")):
                r = getattr(self.client, method)(path, headers={"Authorization": "Bearer "})
                self.assertEqual(r.status_code, 404, path)
        self.assertEqual(self.client.get("/api/admin/nonprofit").status_code, 401)
        self.assertEqual(self.client.get(
            "/api/admin/nonprofit", headers={"Authorization": "Bearer nope"}).status_code, 401)
        self.assertEqual(self.client.get(
            "/api/admin/nonprofit", headers={"Authorization": "admin-secret"}).status_code, 401)
        r = self.client.get("/api/admin/nonprofit", headers=ADMIN)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["applications"], [])

    def test_approve_applies_coupon_to_existing_sub_and_sets_until(self):
        host_id = self.signup()
        self.subscribe("community")
        self.assertEqual(self.apply().status_code, 200)
        listed = self.client.get("/api/admin/nonprofit", headers=ADMIN).json()["applications"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["email"], "owner@example.com")
        app_id = listed[0]["id"]
        r = self.client.post(f"/api/admin/nonprofit/{app_id}/decision", headers=ADMIN,
                             json={"approve": True, "note": "ok"})
        self.assertEqual(r.status_code, 200, r.text)
        host = accounts.get(host_id)
        self.assertEqual(host.nonprofit_status, "approved")
        delta = host.nonprofit_until - datetime.now(timezone.utc)
        self.assertAlmostEqual(delta.total_seconds(), 365 * 86400, delta=120)
        self.assertEqual(self.gw.coupons, [("sub_1", "murmi_nonprofit_50")])
        self.assertTrue(any(c.args[0] == "owner@example.com" for c in self.mail.await_args_list))
        self.assertEqual(self.me()["nonprofitStatus"], "approved")
        # decided applications leave the pending list, and cannot be decided twice
        self.assertEqual(self.client.get("/api/admin/nonprofit", headers=ADMIN).json()["applications"], [])
        r = self.client.post(f"/api/admin/nonprofit/{app_id}/decision", headers=ADMIN,
                             json={"approve": False, "note": ""})
        self.assertEqual(r.status_code, 409)
        # reject path
        other = TestClient(app, base_url=HTTPS_CLIENT)
        self.signup("two@example.com", client=other)
        other.post("/api/nonprofit/apply", json=APPLICATION)
        app2 = self.client.get("/api/admin/nonprofit", headers=ADMIN).json()["applications"][0]["id"]
        r = self.client.post(f"/api/admin/nonprofit/{app2}/decision", headers=ADMIN,
                             json={"approve": False, "note": "not eligible"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.gw.coupons, [("sub_1", "murmi_nonprofit_50")])
        self.assertTrue(any("not eligible" in c.args[2] for c in self.mail.await_args_list))

    def test_renewal_reminder_30_days_before(self):
        host_id = self.signup()
        host = accounts.get(host_id)
        now = datetime.now(timezone.utc)
        host.nonprofit_status = "approved"
        host.nonprofit_until = now + timedelta(days=40)
        self.assertEqual(asyncio.run(billing.run_nonprofit_reminders(now)), 0)
        host.nonprofit_until = now + timedelta(days=29)
        self.mail.reset_mock()
        self.assertEqual(asyncio.run(billing.run_nonprofit_reminders(now)), 1)
        self.assertEqual(self.mail.await_args.args[0], "owner@example.com")
        self.assertIn("/nonprofit", self.mail.await_args.args[2])
        self.assertEqual(asyncio.run(billing.run_nonprofit_reminders(now + timedelta(hours=1))), 0)
        host.nonprofit_until = now - timedelta(days=1)  # expired: no reminder
        host.nonprofit_status = "approved"
        self.assertEqual(asyncio.run(billing.run_nonprofit_reminders(now + timedelta(days=2))), 0)

    def test_invoice_subscription_uses_send_invoice(self):
        from types import SimpleNamespace

        from backend.app.stripe_gateway import LiveStripeGateway

        client = mock.MagicMock()
        client.v1.subscriptions.create.return_value = stripe.StripeObject.construct_from(
            {"id": "sub_x", "items": {"data": []}}, "k")
        LiveStripeGateway("sk_test_x", client=client).create_invoice_subscription(
            "cus_1", "price_1", 30, {"host_id": "h1"})
        params = client.v1.subscriptions.create.call_args.kwargs["params"]
        self.assertEqual(params["collection_method"], "send_invoice")
        self.assertEqual(params["days_until_due"], 30)
        self.assertEqual(params["metadata"], {"host_id": "h1"})
        self.assertEqual(params["items"], [{"price": "price_1"}])
        client.v1.invoices.pay.return_value = stripe.StripeObject.construct_from({"id": "in_1"}, "k")
        LiveStripeGateway("sk_test_x", client=client).pay_invoice_out_of_band("in_1")
        self.assertEqual(client.v1.invoices.pay.call_args.kwargs["params"], {"paid_out_of_band": True})

        host_id = self.signup()
        r = self.client.post("/api/admin/invoice-subscription", headers=ADMIN,
                             json={"hostId": host_id, "plan": "organisation", "daysUntilDue": 30})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["invoiceId"], "in_sub_inv_1")
        call = self.gw.invoice_subscriptions[0]
        self.assertEqual(call["price_id"], "price_murmi_organisation_monthly")
        self.assertEqual(call["days_until_due"], 30)
        self.assertEqual(call["metadata"]["host_id"], host_id)
        self.assertEqual(accounts.subscriptions[host_id].plan_id, "organisation")
        self.assertEqual(self.me()["planId"], "organisation")
        bad = self.client.post("/api/admin/invoice-subscription", headers=ADMIN,
                               json={"hostId": host_id, "plan": "pro", "daysUntilDue": 30})
        self.assertEqual(bad.status_code, 400)
        missing = self.client.post("/api/admin/invoice-subscription", headers=ADMIN,
                                   json={"hostId": "nope", "plan": "organisation", "daysUntilDue": 30})
        self.assertEqual(missing.status_code, 404)
        r = self.client.post("/api/admin/invoice/in_sub_inv_1/mark-paid", headers=ADMIN)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.gw.paid_invoices, ["in_sub_inv_1"])
        self.assertEqual(self.client.post("/api/admin/invoice/bad id/mark-paid", headers=ADMIN).status_code, 404)

    def test_partner_custom_allowance(self):
        host_id = self.signup()
        r = self.client.post("/api/admin/partner", headers=ADMIN,
                             json={"hostId": host_id, "minutesPerMonth": 6000, "byok": True})
        self.assertEqual(r.status_code, 200, r.text)
        host = accounts.get(host_id)
        self.assertEqual(host.custom_allowance_minutes, 6000)
        self.assertTrue(host.byok)
        row = accounts.subscriptions[host_id]
        self.assertEqual((row.plan_id, row.status, row.stripe_subscription_id), ("partner", "active", None))
        self.assertEqual(accounts.state(host_id, datetime.now(timezone.utc)).custom_allowance_minutes, 6000)
        me = self.me()
        self.assertEqual(me["planId"], "partner")
        self.assertEqual(me["minutesLeft"] - me["trialMinutesLeft"], 6000)
        self.assertEqual(self.client.post("/api/admin/partner", headers=ADMIN,
                         json={"hostId": host_id, "minutesPerMonth": 0, "byok": False}).status_code, 400)
        # the monthly roll resets usage without any Stripe event
        row.seconds_used = 600
        later = row.period_end + timedelta(minutes=1)
        self.assertEqual(asyncio.run(billing.roll_partner_periods(later)), 1)
        self.assertEqual(row.seconds_used, 0)
        self.assertGreater(row.period_end, later)
        self.assertEqual(asyncio.run(billing.roll_partner_periods(later)), 0)
        # a later Stripe event for an invoice-billed partner keeps the partner plan
        sub = make_sub("sub_p", "cus_x", "murmi_organisation_monthly")
        row.stripe_subscription_id = "sub_p"
        asyncio.run(billing.apply_stripe_state(host_id, sub, later))
        self.assertEqual(row.plan_id, "partner")


class PartnerContactTests(StripeBillingBase):
    BODY = {"name": "Ada", "org": "Lab", "email": "ada@example.org", "message": "Hello",
            "interest": "protocol", "turnstileToken": "tok"}

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"OPS_ALERT_EMAIL": "ops@murmi.test"})
        env.start()
        self.addCleanup(env.stop)

    def test_partner_contact_requires_turnstile(self):
        with mock.patch.dict(os.environ, {"TURNSTILE_SECRET_KEY": "secret"}):
            r = self.client.post("/api/partner/contact", json={**self.BODY, "turnstileToken": None})
            self.assertEqual(r.status_code, 400)
            self.assertEqual(r.json()["detail"]["code"], "turnstile_failed")
            self.assertFalse(self.mail.await_count)
            with mock.patch("backend.app.routes_billing.verify_turnstile",
                            mock.AsyncMock(return_value=True)):
                r = self.client.post("/api/partner/contact", json=self.BODY)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.mail.await_args.args[0], "ops@murmi.test")
        self.assertIn("protocol", self.mail.await_args.args[2])
        # dev (no secret): no check, but the interest is validated
        r = self.client.post("/api/partner/contact", json={**self.BODY, "interest": "other"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/partner/contact", json={**self.BODY, "email": "nope"})
        self.assertEqual(r.status_code, 400)

    def test_config_exposes_turnstile_site_key(self):
        with mock.patch.dict(os.environ, {"TURNSTILE_SITE_KEY": "0xSITE"}):
            self.assertEqual(self.client.get("/api/billing/config").json()["turnstileSiteKey"], "0xSITE")
        with mock.patch.dict(os.environ, {"TURNSTILE_SITE_KEY": ""}):
            self.assertEqual(self.client.get("/api/billing/config").json()["turnstileSiteKey"], "")



class Task12BackendTests(StripeBillingBase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"ADMIN_TOKEN": "admin-secret"})
        env.start()
        self.addCleanup(env.stop)
        # BASE is a public https host; the debit QA tool only exists off public deployments.
        local = mock.patch("backend.app.main.is_public_deployment", return_value=False)
        local.start()
        self.addCleanup(local.stop)

    def test_config_exposes_dpa_and_priority_support(self):
        with mock.patch.dict(os.environ, {"DPA_URL": " https://murmi.test/dpa.pdf ",
                                          "SUPPORT_PRIORITY_EMAIL": "priority@murmi.test"}):
            body = self.client.get("/api/billing/config").json()
        self.assertEqual(body["dpaUrl"], "https://murmi.test/dpa.pdf")
        self.assertEqual(body["supportPriorityEmail"], "priority@murmi.test")

    def test_plans_include_event_pass(self):
        body = self.client.get("/api/plans").json()
        self.assertEqual([p["id"] for p in body["plans"]], ["free", "community", "pro", "organisation"])
        event_pass = body["eventPass"]
        self.assertEqual(event_pass["id"], "event_pass")
        self.assertEqual(event_pass["priceChf"], 19)
        self.assertEqual(event_pass["minutes"], 180)
        self.assertEqual(event_pass["validityDays"], 30)
        self.assertEqual(event_pass["billing"], "one_time")
        self.assertFalse(event_pass["nonprofitEligible"])
        self.assertTrue(event_pass["features"]["pdfExport"])
        self.assertNotIn("stripe", json.dumps(event_pass).lower())

    def test_me_reports_allowance_and_use(self):
        self.signup()
        me = self.me()
        self.assertEqual((me["allowanceMinutes"], me["minutesUsed"]), (30, 0))
        self.subscribe("pro")
        me = self.me()
        self.assertEqual((me["allowanceMinutes"], me["minutesUsed"]), (720, 0))

    def test_admin_debit_requires_token(self):
        with mock.patch.dict(os.environ, {"ADMIN_TOKEN": ""}):
            r = self.client.post("/api/admin/debit", json={"hostId": "x", "seconds": 60})
            self.assertEqual(r.status_code, 404)
        r = self.client.post("/api/admin/debit", json={"hostId": "x", "seconds": 60},
                             headers={"Authorization": "Bearer nope"})
        self.assertEqual(r.status_code, 401)
        r = self.client.post("/api/admin/debit", json={"hostId": "x", "seconds": 60}, headers=ADMIN)
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["detail"]["code"], "host_not_found")

    def test_admin_debit_without_stream_moves_minutes_left(self):
        host_id = self.signup()
        self.assertEqual(self.me()["minutesLeft"], 30)
        r = self.client.post("/api/admin/debit", json={"hostId": host_id, "seconds": 0}, headers=ADMIN)
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/admin/debit", json={"hostId": host_id, "seconds": 600}, headers=ADMIN)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["mode"], "account")
        self.assertEqual(r.json()["minutesLeft"], 20)
        self.assertEqual(self.me()["minutesLeft"], 20)
        self.assertEqual(self.me()["minutesUsed"], 10)
        r = self.client.post("/api/admin/debit", json={"hostId": host_id, "seconds": 900}, headers=ADMIN)
        self.assertEqual(r.json()["status"], "warn_80")  # 25 of 30 min used crosses 80 %

    def test_admin_debit_goes_through_live_stream(self):
        from backend.app import main

        host_id = self.signup()
        sid = self.client.post("/api/sessions", json={"topic": "T"}).json()["sessionId"]
        self.addCleanup(main.recording_streams.clear)
        self.assertIsNone(asyncio.run(main.begin_recording_stream(sid, "p1")))
        stream_id = main.recording_streams[sid][1]
        r = self.client.post("/api/admin/debit", json={"hostId": host_id, "seconds": 1500}, headers=ADMIN)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["mode"], r.json()["status"]), ("stream", "warn_80"))
        self.assertEqual(self.me()["minutesLeft"], 5)
        r = self.client.post("/api/admin/debit", json={"hostId": host_id, "seconds": 400}, headers=ADMIN)
        self.assertEqual(r.json()["status"], "grace_started")
        self.assertGreater(r.json()["graceSecondsLeft"], 0)
        self.assertTrue(ledger.has_stream(stream_id))
        r = self.client.post("/api/admin/debit", json={"hostId": host_id, "seconds": 100_000}, headers=ADMIN)
        self.assertEqual(r.json()["status"], "paused")
        self.assertNotIn(sid, main.recording_streams)
        self.assertTrue(sessions.get(sid).ai_paused)


class FinalReviewFixTests(StripeBillingBase):
    """Final review I1 (period reset when Stripe opens a new period) and I2 (admin
    endpoints refuse to stack subscriptions)."""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"ADMIN_TOKEN": "admin-secret", "OPS_ALERT_EMAIL": "ops@murmi.test"})
        env.start()
        self.addCleanup(env.stop)

    def advance_period(self, sub_id, latest_invoice=None):
        """What Stripe does on the renewal date: the item's period moves on 30 days."""
        sub = self.gw.subscriptions[sub_id]
        item = sub["items"]["data"][0]
        item["current_period_start"] = item["current_period_end"]
        item["current_period_end"] += 30 * 86400
        sub["latest_invoice"] = latest_invoice
        return datetime.fromtimestamp(item["current_period_start"], tz=timezone.utc)

    def cycle_invoice(self, host_id, sub_id, invoice_id="in_cycle"):
        return {"id": invoice_id, "object": "invoice", "customer": f"cus_{host_id}",
                "billing_reason": "subscription_cycle",
                "parent": {"subscription_details": {"subscription": sub_id}}}

    def ops_mails(self):
        return [c for c in self.mail.await_args_list if c.args[0] == "ops@murmi.test"]

    # --- I1 ---

    def test_send_invoice_renewal_resets_while_invoice_still_open(self):
        host_id = self.signup()
        r = self.client.post("/api/admin/invoice-subscription", headers=ADMIN,
                             json={"hostId": host_id, "plan": "organisation", "daysUntilDue": 30})
        self.assertEqual(r.status_code, 200, r.text)
        accounts.apply_debit(host_id, subscription=3000 * 60)  # month 1 used up
        self.assertEqual(self.me()["minutesLeft"], 30)  # grace only
        new_start = self.advance_period("sub_inv_1", {"id": "in_2", "status": "open",
                                                      "billing_reason": "subscription_cycle"})
        sub = self.gw.subscriptions["sub_inv_1"]
        self.assertEqual(self.post_event(event("customer.subscription.updated", sub)).status_code, 200)
        row = accounts.subscriptions[host_id]
        self.assertEqual(row.period_start, new_start)
        self.assertEqual(row.seconds_used, 0)
        self.assertEqual(self.me()["minutesLeft"], 3000 + 30)
        # Accounts payable pays on day 25: invoice.paid for the same period resets nothing,
        # so minutes used in the meantime stay used.
        accounts.apply_debit(host_id, subscription=240)
        self.assertEqual(self.post_event(event("invoice.paid", self.cycle_invoice(host_id, "sub_inv_1"))).status_code, 200)
        self.assertEqual(row.seconds_used, 240)
        self.assertIs(accounts.subscriptions[host_id], row)

    def test_card_renewal_waits_for_the_paid_invoice(self):
        host_id = self.signup()
        self.subscribe("community")
        accounts.apply_debit(host_id, subscription=170 * 60)
        new_start = self.advance_period("sub_1", {"id": "in_2", "status": "draft",
                                                  "billing_reason": "subscription_cycle"})
        sub = self.gw.subscriptions["sub_1"]
        self.assertEqual(self.post_event(event("customer.subscription.updated", sub)).status_code, 200)
        self.assertEqual(accounts.subscriptions[host_id].seconds_used, 170 * 60)  # not paid yet
        sub["latest_invoice"]["status"] = "paid"
        self.assertEqual(self.post_event(event("invoice.paid", self.cycle_invoice(host_id, "sub_1"))).status_code, 200)
        row = accounts.subscriptions[host_id]
        self.assertEqual((row.seconds_used, row.period_start), (0, new_start))
        # The late subscription.updated for the same period does not reset again.
        accounts.apply_debit(host_id, subscription=90)
        self.assertEqual(self.post_event(event("customer.subscription.updated", sub)).status_code, 200)
        self.assertEqual(row.seconds_used, 90)

    def test_resync_heals_a_missed_invoice_paid(self):
        host_id = self.signup()
        self.subscribe("community")
        accounts.apply_debit(host_id, subscription=180 * 60)
        new_start = self.advance_period("sub_1", {"id": "in_2", "status": "paid",
                                                  "billing_reason": "subscription_cycle"})
        # invoice.paid never arrives; the /me resync fetches the subscription.
        asyncio.run(billing.resync(host_id))
        row = accounts.subscriptions[host_id]
        self.assertEqual((row.seconds_used, row.period_start), (0, new_start))
        accounts.apply_debit(host_id, subscription=60)
        asyncio.run(billing.resync(host_id))
        self.assertEqual(row.seconds_used, 60)

    def test_paid_update_invoice_does_not_open_a_period(self):
        host_id = self.signup()
        self.subscribe("community")
        accounts.apply_debit(host_id, subscription=600)
        self.advance_period("sub_1", {"id": "in_u", "status": "paid", "billing_reason": "subscription_update"})
        asyncio.run(billing.resync(host_id))
        self.assertEqual(accounts.subscriptions[host_id].seconds_used, 600)

    def test_past_due_renewal_does_not_reset(self):
        host_id = self.signup()
        r = self.client.post("/api/admin/invoice-subscription", headers=ADMIN,
                             json={"hostId": host_id, "plan": "organisation", "daysUntilDue": 30})
        self.assertEqual(r.status_code, 200, r.text)
        accounts.apply_debit(host_id, subscription=600)
        self.advance_period("sub_inv_1")
        self.gw.subscriptions["sub_inv_1"]["status"] = "past_due"
        asyncio.run(billing.resync(host_id))
        self.assertEqual(accounts.subscriptions[host_id].seconds_used, 600)

    def test_live_gateway_expands_latest_invoice(self):
        from backend.app.stripe_gateway import LiveStripeGateway

        client = mock.MagicMock()
        client.v1.subscriptions.retrieve.return_value = stripe.StripeObject.construct_from({"id": "sub_x"}, "k")
        LiveStripeGateway("sk_test_x", client=client).retrieve_subscription("sub_x")
        params = client.v1.subscriptions.retrieve.call_args.kwargs["params"]
        self.assertIn("latest_invoice", params["expand"])
        self.assertIn("schedule", params["expand"])

    # --- I2 ---

    def test_invoice_subscription_refuses_existing_card_subscription(self):
        host_id = self.signup()
        self.subscribe("organisation")
        body = {"hostId": host_id, "plan": "organisation", "daysUntilDue": 30}
        r = self.client.post("/api/admin/invoice-subscription", headers=ADMIN, json=body)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["detail"], {"code": "existing_subscription", "subscriptionId": "sub_1",
                                              "planId": "organisation", "status": "active"})
        self.assertEqual(self.gw.invoice_subscriptions, [])
        self.assertEqual(self.gw.cancel_calls, [])

        self.mail.reset_mock()
        r = self.client.post("/api/admin/invoice-subscription", headers=ADMIN,
                             json={**body, "replaceExisting": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.gw.cancel_calls, [("sub_1", True)])
        row = accounts.subscriptions[host_id]
        self.assertEqual((row.stripe_subscription_id, row.plan_id, row.status),
                         ("sub_inv_1", "organisation", "active"))
        self.assertEqual(len(self.ops_mails()), 1)
        self.assertIn("sub_1", self.ops_mails()[0].args[2])
        # Stripe's deletion event for the old subscription leaves the new one alone.
        self.gw.subscriptions["sub_1"]["status"] = "canceled"
        old = self.gw.subscriptions["sub_1"]
        self.assertEqual(self.post_event(event("customer.subscription.deleted", old)).status_code, 200)
        self.assertEqual((row.stripe_subscription_id, row.status), ("sub_inv_1", "active"))
        self.assertEqual(self.gw.cancel_calls, [("sub_1", True)])
        # Running it again would stack a second invoice subscription: refused.
        r = self.client.post("/api/admin/invoice-subscription", headers=ADMIN, json=body)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(len(self.gw.invoice_subscriptions), 1)

    def test_set_partner_refuses_live_card_subscription(self):
        host_id = self.signup()
        self.subscribe("pro")
        body = {"hostId": host_id, "minutesPerMonth": 6000, "byok": False}
        r = self.client.post("/api/admin/partner", headers=ADMIN, json=body)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["detail"]["subscriptionId"], "sub_1")
        self.assertEqual(accounts.subscriptions[host_id].plan_id, "pro")
        self.assertIsNone(accounts.get(host_id).custom_allowance_minutes)

        r = self.client.post("/api/admin/partner", headers=ADMIN, json={**body, "replaceExisting": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.gw.cancel_calls, [("sub_1", True)])
        row = accounts.subscriptions[host_id]
        self.assertEqual((row.plan_id, row.status, row.stripe_subscription_id), ("partner", "active", None))
        self.assertEqual(self.me()["planId"], "partner")
        # The old subscription's deletion event does not touch the manual Partner row.
        self.gw.subscriptions["sub_1"]["status"] = "canceled"
        self.assertEqual(self.post_event(event("customer.subscription.deleted",
                                               self.gw.subscriptions["sub_1"])).status_code, 200)
        self.assertEqual((row.plan_id, row.status), ("partner", "active"))

    def test_failed_replacement_alerts_ops_and_says_so(self):
        host_id = self.signup()
        self.subscribe("pro")
        self.mail.reset_mock()
        body = {"hostId": host_id, "plan": "organisation", "daysUntilDue": 30, "replaceExisting": True}
        with mock.patch.object(self.gw, "create_invoice_subscription",
                               side_effect=RuntimeError("stripe down")):
            r = self.client.post("/api/admin/invoice-subscription", headers=ADMIN, json=body)
        self.assertEqual(r.status_code, 502, r.text)
        detail = r.json()["detail"]
        self.assertEqual(detail["code"], "replacement_failed")
        self.assertIn("no subscription", detail["message"])
        self.assertEqual(self.gw.cancel_calls, [("sub_1", True)])
        subjects = [c.args[1] for c in self.ops_mails()]
        self.assertIn("Murmi: replacement failed — customer has no subscription", subjects)
        self.assertEqual(accounts.subscriptions[host_id].status, "canceled")

    def test_failed_partner_replacement_alerts_ops(self):
        host_id = self.signup()
        self.subscribe("pro")
        self.mail.reset_mock()
        body = {"hostId": host_id, "minutesPerMonth": 6000, "byok": False, "replaceExisting": True}
        with mock.patch.object(billing, "_persist_sub", mock.AsyncMock(side_effect=[None, RuntimeError("db")])):
            r = self.client.post("/api/admin/partner", headers=ADMIN, json=body)
        self.assertEqual(r.status_code, 502, r.text)
        self.assertEqual(r.json()["detail"]["code"], "replacement_failed")
        subjects = [c.args[1] for c in self.ops_mails()]
        self.assertIn("Murmi: replacement failed — customer has no subscription", subjects)

    def test_failed_create_without_replace_is_plain_provider_error(self):
        host_id = self.signup()
        self.mail.reset_mock()
        with mock.patch.object(self.gw, "create_invoice_subscription",
                               side_effect=RuntimeError("stripe down")):
            r = self.client.post("/api/admin/invoice-subscription", headers=ADMIN,
                                 json={"hostId": host_id, "plan": "organisation", "daysUntilDue": 30})
        self.assertEqual(r.status_code, 502)
        self.assertEqual(r.json()["detail"]["code"], "payment_provider_error")
        self.assertEqual(self.ops_mails(), [])

    def test_partner_invoice_path(self):
        host_id = self.signup()
        r = self.client.post("/api/admin/partner", headers=ADMIN,
                             json={"hostId": host_id, "minutesPerMonth": 6000, "byok": True})
        self.assertEqual(r.status_code, 200, r.text)
        # The runbook's order: Partner plan first, then invoice billing for it.
        r = self.client.post("/api/admin/invoice-subscription", headers=ADMIN,
                             json={"hostId": host_id, "plan": "partner", "daysUntilDue": 30})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["subscriptionId"], "sub_inv_1")
        self.assertEqual(self.gw.invoice_subscriptions[0]["price_id"], "price_murmi_organisation_monthly")
        self.assertEqual(self.gw.invoice_subscriptions[0]["metadata"]["plan"], "partner")
        self.assertEqual(self.gw.cancel_calls, [])
        row = accounts.subscriptions[host_id]
        self.assertEqual((row.plan_id, row.status, row.stripe_subscription_id),
                         ("partner", "active", "sub_inv_1"))
        self.assertEqual(accounts.get(host_id).custom_allowance_minutes, 6000)
        me = self.me()
        self.assertEqual(me["planId"], "partner")
        self.assertEqual(me["minutesLeft"] - me["trialMinutesLeft"], 6000)
        # Adjusting the allowance of an invoice-billed Partner is not a conflict.
        r = self.client.post("/api/admin/partner", headers=ADMIN,
                             json={"hostId": host_id, "minutesPerMonth": 8000, "byok": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((row.plan_id, row.stripe_subscription_id), ("partner", "sub_inv_1"))
        # A renewal resets the Partner allowance (roll_partner_periods skips Stripe rows).
        accounts.apply_debit(host_id, subscription=8000 * 60)
        self.advance_period("sub_inv_1")
        asyncio.run(billing.resync(host_id))
        self.assertEqual((row.plan_id, row.seconds_used), ("partner", 0))
        # A second invoice subscription for the same Partner is refused.
        r = self.client.post("/api/admin/invoice-subscription", headers=ADMIN,
                             json={"hostId": host_id, "plan": "partner", "daysUntilDue": 30})
        self.assertEqual(r.status_code, 409)

        # A fresh host billed as Partner gets the Organisation allowance by default.
        other = TestClient(app, base_url=HTTPS_CLIENT)
        other_id = self.signup("two@example.com", client=other)
        r = self.client.post("/api/admin/invoice-subscription", headers=ADMIN,
                             json={"hostId": other_id, "plan": "partner", "daysUntilDue": 14})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(accounts.subscriptions[other_id].plan_id, "partner")
        self.assertEqual(accounts.get(other_id).custom_allowance_minutes, 3000)

    def test_manual_partner_is_not_overwritten_by_checkout(self):
        host_id = self.signup()
        r = self.client.post("/api/admin/partner", headers=ADMIN,
                             json={"hostId": host_id, "minutesPerMonth": 6000, "byok": False})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(billing.has_open_subscription(host_id))
        r = self.checkout("pro")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["detail"]["code"], "existing_subscription")
        # A Checkout subscription that still lands (opened before) is cancelled as a duplicate.
        row = accounts.subscriptions[host_id]
        stray = make_sub("sub_stray", f"cus_{host_id}", "murmi_pro_monthly")
        self.gw.subscriptions["sub_stray"] = stray
        asyncio.run(billing.apply_stripe_state(host_id, stray, datetime.now(timezone.utc)))
        self.assertEqual((row.plan_id, row.stripe_subscription_id), ("partner", None))
        self.assertEqual(self.gw.cancel_calls, [("sub_stray", True)])
        # Event Pass checkout stays available.
        self.assertEqual(self.checkout("event_pass").status_code, 200)


if __name__ == "__main__":
    unittest.main()
