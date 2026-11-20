import os

os.environ["POSTGRES_HOST"] = ""
os.environ["HOST_AUTH_SECRET"] = "test-secret"

import unittest
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from backend.app.billing import BillingError, HostDirectory
from backend.app.main import app, directory, sessions
from backend.app.plans import (
    audio_tokens_for_seconds,
    pcm16_seconds,
)


def _recv_type(ws, wanted, limit=12):
    last = None
    for _ in range(limit):
        last = ws.receive_json()
        if last.get("type") == wanted:
            return last
    raise AssertionError(last)


class PlanLimitTests(unittest.TestCase):
    def test_audio_minute_is_1200_tokens(self):
        self.assertEqual(audio_tokens_for_seconds(60), 1200)
        pcm = b"\x00\x00" * 24000
        self.assertEqual(pcm16_seconds(pcm), 1.0)

    def test_free_can_be_activated_only_once(self):
        hosts = HostDirectory()
        host = hosts.signup("once@example.com", "password123")
        hosts.activate(host.id, "free")
        with self.assertRaises(BillingError) as raised:
            hosts.activate(host.id, "free")
        self.assertEqual(raised.exception.code, "trial_used")
        hosts.activate(host.id, "pro")
        self.assertEqual(hosts.subscription(host.id).plan_id, "pro")

    def test_old_v1_plan_ids_no_longer_resolve(self):
        hosts = HostDirectory()
        host = hosts.signup("old@example.com", "password123")
        for old in ("trial", "circle", "commons"):
            with self.assertRaises(BillingError) as raised:
                hosts.activate(host.id, old)
            self.assertEqual(raised.exception.code, "unknown_plan")

    def test_limit_is_derived_from_allowance_minutes(self):
        hosts = HostDirectory()
        host = hosts.signup("limit@example.com", "password123")
        sub = hosts.activate(host.id, "free")
        self.assertEqual(sub.tokens_limit, 30 * 1200)
        hosts.consume_audio_seconds(host.id, 30 * 60, "ABC123")
        self.assertEqual(hosts.access_block(host.id), "tokens_exhausted")


class HostPlanHttpTests(unittest.TestCase):
    def setUp(self):
        directory.reset()
        sessions.sessions.clear()
        self.client = TestClient(app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        directory.reset()
        sessions.sessions.clear()

    def _signup(self, email="host@example.com"):
        response = self.client.post(
            "/api/auth/signup",
            json={"email": email, "password": "password123"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _activate(self, plan_id):
        response = self.client.post("/api/billing/activate", json={"planId": plan_id})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _host(self, plan_id="free", email="host@example.com"):
        self._signup(email)
        self._activate(plan_id)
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
        from backend.app.billing import allows_feature

        free_id = self._host("free", "ci-free@example.com")
        self.assertFalse(allows_feature(sessions.get(free_id), "common_ground_instructions"))
        self.assertTrue(allows_feature(sessions.get(free_id), "common_ground"))
        directory.reset()
        sessions.sessions.clear()
        paid_id = self._host("community", "ci-comm@example.com")
        self.assertTrue(allows_feature(sessions.get(paid_id), "common_ground_instructions"))

    def test_signup_route_rejects_a_second_free_activation(self):
        self._signup("second@example.com")
        first = self.client.post("/api/billing/activate", json={"planId": "free"})
        self.assertEqual(first.status_code, 200)
        second = self.client.post("/api/billing/activate", json={"planId": "free"})
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.json()["detail"]["code"], "trial_used")


if __name__ == "__main__":
    unittest.main()
