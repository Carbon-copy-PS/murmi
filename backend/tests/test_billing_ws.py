import os

os.environ["POSTGRES_HOST"] = ""
os.environ["HOST_AUTH_SECRET"] = "test-secret"

import asyncio
import base64
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from fastapi.testclient import TestClient

from backend.app import mailer
from backend.app import main as main_mod
from backend.app.accounts import EventPass, Subscription, accounts
from backend.app.entitlements import FREE_TRIAL_SECONDS, set_account_state_provider
from backend.app.main import app, sessions
from backend.app.metering import SYNTHESIS_MAX_PER_SESSION, ledger, synthesis_limiter
from backend.app.plans import get_plan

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
        synthesis_limiter.reset()
        self.addCleanup(synthesis_limiter.reset)
        main_mod.recording_streams.clear()
        self.addCleanup(main_mod.recording_streams.clear)
        self.bridge = FakeBridge()
        bridge_patch = mock.patch.object(
            main_mod, "get_realtime_session", mock.AsyncMock(return_value=self.bridge)
        )
        bridge_patch.start()
        self.addCleanup(bridge_patch.stop)
        self.client = TestClient(app)

    def _owned_session(self, seconds_left=2, plan_id="community", email="owner@example.com"):
        response = self.client.post(
            "/api/auth/signup",
            json={"email": email, "password": "password123", "turnstileToken": "t"},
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
                seconds_used=get_plan(plan_id).allowance_minutes * 60 - seconds_left,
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
        _host_id, session_id = self._owned_session(seconds_left=2, plan_id="pro")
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
        _host_id, session_id = self._owned_session(seconds_left=2, plan_id="pro")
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

    def test_plan_status_carries_session_view_and_pause_on_rejoin(self):
        host_id, session_id = self._owned_session(seconds_left=2, plan_id="pro")
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        self._record_until_paused(owner)
        owner2, _ = self._join(self.client, session_id, "Owner", "owner-client-2", True)
        status = next(m for m in _drain(owner2) if m.get("type") == "plan_status")
        self.assertTrue(status["billingOwner"])
        self.assertTrue(status["aiPaused"])
        self.assertEqual(status["sessionSource"], "plan")
        self.assertEqual(status["allowanceMinutes"], 720)
        self.assertNotIn("sessionPassMinutesLeft", status)
        # a co-host who joins later learns only that AI is paused
        cohost_client = TestClient(app)
        sessions.get(session_id).host_client_ids.add("late-co")
        cohost, _ = self._join(cohost_client, session_id, "Late", "late-co", True)
        messages = _drain(cohost)
        self.assertIn({"type": "ai_status", "paused": True}, messages)
        for message in messages:
            self.assertNotIn(message.get("type"), BILLING_TYPES)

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
        sessions.set_host(session_id, cohost_pid, True)  # bypasses the plan gate on purpose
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

    def _start_cg(self, owner):
        # Common ground is built from server evidence (approved, voted statements), never
        # from the client payload; stand in for a session that already has votes.
        evidence = mock.patch(
            "backend.app.policy_evidence.build_policy_evidence",
            return_value={"arguments": [{"id": "s1", "text": "Shared claim"}], "voterCount": 3},
        )
        evidence.start()
        self.addCleanup(evidence.stop)
        owner.send_json({"type": "get_common_ground", "mode": "generic", "analysis": {}})

    def test_free_can_generate_common_ground_and_report(self):
        _host_id, session_id = self._owned_session(plan_id="free")
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        with mock.patch.object(main_mod.analysis, "generate_common_ground", mock.AsyncMock(return_value=None)), \
                mock.patch.object(main_mod, "run_report_generation", mock.AsyncMock()):
            self._start_cg(owner)
            messages = _recv_until(owner, _type("common_ground_pending"))
            owner.send_json({"type": "finalize_report"})
            messages += _recv_until(owner, _type("voting_status_updated"))
            owner.send_json({"type": "regenerate_report"})
            owner.send_json({"type": "publish_report"})
            messages += _drain(owner)
        self.assertNotIn("plan_limit", [m.get("type") for m in messages])

    def test_free_cannot_set_custom_instructions(self):
        _host_id, session_id = self._owned_session(plan_id="free")
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        owner.send_json({"type": "set_common_ground_instructions", "instructions": "Be brief"})
        locked = _recv_until(owner, _type("plan_limit"))[-1]
        self.assertEqual(locked["code"], "feature_locked")
        self.assertEqual(locked["feature"], "custom_cg_instructions")
        self.assertNotEqual(sessions.get(session_id).common_ground_instructions, "Be brief")

    def test_community_cannot_add_cohost_pro_can_up_to_4(self):
        _host_id, session_id = self._owned_session(plan_id="community")
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        guest, guest_pid = self._join(TestClient(app), session_id, "G", "g-client", False)
        owner.send_json({"type": "set_host", "participantId": guest_pid, "host": True})
        locked = _recv_until(owner, _type("plan_limit"))[-1]
        self.assertEqual((locked["code"], locked["feature"]), ("feature_locked", "cohosts"))
        self.assertFalse(sessions.is_host(session_id, guest_pid))
        for message in _drain(guest):
            self.assertNotIn(message.get("type"), BILLING_TYPES)

        _host_id, session_id = self._owned_session(plan_id="pro", email="pro@example.com")
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        guests = [self._join(TestClient(app), session_id, f"G{i}", f"g{i}-client", False) for i in range(5)]
        for _ws, pid in guests[:4]:
            owner.send_json({"type": "set_host", "participantId": pid, "host": True})
            _recv_until(owner, lambda m, pid=pid: m.get("type") == "hosts_updated" and pid in m["hostIds"])
        owner.send_json({"type": "set_host", "participantId": guests[4][1], "host": True})
        locked = _recv_until(owner, _type("plan_limit"))[-1]
        self.assertEqual((locked["code"], locked["feature"]), ("feature_locked", "max_cohosts"))
        self.assertFalse(sessions.is_host(session_id, guests[4][1]))
        # Demoting is always allowed.
        owner.send_json({"type": "set_host", "participantId": guests[0][1], "host": False})
        _recv_until(owner, lambda m: m.get("type") == "hosts_updated" and guests[0][1] not in m["hostIds"])

    def test_mic_handover_needs_cohosts(self):
        _host_id, session_id = self._owned_session(plan_id="free")
        owner, owner_pid = self._join(self.client, session_id, "Owner", "owner-client", True)
        guest, guest_pid = self._join(TestClient(app), session_id, "G", "g-client", True)
        sessions.set_host(session_id, guest_pid, True)  # bypasses the plan gate on purpose
        owner.send_json({"type": "set_recorder", "participantId": guest_pid})
        locked = _recv_until(owner, _type("plan_limit"))[-1]
        self.assertEqual(locked["feature"], "cohosts")
        self.assertEqual(sessions.get(session_id).host_participant_id, owner_pid)
        # Handing the recorder back to the owner is always allowed.
        sessions.set_recorder(session_id, guest_pid)
        owner.send_json({"type": "set_recorder", "participantId": owner_pid})
        _recv_until(owner, lambda m: m.get("type") == "hosts_updated" and m.get("recorderId", owner_pid) == owner_pid)
        self.assertEqual(sessions.get(session_id).host_participant_id, owner_pid)

    def test_synthesis_rate_limited(self):
        _host_id, session_id = self._owned_session(plan_id="free")
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        guest, _ = self._join(TestClient(app), session_id, "G", "g-client", False)
        with mock.patch.object(main_mod.analysis, "generate_common_ground", mock.AsyncMock(return_value=None)):
            self._start_cg(owner)
            _recv_until(owner, _type("common_ground_pending"))
            self._start_cg(owner)
            limited = _recv_until(owner, _type("rate_limited"))[-1]
        self.assertEqual(limited["kind"], "common_ground")
        self.assertGreater(limited["retryAfterSeconds"], 0)
        for message in _drain(guest):
            self.assertNotEqual(message.get("type"), "rate_limited")
            self.assertNotIn(message.get("type"), BILLING_TYPES)

    def test_synthesis_not_limited_with_billing_off(self):
        # murmi.org runs billing off: synthesis keeps production's unlimited behaviour.
        socket = mock.AsyncMock()
        with mock.patch.dict(os.environ, {"BILLING_MODE": "off"}):
            for _ in range(SYNTHESIS_MAX_PER_SESSION + 3):
                self.assertTrue(asyncio.run(main_mod.allow_synthesis(socket, "OFFLIMIT", "common_ground")))
        socket.send_json.assert_not_awaited()

    def test_rate_limited_reply_with_billing_on(self):
        socket = mock.AsyncMock()
        self.assertTrue(asyncio.run(main_mod.allow_synthesis(socket, "ONLIMIT", "report")))
        self.assertFalse(asyncio.run(main_mod.allow_synthesis(socket, "ONLIMIT", "report")))
        reply = socket.send_json.await_args.args[0]
        self.assertEqual((reply["type"], reply["kind"]), ("rate_limited", "report"))
        self.assertGreater(reply["retryAfterSeconds"], 0)

    def test_synthesis_limiter_window_and_session_cap(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        limiter = main_mod.SynthesisRateLimiter()
        self.assertTrue(limiter.allow("s", "report", now))
        self.assertFalse(limiter.allow("s", "report", now + timedelta(seconds=29)))
        self.assertTrue(limiter.allow("other", "report", now))
        self.assertTrue(limiter.allow("s", "recommendations", now))
        t = now
        allowed = 1
        for _ in range(SYNTHESIS_MAX_PER_SESSION + 5):
            t += timedelta(seconds=31)
            allowed += limiter.allow("s", "report", t)
        self.assertEqual(allowed, SYNTHESIS_MAX_PER_SESSION)

    def test_billing_off_all_features(self):
        with mock.patch.dict(os.environ, {"BILLING_MODE": "off"}):
            session_id = self.client.post("/api/sessions", json={"topic": "T"}).json()["sessionId"]
            owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
            guests = [self._join(TestClient(app), session_id, f"G{i}", f"g{i}", False) for i in range(3)]
            owner.send_json({"type": "set_common_ground_instructions", "instructions": "Be brief"})
            messages = _recv_until(owner, _type("common_ground_instructions_updated"))
            for _ws, pid in guests:
                owner.send_json({"type": "set_host", "participantId": pid, "host": True})
                _recv_until(owner, lambda m, pid=pid: m.get("type") == "hosts_updated" and pid in m["hostIds"])
            owner.send_json({"type": "set_recorder", "participantId": guests[0][1]})
            messages += _drain(owner)
        self.assertNotIn("plan_limit", [m.get("type") for m in messages])
        self.assertNotIn("rate_limited", [m.get("type") for m in messages])

    def test_exhausted_allowance_does_not_block_synthesis(self):
        _host_id, session_id = self._owned_session(plan_id="free")  # trial fully used
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        owner.send_json({"type": "get_common_ground", "mode": "policy"})
        messages = _recv_until(owner, _type("common_ground_error"))
        self.assertEqual(messages[-1]["code"], "cgNeedsVotes")
        self.assertNotIn("plan_limit", [m.get("type") for m in messages])

    def test_daily_cap_pauses_live_stream_with_daily_cap_code(self):
        _host_id, session_id = self._owned_session(seconds_left=600)
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        # 1.2 s cap; a live stream pauses at twice the cap (2.4 s), so the 4th frame stops.
        with mock.patch.dict(os.environ, {"ACCOUNT_DAILY_MINUTES_CAP": "0.02"}):
            owner.send_json({"type": "set_recording", "recording": True})
            _recv_until(owner, _type("recording_started"))
            seen = []
            for _ in range(4):
                owner.send_json({"type": "audio_frame", "audio": ONE_SECOND_FRAME})
                seen.extend(_drain(owner))
        limits = [m["code"] for m in seen if m.get("type") == "plan_limit"]
        self.assertEqual(limits, ["daily_cap"])
        self.assertEqual(len(self.bridge.frames), 3)
        self.assertFalse(sessions.get(session_id).recording)
        # The owner learns why, so the client shows the daily safety notice instead of
        # the "discussion time is used up" upgrade dialog.
        paused = [m for m in seen if m.get("type") == "billing_state" and m.get("status") == "paused"]
        self.assertEqual([m.get("reason") for m in paused], ["daily_cap"])

    def test_handler_crash_frees_the_stream(self):
        host_id, session_id = self._owned_session(seconds_left=600)
        ws = self.client.websocket_connect(f"/ws/{session_id}")
        ws.__enter__()
        ws.send_json({"type": "join", "name": "Owner", "wantsHost": True, "clientId": "owner-client"})
        _recv_until(ws, _type("joined"))
        ws.send_json({"type": "set_recording", "recording": True})
        _recv_until(ws, _type("recording_started"))
        self.assertEqual(ledger.active_streams(host_id), 1)
        with mock.patch.object(sessions, "vote_matrix", side_effect=RuntimeError("boom")):
            ws.send_json({"type": "get_results"})
            with self.assertRaises(Exception):
                ws.receive_json()
        try:
            ws.__exit__(None, None, None)
        except Exception:
            pass
        self.assertEqual(ledger.active_streams(host_id), 0)
        self.assertEqual(main_mod.recording_streams, {})

    def test_idle_stream_is_expired_and_mapping_cleared(self):
        from datetime import datetime, timezone

        host_id, session_id = self._owned_session(seconds_left=600)
        owner, _ = self._join(self.client, session_id, "Owner", "owner-client", True)
        owner.send_json({"type": "set_recording", "recording": True})
        _recv_until(owner, _type("recording_started"))
        self.assertEqual(ledger.active_streams(host_id), 1)
        later = datetime.now(timezone.utc) + timedelta(seconds=121)
        asyncio.run(main_mod.expire_idle_streams(now=later))
        self.assertEqual(ledger.active_streams(host_id), 0)
        self.assertEqual(main_mod.recording_streams, {})
        # Still recording: the next frame starts a fresh stream instead of pausing AI.
        owner.send_json({"type": "audio_frame", "audio": ONE_SECOND_FRAME})
        _drain(owner)
        self.assertEqual(ledger.active_streams(host_id), 1)
        self.assertEqual(len(self.bridge.frames), 1)

    def test_host_leaving_ends_the_session_stream(self):
        host_id, session_id = self._owned_session(seconds_left=600)
        ws = self.client.websocket_connect(f"/ws/{session_id}")
        ws.__enter__()
        ws.send_json({"type": "join", "name": "Owner", "wantsHost": True, "clientId": "owner-client"})
        _recv_until(ws, _type("joined"))
        participant, _ = self._join(TestClient(app), session_id, "Pat", "pat-client", False)
        ws.send_json({"type": "set_recording", "recording": True})
        _recv_until(ws, _type("recording_started"))
        ws.__exit__(None, None, None)
        _recv_until(participant, _type("recording_stopped"))
        self.assertEqual(ledger.active_streams(host_id), 0)
        self.assertEqual(main_mod.recording_streams, {})


class SessionOwnershipTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {
            "BILLING_MODE": "on",
            "TURNSTILE_SECRET_KEY": "",
            "ENHANCED_ANALYSIS_ENABLED": "true",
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
        self.client = TestClient(app)

    def _signup(self, client, email, plan_id=None, used_seconds=0, trial_used=True):
        response = client.post(
            "/api/auth/signup",
            json={"email": email, "password": "password123", "turnstileToken": "t"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        host_id = response.json()["hostId"]
        token = asyncio.run(accounts.issue_token(host_id, "verify"))
        asyncio.run(accounts.verify_email(token))
        if trial_used:
            accounts.hosts[host_id].trial_seconds_used = FREE_TRIAL_SECONDS
        if plan_id:
            now = accounts.clock()
            asyncio.run(accounts.save_subscription(Subscription(
                host_id=host_id, plan_id=plan_id, status="active",
                period_start=now - timedelta(days=1), period_end=now + timedelta(days=29),
                stripe_subscription_id=f"sub_{host_id}", seconds_used=used_seconds,
            )))
        return host_id

    def _add_pass(self, host_id, pass_id="pass1", seconds_total=180 * 60, seconds_used=0):
        now = accounts.clock()
        asyncio.run(accounts.save_event_pass(EventPass(
            id=pass_id, host_id=host_id, stripe_payment_intent_id=f"pi_{pass_id}",
            purchased_at=now, expires_at=now + timedelta(days=30),
            seconds_total=seconds_total, seconds_used=seconds_used,
        )))

    def _join(self, client, session_id, client_id, wants_host):
        ws = client.websocket_connect(f"/ws/{session_id}")
        ws.__enter__()
        self.addCleanup(lambda: ws.__exit__(None, None, None))
        ws.send_json({"type": "join", "name": client_id, "wantsHost": wants_host, "clientId": client_id})
        return _recv_until(ws, _type("joined"))[-1]

    def test_owner_is_host_from_second_browser(self):
        self._signup(self.client, "owner@example.com", plan_id="community")
        session_id = self.client.post("/api/sessions", json={"topic": "T"}).json()["sessionId"]
        first = self._join(self.client, session_id, "laptop", True)
        self.assertTrue(first["isHost"])
        second_browser = TestClient(app)
        login = second_browser.post(
            "/api/auth/login", json={"email": "owner@example.com", "password": "password123"}
        )
        self.assertEqual(login.status_code, 200)
        second = self._join(second_browser, session_id, "phone", True)
        self.assertTrue(second["isHost"])
        self.assertIn(second["participantId"], second["hostIds"])

    def test_code_holder_without_account_is_not_host_when_billing_on(self):
        self._signup(self.client, "owner@example.com", plan_id="community")
        session_id = self.client.post("/api/sessions", json={"topic": "T"}).json()["sessionId"]
        holder = self._join(TestClient(app), session_id, "stranger", True)
        self.assertFalse(holder["isHost"])
        owner = self._join(self.client, session_id, "laptop", True)
        self.assertTrue(owner["isHost"])
        again = self._join(TestClient(app), session_id, "stranger2", True)
        self.assertFalse(again["isHost"])
        self.assertNotIn(again["participantId"], again["hostIds"])

    def _join_ws(self, client, session_id, client_id, wants_host):
        ws = client.websocket_connect(f"/ws/{session_id}")
        ws.__enter__()
        self.addCleanup(lambda: ws.__exit__(None, None, None))
        ws.send_json({"type": "join", "name": client_id, "wantsHost": wants_host, "clientId": client_id})
        return ws, _recv_until(ws, _type("joined"))

    def test_host_rights_follow_the_account_not_the_tab(self):
        """QA: after switching accounts in one tab, the old room must not reopen with
        host rights (or billing UI) for the new account. Co-hosts keep theirs."""
        self._signup(self.client, "owner@example.com", plan_id="pro")
        session_id = self.client.post("/api/sessions", json={"topic": "T"}).json()["sessionId"]
        session = sessions.get(session_id)
        owner_ws, seen = self._join_ws(self.client, session_id, "tab1", True)
        self.assertTrue(seen[-1]["isHost"])
        self.assertIn("tab1", session.owner_client_ids)
        # The owner makes an account-less participant a co-host.
        cohost_ws, seen = self._join_ws(TestClient(app), session_id, "cohost-tab", False)
        cohost_pid = seen[-1]["participantId"]
        owner_ws.send_json({"type": "set_host", "participantId": cohost_pid, "host": True})
        _drain(owner_ws)
        self.assertIn("cohost-tab", session.host_client_ids)

        # Same tab (same client id): sign out, sign in as another account, reopen the room.
        self.assertEqual(self.client.post("/api/auth/logout").status_code, 200)
        other_id = self._signup(self.client, "other@example.com", plan_id="community")
        switched_ws, seen = self._join_ws(self.client, session_id, "tab1", True)
        joined = seen[-1]
        seen += _drain(switched_ws)
        self.assertFalse(joined["isHost"])
        self.assertNotIn(joined["participantId"], joined["hostIds"])
        self.assertNotIn("tab1", session.host_client_ids)
        self.assertNotIn("tab1", session.owner_client_ids)
        self.assertFalse(session.participants[joined["participantId"]].billing_owner)
        self.assertFalse(any(m.get("type") in ("plan_status", "plan_usage", "billing_state") for m in seen))
        self.assertNotEqual(session.owner_host_id, other_id)

        # Signed out entirely: still no host rights in that tab.
        self.client.post("/api/auth/logout")
        _, seen = self._join_ws(self.client, session_id, "tab1", True)
        self.assertFalse(seen[-1]["isHost"])

        # The co-host keeps its rights whoever is signed in (co-host rules unchanged).
        _, seen = self._join_ws(TestClient(app), session_id, "cohost-tab", False)
        self.assertTrue(seen[-1]["isHost"])

        # The owner signs back in on that tab: host and billing owner again.
        login = self.client.post(
            "/api/auth/login", json={"email": "owner@example.com", "password": "password123"})
        self.assertEqual(login.status_code, 200)
        _, seen = self._join_ws(self.client, session_id, "tab1", True)
        self.assertTrue(seen[-1]["isHost"])
        self.assertTrue(session.participants[seen[-1]["participantId"]].billing_owner)

    def test_owner_flag_survives_a_restart(self):
        from backend.app.session import SessionManager

        manager = SessionManager()
        manager.hydrate({
            "id": "ABC123", "owner_host_id": "h1", "statements": [], "transcript": [],
            "members": {
                "tab1": {"participant_id": "p1", "name": "A", "is_host": True, "is_owner": True},
                "co": {"participant_id": "p2", "name": "B", "is_host": True, "is_owner": False},
            },
        })
        restored = manager.get("ABC123")
        self.assertEqual(restored.owner_client_ids, {"tab1"})
        self.assertEqual(restored.host_client_ids, {"tab1", "co"})
        manager.revoke_owner_client("ABC123", "tab1")
        self.assertEqual(restored.host_client_ids, {"co"})

    def test_pass_session_source_and_foreign_pass_rejected(self):
        owner_id = self._signup(self.client, "owner@example.com")
        self._add_pass(owner_id, "pass1")
        other = TestClient(app)
        other_id = self._signup(other, "other@example.com")
        self._add_pass(other_id, "pass-other")
        ok = self.client.post("/api/sessions", json={"topic": "T", "usePassId": "pass1"})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(sessions.get(ok.json()["sessionId"]).entitlement_source, "pass:pass1")
        self.assertEqual(ok.json()["remainingMinutes"], 180)
        self.assertTrue(ok.json()["aiAvailable"])
        count = len(sessions.sessions)
        foreign = self.client.post("/api/sessions", json={"topic": "T", "usePassId": "pass-other"})
        self.assertEqual(foreign.status_code, 400)
        self.assertEqual(foreign.json()["detail"]["code"], "invalid_pass")
        self.assertEqual(len(sessions.sessions), count)
        self._add_pass(owner_id, "spent", seconds_used=180 * 60)
        spent = self.client.post("/api/sessions", json={"topic": "T", "usePassId": "spent"})
        self.assertEqual(spent.status_code, 400)

    def test_pass_session_plan_status_shows_pass_minutes(self):
        owner_id = self._signup(self.client, "owner@example.com")
        self._add_pass(owner_id, "pass1", seconds_used=60 * 60)
        created = self.client.post("/api/sessions", json={"topic": "T", "usePassId": "pass1"})
        session_id = created.json()["sessionId"]
        owner = self.client.websocket_connect(f"/ws/{session_id}")
        owner.__enter__()
        self.addCleanup(lambda: owner.__exit__(None, None, None))
        owner.send_json({"type": "join", "name": "Owner", "wantsHost": True, "clientId": "owner-client"})
        status = _recv_until(owner, _type("plan_status"))[-1]
        self.assertEqual(status["sessionSource"], "pass")
        self.assertEqual(status["sessionPassMinutesLeft"], 120)
        self.assertFalse(status["aiPaused"])

    def test_enhanced_coerced_on_community(self):
        self._signup(self.client, "owner@example.com", plan_id="community")
        response = self.client.post("/api/sessions", json={"analysisQuality": "enhanced"})
        self.assertEqual(response.json()["analysisQualityApplied"], "standard")
        self.assertEqual(sessions.get(response.json()["sessionId"]).analysis_quality, "standard")
        pro = TestClient(app)
        self._signup(pro, "pro@example.com", plan_id="pro")
        applied = pro.post("/api/sessions", json={"analysisQuality": "enhanced"})
        self.assertEqual(applied.json()["analysisQualityApplied"], "enhanced")
        self.assertEqual(sessions.get(applied.json()["sessionId"]).analysis_quality, "enhanced")
        with mock.patch.dict(os.environ, {"ENHANCED_ANALYSIS_ENABLED": "false"}):
            off = pro.post("/api/sessions", json={"analysisQuality": "enhanced"})
        self.assertEqual(off.json()["analysisQualityApplied"], "standard")

    def test_create_returns_short_time_warning(self):
        self._signup(self.client, "owner@example.com", plan_id="community", used_seconds=COMMUNITY_SECONDS - 10 * 60)
        short = self.client.post("/api/sessions", json={}).json()
        self.assertEqual(short["remainingMinutes"], 10)
        self.assertTrue(short["shortTimeWarning"])
        rich = TestClient(app)
        self._signup(rich, "rich@example.com", plan_id="community", used_seconds=COMMUNITY_SECONDS - 100 * 60)
        self.assertFalse(rich.post("/api/sessions", json={}).json()["shortTimeWarning"])
        self.assertTrue(rich.post("/api/sessions", json={"expectedMinutes": 120}).json()["shortTimeWarning"])
        self.assertFalse(rich.post("/api/sessions", json={"expectedMinutes": 60}).json()["shortTimeWarning"])
        free = TestClient(app)
        self._signup(free, "free@example.com")
        none = free.post("/api/sessions", json={}).json()
        self.assertFalse(none["aiAvailable"])
        self.assertEqual(none["remainingMinutes"], 0)
        self.assertTrue(none["shortTimeWarning"])

    def test_billing_off_create_keys(self):
        with mock.patch.dict(os.environ, {"BILLING_MODE": "off"}):
            body = TestClient(app).post(
                "/api/sessions", json={"analysisQuality": "enhanced", "usePassId": "x"}
            ).json()
        self.assertIsNone(body["remainingMinutes"])
        self.assertFalse(body["shortTimeWarning"])
        self.assertTrue(body["aiAvailable"])
        self.assertEqual(body["analysisQualityApplied"], "enhanced")

    def test_session_history_lists_only_own_sessions(self):
        self.assertEqual(self.client.get("/api/account/sessions").status_code, 401)
        owner_id = self._signup(self.client, "owner@example.com", plan_id="community")
        other = TestClient(app)
        self._signup(other, "other@example.com", plan_id="community")
        first = self.client.post("/api/sessions", json={"topic": "First"}).json()["sessionId"]
        sessions.get(first).created_at -= 100
        second = self.client.post("/api/sessions", json={"topic": "Second"}).json()["sessionId"]
        other.post("/api/sessions", json={"topic": "Theirs"})
        sessions.add_custom_statement(second, "A statement")
        listing = self.client.get("/api/account/sessions")
        self.assertEqual(listing.status_code, 200)
        items = listing.json()["sessions"]
        self.assertEqual([i["id"] for i in items], [second, first])
        self.assertEqual(
            set(items[0]),
            {"id", "topic", "createdAt", "expiresAt", "archived", "billedMinutes",
             "statementCount", "participantCount"},
        )
        self.assertEqual(items[0]["statementCount"], 1)
        self.assertEqual(items[0]["billedMinutes"], 0)
        self.assertFalse(items[0]["archived"])
        self.assertEqual(owner_id, sessions.get(first).owner_host_id)

    def test_history_includes_db_only_sessions_and_billed_minutes(self):
        owner_id = self._signup(self.client, "owner@example.com", plan_id="community")
        gone = {
            "id": "OLD123", "topic": "Old", "created_at": 1.0, "expires_at": None,
            "archived": True, "statement_count": 3, "participant_count": 4, "billed_seconds": 600.0,
        }
        with mock.patch.object(main_mod.db, "enabled", True), \
                mock.patch.object(main_mod.db, "list_sessions_for_owner", mock.AsyncMock(return_value=[gone])) as q:
            items = self.client.get("/api/account/sessions").json()["sessions"]
        q.assert_awaited_once()
        self.assertEqual(q.await_args.args[0], owner_id)
        self.assertEqual(items[0]["id"], "OLD123")
        self.assertEqual(items[0]["billedMinutes"], 10)
        self.assertTrue(items[0]["archived"])
        self.assertEqual(items[0]["participantCount"], 4)


if __name__ == "__main__":
    unittest.main()


class ExportAccessTests(unittest.TestCase):
    """QA 2b: exports follow the spec's matrix (p3) and participants never get them."""

    setUp = SessionOwnershipTests.setUp
    _signup = SessionOwnershipTests._signup
    _add_pass = SessionOwnershipTests._add_pass
    _join_ws = SessionOwnershipTests._join_ws

    def _access(self, client, session_id, client_id, wants_host):
        ws, seen = self._join_ws(client, session_id, client_id, wants_host)
        seen += _drain(ws)
        found = [m for m in seen if m.get("type") == "export_access"]
        self.assertTrue(found, [m.get("type") for m in seen])
        access = dict(found[-1])
        access.pop("type")
        return ws, access

    def _room(self, plan_id=None, **create):
        self._signup(self.client, "owner@example.com", plan_id=plan_id)
        return self.client.post("/api/sessions", json={"topic": "T", **create}).json()["sessionId"]

    def test_free_host_gets_no_file_exports(self):
        session_id = self._room(None)
        _, owner = self._access(self.client, session_id, "tab1", True)
        self.assertEqual(owner, {"pdf": False, "data": False, "summary": True, "ownerNote": True})
        _, guest = self._access(TestClient(app), session_id, "guest", False)
        self.assertEqual(guest, {"pdf": False, "data": False, "summary": False, "ownerNote": False})

    def test_community_gets_pdf_only_and_pro_gets_everything(self):
        session_id = self._room("community")
        _, owner = self._access(self.client, session_id, "tab1", True)
        self.assertEqual((owner["pdf"], owner["data"]), (True, False))
        accounts.reset()
        sessions.sessions.clear()
        session_id = self._room("pro")
        owner_ws, owner = self._access(self.client, session_id, "tab1", True)
        self.assertEqual((owner["pdf"], owner["data"]), (True, True))
        _, guest = self._access(TestClient(app), session_id, "guest", False)
        self.assertEqual((guest["pdf"], guest["data"], guest["summary"]), (False, False, False))

    def test_cohost_gets_the_session_exports_without_plan_hints(self):
        session_id = self._room("pro")
        owner_ws, _ = self._access(self.client, session_id, "tab1", True)
        guest_client = TestClient(app)
        guest_ws, seen = self._join_ws(guest_client, session_id, "co", False)
        guest_pid = seen[-1]["participantId"]
        owner_ws.send_json({"type": "set_host", "participantId": guest_pid, "host": True})
        _drain(owner_ws)
        pushed = [m for m in _drain(guest_ws) if m.get("type") == "export_access"]
        self.assertEqual(pushed[-1]["pdf"], True)
        self.assertEqual(pushed[-1]["data"], True)
        self.assertEqual(pushed[-1]["ownerNote"], False)

    def test_event_pass_session_gets_full_exports_on_a_free_account(self):
        owner_id = self._signup(self.client, "owner@example.com")
        self._add_pass(owner_id, "pass1")
        session_id = self.client.post(
            "/api/sessions", json={"topic": "T", "usePassId": "pass1"}).json()["sessionId"]
        _, owner = self._access(self.client, session_id, "tab1", True)
        self.assertEqual((owner["pdf"], owner["data"]), (True, True))
        # Still there once the pass is spent (#26).
        accounts.passes[owner_id][0].seconds_used = 180 * 60
        _, again = self._access(self.client, session_id, "tab1", True)
        self.assertEqual((again["pdf"], again["data"]), (True, True))

    def test_billing_off_keeps_exports_for_everyone(self):
        with mock.patch.dict(os.environ, {"BILLING_MODE": "off"}):
            session_id = self.client.post("/api/sessions", json={"topic": "T"}).json()["sessionId"]
            _, host = self._access(self.client, session_id, "tab1", True)
            _, guest = self._access(TestClient(app), session_id, "guest", False)
        self.assertEqual(host, {"pdf": True, "data": True, "summary": True, "ownerNote": False})
        self.assertEqual(guest, host)
