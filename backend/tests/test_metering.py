import os

os.environ["POSTGRES_HOST"] = ""
os.environ["HOST_AUTH_SECRET"] = "test-secret"

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from backend.app import mailer
from backend.app.accounts import AccountDirectory, EventPass, Host, Subscription
from backend.app.entitlements import FREE_TRIAL_SECONDS
from backend.app.metering import Ledger

NOW = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)
COMMUNITY_SECONDS = 180 * 60


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


class FakeDb:
    def __init__(self):
        self.enabled = True
        self.hosts = {}
        self.subscriptions = {}
        self.passes = {}
        self.events = {}
        self.fail = 0

    def _maybe_fail(self):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("db down")

    async def save_host(self, host):
        self._maybe_fail()
        self.hosts[host.id] = dict(vars(host))

    async def save_subscription(self, sub):
        self._maybe_fail()
        self.subscriptions[sub.host_id] = dict(vars(sub))

    async def save_event_pass(self, p):
        self._maybe_fail()
        self.passes[p.id] = dict(vars(p))

    async def insert_usage_events(self, rows):
        self._maybe_fail()
        for row in rows:
            self.events[row["id"]] = dict(row)


class LedgerTestBase(unittest.TestCase):
    billing_mode = "on"

    def setUp(self):
        env = mock.patch.dict(os.environ, {
            "BILLING_MODE": self.billing_mode,
            "GRACE_BUFFER_MINUTES": "20",
            "ENHANCED_MULTIPLIER": "2.0",
            "ACCOUNT_DAILY_MINUTES_CAP": "100000",
            "DAILY_AI_SPEND_ALERT_CHF": "100000",
            "DAILY_AI_SPEND_HARD_LIMIT_CHF": "100000",
            "OPS_ALERT_EMAIL": "",
        })
        env.start()
        self.addCleanup(env.stop)
        self.clock = Clock()
        self.accounts = AccountDirectory()
        self.accounts.clock = self.clock
        self.ledger = Ledger(self.accounts, clock=self.clock)

    def host(self, host_id="h1", plan_id="free", seconds_used=0, trial_used=None, verified=True):
        if trial_used is None:
            trial_used = 0 if plan_id == "free" else FREE_TRIAL_SECONDS
        self.accounts.hosts[host_id] = Host(
            id=host_id,
            email=f"{host_id}@example.com",
            password_hash="x",
            created_at=NOW - timedelta(days=10),
            email_verified_at=NOW - timedelta(days=9) if verified else None,
            trial_seconds_used=trial_used,
        )
        if plan_id != "free":
            self.accounts.subscriptions[host_id] = Subscription(
                host_id=host_id,
                plan_id=plan_id,
                status="active",
                period_start=NOW - timedelta(days=1),
                period_end=NOW + timedelta(days=29),
                stripe_subscription_id=f"sub_{host_id}",
                seconds_used=seconds_used,
            )
        return host_id

    def add_pass(self, host_id, pass_id="p1", total=600):
        event_pass = EventPass(
            id=pass_id,
            host_id=host_id,
            stripe_payment_intent_id=f"pi_{pass_id}",
            purchased_at=NOW - timedelta(days=1),
            expires_at=NOW + timedelta(days=29),
            seconds_total=total,
        )
        self.accounts.passes.setdefault(host_id, []).append(event_pass)
        return event_pass

    def start(self, stream_id, host_id="h1", session_id="S1", source="plan", quality="standard"):
        return self.ledger.start_stream(
            session_id, stream_id, host_id, source=source, quality=quality, now=self.clock()
        )

    def debit(self, stream_id, seconds):
        return self.ledger.debit(stream_id, seconds, self.clock())

    def sub(self, host_id="h1"):
        return self.accounts.subscriptions[host_id]


class MeteringTests(LedgerTestBase):
    def test_one_minute_on_one_stream_debits_60_seconds(self):
        self.host(plan_id="community")
        self.assertIsNone(self.start("s1"))
        for _ in range(600):  # 0.1 s frames, as the browser sends them
            result = self.debit("s1", 0.1)
        self.assertEqual(result.status, "ok")
        self.assertEqual(self.sub().seconds_used, 60)
        self.assertEqual(result.seconds_left, COMMUNITY_SECONDS - 60)

    def test_two_rooms_one_hour_use_two_hours(self):
        self.host(plan_id="organisation")
        self.assertIsNone(self.start("a", session_id="A"))
        self.assertIsNone(self.start("b", session_id="B"))
        for _ in range(60):
            self.debit("a", 60)
            self.debit("b", 60)
        self.assertEqual(self.sub().seconds_used, 7200)
        self.assertEqual(self.ledger.active_streams("h1"), 2)

    def test_enhanced_counts_double(self):
        self.host(plan_id="pro")
        self.assertIsNone(self.start("s1", quality="enhanced"))
        self.debit("s1", 60)
        self.assertEqual(self.sub().seconds_used, 120)

    def test_order_pass_then_subscription_then_trial(self):
        self.host(plan_id="community", trial_used=0)
        event_pass = self.add_pass("h1", "p1", total=600)
        self.assertIsNone(self.start("plan", session_id="A"))
        self.debit("plan", 60)
        self.assertEqual(self.sub().seconds_used, 60)
        self.assertEqual(event_pass.seconds_used, 0)
        self.assertEqual(self.accounts.hosts["h1"].trial_seconds_used, 0)
        self.ledger.end_stream("plan")

        self.assertIsNone(self.start("pass", session_id="B", source="pass:p1"))
        self.debit("pass", 30)
        self.assertEqual(event_pass.seconds_used, 30)
        self.assertEqual(self.sub().seconds_used, 60)
        self.ledger.end_stream("pass")

        # Subscription first, then the (unused) free trial.
        self.sub().seconds_used = COMMUNITY_SECONDS - 10
        self.assertIsNone(self.start("plan2", session_id="C"))
        result = self.debit("plan2", 25)
        self.assertEqual(result.status, "ok")
        self.assertEqual(self.sub().seconds_used, COMMUNITY_SECONDS)
        self.assertEqual(self.accounts.hosts["h1"].trial_seconds_used, 15)
        self.assertEqual(event_pass.seconds_used, 30)

    def test_pass_session_never_falls_back_to_subscription(self):
        self.host(plan_id="community")
        event_pass = self.add_pass("h1", "p1", total=10)
        self.assertIsNone(self.start("pass", source="pass:p1"))
        result = self.debit("pass", 15)
        self.assertEqual(event_pass.seconds_used, 10)
        self.assertEqual(self.sub().seconds_used, 0)
        self.assertEqual(result.status, "grace_started")

    def test_warn_80_emitted_once(self):
        self.host(plan_id="community", seconds_used=8600)  # 80% = 8640
        self.assertIsNone(self.start("s1"))
        self.assertEqual(self.debit("s1", 30).status, "ok")
        self.assertEqual(self.debit("s1", 20).status, "warn_80")
        self.assertEqual(self.debit("s1", 10).status, "ok")
        self.ledger.end_stream("s1")
        self.assertIsNone(self.start("s2"))
        self.assertEqual(self.debit("s2", 10).status, "ok")

    def test_grace_then_paused_after_20_minutes(self):
        self.host(plan_id="community", seconds_used=COMMUNITY_SECONDS - 10)
        self.assertIsNone(self.start("s1"))
        result = self.debit("s1", 10)
        self.assertEqual(result.status, "grace_started")
        self.assertEqual(result.seconds_left, 0)
        self.assertEqual(result.grace_seconds_left, 1200)
        result = self.debit("s1", 600)
        self.assertEqual(result.status, "grace")
        self.assertEqual(result.grace_seconds_left, 600)
        result = self.debit("s1", 600)
        self.assertEqual(result.status, "paused")
        self.assertEqual(self.sub().grace_seconds_used, 1200)
        self.assertEqual(self.sub().seconds_used, COMMUNITY_SECONDS)
        # Once paused, nothing more is counted.
        self.assertEqual(self.debit("s1", 60).status, "paused")
        self.assertEqual(self.sub().grace_seconds_used, 1200)
        self.assertEqual(self.sub().seconds_used, COMMUNITY_SECONDS)

    def test_grace_usage_events_are_recorded_with_source_grace(self):
        self.host(plan_id="community", seconds_used=COMMUNITY_SECONDS - 10)
        self.assertIsNone(self.start("s1"))
        self.debit("s1", 40)
        db = FakeDb()
        asyncio.run(self.ledger.flush(db))
        by_source = {}
        for row in db.events.values():
            by_source[row["source"]] = by_source.get(row["source"], 0) + row["seconds_billed"]
        self.assertEqual(by_source, {"subscription": 10, "grace": 30})

    def test_free_account_gets_grace_on_host(self):
        self.host(plan_id="free", trial_used=FREE_TRIAL_SECONDS - 5)
        self.assertIsNone(self.start("s1"))
        self.assertEqual(self.debit("s1", 5).status, "grace_started")
        self.assertEqual(self.debit("s1", 30).status, "grace")
        self.assertEqual(self.accounts.hosts["h1"].grace_seconds_used, 30)
        state = self.accounts.state("h1", NOW)
        self.assertEqual(state.grace_seconds_used, 30)

    def test_grace_only_once_per_period(self):
        self.host(plan_id="community", seconds_used=COMMUNITY_SECONDS - 10)
        self.assertIsNone(self.start("s1"))
        self.assertEqual(self.debit("s1", 10).status, "grace_started")
        self.assertEqual(self.debit("s1", 60).status, "grace")
        self.ledger.end_stream("s1")
        self.assertEqual(self.start("s2"), "allowance_exhausted")
        self.assertEqual(self.ledger.active_streams("h1"), 0)

    def test_new_recording_with_nothing_left_gets_no_grace(self):
        self.host(plan_id="community", seconds_used=COMMUNITY_SECONDS)
        self.assertEqual(self.start("s1"), "allowance_exhausted")

    def test_reset_period_clears_used_and_grace(self):
        self.host(plan_id="community", seconds_used=COMMUNITY_SECONDS - 10)
        self.assertIsNone(self.start("s1"))
        self.debit("s1", 100)
        self.ledger.end_stream("s1")
        start = NOW + timedelta(days=29)
        self.ledger.reset_period("h1", start, start + timedelta(days=30))
        self.assertEqual(self.sub().seconds_used, 0)
        self.assertEqual(self.sub().grace_seconds_used, 0)
        self.assertEqual(self.sub().period_start, start)
        self.assertIsNone(self.start("s2"))

    def test_concurrent_stream_cap_community(self):
        self.host("c", plan_id="community")
        self.assertIsNone(self.start("c1", host_id="c", session_id="A"))
        self.assertEqual(self.start("c2", host_id="c", session_id="B"), "concurrent_streams")
        self.ledger.end_stream("c1")
        self.assertIsNone(self.start("c2", host_id="c", session_id="B"))

        self.host("o", plan_id="organisation")
        self.assertIsNone(self.start("o1", host_id="o", session_id="C"))
        self.assertIsNone(self.start("o2", host_id="o", session_id="D"))
        self.assertEqual(self.ledger.active_streams("o"), 2)

    def test_unverified_and_unknown_owner_are_refused(self):
        self.host("u", plan_id="community", verified=False)
        self.assertEqual(self.start("u1", host_id="u"), "email_unverified")
        self.assertEqual(self.start("n1", host_id=None), "no_owner")
        self.assertEqual(self.start("n2", host_id="missing"), "no_owner")

    def test_daily_cap_and_global_spend_limit_block_new_streams(self):
        self.host("o", plan_id="organisation")
        with mock.patch.dict(os.environ, {"ACCOUNT_DAILY_MINUTES_CAP": "1"}):  # x10 rooms
            self.assertIsNone(self.start("o1", host_id="o", session_id="A"))
            self.debit("o1", 600)
            self.ledger.end_stream("o1")
            self.assertEqual(self.start("o2", host_id="o", session_id="B"), "daily_cap")
            self.clock.now = NOW + timedelta(days=1)
            self.assertIsNone(self.start("o3", host_id="o", session_id="C"))
            self.ledger.end_stream("o3")

        self.host("g", plan_id="organisation")
        # 60 s of gpt-4o-transcribe is ~0.0054 CHF.
        with mock.patch.dict(os.environ, {"DAILY_AI_SPEND_HARD_LIMIT_CHF": "0.005"}):
            self.assertIsNone(self.start("o4", host_id="o", session_id="D"))
            self.debit("o4", 60)
            self.assertEqual(self.start("g1", host_id="g", session_id="E"), "global_spend_limit")
            self.clock.now = NOW + timedelta(days=2)
            self.assertIsNone(self.start("g2", host_id="g", session_id="F"))

    def test_spend_alert_sent_once_per_day(self):
        self.host("o", plan_id="organisation")
        sender = mock.AsyncMock()
        env = {
            "OPS_ALERT_EMAIL": "ops@example.com",
            "DAILY_AI_SPEND_ALERT_CHF": "0.005",
            "ACCOUNT_DAILY_MINUTES_CAP": "10",
        }
        with mock.patch.dict(os.environ, env), mock.patch.object(mailer, "send_mail", sender):
            self.assertIsNone(self.start("o1", host_id="o"))
            self.debit("o1", 60)   # crosses the global alert threshold
            self.debit("o1", 60)
            self.assertEqual(sender.await_count, 1)
            self.assertEqual(sender.await_args.args[0], "ops@example.com")
            self.debit("o1", 200)  # 320 s > 50% of a 10 min daily cap within 1 h
            self.debit("o1", 60)
            self.assertEqual(sender.await_count, 2)
            self.clock.now = NOW + timedelta(days=1)
            self.debit("o1", 60)
            self.assertEqual(sender.await_count, 3)

    def test_no_alert_mail_without_ops_address(self):
        self.host("o", plan_id="organisation")
        sender = mock.AsyncMock()
        with mock.patch.dict(os.environ, {"DAILY_AI_SPEND_ALERT_CHF": "0.001"}), \
                mock.patch.object(mailer, "send_mail", sender):
            self.assertIsNone(self.start("o1", host_id="o"))
            self.debit("o1", 60)
        sender.assert_not_awaited()

    def test_end_stream_idempotent_and_flush_persists(self):
        self.host(plan_id="community", trial_used=0)
        self.assertIsNone(self.start("s1"))
        self.debit("s1", 60)
        self.ledger.end_stream("s1")
        self.ledger.end_stream("s1")
        self.assertEqual(self.ledger.active_streams("h1"), 0)
        self.assertEqual(self.debit("s1", 60).status, "blocked")
        self.assertEqual(self.sub().seconds_used, 60)

        db = FakeDb()
        db.fail = 1
        asyncio.run(self.ledger.flush(db))  # failure is logged, retried next tick
        asyncio.run(self.ledger.flush(db))
        self.assertEqual(db.subscriptions["h1"]["seconds_used"], 60)
        self.assertIn("h1", db.hosts)
        events = list(db.events.values())
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["source"], "subscription")
        self.assertEqual(events[0]["seconds_billed"], 60)
        self.assertEqual(events[0]["stream_id"], "s1")
        self.assertEqual(events[0]["host_id"], "h1")
        self.assertEqual(events[0]["session_id"], "S1")
        self.assertEqual(events[0]["kind"], "audio")
        asyncio.run(self.ledger.flush(db))
        self.assertEqual(len(db.events), 1)  # nothing is written twice

    def test_daily_cap_pauses_a_live_stream_and_it_stays_paused(self):
        self.host("c", plan_id="community")
        with mock.patch.dict(os.environ, {"ACCOUNT_DAILY_MINUTES_CAP": "1"}):
            self.assertIsNone(self.start("c1", host_id="c"))
            self.assertEqual(self.debit("c1", 60).status, "ok")
            # At the cap only new recordings are refused; the live one carries on ...
            self.assertEqual(self.start("c2", host_id="c", session_id="B"), "daily_cap")
            self.assertEqual(self.debit("c1", 60).status, "ok")
            # ... until the runaway ceiling (twice the cap).
            result = self.debit("c1", 1)
            self.assertEqual(result.status, "paused")
            self.assertEqual(result.reason, "daily_cap")
            self.assertEqual(self.sub("c").seconds_used, 120)
            # A new UTC day does not revive a stream the cap paused.
            self.clock.now = NOW + timedelta(days=1)
            result = self.debit("c1", 1)
            self.assertEqual(result.status, "paused")
            self.assertEqual(result.reason, "daily_cap")
            self.assertEqual(self.sub("c").seconds_used, 120)

    def test_organisation_event_8_rooms_90_minutes_not_cut_by_daily_cap(self):
        self.host("o", plan_id="organisation")
        with mock.patch.dict(os.environ, {"ACCOUNT_DAILY_MINUTES_CAP": "600"}):
            rooms = [f"r{i}" for i in range(8)]
            for i, room in enumerate(rooms):
                self.assertIsNone(self.start(room, host_id="o", session_id=f"S{i}"))
            for _minute in range(90):
                self.clock.now += timedelta(minutes=1)
                for room in rooms:
                    self.assertIn(self.debit(room, 60).status, ("ok", "warn_80"))
            self.assertEqual(self.sub("o").seconds_used, 8 * 90 * 60)
            # A ninth room may still start: 720 min is far below 10 rooms x 600 min.
            self.assertIsNone(self.start("r8", host_id="o", session_id="S8"))

    def test_daily_cap_counts_raw_not_enhanced_seconds(self):
        self.host("c", plan_id="community")
        with mock.patch.dict(os.environ, {"ACCOUNT_DAILY_MINUTES_CAP": "1"}):
            self.assertIsNone(self.start("e1", host_id="c", quality="enhanced"))
            self.debit("e1", 40)  # 80 s billed, 40 s of audio
            self.assertEqual(self.sub("c").seconds_used, 80)
            self.ledger.end_stream("e1")
            self.assertIsNone(self.start("e2", host_id="c", session_id="B"))
            self.debit("e2", 20)
            self.ledger.end_stream("e2")
            self.assertEqual(self.start("e3", host_id="c", session_id="C"), "daily_cap")

    def test_daily_cap_scales_with_plan_concurrency(self):
        self.host("c", plan_id="community")
        self.host("o", plan_id="organisation")
        now = self.clock()
        cap = self.ledger.daily_cap_seconds
        with mock.patch.dict(os.environ, {"ACCOUNT_DAILY_MINUTES_CAP": "600"}):
            self.assertEqual(cap(self.accounts.state("c", now), now), 600 * 60)
            self.assertEqual(cap(self.accounts.state("o", now), now), 10 * 600 * 60)

    def test_grace_pause_has_no_daily_cap_reason(self):
        self.host(plan_id="community", seconds_used=COMMUNITY_SECONDS - 1)
        with mock.patch.dict(os.environ, {"GRACE_BUFFER_MINUTES": "0"}):
            self.assertIsNone(self.start("s1"))
            result = self.debit("s1", 5)
        self.assertEqual(result.status, "paused")
        self.assertIsNone(result.reason)

    def test_one_debit_spans_subscription_trial_and_grace(self):
        self.host(plan_id="community", seconds_used=COMMUNITY_SECONDS - 4,
                  trial_used=FREE_TRIAL_SECONDS - 3)
        self.assertIsNone(self.start("s1"))
        result = self.debit("s1", 10)
        self.assertEqual(result.status, "grace_started")
        self.assertEqual(self.sub().seconds_used, COMMUNITY_SECONDS)
        self.assertEqual(self.accounts.hosts["h1"].trial_seconds_used, FREE_TRIAL_SECONDS)
        self.assertEqual(self.sub().grace_seconds_used, 3)
        self.assertEqual(result.grace_seconds_left, 1197)

    def test_enhanced_debit_straddling_the_allowance_edge(self):
        self.host(plan_id="pro", seconds_used=720 * 60 - 10)
        self.assertIsNone(self.start("s1", quality="enhanced"))
        result = self.debit("s1", 8)  # 16 billed: 10 allowance + 6 grace
        self.assertEqual(result.status, "grace_started")
        self.assertEqual(self.sub().seconds_used, 720 * 60)
        self.assertEqual(self.sub().grace_seconds_used, 6)

    def test_idle_stream_expires_after_timeout(self):
        self.host("c", plan_id="community")
        self.assertIsNone(self.start("c1", host_id="c"))
        self.debit("c1", 1)
        self.clock.now = NOW + timedelta(seconds=119)
        self.assertEqual(self.ledger.expire_idle(self.clock()), [])
        self.clock.now = NOW + timedelta(seconds=121)
        self.assertEqual(self.ledger.expire_idle(self.clock()), ["c1"])
        self.assertEqual(self.ledger.active_streams("c"), 0)
        self.assertIsNone(self.start("c2", host_id="c"))  # concurrency slot is free again
        with mock.patch.dict(os.environ, {"STREAM_IDLE_TIMEOUT_SECONDS": "10"}):
            self.clock.now = NOW + timedelta(seconds=132)
            self.assertEqual(self.ledger.expire_idle(self.clock()), ["c2"])

    def test_spend_estimate_counts_spend_passes(self):
        self.host("o", plan_id="organisation")
        self.assertIsNone(self.start("o1", host_id="o"))
        self.debit("o1", 60)
        with mock.patch.dict(os.environ, {"SPEND_PASSES": "1"}):
            one = self.ledger.spend_today_chf(self.clock())
        default = self.ledger.spend_today_chf(self.clock())
        self.assertAlmostEqual(default, 2 * one)

    def test_llm_usage_is_unmetered_telemetry(self):
        self.host(plan_id="community")
        self.ledger.record_llm_usage("h1", "S1", [("gpt-4o-mini", 100, 20)])
        db = FakeDb()
        asyncio.run(self.ledger.flush(db))
        rows = list(db.events.values())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "unmetered")
        self.assertEqual(rows[0]["kind"], "llm")
        self.assertEqual(rows[0]["prompt_tokens"], 100)
        self.assertEqual(self.sub().seconds_used, 0)

    def test_pass_counters_are_flushed(self):
        self.host(plan_id="free")
        event_pass = self.add_pass("h1", "p1", total=600)
        self.assertIsNone(self.start("s1", source="pass:p1"))
        self.debit("s1", 45)
        db = FakeDb()
        asyncio.run(self.ledger.flush(db))
        self.assertEqual(db.passes["p1"]["seconds_used"], 45)
        self.assertEqual(event_pass.seconds_used, 45)


class BillingOffTests(LedgerTestBase):
    billing_mode = "off"

    def test_billing_off_never_counts(self):
        self.host(plan_id="community")
        self.assertIsNone(self.start("s1"))
        self.assertIsNone(self.start("s2", host_id=None))
        result = self.debit("s1", 600)
        self.assertEqual(result.status, "ok")
        self.assertEqual(self.debit("unknown", 600).status, "ok")
        self.assertEqual(self.sub().seconds_used, 0)
        self.assertEqual(self.ledger.active_streams("h1"), 0)
        db = FakeDb()
        asyncio.run(self.ledger.flush(db))
        self.assertEqual(db.events, {})


if __name__ == "__main__":
    unittest.main()
