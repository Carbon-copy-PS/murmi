import os

os.environ["POSTGRES_HOST"] = ""
os.environ["HOST_AUTH_SECRET"] = "test-secret"

import asyncio
import re
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from fastapi.testclient import TestClient

from backend.app import accounts as accounts_mod
from backend.app import billing
from backend.app import mailer
from backend.app.accounts import (
    AccountDirectory,
    AccountError,
    Subscription,
    accounts,
    canonical_email,
)
from backend.app.main import app, sessions, startup_safety_checks


PASSWORD = "password123"
ME_KEYS = {
    "authenticated", "hostId", "email", "emailVerified", "billingMode", "planId", "planName",
    "subscriptionStatus", "cancelAtPeriodEnd", "pendingPlanId", "periodEnd", "billingInterval", "pastDue",
    "pastDueDaysLeft", "minutesLeft", "allowanceMinutes", "minutesUsed", "trialMinutesLeft", "passMinutesLeft",
    "graceMinutesLeft", "aiAllowed", "blockReason", "features", "retentionDays",
    "maxConcurrentStreams", "maxCohosts", "nonprofitStatus", "passes",
}


class FakeGateway:
    """Stands in for Stripe in every test here, so /me's background resync never reaches
    the network (the live gateway would be built from STRIPE_SECRET_KEY in .env)."""

    def __init__(self):
        self.cancelled = []
        self.subscriptions = {}
        self.retrieved = []

    def add_subscription(self, sub_id, lookup_key, host_id, start, end, status="active"):
        self.subscriptions[sub_id] = {
            "id": sub_id, "object": "subscription", "customer": None, "status": status,
            "cancel_at_period_end": False, "cancel_at": None, "schedule": None,
            "metadata": {"host_id": host_id},
            "items": {"data": [{
                "id": f"si_{sub_id}",
                "current_period_start": int(start.timestamp()),
                "current_period_end": int(end.timestamp()),
                "price": {"id": f"price_{lookup_key}", "lookup_key": lookup_key},
            }]},
        }

    def retrieve_subscription(self, sub_id):
        self.retrieved.append(sub_id)
        if sub_id not in self.subscriptions:
            raise LookupError(sub_id)
        return dict(self.subscriptions[sub_id])

    def cancel_subscription(self, sub_id, prorate=False):
        self.cancelled.append(sub_id)
        if sub_id in self.subscriptions:
            self.subscriptions[sub_id]["status"] = "canceled"


class FakeDb:
    """In-memory stand-in for the Postgres adapter (dict per table)."""

    def __init__(self):
        self.enabled = True
        self.hosts = {}
        self.subscriptions = {}
        self.passes = {}
        self.tokens = {}

    async def save_host(self, host):
        self.hosts[host.id] = dict(vars(host))

    async def save_subscription(self, sub):
        self.subscriptions[sub.host_id] = dict(vars(sub))

    async def save_event_pass(self, p):
        self.passes[p.id] = dict(vars(p))

    async def insert_auth_token(self, token_hash, host_id, purpose, expires_at):
        self.tokens[token_hash] = {
            "token_hash": token_hash, "host_id": host_id, "purpose": purpose,
            "expires_at": expires_at, "used_at": None,
        }

    async def mark_auth_tokens_used(self, token_hashes, used_at):
        for h in token_hashes:
            if h in self.tokens and self.tokens[h]["used_at"] is None:
                self.tokens[h]["used_at"] = used_at

    async def load_accounts(self):
        return {
            "hosts": list(self.hosts.values()),
            "subscriptions": list(self.subscriptions.values()),
            "passes": list(self.passes.values()),
            "tokens": list(self.tokens.values()),
        }


def _run(coro):
    return asyncio.run(coro)


class AccountTestBase(unittest.TestCase):
    billing_mode = "on"

    def setUp(self):
        env = mock.patch.dict(os.environ, {
            "BILLING_MODE": self.billing_mode,
            "TURNSTILE_SECRET_KEY": "",
            "PUBLIC_BASE_URL": "http://localhost:5173",
            "SMTP_HOST": "",
            "HOST_AUTH_SECRET": "test-secret",
        })
        env.start()
        self.addCleanup(env.stop)
        self.outbox = []

        async def fake_send(to, subject, text):
            self.outbox.append({"to": to, "subject": subject, "text": text})

        sender = mock.patch.object(mailer, "send_mail", fake_send)
        sender.start()
        self.addCleanup(sender.stop)
        accounts.reset()
        self.addCleanup(accounts.reset)
        self.gateway = FakeGateway()
        previous = (billing._gateway, accounts.gateway)
        billing.set_gateway(self.gateway)

        def restore_gateway():
            billing._gateway, accounts.gateway = previous

        self.addCleanup(restore_gateway)
        sessions.sessions.clear()
        self.addCleanup(sessions.sessions.clear)
        self.client = TestClient(app)

    def signup(self, email="host@example.com", password=PASSWORD, client=None, expect=200):
        client = client or self.client
        response = client.post(
            "/api/auth/signup",
            json={"email": email, "password": password, "turnstileToken": "tok"},
        )
        self.assertEqual(response.status_code, expect, response.text)
        return response

    def last_token(self, path):
        self.assertTrue(self.outbox, "no mail sent")
        match = re.search(rf"{re.escape(path)}\?token=([A-Za-z0-9_\-]+)", self.outbox[-1]["text"])
        self.assertIsNotNone(match, self.outbox[-1]["text"])
        return match.group(1)

    def verify(self, client=None):
        client = client or self.client
        token = self.last_token("/verify")
        response = client.post("/api/auth/verify", json={"token": token})
        self.assertEqual(response.status_code, 200, response.text)
        return response


class SignupAndVerificationTests(AccountTestBase):
    def test_signup_sends_verification_and_session_create_requires_verified(self):
        body = self.signup().json()
        self.assertTrue(body["authenticated"])
        self.assertFalse(body["emailVerified"])
        self.assertEqual(len(self.outbox), 1)
        self.assertEqual(self.outbox[0]["to"], "host@example.com")
        self.assertIn("http://localhost:5173/verify?token=", self.outbox[0]["text"])

        blocked = self.client.post("/api/sessions", json={"topic": "Housing"})
        self.assertEqual(blocked.status_code, 403, blocked.text)
        self.assertEqual(blocked.json()["detail"]["code"], "email_unverified")

        self.verify()
        created = self.client.post("/api/sessions", json={"topic": "Housing"})
        self.assertEqual(created.status_code, 200, created.text)
        session = sessions.get(created.json()["sessionId"])
        self.assertEqual(session.owner_host_id, body["hostId"])

    def test_session_create_without_cookie_needs_auth_when_billing_on(self):
        response = self.client.post("/api/sessions", json={"topic": "Housing"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"]["code"], "auth_required")

    def test_me_payload_shape(self):
        self.signup()
        self.verify()
        me = self.client.get("/api/auth/me").json()
        self.assertEqual(set(me), ME_KEYS)
        self.assertEqual(me["billingMode"], "on")
        self.assertEqual(me["planId"], "free")
        self.assertEqual(me["planName"], "Free")
        self.assertTrue(me["emailVerified"])
        self.assertEqual(me["trialMinutesLeft"], 30)
        self.assertEqual(me["minutesLeft"], 30)
        self.assertEqual(me["passMinutesLeft"], 0)
        self.assertEqual(me["graceMinutesLeft"], 20)
        self.assertTrue(me["aiAllowed"])
        self.assertIsNone(me["blockReason"])
        self.assertIsNone(me["subscriptionStatus"])
        self.assertEqual(me["passes"], [])
        self.assertIn("customCgInstructions", me["features"])
        self.assertEqual(me["retentionDays"], 2)
        self.assertEqual(me["nonprofitStatus"], "none")

    def test_unauthenticated_me(self):
        self.assertEqual(
            self.client.get("/api/auth/me").json(),
            {"authenticated": False, "billingMode": "on"},
        )

    def test_turnstile_failure_rejected(self):
        with mock.patch.dict(os.environ, {"TURNSTILE_SECRET_KEY": "secret"}), \
                mock.patch.object(accounts_mod, "verify_turnstile", mock.AsyncMock(return_value=False)):
            response = self.signup(expect=400)
        self.assertEqual(response.json()["detail"]["code"], "captcha_failed")
        self.assertEqual(self.outbox, [])

    def test_verify_turnstile_is_open_without_secret(self):
        self.assertTrue(_run(accounts_mod.verify_turnstile(None, None)))
        with mock.patch.dict(os.environ, {"TURNSTILE_SECRET_KEY": "secret"}):
            self.assertFalse(_run(accounts_mod.verify_turnstile("", "1.2.3.4")))

    def test_plus_alias_gets_no_second_trial(self):
        self.signup("a@gmail.com")
        self.verify()
        other = TestClient(app)
        self.signup("a+1@gmail.com", client=other)
        self.verify(client=other)
        me = other.get("/api/auth/me").json()
        self.assertEqual(me["email"], "a+1@gmail.com")
        self.assertEqual(me["trialMinutesLeft"], 0)

    def test_unverified_alias_does_not_reduce_original_trial(self):
        squatter = TestClient(app)
        self.signup("b+squat@gmail.com", client=squatter)
        self.assertEqual(squatter.get("/api/auth/me").json()["trialMinutesLeft"], 30)
        self.outbox.clear()
        self.signup("b@gmail.com")
        self.verify()
        self.assertEqual(self.client.get("/api/auth/me").json()["trialMinutesLeft"], 30)

    def test_weak_password_and_duplicate_email(self):
        response = self.signup(password="short", expect=400)
        self.assertEqual(response.json()["detail"]["code"], "weak_password")
        self.signup("dup@example.com")
        response = self.signup("DUP@example.com", client=TestClient(app), expect=409)
        self.assertEqual(response.json()["detail"]["code"], "email_taken")

    def test_signup_limit_env_override(self):
        with mock.patch.dict(os.environ, {"SIGNUPS_PER_IP_PER_DAY": "2"}):
            self.signup("o1@example.com", client=TestClient(app))
            self.signup("o2@example.com", client=TestClient(app))
            response = self.signup("o3@example.com", client=TestClient(app), expect=429)
            self.assertEqual(response.json()["detail"]["code"], "signup_throttled")
        for bad in ("0", "-3", "lots"):
            with mock.patch.dict(os.environ, {"SIGNUPS_PER_IP_PER_DAY": bad}):
                self.assertEqual(accounts_mod.signups_per_ip_per_day(), 5)

    def test_ip_signup_throttle(self):
        with mock.patch.dict(os.environ, {"SIGNUPS_PER_IP_PER_DAY": ""}):
            for index in range(5):
                self.signup(f"user{index}@example.com", client=TestClient(app))
            response = self.signup("user5@example.com", client=TestClient(app), expect=429)
        self.assertEqual(response.json()["detail"]["code"], "signup_throttled")
        host = next(iter(accounts.hosts.values()))
        self.assertNotIn("testclient", host.signup_ip_hash or "")
        self.assertEqual(len(host.signup_ip_hash), 64)

    def test_ip_throttle_window_is_24_hours(self):
        start = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
        accounts.clock = lambda: start
        for index in range(5):
            self.signup(f"w{index}@example.com", client=TestClient(app))
        accounts.clock = lambda: start + timedelta(hours=24, minutes=1)
        self.signup("w5@example.com", client=TestClient(app))

    def test_resend_verification_is_limited(self):
        self.signup()
        for _ in range(3):
            response = self.client.post("/api/auth/resend-verification")
            self.assertEqual(response.status_code, 200, response.text)
        response = self.client.post("/api/auth/resend-verification")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["detail"]["code"], "too_many_requests")
        self.assertEqual(len(self.outbox), 4)

    def test_verify_rejects_garbage_and_reset_tokens(self):
        self.signup()
        response = self.client.post("/api/auth/verify", json={"token": "nope"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"]["code"], "invalid_token")
        self.client.post("/api/auth/forgot", json={"email": "host@example.com"})
        reset_token = self.last_token("/reset")
        response = self.client.post("/api/auth/verify", json={"token": reset_token})
        self.assertEqual(response.status_code, 400)

    def test_verify_token_expires_after_48_hours(self):
        start = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
        accounts.clock = lambda: start
        self.signup()
        token = self.last_token("/verify")
        accounts.clock = lambda: start + timedelta(hours=48, seconds=1)
        response = self.client.post("/api/auth/verify", json={"token": token})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"]["code"], "token_expired")


class LoginTests(AccountTestBase):
    def test_login_logout(self):
        self.signup()
        other = TestClient(app)
        bad = other.post("/api/auth/login", json={"email": "host@example.com", "password": "wrong-pass"})
        self.assertEqual(bad.status_code, 401)
        self.assertEqual(bad.json()["detail"]["code"], "invalid_credentials")
        ok = other.post("/api/auth/login", json={"email": "HOST@example.com", "password": PASSWORD})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(set(ok.json()), ME_KEYS)
        other.post("/api/auth/logout")
        self.assertFalse(other.get("/api/auth/me").json()["authenticated"])

    def test_login_throttled_after_10_failures(self):
        self.signup()
        other = TestClient(app)
        for _ in range(10):
            response = other.post("/api/auth/login", json={"email": "host@example.com", "password": "wrong-pass"})
            self.assertEqual(response.status_code, 401)
        response = other.post("/api/auth/login", json={"email": "host@example.com", "password": PASSWORD})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["detail"]["code"], "too_many_attempts")

    def test_unknown_email_failures_look_the_same(self):
        response = self.client.post("/api/auth/login", json={"email": "ghost@example.com", "password": PASSWORD})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"]["code"], "invalid_credentials")


class PasswordResetTests(AccountTestBase):
    def test_forgot_password_does_not_enumerate(self):
        response = self.client.post("/api/auth/forgot", json={"email": "nobody@example.com"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.outbox, [])
        self.signup()
        self.outbox.clear()
        known = self.client.post("/api/auth/forgot", json={"email": "host@example.com"})
        self.assertEqual(known.status_code, 200)
        self.assertEqual(known.json(), response.json())
        self.assertEqual(len(self.outbox), 1)
        self.assertIn("/reset?token=", self.outbox[0]["text"])

    def test_reset_token_single_use_and_expires(self):
        start = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
        accounts.clock = lambda: start
        self.signup()
        self.client.post("/api/auth/forgot", json={"email": "host@example.com"})
        token = self.last_token("/reset")
        weak = self.client.post("/api/auth/reset", json={"token": token, "password": "short"})
        self.assertEqual(weak.status_code, 400)
        self.assertEqual(weak.json()["detail"]["code"], "weak_password")
        first = self.client.post("/api/auth/reset", json={"token": token, "password": "new-password-1"})
        self.assertEqual(first.status_code, 200, first.text)
        again = self.client.post("/api/auth/reset", json={"token": token, "password": "new-password-2"})
        self.assertEqual(again.status_code, 400)
        self.assertEqual(again.json()["detail"]["code"], "invalid_token")
        login = TestClient(app).post("/api/auth/login", json={"email": "host@example.com", "password": "new-password-1"})
        self.assertEqual(login.status_code, 200)

        self.client.post("/api/auth/forgot", json={"email": "host@example.com"})
        late = self.last_token("/reset")
        accounts.clock = lambda: start + timedelta(hours=1, seconds=1)
        expired = self.client.post("/api/auth/reset", json={"token": late, "password": "new-password-3"})
        self.assertEqual(expired.status_code, 400)
        self.assertEqual(expired.json()["detail"]["code"], "token_expired")

    def test_reset_signs_out_old_cookies(self):
        start = datetime.now(timezone.utc)
        old = TestClient(app)
        self.signup(client=old)
        self.assertTrue(old.get("/api/auth/me").json()["authenticated"])
        accounts.clock = lambda: start + timedelta(seconds=5)
        self.client.post("/api/auth/forgot", json={"email": "host@example.com"})
        token = self.last_token("/reset")
        with mock.patch.object(accounts_mod.time, "time", return_value=start.timestamp() + 5):
            response = self.client.post("/api/auth/reset", json={"token": token, "password": "new-password-1"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(old.get("/api/auth/me").json()["authenticated"])


    def test_cookie_issued_in_same_instant_as_reset_is_rejected(self):
        fixed = datetime(2026, 11, 20, 12, 0, 0, 123456, tzinfo=timezone.utc)
        accounts.clock = lambda: fixed
        with mock.patch.object(accounts_mod.time, "time", return_value=fixed.timestamp()):
            old = TestClient(app)
            self.signup(client=old)
            self.assertTrue(old.get("/api/auth/me").json()["authenticated"])
            self.client.post("/api/auth/forgot", json={"email": "host@example.com"})
            token = self.last_token("/reset")
            response = self.client.post("/api/auth/reset", json={"token": token, "password": "new-password-1"})
            self.assertEqual(response.status_code, 200)
            self.assertFalse(old.get("/api/auth/me").json()["authenticated"])
            self.assertTrue(self.client.get("/api/auth/me").json()["authenticated"])

    def test_reset_marks_email_verified(self):
        self.signup()
        self.assertFalse(self.client.get("/api/auth/me").json()["emailVerified"])
        self.client.post("/api/auth/forgot", json={"email": "host@example.com"})
        token = self.last_token("/reset")
        response = self.client.post("/api/auth/reset", json={"token": token, "password": "new-password-1"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["emailVerified"])
        self.assertEqual(response.json()["trialMinutesLeft"], 30)


class DeletionTests(AccountTestBase):
    def test_delete_account_cancels_subscription(self):
        gateway = self.gateway
        host_id = self.signup().json()["hostId"]
        self.verify()
        now = accounts.clock()
        gateway.add_subscription("sub_123", "murmi_pro_monthly", host_id, now, now + timedelta(days=30))
        _run(accounts.save_subscription(Subscription(
            host_id=host_id, plan_id="pro", status="active",
            period_start=now, period_end=now + timedelta(days=30),
            stripe_subscription_id="sub_123",
        )))
        self.assertEqual(self.client.get("/api/auth/me").json()["planId"], "pro")
        created = self.client.post("/api/sessions", json={"topic": "Kept"})
        session_id = created.json()["sessionId"]

        response = self.client.delete("/api/account")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(gateway.retrieved, ["sub_123"])  # /me resync went to the fake
        self.assertEqual(gateway.cancelled, ["sub_123"])
        self.assertFalse(self.client.get("/api/auth/me").json()["authenticated"])
        host = accounts.hosts[host_id]
        self.assertIsNotNone(host.deleted_at)
        self.assertNotIn("host@example.com", host.email)
        self.assertNotIn("host@example.com", host.canonical_email or "")
        self.assertIsNotNone(sessions.get(session_id))
        login = TestClient(app).post("/api/auth/login", json={"email": "host@example.com", "password": PASSWORD})
        self.assertEqual(login.status_code, 401)

        again = TestClient(app)
        self.signup(client=again)
        self.verify(client=again)
        self.assertEqual(again.get("/api/auth/me").json()["trialMinutesLeft"], 0)

    def test_delete_requires_login(self):
        response = self.client.delete("/api/account")
        self.assertEqual(response.status_code, 401)


class BillingOffTests(AccountTestBase):
    billing_mode = "off"

    def test_billing_off_needs_no_account(self):
        response = self.client.post("/api/sessions", json={"topic": "Open"})
        self.assertEqual(response.status_code, 200, response.text)
        session = sessions.get(response.json()["sessionId"])
        self.assertIsNone(session.owner_host_id)
        self.assertEqual(self.client.get("/api/auth/me").json()["billingMode"], "off")


class CanonicalEmailTests(unittest.TestCase):
    def test_canonical_email(self):
        self.assertEqual(canonical_email("A.B+x@Gmail.com"), "ab@gmail.com")
        self.assertEqual(canonical_email("a.b+x@googlemail.com"), "ab@gmail.com")
        self.assertEqual(canonical_email("First.Last+news@Example.org"), "first.last@example.org")
        self.assertEqual(canonical_email(" x@y.ch "), "x@y.ch")


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {
            "BILLING_MODE": "on", "TURNSTILE_SECRET_KEY": "", "HOST_AUTH_SECRET": "test-secret",
        })
        env.start()
        self.addCleanup(env.stop)
        sender = mock.patch.object(mailer, "send_mail", mock.AsyncMock())
        sender.start()
        self.addCleanup(sender.stop)

    def test_write_through_and_restore(self):
        fake = FakeDb()
        first = AccountDirectory(db=fake)
        host = _run(first.signup("p@example.com", PASSWORD, turnstile_token=None, ip="1.2.3.4"))
        token = _run(first.issue_token(host.id, "verify"))
        self.assertEqual(fake.hosts[host.id]["email"], "p@example.com")
        self.assertNotIn(token, fake.tokens)  # only the sha256 is stored

        second = AccountDirectory(db=fake)
        _run(second.restore())
        self.assertEqual(second.hosts[host.id].email, "p@example.com")
        verified = _run(second.verify_email(token))
        self.assertTrue(verified.email_verified_at)
        self.assertIsNotNone(fake.hosts[host.id]["email_verified_at"])
        self.assertIsNotNone(fake.tokens[accounts_mod.hash_token(token)]["used_at"])
        with self.assertRaises(AccountError) as raised:
            _run(second.verify_email(token))
        self.assertEqual(raised.exception.code, "invalid_token")

    def test_restore_ignores_v1_free_rows_and_unpaid_monthly_rows(self):
        fake = FakeDb()
        first = AccountDirectory(db=fake)
        host = _run(first.signup("v1@example.com", PASSWORD, turnstile_token=None, ip="1.2.3.4"))
        now = datetime.now(timezone.utc)
        base = {
            "host_id": host.id, "status": "active", "period_start": now,
            "period_end": now + timedelta(days=30), "stripe_subscription_id": None,
            "cancel_at_period_end": False, "seconds_used": 0, "grace_seconds_used": 0,
            "past_due_since": None, "pending_plan_id": None,
        }
        for plan_id in ("free", "pro"):
            fake.subscriptions[host.id] = {**base, "plan_id": plan_id}
            second = AccountDirectory(db=fake)
            _run(second.restore())
            self.assertIsNone(second.subscription(host.id))
            self.assertEqual(second.state(host.id, now).plan_id, "free")
        fake.subscriptions[host.id] = {**base, "plan_id": "pro", "stripe_subscription_id": "sub_9"}
        third = AccountDirectory(db=fake)
        _run(third.restore())
        self.assertEqual(third.state(host.id, now).plan_id, "pro")


PROD_ENV = {
    "BILLING_MODE": "on", "HOST_AUTH_SECRET": "a-long-random-secret",
    "PUBLIC_BASE_URL": "https://murmi.example", "SMTP_HOST": "smtp.example",
    "TURNSTILE_SECRET_KEY": "turnstile-secret", "STRIPE_WEBHOOK_SECRET": "whsec_x",
    "STRIPE_SECRET_KEY": "sk_test_x", "BILLING_ALLOW_INSECURE_DEV": "", "TURNSTILE_OPTIONAL": "",
}


class StartupChecksTests(unittest.TestCase):
    def setUp(self):
        # Hermetic: .env may set MURMI_LOCAL_DEV=1 (local dev) and admin settings.
        env = mock.patch.dict(os.environ, {"MURMI_LOCAL_DEV": "", "ADMIN_EMAIL": "", "ADMIN_TOKEN": ""})
        env.start()
        self.addCleanup(env.stop)

    def test_billing_on_requires_postgres(self):
        with mock.patch.dict(os.environ, {"BILLING_MODE": "on", "WEB_CONCURRENCY": "1", "MURMI_LOCAL_DEV": "1"}):
            with self.assertRaises(RuntimeError) as raised:
                startup_safety_checks(db_enabled=False)
            self.assertEqual(str(raised.exception), "BILLING_MODE=on requires Postgres")
            startup_safety_checks(db_enabled=True)
        with mock.patch.dict(os.environ, {"BILLING_MODE": "off"}):
            startup_safety_checks(db_enabled=False)

    def test_default_secret_refused_only_on_https(self):
        for secret in ("change-me", ""):
            with mock.patch.dict(os.environ, {
                "BILLING_MODE": "off", "HOST_AUTH_SECRET": secret,
                "PUBLIC_BASE_URL": "https://murmi.example",
            }):
                with self.assertRaises(RuntimeError):
                    startup_safety_checks(db_enabled=False)
            with mock.patch.dict(os.environ, {
                "BILLING_MODE": "off", "HOST_AUTH_SECRET": secret,
                "PUBLIC_BASE_URL": "http://localhost:5173",
            }):
                startup_safety_checks(db_enabled=False)

    def test_billing_on_default_secret_refused_on_public_http(self):
        for secret in ("change-me", ""):
            with mock.patch.dict(os.environ, {
                "BILLING_MODE": "on", "HOST_AUTH_SECRET": secret,
                "PUBLIC_BASE_URL": "http://murmi.example",
            }):
                with self.assertRaises(RuntimeError):
                    startup_safety_checks(db_enabled=True)

    def test_billing_on_default_secret_allowed_locally_with_warning(self):
        import contextlib
        import io

        for url in (None, "", "http://localhost:5173", "http://127.0.0.1:8000"):
            env = {"BILLING_MODE": "on", "HOST_AUTH_SECRET": "change-me", "MURMI_LOCAL_DEV": "1"}
            if url is not None:
                env["PUBLIC_BASE_URL"] = url
            with mock.patch.dict(os.environ, env):
                if url is None:
                    os.environ.pop("PUBLIC_BASE_URL", None)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    startup_safety_checks(db_enabled=True)
                self.assertIn("HOST_AUTH_SECRET", out.getvalue())

    def test_billing_on_real_secret_starts(self):
        with mock.patch.dict(os.environ, PROD_ENV):
            startup_safety_checks(db_enabled=True)

    def test_billing_on_public_host_refuses_each_missing_secret(self):
        for name, value in (("TURNSTILE_SECRET_KEY", ""), ("STRIPE_WEBHOOK_SECRET", ""),
                            ("SMTP_HOST", ""), ("HOST_AUTH_SECRET", "change-me"),
                            ("HOST_AUTH_SECRET", "murmi-dev-host-secret"), ("HOST_AUTH_SECRET", "")):
            with mock.patch.dict(os.environ, {**PROD_ENV, name: value}):
                with self.assertRaises(RuntimeError) as raised:
                    startup_safety_checks(db_enabled=True)
                self.assertIn(name, str(raised.exception))

    def test_turnstile_optional_allows_public_start_without_captcha(self):
        import contextlib
        import io

        env = {**PROD_ENV, "TURNSTILE_SECRET_KEY": "", "TURNSTILE_OPTIONAL": "1"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            startup_safety_checks(db_enabled=True)
        self.assertIn("TURNSTILE_OPTIONAL=1", out.getvalue())
        # The opt-out covers the bot check only: other missing secrets still refuse.
        with mock.patch.dict(os.environ, {**env, "SMTP_HOST": ""}):
            with self.assertRaises(RuntimeError) as raised:
                startup_safety_checks(db_enabled=True)
            self.assertIn("SMTP_HOST", str(raised.exception))
        for off in ("", "0", "no"):
            with mock.patch.dict(os.environ, {**env, "TURNSTILE_OPTIONAL": off}):
                with self.assertRaises(RuntimeError):
                    startup_safety_checks(db_enabled=True)

    def test_live_stripe_key_without_public_base_url_refused(self):
        # The effective host decides, not PUBLIC_BASE_URL being empty: a live key is public.
        env = {**PROD_ENV, "PUBLIC_BASE_URL": "", "STRIPE_SECRET_KEY": "sk_live_x"}
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(RuntimeError) as raised:
                startup_safety_checks(db_enabled=True)
            self.assertIn("PUBLIC_BASE_URL", str(raised.exception))
        with mock.patch.dict(os.environ, {**env, "PUBLIC_BASE_URL": "http://localhost:5173",
                                          "TURNSTILE_SECRET_KEY": ""}):
            with self.assertRaises(RuntimeError):
                startup_safety_checks(db_enabled=True)  # sk_live_ + localhost: still public

    def test_local_dev_with_billing_on_starts_with_warnings(self):
        """Like the dev .env: BILLING_MODE=on, test key, no PUBLIC_BASE_URL, no Turnstile,
        no SMTP, no HOST_AUTH_SECRET."""
        import contextlib
        import io

        for url in (None, "http://localhost:5173", "http://app.localhost:5173", "http://[::1]:8000"):
            env = {"BILLING_MODE": "on", "STRIPE_SECRET_KEY": "sk_test_x", "HOST_AUTH_SECRET": "",
                   "TURNSTILE_SECRET_KEY": "", "SMTP_HOST": "", "STRIPE_WEBHOOK_SECRET": "",
                   "MURMI_LOCAL_DEV": "1"}  # the dev .env sets it: no PUBLIC_BASE_URL needs it
            if url is not None:
                env["PUBLIC_BASE_URL"] = url
            with mock.patch.dict(os.environ, env):
                if url is None:
                    os.environ.pop("PUBLIC_BASE_URL", None)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    startup_safety_checks(db_enabled=True)
                for name in ("TURNSTILE_SECRET_KEY", "SMTP_HOST", "STRIPE_WEBHOOK_SECRET", "HOST_AUTH_SECRET"):
                    self.assertIn(name, out.getvalue())

    def test_insecure_dev_hatch_waives_all_but_auth_secret_and_live_key(self):
        import contextlib
        import io

        env = {**PROD_ENV, "PUBLIC_BASE_URL": "https://staging.murmi.example",
               "TURNSTILE_SECRET_KEY": "", "SMTP_HOST": "", "BILLING_ALLOW_INSECURE_DEV": "1"}
        with mock.patch.dict(os.environ, env):
            with contextlib.redirect_stdout(io.StringIO()):
                startup_safety_checks(db_enabled=True)
        with mock.patch.dict(os.environ, {**env, "HOST_AUTH_SECRET": "change-me"}):
            with self.assertRaises(RuntimeError):
                startup_safety_checks(db_enabled=True)
        with mock.patch.dict(os.environ, {**env, "STRIPE_SECRET_KEY": "sk_live_x"}):
            with self.assertRaises(RuntimeError):
                startup_safety_checks(db_enabled=True)

    def test_multiple_workers_refused(self):
        with mock.patch.dict(os.environ, {"BILLING_MODE": "off", "WEB_CONCURRENCY": "2"}):
            with self.assertRaises(RuntimeError):
                startup_safety_checks(db_enabled=False)


if __name__ == "__main__":
    unittest.main()


class VerificationSwitchTests(AccountTestBase):
    def off(self):
        patch = mock.patch.dict(os.environ, {"EMAIL_VERIFICATION_REQUIRED": "false"})
        patch.start()
        self.addCleanup(patch.stop)

    def test_switch_values(self):
        for value, required in (("", True), ("true", True), ("1", True), ("false", False),
                                ("0", False), ("off", False), ("No", False)):
            with mock.patch.dict(os.environ, {"EMAIL_VERIFICATION_REQUIRED": value}):
                self.assertEqual(accounts_mod.email_verification_required(), required, value)

    def test_signup_is_verified_with_trial_and_no_mail_when_off(self):
        self.off()
        data = self.signup("fresh@example.com").json()
        self.assertTrue(data["emailVerified"])
        self.assertEqual(data["trialMinutesLeft"], 30)
        self.assertEqual(self.outbox, [])

    def test_alias_still_gets_no_second_trial_when_off(self):
        self.off()
        self.signup("b@gmail.com")
        alias = self.signup("b+x@gmail.com", client=TestClient(app)).json()
        self.assertTrue(alias["emailVerified"])
        self.assertEqual(alias["trialMinutesLeft"], 0)

    def test_stuck_unverified_account_is_confirmed_at_next_me(self):
        response = self.signup("stuck@example.com")
        self.assertFalse(response.json()["emailVerified"])
        self.off()
        me = self.client.get("/api/auth/me").json()
        self.assertTrue(me["emailVerified"])
        self.assertEqual(me["trialMinutesLeft"], 30)
