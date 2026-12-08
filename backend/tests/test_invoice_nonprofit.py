"""#111: an invoice subscription for an approved nonprofit gets the same coupon as Checkout."""

import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import stripe

from backend.app.accounts import accounts
from backend.tests.test_stripe_billing import ADMIN, StripeBillingBase

YEAR = timedelta(days=365)


class InvoiceNonprofitCouponTests(StripeBillingBase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"ADMIN_TOKEN": "admin-secret"})
        env.start()
        self.addCleanup(env.stop)

    def invoice(self, host_id, plan="organisation"):
        return self.client.post("/api/admin/invoice-subscription", headers=ADMIN,
                                json={"hostId": host_id, "plan": plan, "daysUntilDue": 30})

    def test_approved_nonprofit_invoice_subscription_gets_the_coupon(self):
        host_id = self.signup()
        host = accounts.get(host_id)
        host.nonprofit_status = "approved"
        host.nonprofit_until = datetime.now(timezone.utc) + YEAR
        r = self.invoice(host_id)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.gw.invoice_subscriptions[0]["coupon"], "murmi_nonprofit_50")

    def test_no_coupon_without_a_current_approval(self):
        for i, (status, until) in enumerate((
            (None, None),
            ("pending", None),
            ("approved", datetime.now(timezone.utc) - timedelta(days=1)),
        )):
            host_id = self.signup(f"o{i}@example.com")
            host = accounts.get(host_id)
            host.nonprofit_status, host.nonprofit_until = status, until
            self.assertEqual(self.invoice(host_id).status_code, 200)
            self.assertIsNone(self.gw.invoice_subscriptions[-1]["coupon"], status)

    def test_live_gateway_sends_the_discount(self):
        from backend.app.stripe_gateway import LiveStripeGateway

        client = mock.MagicMock()
        client.v1.subscriptions.create.return_value = stripe.StripeObject.construct_from(
            {"id": "sub_x", "items": {"data": []}}, "k")
        gw = LiveStripeGateway("sk_test_x", client=client)
        gw.create_invoice_subscription("cus_1", "price_1", 30, {"host_id": "h1"}, coupon="murmi_nonprofit_50")
        params = client.v1.subscriptions.create.call_args.kwargs["params"]
        self.assertEqual(params["discounts"], [{"coupon": "murmi_nonprofit_50"}])
        gw.create_invoice_subscription("cus_1", "price_1", 30, {"host_id": "h1"})
        self.assertNotIn("discounts", client.v1.subscriptions.create.call_args.kwargs["params"])


if __name__ == "__main__":
    unittest.main()
