import os

os.environ["POSTGRES_HOST"] = ""
os.environ["HOST_AUTH_SECRET"] = "test-secret"

import asyncio
import base64
import json
import unittest
from datetime import timedelta
from unittest import mock

from fastapi.testclient import TestClient

from backend.app import mailer
from backend.app import main as main_mod
from backend.app.accounts import Subscription, accounts
from backend.app.entitlements import FREE_TRIAL_SECONDS, set_account_state_provider
from backend.app.main import app, sessions
from backend.app.metering import ledger

BILLING_TYPES = {"plan_status", "plan_usage", "billing_state", "plan_limit"}
COMMUNITY_SECONDS = 180 * 60
ONE_SECOND_FRAME = base64.b64encode(b"\x00\x00" * 24000).decode("ascii")


class FakeBridge:
    def __init__(self):
        self.frames = []

    async def send_audio(self, audio):
        self.frames.append(audio)


def _recv_until(ws, wanted, limit=60):
    seen = []
    for _ in range(limit):
        message = ws.receive_json()
        seen.append(message)
        if wanted(message):
            return seen
    raise AssertionError(f"not found in {[m.get('type') for m in seen]}")


def _type(name):
    return lambda message: message.get("type") == name


def _drain(ws, limit=50):
    """Collect everything queued for this socket (up to `limit`) using a ping barrier."""
    ws.send_json({"type": "ping"})
    seen = _recv_until(ws, _type("pong"), limit=limit)
    return seen[:-1]


class BillingWebsocketTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {
            "BILLING_MODE": "on",
            "TURNSTILE_SECRET_KEY": "",
            "GRACE_BUFFER_MINUTES": "0.05",  # 3 s of grace keeps frames small
            "ACCOUNT_DAILY_MINUTES_CAP": "100000",
            "DAILY_AI_SPEND_ALERT_CHF": "100000",
            "DAILY_AI_SPEND_HARD_LIMIT_CHF": "100000",
            "OPS_ALERT_EMAIL": "",
        })
        env.start()
        self.addCleanup(env.stop)
        sender = mock.patch.object(mailer, "send_mail", mock.AsyncMock())
        sender.start()
        self.addCleanup(sender.stop)
        accounts.reset()
        self.addCleanup(accounts.reset)
        set_account_state_provider(accounts.state)
        ledger.reset()
        self.addCleanup(ledger.reset)
        sessions.sessions.clear()
        self.addCleanup(sessions.sessions.clear)
        main_mod.recording_streams.clear()
        self.addCleanup(main_mod.recording_streams.clear)
        self.bridge = FakeBridge()
        bridge_patch = mock.patch.object(
            main_mod, "get_realtime_session", mock.AsyncMock(return_value=self.bridge)
        )
        bridge_patch.start()
        self.addCleanup(bridge_patch.stop)
        self.client = TestClient(app)

    def _owned_session(self, seconds_left=2, plan_id="community"):
        response = self.client.post(
            "/api/auth/signup",
            json={"email": "owner@example.com", "password": "password123", "turnstileToken": "t"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        host_id = response.json()["hostId"]
        token = asyncio.run(accounts.issue_token(host_id, "verify"))
        asyncio.run(accounts.verify_email(token))
        accounts.hosts[host_id].trial_seconds_used = FREE_TRIAL_SECONDS
        now = accounts.clock()
        if plan_id != "free":
            asyncio.run(accounts.save_subscription(Subscription(
                host_id=host_id, plan_id=plan_id, status="active",
                period_start=now - timedelta(days=1), period_end=now + timedelta(days=29),
                stripe_subscription_id=f"sub_{host_id}",
                seconds_used=COMMUNITY_SECONDS - seconds_left,
            )))
        created = self.client.post("/api/sessions", json={"topic": "Housing"})
        self.assertEqual(created.status_code, 200, created.text)
        return host_id, created.json()["sessionId"]

    def _join(self, client, session_id, name, client_id, wants_host):
        ws = client.websocket_connect(f"/ws/{session_id}")
        ws.__enter__()
        self.addCleanup(lambda: ws.__exit__(None, None, None))
        ws.send_json({"type": "join", "name": name, "wantsHost": wants_host, "clientId": client_id})
        joined = _recv_until(ws, _type("joined"))[-1]
        return ws, joined["participantId"]

    def _record_until_paused(self, owner):
        owner.send_json({"type": "set_recording", "recording": True})
        _recv_until(owner, _type("recording_started"))
        seen = []
        for _ in range(8):
            owner.send_json({"type": "audio_frame", "audio": ONE_SECOND_FRAME})
            owner.send_json({"type": "ping"})
            batch = _recv_until(owner, _type("pong"))
            seen.extend(batch)
            if any(m.get("type") == "plan_limit" and m.get("code") == "ai_paused" for m in batch):
                return seen
        raise AssertionError([m.get("type") for m in seen])

    def test_participant_never_receives_billing_messages(self):
        _host_id, session_id = self._owned_session(seconds_left=2)
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        anon = TestClient(app)
        participant, _ = self._join(anon, session_id, "Pat", "pat-client", False)

        owner_seen = self._record_until_paused(owner)
        states = [m["status"] for m in owner_seen if m.get("type") == "billing_state"]
        self.assertIn("grace", states)
        self.assertEqual(states[-1], "paused")
        grace = next(m for m in owner_seen if m.get("type") == "billing_state" and m["status"] == "grace")
        self.assertIn("graceSecondsLeft", grace)
        self.assertIn("minutesLeft", grace)
        # 2 s of allowance + 2 s of grace were forwarded; the frame that used up the
        # grace buffer paused AI processing and was not forwarded.
        self.assertEqual(len(self.bridge.frames), 4)
        session = sessions.get(session_id)
        self.assertFalse(session.recording)
        self.assertTrue(session.ai_paused)

        messages = _drain(participant, limit=50)
        self.assertIn("recording_stopped", [m.get("type") for m in messages])
        for message in messages:
            self.assertNotIn(message.get("type"), BILLING_TYPES | {"ai_status"})
            raw = json.dumps(message)
            self.assertNotIn("CHF", raw)
            self.assertNotIn("minutes", raw.lower())

    def test_cohost_gets_neutral_ai_status_only(self):
        _host_id, session_id = self._owned_session(seconds_left=2)
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        cohost_client = TestClient(app)
        cohost, cohost_pid = self._join(cohost_client, session_id, "Co", "co-client", True)
        owner.send_json({"type": "set_host", "participantId": cohost_pid, "host": True})
        _recv_until(cohost, lambda m: m.get("type") == "hosts_updated" and cohost_pid in m["hostIds"])
        self.assertTrue(sessions.is_host(session_id, cohost_pid))

        self._record_until_paused(owner)
        messages = _drain(cohost, limit=50)
        statuses = [m for m in messages if m.get("type") == "ai_status"]
        self.assertEqual(statuses, [{"type": "ai_status", "paused": True}])
        for message in messages:
            self.assertNotIn(message.get("type"), BILLING_TYPES)
            raw = json.dumps(message)
            self.assertNotIn("CHF", raw)
            self.assertNotIn("minutes", raw.lower())

    def test_voting_continues_after_pause(self):
        _host_id, session_id = self._owned_session(seconds_left=2)
        statement = sessions.add_custom_statement(session_id, "Build more housing")
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        anon = TestClient(app)
        participant, _ = self._join(anon, session_id, "Pat", "pat-client", False)

        self._record_until_paused(owner)
        participant.send_json({"type": "vote", "statementId": statement.id, "vote": "agree"})
        update = _recv_until(participant, _type("vote_updated"))[-1]
        self.assertEqual(update["statementId"], statement.id)
        self.assertEqual(update["agrees"], 1)
        participant.send_json({"type": "get_results"})
        results = _recv_until(participant, _type("results"))[-1]
        self.assertEqual(results["voters"][0]["votes"], {statement.id: "agree"})

    def test_ownerless_session_cannot_record_when_billing_on(self):
        session_id = sessions.create(topic="Legacy")
        host, _ = self._join(TestClient(app), session_id, "Host", "legacy-host", True)
        host.send_json({"type": "set_recording", "recording": True})
        host.send_json({"type": "audio_frame", "audio": ONE_SECOND_FRAME})
        messages = _drain(host)
        types = [m.get("type") for m in messages]
        self.assertNotIn("recording_started", types)
        self.assertIn({"type": "ai_status", "paused": True}, messages)
        self.assertFalse(sessions.get(session_id).recording)
        self.assertEqual(self.bridge.frames, [])
        self.assertEqual(main_mod.recording_streams, {})

    def test_owner_resuming_after_pause_is_refused_with_no_time_left(self):
        _host_id, session_id = self._owned_session(seconds_left=2)
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        self._record_until_paused(owner)
        owner.send_json({"type": "set_recording", "recording": True})
        messages = _drain(owner)
        limits = [m for m in messages if m.get("type") == "plan_limit"]
        self.assertEqual(limits[0]["code"], "allowance_exhausted")
        self.assertFalse(sessions.get(session_id).recording)

    def test_stop_recording_ends_stream_and_restart_meters_again(self):
        host_id, session_id = self._owned_session(seconds_left=600)
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        owner.send_json({"type": "set_recording", "recording": True})
        _recv_until(owner, _type("recording_started"))
        owner.send_json({"type": "audio_frame", "audio": ONE_SECOND_FRAME})
        owner.send_json({"type": "set_recording", "recording": False})
        _recv_until(owner, _type("recording_stopped"))
        self.assertEqual(ledger.active_streams(host_id), 0)
        self.assertEqual(main_mod.recording_streams, {})
        self.assertEqual(accounts.subscriptions[host_id].seconds_used, COMMUNITY_SECONDS - 599)

    def _with_cohost(self, session_id):
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        cohost, cohost_pid = self._join(TestClient(app), session_id, "Co", "co-client", True)
        owner.send_json({"type": "set_host", "participantId": cohost_pid, "host": True})
        _recv_until(cohost, lambda m: m.get("type") == "hosts_updated" and cohost_pid in m["hostIds"])
        return owner, cohost

    def test_feature_locked_reaches_only_the_billing_owner(self):
        _host_id, session_id = self._owned_session(plan_id="free")
        owner, cohost = self._with_cohost(session_id)
        cohost.send_json({"type": "set_common_ground_instructions", "instructions": "Be brief"})
        for message in _drain(cohost):
            self.assertNotIn(message.get("type"), BILLING_TYPES)
        owner.send_json({"type": "set_common_ground_instructions", "instructions": "Be brief"})
        locked = _recv_until(owner, _type("plan_limit"))[-1]
        self.assertEqual(locked["code"], "feature_locked")

    def test_exhausted_allowance_does_not_block_synthesis(self):
        _host_id, session_id = self._owned_session(plan_id="free")  # trial fully used
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        owner.send_json({"type": "get_common_ground", "mode": "policy"})
        messages = _recv_until(owner, _type("common_ground_error"))
        self.assertEqual(messages[-1]["code"], "cgNeedsVotes")
        self.assertNotIn("plan_limit", [m.get("type") for m in messages])


if __name__ == "__main__":
    unittest.main()
