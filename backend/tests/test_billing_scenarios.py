"""End-to-end billing scenarios (brief Phase 5): TestClient + FakeStripeGateway + a frozen clock.

Each test walks one organiser story across the HTTP API, the Stripe webhook/confirm paths and
the live websocket, reusing the fixtures of test_stripe_billing and test_billing_ws.
"""
import os

os.environ["POSTGRES_HOST"] = ""
os.environ["HOST_AUTH_SECRET"] = "test-secret"

import asyncio
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from fastapi.testclient import TestClient

# PUBLIC_BASE_URL is a public https host here, so the host cookie is Secure (as in
# production): the client must speak https for the cookie to come back.
HTTPS_CLIENT = "https://testserver"

from backend.app import main as main_mod
from backend.app.accounts import accounts
from backend.app.entitlements import FREE_TRIAL_SECONDS
from backend.app.main import app, sessions
from backend.app.metering import ledger, synthesis_limiter
from backend.tests import test_billing_ws as bw
from backend.tests import test_stripe_billing as sb

FROZEN = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
BILLING_KEYS = {
    "planId", "planName", "allowanceMinutes", "minutesLeft", "minutesUsed", "billingOwner",
    "graceSecondsLeft", "pastDue", "subscriptionStatus", "priceChf",
}


class ScenarioBase(sb.StripeBillingBase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {
            "GRACE_BUFFER_MINUTES": "0.05",  # 3 s of grace keeps frames small
            "ACCOUNT_DAILY_MINUTES_CAP": "100000",
            "DAILY_AI_SPEND_ALERT_CHF": "100000",
            "DAILY_AI_SPEND_HARD_LIMIT_CHF": "100000",
            "OPS_ALERT_EMAIL": "",
            "SIGNUPS_PER_IP_PER_DAY": "",  # .env may raise it; the scenarios need the default 5
        })
        env.start()
        self.addCleanup(env.stop)
        synthesis_limiter.reset()
        self.addCleanup(synthesis_limiter.reset)
        self.addCleanup(ledger.reset)
        main_mod.recording_streams.clear()
        self.addCleanup(main_mod.recording_streams.clear)
        self.bridge = bw.FakeBridge()
        patch = mock.patch.object(
            main_mod, "get_realtime_session", mock.AsyncMock(return_value=self.bridge)
        )
        patch.start()
        self.addCleanup(patch.stop)

    # --- helpers ---

    def new_session(self, client=None, topic="Housing"):
        r = (client or self.client).post("/api/sessions", json={"topic": topic})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["sessionId"]

    def join(self, client, session_id, name, client_id, wants_host):
        # The test client does not attach Secure cookies to a wss:// URL; a browser does.
        cookie = client.cookies.get("murmi_host")
        headers = {"cookie": f"murmi_host={cookie}"} if cookie else {}
        ws = client.websocket_connect(f"/ws/{session_id}", headers=headers)
        ws.__enter__()
        self.addCleanup(self._close, ws)
        ws.send_json({"type": "join", "name": name, "wantsHost": wants_host, "clientId": client_id})
        joined = bw._recv_until(ws, bw._type("joined"))[-1]
        return ws, joined

    @staticmethod
    def _close(ws):
        try:
            ws.__exit__(None, None, None)
        except Exception:
            pass  # already closed by the test

    def start_recording(self, ws):
        ws.send_json({"type": "set_recording", "recording": True})
        return bw._recv_until(ws, bw._type("recording_started"))

    def send_second(self, ws):
        """One second of audio, then a ping barrier; returns what the owner received."""
        ws.send_json({"type": "audio_frame", "audio": bw.ONE_SECOND_FRAME})
        return bw._drain(ws)

    def record_until_paused(self, ws, limit=10):
        seen = []
        for _ in range(limit):
            batch = self.send_second(ws)
            seen.extend(batch)
            if any(m.get("type") == "plan_limit" and m.get("code") == "ai_paused" for m in batch):
                return seen
        raise AssertionError([m.get("type") for m in seen])

    def sub_event(self, etype="customer.subscription.updated", sub_id="sub_1"):
        return self.post_event(sb.event(etype, self.gw.subscriptions[sub_id]))


class TrialAbuseScenario(ScenarioBase):
    def test_trial_abuse_alias_ip_and_resignup(self):
        accounts.clock = lambda: FROZEN
        clients = []
        for email in ("abuser@gmail.com", "abuser+1@gmail.com", "a.buser+2@gmail.com"):
            c = TestClient(app, base_url=HTTPS_CLIENT)
            self.signup(email, client=c)
            clients.append(c)
        # Verified in the order signed up: only the first alias to verify gets the trial.
        for c in clients:
            token = asyncio.run(accounts.issue_token(self.me(c)["hostId"], "verify"))
            asyncio.run(accounts.verify_email(token))
        left = [self.me(c)["trialMinutesLeft"] for c in clients]
        self.assertEqual(sorted(left), [0, 0, 30])
        self.assertEqual(sum(left), 30)

        # Two more sign-ups from this IP are fine, the 6th inside 24 h is throttled.
        self.signup("other1@example.com", client=TestClient(app, base_url=HTTPS_CLIENT))
        self.signup("other2@example.com", client=TestClient(app, base_url=HTTPS_CLIENT))
        r = TestClient(app, base_url=HTTPS_CLIENT).post(
            "/api/auth/signup",
            json={"email": "other3@example.com", "password": "password123", "turnstileToken": "t"},
        )
        self.assertEqual(r.status_code, 429, r.text)
        self.assertEqual(r.json()["detail"]["code"], "signup_throttled")

        # Delete the account that holds the trial, then re-sign up with the same address.
        winner = next(c for c, minutes in zip(clients, left) if minutes == 30)
        email = self.me(winner)["email"]
        self.assertEqual(winner.delete("/api/account").status_code, 200)
        accounts.clock = lambda: FROZEN + timedelta(hours=25)  # past the IP window
        again = TestClient(app, base_url=HTTPS_CLIENT)
        self.signup(email, client=again)
        token = asyncio.run(accounts.issue_token(self.me(again)["hostId"], "verify"))
        asyncio.run(accounts.verify_email(token))
        self.assertEqual(self.me(again)["trialMinutesLeft"], 0)


class UpgradeMidSessionScenario(ScenarioBase):
    def test_upgrade_mid_live_session_no_interrupt(self):
        host_id = self.signup()
        self.subscribe("community")
        sid = self.new_session()
        owner, _ = self.join(self.client, sid, "Owner", "owner-client", True)
        self.start_recording(owner)
        self.send_second(owner)
        stream_id = main_mod.recording_streams[sid][1]
        used_before = accounts.subscriptions[host_id].seconds_used
        self.assertEqual(len(self.bridge.frames), 1)

        sub = self.gw.subscriptions["sub_1"]
        sub["items"]["data"][0]["price"] = {"id": "price_murmi_pro_monthly",
                                            "lookup_key": "murmi_pro_monthly"}
        self.assertEqual(self.sub_event().status_code, 200)

        self.assertEqual(self.me()["planId"], "pro")
        self.assertTrue(sessions.get(sid).recording)
        self.assertTrue(ledger.has_stream(stream_id))
        self.assertEqual(main_mod.recording_streams[sid][1], stream_id)
        messages = self.send_second(owner)
        self.assertNotIn("recording_stopped", [m.get("type") for m in messages])
        self.assertNotIn("plan_limit", [m.get("type") for m in messages])
        self.assertEqual(len(self.bridge.frames), 2)
        row = accounts.subscriptions[host_id]
        self.assertEqual(row.plan_id, "pro")
        self.assertGreater(row.seconds_used, used_before)  # same period, same counters


class CancelScenario(ScenarioBase):
    def test_cancel_at_period_end_keeps_access_then_free(self):
        host_id = self.signup()
        start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=20)
        end = start + timedelta(days=30)
        self.subscribe("community", start=start, end=end)
        sid = self.new_session()
        created = sessions.get(sid)
        retention = created.expires_at
        sessions.add_custom_statement(sid, "Build more housing")

        self.gw.subscriptions["sub_1"]["cancel_at_period_end"] = True
        self.assertEqual(self.sub_event().status_code, 200)
        me = self.me()
        self.assertEqual((me["planId"], me["subscriptionStatus"]), ("community", "active"))
        self.assertTrue(me["cancelAtPeriodEnd"])
        self.assertTrue(me["aiAllowed"])
        owner, _ = self.join(self.client, sid, "Owner", "owner-client", True)
        self.start_recording(owner)  # still allowed until the period ends
        owner.send_json({"type": "set_recording", "recording": False})
        bw._recv_until(owner, bw._type("recording_stopped"))

        # Period end: Stripe deletes the subscription.
        self.gw.subscriptions["sub_1"]["status"] = "canceled"
        self.assertEqual(self.sub_event("customer.subscription.deleted").status_code, 200)
        me = self.me()
        self.assertEqual(me["planId"], "free")
        self.assertEqual(me["subscriptionStatus"], "canceled")
        # Nothing is deleted and retention is never shortened.
        self.assertIs(sessions.get(sid), created)
        self.assertGreaterEqual(created.expires_at, retention)
        self.assertEqual(len(created.statements), 1)
        self.assertIsNotNone(accounts.get(host_id))


class FailedPaymentScenario(ScenarioBase):
    def test_failed_payment_7_day_grace_then_free_no_data_loss(self):
        host_id = self.signup()
        self.subscribe("community")
        sid = self.new_session()
        session = sessions.get(sid)
        retention = session.expires_at
        sessions.add_custom_statement(sid, "Build more housing")
        statements_before = len(session.statements)

        self.gw.subscriptions["sub_1"]["status"] = "past_due"
        invoice = {
            "id": "in_fail", "object": "invoice", "customer": f"cus_{host_id}",
            "billing_reason": "subscription_cycle",
            "parent": {"type": "subscription_details",
                       "subscription_details": {"subscription": "sub_1"}},
        }
        self.assertEqual(self.post_event(sb.event("invoice.payment_failed", invoice)).status_code, 200)
        since = accounts.subscriptions[host_id].past_due_since
        self.assertIsNotNone(since)

        accounts.clock = lambda: since + timedelta(days=6, hours=23)
        me = self.me()
        self.assertEqual((me["planId"], me["pastDue"]), ("community", True))
        self.assertEqual(me["pastDueDaysLeft"], 1)

        accounts.clock = lambda: since + timedelta(days=7, hours=1)
        me = self.me()
        self.assertEqual(me["planId"], "free")
        self.assertFalse(me["pastDue"])
        self.assertGreaterEqual(self.mail.await_count, 1)

        # Free rules: no data loss, retention untouched, voting still works.
        self.assertIs(sessions.get(sid), session)
        self.assertEqual(session.expires_at, retention)
        self.assertEqual(len(session.statements), statements_before)
        asyncio.run(sb.billing.run_dunning(since + timedelta(days=7, hours=1)))
        self.assertIs(sessions.get(sid), session)

        # Paying the invoice restores the plan.
        self.gw.subscriptions["sub_1"]["status"] = "active"
        self.assertEqual(self.post_event(sb.event("invoice.paid", invoice)).status_code, 200)
        accounts.clock = lambda: datetime.now(timezone.utc)
        me = self.me()
        self.assertEqual((me["planId"], me["pastDue"]), ("community", False))
        self.assertIsNone(accounts.subscriptions[host_id].past_due_since)


class LimitGraceUpgradeScenario(ScenarioBase):
    def test_limit_grace_pause_then_upgrade_resume(self):
        host_id = self.signup()
        accounts.hosts[host_id].trial_seconds_used = FREE_TRIAL_SECONDS - 2
        sid = self.new_session()
        owner, _ = self.join(self.client, sid, "Owner", "owner-client", True)
        guest, _ = self.join(TestClient(app, base_url=HTTPS_CLIENT), sid, "Pat", "pat-client", False)
        self.start_recording(owner)
        seen = self.record_until_paused(owner)
        states = [m["status"] for m in seen if m.get("type") == "billing_state"]
        self.assertIn("grace", states)
        self.assertEqual(states[-1], "paused")
        self.assertTrue(sessions.get(sid).ai_paused)
        self.assertFalse(sessions.get(sid).recording)
        self.assertEqual(len(self.bridge.frames), 4)  # 2 s trial + 2 s grace

        # Starting again is refused while nothing is left.
        owner.send_json({"type": "set_recording", "recording": True})
        refused = [m for m in bw._drain(owner) if m.get("type") == "plan_limit"]
        self.assertEqual(refused[0]["code"], "allowance_exhausted")
        self.assertEqual(main_mod.recording_streams, {})

        # Upgrade and pay: the confirm endpoint activates, the pause is lifted.
        self.subscribe("community")
        self.assertFalse(sessions.get(sid).ai_paused)
        status = [m for m in bw._drain(owner) if m.get("type") == "plan_status"][-1]
        self.assertFalse(status["aiPaused"])
        self.start_recording(owner)
        self.send_second(owner)
        self.assertTrue(sessions.get(sid).recording)
        self.assertEqual(len(self.bridge.frames), 5)
        for message in bw._drain(guest):
            self.assertNotIn(message.get("type"), bw.BILLING_TYPES)


class ReturnAfterCheckoutScenario(ScenarioBase):
    def test_return_to_active_session_after_checkout(self):
        host_id = self.signup()
        sid = self.new_session()
        path = f"/session/{sid}"
        owner, _ = self.join(self.client, sid, "Owner", "owner-client", True)
        guest, _ = self.join(TestClient(app, base_url=HTTPS_CLIENT), sid, "Pat", "pat-client", False)
        r = self.checkout("pro", return_to=path)
        self.assertEqual(r.status_code, 200, r.text)
        cs_id = r.json()["id"]
        call = self.gw.checkout_calls[-1]
        self.assertTrue(call["success_url"].startswith(f"{sb.BASE}{path}?checkout=success&cs="))
        self.assertTrue(call["cancel_url"].startswith(f"{sb.BASE}{path}?checkout=cancel"))

        # The owner leaves for Stripe; the room stays open for the others.
        self._close(owner)
        self.gw.pay_subscription(cs_id, "sub_1", "murmi_pro_monthly")
        r = self.client.post("/api/billing/confirm", json={"cs": cs_id})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["planId"], "pro")

        # Back on the success URL: the same browser rejoins as host with the new plan.
        again, joined = self.join(self.client, sid, "Owner", "owner-client-2", True)
        self.assertTrue(joined["isHost"])
        status = next(m for m in bw._drain(again) if m.get("type") == "plan_status")
        self.assertTrue(status["billingOwner"])
        self.assertEqual(status["allowanceMinutes"], 720)
        self.start_recording(again)
        self.assertEqual(accounts.subscriptions[host_id].plan_id, "pro")


class ParticipantsScenario(ScenarioBase):
    def test_participants_never_see_billing_end_to_end(self):
        host_id = self.signup()
        self.subscribe("community")
        accounts.hosts[host_id].trial_seconds_used = FREE_TRIAL_SECONDS
        accounts.apply_debit(host_id, subscription=COMMUNITY_SECONDS - 2)
        sid = self.new_session()
        statement = sessions.add_custom_statement(sid, "Build more housing")
        owner, _ = self.join(self.client, sid, "Owner", "owner-client", True)
        anon = TestClient(app, base_url=HTTPS_CLIENT)
        guest, joined = self.join(anon, sid, "Pat", "pat-client", False)
        self.assertFalse(joined["isHost"])
        received = [joined]

        self.start_recording(owner)
        self.record_until_paused(owner)
        guest.send_json({"type": "vote", "statementId": statement.id, "vote": "agree"})
        received += bw._recv_until(guest, bw._type("vote_updated"))
        # Upgrade while the guest is connected (plan change and resume).
        sub = self.gw.subscriptions["sub_1"]
        sub["items"]["data"][0]["price"] = {"id": "price_murmi_pro_monthly",
                                            "lookup_key": "murmi_pro_monthly"}
        self.assertEqual(self.sub_event().status_code, 200)
        received += bw._drain(guest, limit=100)

        for message in received:
            self.assertNotIn(message.get("type"), bw.BILLING_TYPES)
            self.assertFalse(BILLING_KEYS & set(message), message.get("type"))
            raw = json.dumps(message).lower()
            for word in ("chf", "upgrade", "pricing", "subscription", "allowance", "stripe"):
                self.assertNotIn(word, raw, message.get("type"))
        # The anonymous browser has no account, and billing endpoints are closed to it.
        me = anon.get("/api/auth/me").json()
        self.assertEqual(me, {"authenticated": False, "billingMode": "on"})
        r = anon.post("/api/billing/checkout", json={"plan": "pro", "returnTo": "/"},
                      headers={"Origin": sb.BASE})
        self.assertIn(r.status_code, (401, 403))
        self.assertIn(anon.post("/api/billing/portal", json={}).status_code, (401, 403))


COMMUNITY_SECONDS = bw.COMMUNITY_SECONDS


if __name__ == "__main__":
    unittest.main()
