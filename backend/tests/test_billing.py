import os

os.environ["POSTGRES_HOST"] = ""
os.environ["HOST_AUTH_SECRET"] = "test-secret"

import unittest
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from backend.app.billing import BillingError, HostDirectory
from backend.app.main import app, directory, sessions
from backend.app.plans import (
    CIRCLE,
    COMMONS,
    TRIAL,
    audio_tokens_for_seconds,
    pcm16_seconds,
    room_has_capacity,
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

    def test_trial_period_ends_before_tokens(self):
        hosts = HostDirectory()
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        host = hosts.signup("trial@example.com", "password123", now=start)
        hosts.activate(host.id, "trial", now=start)
        later = start + timedelta(days=14)
        self.assertEqual(hosts.access_block(host.id, now=later), "period_ended")
        self.assertLess(hosts.subscription(host.id).tokens_used, TRIAL.token_limit)

    def test_trial_tokens_end_inside_14_days(self):
        hosts = HostDirectory()
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        host = hosts.signup("tokens@example.com", "password123", now=start)
        hosts.activate(host.id, "trial", now=start)
        hosts.consume_tokens(host.id, TRIAL.token_limit, "ABC123", "llm", now=start)
        inside = start + timedelta(days=3)
        self.assertEqual(hosts.access_block(host.id, now=inside), "tokens_exhausted")

    def test_circle_month_and_token_limits(self):
        hosts = HostDirectory()
        start = datetime(2026, 3, 1, tzinfo=timezone.utc)
        host = hosts.signup("circle@example.com", "password123", now=start)
        hosts.activate(host.id, "circle", now=start)
        self.assertIsNone(hosts.access_block(host.id, now=start + timedelta(days=29)))
        self.assertEqual(
            hosts.access_block(host.id, now=start + timedelta(days=30)),
            "period_ended",
        )
        hosts.activate(host.id, "circle", now=start)
        hosts.consume_tokens(host.id, CIRCLE.token_limit, "ABC123", "audio", now=start)
        self.assertEqual(
            hosts.access_block(host.id, now=start + timedelta(days=2)),
            "tokens_exhausted",
        )

    def test_trial_can_be_activated_only_once(self):
        hosts = HostDirectory()
        host = hosts.signup("once@example.com", "password123")
        hosts.activate(host.id, "trial")
        with self.assertRaises(BillingError) as raised:
            hosts.activate(host.id, "trial")
        self.assertEqual(raised.exception.code, "trial_used")
        hosts.activate(host.id, "commons")
        self.assertEqual(hosts.subscription(host.id).plan_id, "commons")
        self.assertEqual(hosts.subscription(host.id).tokens_limit, COMMONS.token_limit)

    def test_room_cap_math(self):
        self.assertFalse(room_has_capacity(12, returning=False, max_participants=12))
        self.assertTrue(room_has_capacity(12, returning=True, max_participants=12))
        self.assertTrue(room_has_capacity(11, returning=False, max_participants=12))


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

    def _host(self, plan_id="trial", email="host@example.com"):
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

    def test_circle_rejects_one_past_the_cap(self):
        self.assertEqual(CIRCLE.max_participants, 40)
        self.assertEqual(CIRCLE.max_hosts, 1)
        session_id = self._host("circle", "circle-host@example.com")
        session = sessions.get(session_id)
        for index in range(CIRCLE.max_participants):
            session.participant_names[f"p{index}"] = f"Person {index}"
        with self.client.websocket_connect(f"/ws/{session_id}") as ws:
            ws.send_json({
                "type": "join",
                "name": "Extra",
                "wantsHost": False,
                "clientId": "extra-client",
            })
            message = ws.receive_json()
        self.assertEqual(message["type"], "room_full")

    def test_commons_still_accepts_someone_after_forty_people(self):
        self.assertIsNone(COMMONS.max_participants)
        self.assertEqual(COMMONS.max_hosts, 5)
        session_id = self._host("commons", "commons-host@example.com")
        session = sessions.get(session_id)
        for index in range(40):
            session.participant_names[f"p{index}"] = f"Person {index}"
        with self.client.websocket_connect(f"/ws/{session_id}") as ws:
            ws.send_json({
                "type": "join",
                "name": "Still Welcome",
                "wantsHost": False,
                "clientId": "commons-extra",
            })
            message = _recv_type(ws, "joined")
        self.assertEqual(message["type"], "joined")

    def test_common_ground_is_commons_and_trial_only(self):
        circle_id = self._host("circle", "cg-circle@example.com")
        with self.client.websocket_connect(f"/ws/{circle_id}") as ws:
            ws.send_json({
                "type": "join",
                "name": "Host",
                "wantsHost": True,
                "clientId": "circle-owner",
            })
            _recv_type(ws, "joined")
            ws.send_json({"type": "get_common_ground", "mode": "policy"})
            limited = _recv_type(ws, "plan_limit")
        self.assertEqual(limited["code"], "feature_locked")
        self.assertEqual(limited["feature"], "common_ground")

        directory.reset()
        sessions.sessions.clear()
        trial_id = self._host("trial", "cg-trial@example.com")
        with self.client.websocket_connect(f"/ws/{trial_id}") as ws:
            ws.send_json({
                "type": "join",
                "name": "Host",
                "wantsHost": True,
                "clientId": "trial-owner",
            })
            _recv_type(ws, "joined")
            ws.send_json({"type": "get_common_ground", "mode": "policy"})
            allowed = _recv_type(ws, "common_ground_error")
        self.assertEqual(allowed["code"], "cgNeedsVotes")

    def test_signup_route_rejects_a_second_trial(self):
        self._signup("second@example.com")
        first = self.client.post("/api/billing/activate", json={"planId": "trial"})
        self.assertEqual(first.status_code, 200)
        second = self.client.post("/api/billing/activate", json={"planId": "trial"})
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.json()["detail"]["code"], "trial_used")


if __name__ == "__main__":
    unittest.main()
