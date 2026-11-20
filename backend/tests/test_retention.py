import os

os.environ["POSTGRES_HOST"] = ""
os.environ["HOST_AUTH_SECRET"] = "test-secret"

import asyncio
import time
import unittest
from datetime import timedelta
from unittest import mock

from fastapi.testclient import TestClient

from backend.app import mailer
from backend.app.accounts import EventPass, Subscription, accounts
from backend.app.db import NEVER_EXPIRES_SECONDS
from backend.app.entitlements import set_account_state_provider
from backend.app.main import app, db, sessions
from backend.app.routes_billing import apply_retention_upgrade

HOUR = 3600
DAY = 86400


class RetentionBase(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"BILLING_MODE": "on", "TURNSTILE_SECRET_KEY": ""})
        env.start()
        self.addCleanup(env.stop)
        sender = mock.patch.object(mailer, "send_mail", mock.AsyncMock())
        sender.start()
        self.addCleanup(sender.stop)
        accounts.reset()
        self.addCleanup(accounts.reset)
        set_account_state_provider(accounts.state)
        sessions.sessions.clear()
        self.addCleanup(sessions.sessions.clear)
        self.client = TestClient(app)

    def _signup(self, plan_id="free", email="owner@example.com", client=None):
        client = client or self.client
        response = client.post(
            "/api/auth/signup",
            json={"email": email, "password": "password123", "turnstileToken": "t"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        host_id = response.json()["hostId"]
        token = asyncio.run(accounts.issue_token(host_id, "verify"))
        asyncio.run(accounts.verify_email(token))
        self._set_plan(host_id, plan_id)
        return host_id

    def _set_plan(self, host_id, plan_id, status="active"):
        if plan_id == "free":
            accounts.subscriptions.pop(host_id, None)
            return
        now = accounts.clock()
        asyncio.run(accounts.save_subscription(Subscription(
            host_id=host_id, plan_id=plan_id, status=status,
            period_start=now - timedelta(days=1), period_end=now + timedelta(days=29),
            stripe_subscription_id=f"sub_{host_id}",
        )))

    def _create(self, **body):
        response = self.client.post("/api/sessions", json={"topic": "T", **body})
        self.assertEqual(response.status_code, 200, response.text)
        return sessions.get(response.json()["sessionId"])


class RetentionOnCreateTests(RetentionBase):
    def test_free_session_expires_in_48h(self):
        self._signup("free")
        s = self._create()
        self.assertAlmostEqual(s.expires_at - s.created_at, 48 * HOUR, delta=5)

    def test_community_session_expires_in_90d(self):
        self._signup("community")
        s = self._create()
        self.assertAlmostEqual(s.expires_at - s.created_at, 90 * DAY, delta=5)

    def test_pro_session_never_expires(self):
        self._signup("pro")
        s = self._create()
        self.assertGreaterEqual(s.expires_at - s.created_at, NEVER_EXPIRES_SECONDS - 5)

    def test_pass_session_unlimited(self):
        host_id = self._signup("free")
        now = accounts.clock()
        asyncio.run(accounts.save_event_pass(EventPass(
            id="pass1", host_id=host_id, stripe_payment_intent_id="pi_1",
            purchased_at=now, expires_at=now + timedelta(days=30), seconds_total=180 * 60,
        )))
        s = self._create(usePassId="pass1")
        self.assertGreaterEqual(s.expires_at - s.created_at, NEVER_EXPIRES_SECONDS - 5)

    def test_billing_off_keeps_session_ttl_behaviour(self):
        with mock.patch.dict(os.environ, {"BILLING_MODE": "off"}):
            response = self.client.post("/api/sessions", json={"topic": "T"})
            self.assertEqual(response.status_code, 200)
            s = sessions.get(response.json()["sessionId"])
            self.assertIsNone(s.expires_at)


class RetentionLifecycleTests(RetentionBase):
    def test_upgrade_extends_existing_sessions(self):
        host_id = self._signup("free")
        s = self._create()
        before = s.expires_at
        self._set_plan(host_id, "community")
        db_mock = mock.AsyncMock(return_value=3)
        with mock.patch.object(db, "enabled", True), \
                mock.patch.object(db, "extend_owner_sessions", db_mock):
            asyncio.run(apply_retention_upgrade(host_id))
        db_mock.assert_awaited_once_with(host_id, 90)
        self.assertAlmostEqual(s.expires_at - s.created_at, 90 * DAY, delta=5)
        self.assertGreater(s.expires_at, before)
        self._set_plan(host_id, "pro")
        asyncio.run(apply_retention_upgrade(host_id))
        self.assertGreaterEqual(s.expires_at - s.created_at, NEVER_EXPIRES_SECONDS - 5)

    def test_other_owners_sessions_untouched_by_upgrade(self):
        host_id = self._signup("free")
        mine = self._create()
        other_client = TestClient(app)
        self._signup("free", "other@example.com", client=other_client)
        response = other_client.post("/api/sessions", json={"topic": "T"})
        theirs = sessions.get(response.json()["sessionId"])
        theirs_before = theirs.expires_at
        self._set_plan(host_id, "pro")
        asyncio.run(apply_retention_upgrade(host_id))
        self.assertEqual(theirs.expires_at, theirs_before)
        self.assertGreater(mine.expires_at, theirs_before)

    def test_lapse_does_not_shorten_or_purge(self):
        host_id = self._signup("community")
        s = self._create()
        # a 60-day-old Community session
        s.created_at -= 60 * DAY
        s.expires_at = s.created_at + 90 * DAY
        before = s.expires_at
        # account becomes free (cancelled)
        accounts.subscriptions[host_id].status = "canceled"
        db_mock = mock.AsyncMock(return_value=0)
        with mock.patch.object(db, "enabled", True), \
                mock.patch.object(db, "extend_owner_sessions", db_mock):
            asyncio.run(apply_retention_upgrade(host_id))
        self.assertEqual(s.expires_at, before)
        self.assertGreater(s.expires_at, time.time())
        asyncio.run(db.purge_expired())
        self.assertIn(s.id, sessions.sessions)
        self.assertEqual(s.expires_at, before)

    def test_billing_off_upgrade_hook_is_noop(self):
        with mock.patch.dict(os.environ, {"BILLING_MODE": "off"}):
            self.assertEqual(asyncio.run(apply_retention_upgrade("nobody")), 0)


class ArchiveRouteTests(RetentionBase):
    def test_archive_requires_plan_feature_and_owner(self):
        self._signup("organisation")
        s = self._create()
        fake = mock.AsyncMock()
        with mock.patch.object(db, "enabled", True), \
                mock.patch.object(db, "archive_session", fake), \
                mock.patch.object(db, "unarchive_session", fake):
            ok = self.client.post(f"/api/account/sessions/{s.id}/archive", json={"archived": True})
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertTrue(s.archived)
            fake.assert_awaited_with(s.id)
            back = self.client.post(f"/api/account/sessions/{s.id}/archive", json={"archived": False})
            self.assertEqual(back.status_code, 200)
            self.assertFalse(s.archived)
        stranger = TestClient(app)
        self._signup("organisation", "stranger@example.com", client=stranger)
        denied = stranger.post(f"/api/account/sessions/{s.id}/archive", json={"archived": True})
        self.assertEqual(denied.status_code, 404)
        anon = TestClient(app).post(f"/api/account/sessions/{s.id}/archive", json={"archived": True})
        self.assertEqual(anon.status_code, 401)

    def test_archive_locked_on_community(self):
        self._signup("community")
        s = self._create()
        response = self.client.post(f"/api/account/sessions/{s.id}/archive", json={"archived": True})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"]["code"], "feature_locked")
        self.assertFalse(s.archived)


if __name__ == "__main__":
    unittest.main()
