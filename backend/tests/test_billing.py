import os

os.environ["POSTGRES_HOST"] = ""
os.environ["HOST_AUTH_SECRET"] = "test-secret"

import asyncio
import unittest
from datetime import timedelta
from unittest import mock

from fastapi.testclient import TestClient

from backend.app import mailer
from backend.app.accounts import Subscription, accounts
from backend.app.entitlements import set_account_state_provider
from backend.app.main import app, sessions
from backend.app.plans import pcm16_seconds


def _recv_type(ws, wanted, limit=12):
    last = None
    for _ in range(limit):
        last = ws.receive_json()
        if last.get("type") == wanted:
            return last
    raise AssertionError(last)


class PlanLimitTests(unittest.TestCase):
    def test_one_second_of_pcm16(self):
        pcm = b"\x00\x00" * 24000
        self.assertEqual(pcm16_seconds(pcm), 1.0)


class HostPlanHttpTests(unittest.TestCase):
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

    def _host(self, plan_id="free", email="host@example.com"):
        response = self.client.post(
            "/api/auth/signup",
            json={"email": email, "password": "password123", "turnstileToken": "t"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        host_id = response.json()["hostId"]
        token = asyncio.run(accounts.issue_token(host_id, "verify"))
        asyncio.run(accounts.verify_email(token))
        if plan_id != "free":
            now = accounts.clock()
            asyncio.run(accounts.save_subscription(Subscription(
                host_id=host_id, plan_id=plan_id, status="active",
                period_start=now, period_end=now + timedelta(days=30),
                stripe_subscription_id=f"sub_{host_id}",
            )))
        created = self.client.post("/api/sessions", json={"topic": "Housing"})
        self.assertEqual(created.status_code, 200, created.text)
        return created.json()["sessionId"]

    def test_joiner_does_not_need_a_host_cookie(self):
        session_id = self._host()
        anon = TestClient(app)
        missing = anon.post("/api/sessions", json={"topic": "Nope"})
        self.assertEqual(missing.status_code, 401)
        self.assertEqual(missing.json()["detail"]["code"], "auth_required")
        found = anon.get(f"/api/sessions/{session_id}")
        self.assertEqual(found.status_code, 200)
        with anon.websocket_connect(f"/ws/{session_id}") as ws:
            ws.send_json({
                "type": "join",
                "name": "Ada",
                "wantsHost": True,
                "clientId": "ada-client",
            })
            joined = _recv_type(ws, "joined")
        self.assertFalse(joined["isHost"])

    def test_participants_are_never_capped(self):
        session_id = self._host("free", "nocap-host@example.com")
        session = sessions.get(session_id)
        for index in range(200):
            session.participant_names[f"p{index}"] = f"Person {index}"
        with self.client.websocket_connect(f"/ws/{session_id}") as ws:
            ws.send_json({
                "type": "join",
                "name": "Still Welcome",
                "wantsHost": False,
                "clientId": "extra",
            })
            message = _recv_type(ws, "joined")
        self.assertEqual(message["type"], "joined")

    def test_billing_owner_gets_plan_status_with_account_payload(self):
        session_id = self._host("free", "owner@example.com")
        with self.client.websocket_connect(f"/ws/{session_id}") as ws:
            ws.send_json({
                "type": "join",
                "name": "Host",
                "wantsHost": True,
                "clientId": "owner-client",
            })
            status = _recv_type(ws, "plan_status")
        self.assertTrue(status["billingOwner"])
        self.assertEqual(status["planId"], "free")
        self.assertEqual(status["trialMinutesLeft"], 30)
        self.assertNotIn("tokensUsed", status)

    def test_common_ground_is_available_on_free(self):
        session_id = self._host("free", "cg-free@example.com")
        with self.client.websocket_connect(f"/ws/{session_id}") as ws:
            ws.send_json({
                "type": "join",
                "name": "Host",
                "wantsHost": True,
                "clientId": "free-owner",
            })
            _recv_type(ws, "joined")
            ws.send_json({"type": "get_common_ground", "mode": "policy"})
            allowed = _recv_type(ws, "common_ground_error")
        self.assertEqual(allowed["code"], "cgNeedsVotes")

    def test_custom_cg_instructions_locked_on_free_open_on_community(self):
        from datetime import datetime, timezone

        from backend.app.entitlements import session_entitlements

        now = datetime.now(timezone.utc)
        free_id = self._host("free", "ci-free@example.com")
        self.assertFalse(session_entitlements(sessions.get(free_id), now).features.custom_cg_instructions)
        self.client = TestClient(app)
        paid_id = self._host("community", "ci-comm@example.com")
        self.assertTrue(session_entitlements(sessions.get(paid_id), now).features.custom_cg_instructions)

    def test_billing_off_allows_every_feature(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace

        from backend.app.entitlements import session_entitlements

        with mock.patch.dict(os.environ, {"BILLING_MODE": "off"}):
            ent = session_entitlements(SimpleNamespace(owner_host_id=None), datetime.now(timezone.utc))
            self.assertTrue(ent.features.custom_cg_instructions)

if __name__ == "__main__":
    unittest.main()
