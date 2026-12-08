import os

os.environ["POSTGRES_HOST"] = ""
os.environ["HOST_AUTH_SECRET"] = "test-secret"

import asyncio
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from fastapi.testclient import TestClient

from backend.app import mailer
from backend.app.accounts import EventPass, Subscription, accounts
from backend.app.db import NEVER_EXPIRES_SECONDS
from backend.app.entitlements import set_account_state_provider
from backend.app import main as app_main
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
        self.assertEqual(asyncio.run(app_main.purge_expired_sessions()), 0)
        self.assertIn(s.id, sessions.sessions)
        self.assertEqual(s.expires_at, before)

    def test_billing_off_upgrade_hook_is_noop(self):
        with mock.patch.dict(os.environ, {"BILLING_MODE": "off"}):
            self.assertEqual(asyncio.run(apply_retention_upgrade("nobody")), 0)


class FakeSessionStore:
    """In-memory stand-in for the four Database retention methods used by main."""

    CHILDREN = ("transcript_entries", "statements", "votes", "participants",
                "common_ground_runs", "report_snapshots")

    def __init__(self):
        self.rows = {}
        self.children = {}
        self.deleted_batches = []

    def put(self, session):
        self.rows[session.id] = {
            "id": session.id, "owner_host_id": session.owner_host_id,
            "created_at": session.created_at,
            "entitlement_source": session.entitlement_source,
            "expires_at": session.expires_at,
        }
        self.children[session.id] = {name: 2 for name in self.CHILDREN}

    async def expired_sessions(self, now, limit, exclude_ids=()):
        ts = now.timestamp()
        rows = sorted(
            (r for r in self.rows.values() if r["expires_at"] < ts and r["id"] not in exclude_ids),
            key=lambda r: r["expires_at"],
        )
        return [{k: v for k, v in r.items() if k != "expires_at"} for r in rows[:limit]]

    async def delete_expired_sessions(self, ids, now):
        ts = now.timestamp()
        gone = [i for i in ids if i in self.rows and self.rows[i]["expires_at"] < ts]
        for i in gone:
            del self.rows[i]
            del self.children[i]
        self.deleted_batches.append(list(gone))
        return gone

    async def raise_session_expiry(self, session_id, until):
        row = self.rows[session_id]
        row["expires_at"] = max(row["expires_at"], until.timestamp())


class PurgeTests(RetentionBase):
    def setUp(self):
        super().setUp()
        self.store = FakeSessionStore()
        ready = mock.patch.dict(app_main._retention_state, {"ready": True})
        ready.start()
        self.addCleanup(ready.stop)

    def _purge(self, at_offset_seconds, base=None):
        now = (base if base is not None else time.time()) + at_offset_seconds
        when = datetime.fromtimestamp(now, timezone.utc)
        with mock.patch.object(db, "enabled", True), \
                mock.patch.object(db, "expired_sessions", self.store.expired_sessions), \
                mock.patch.object(db, "delete_expired_sessions", self.store.delete_expired_sessions), \
                mock.patch.object(db, "raise_session_expiry", self.store.raise_session_expiry):
            return asyncio.run(app_main.purge_expired_sessions(when))

    def _owned(self, plan_id, email, **body):
        client = TestClient(app)
        self._signup(plan_id, email, client=client)
        response = client.post("/api/sessions", json={"topic": "T", **body})
        self.assertEqual(response.status_code, 200, response.text)
        s = sessions.get(response.json()["sessionId"])
        self.store.put(s)
        return s

    def test_free_session_deleted_after_48h_with_children(self):
        s = self._owned("free", "free@example.com")
        self.assertEqual(self._purge(47 * HOUR, s.created_at), 0)
        self.assertIn(s.id, self.store.rows)
        self.assertEqual(self._purge(48 * HOUR + 60, s.created_at), 1)
        self.assertNotIn(s.id, self.store.rows)
        self.assertNotIn(s.id, self.store.children)
        self.assertIsNone(sessions.get(s.id))  # in-memory copy dropped too

    def test_community_session_deleted_after_90d(self):
        s = self._owned("community", "community@example.com")
        self.assertEqual(self._purge(89 * DAY, s.created_at), 0)
        self.assertIn(s.id, self.store.rows)
        self.assertEqual(self._purge(90 * DAY + 60, s.created_at), 1)
        self.assertIsNone(sessions.get(s.id))

    def test_unlimited_sessions_never_purged(self):
        kept = [
            self._owned("pro", "pro@example.com"),
            self._owned("organisation", "org@example.com"),
            self._owned("partner", "partner@example.com"),
        ]
        host_id = self._signup("free", "pass@example.com", client=TestClient(app))
        now = accounts.clock()
        asyncio.run(accounts.save_event_pass(EventPass(
            id="passX", host_id=host_id, stripe_payment_intent_id="pi_x",
            purchased_at=now, expires_at=now + timedelta(days=30), seconds_total=180 * 60,
        )))
        pass_client = TestClient(app)
        pass_client.post("/api/auth/login", json={"email": "pass@example.com", "password": "password123"})
        response = pass_client.post("/api/sessions", json={"topic": "T", "usePassId": "passX"})
        self.assertEqual(response.status_code, 200, response.text)
        pass_session = sessions.get(response.json()["sessionId"])
        self.store.put(pass_session)
        kept.append(pass_session)
        self.assertEqual(self._purge(5 * 365 * DAY), 0)
        # Even with a wrongly short stored expiry (a missed upgrade hook), the current
        # plan or the pass wins: the expiry is raised instead of the row being deleted.
        for s in kept:
            self.store.rows[s.id]["expires_at"] = s.created_at + 2 * DAY
        self.assertEqual(self._purge(10 * DAY), 0)
        for s in kept:
            self.assertIn(s.id, self.store.rows)
            self.assertIsNotNone(sessions.get(s.id))
            self.assertGreater(self.store.rows[s.id]["expires_at"], time.time() + 50 * 365 * DAY)

    def test_upgraded_owner_keeps_old_free_session(self):
        s = self._owned("free", "upgrader@example.com")
        self._set_plan(s.owner_host_id, "community")  # upgrade hook not run
        self.assertEqual(self._purge(3 * DAY, s.created_at), 0)
        self.assertAlmostEqual(
            self.store.rows[s.id]["expires_at"], s.created_at + 90 * DAY, delta=5
        )
        self.assertAlmostEqual(s.expires_at, s.created_at + 90 * DAY, delta=5)

    def test_lapsed_community_session_kept_until_its_90_days(self):
        s = self._owned("community", "lapse@example.com")
        accounts.subscriptions[s.owner_host_id].status = "canceled"
        self.assertEqual(self._purge(60 * DAY, s.created_at), 0)
        self.assertIn(s.id, self.store.rows)

    def test_live_or_recording_sessions_skipped(self):
        live = self._owned("free", "live@example.com")
        recording = self._owned("free", "rec@example.com")
        idle = self._owned("free", "idle@example.com")
        live.participants["p1"] = mock.Mock()
        with mock.patch.dict(app_main.recording_streams, {recording.id: ("p2", "stream")}):
            self.assertEqual(self._purge(3 * DAY), 1)
        self.assertIn(live.id, self.store.rows)
        self.assertIn(recording.id, self.store.rows)
        self.assertNotIn(idle.id, self.store.rows)
        live.participants.clear()
        self.assertEqual(self._purge(3 * DAY), 2)

    def test_deletes_in_batches(self):
        made = [self._owned("free", f"b{i}@example.com") for i in range(5)]
        with mock.patch.object(app_main, "PURGE_BATCH_SIZE", 2):
            self.assertEqual(self._purge(3 * DAY), 5)
        self.assertEqual([len(b) for b in self.store.deleted_batches], [2, 2, 1])
        for s in made:
            self.assertIsNone(sessions.get(s.id))

    def test_billing_off_never_purges(self):
        s = self._owned("free", "off@example.com")
        with mock.patch.dict(os.environ, {"BILLING_MODE": "off", "SESSION_RETENTION_ENFORCED": ""}):
            self.assertEqual(self._purge(30 * DAY), 0)
        self.assertIn(s.id, self.store.rows)
        self.assertIsNotNone(sessions.get(s.id))

    def test_billing_off_with_opt_in_uses_session_ttl(self):
        with mock.patch.dict(os.environ, {"BILLING_MODE": "off", "SESSION_RETENTION_ENFORCED": "1"}):
            response = self.client.post("/api/sessions", json={"topic": "T"})
            s = sessions.get(response.json()["sessionId"])
            self.assertAlmostEqual(s.expires_at - s.created_at, db.ttl_seconds, delta=5)
            self.store.put(s)
            self.assertEqual(self._purge(db.ttl_seconds - HOUR, s.created_at), 0)
            self.assertEqual(self._purge(db.ttl_seconds + 60, s.created_at), 1)

    def test_no_purge_until_countdown_step_confirmed(self):
        s = self._owned("free", "notready@example.com")
        with mock.patch.dict(app_main._retention_state, {"ready": False}):
            self.assertEqual(self._purge(30 * DAY), 0)
        self.assertIn(s.id, self.store.rows)

    def test_memory_only_purge_when_no_database(self):
        with mock.patch.dict(os.environ, {"BILLING_MODE": "off", "SESSION_RETENTION_ENFORCED": "1"}):
            response = self.client.post("/api/sessions", json={"topic": "T"})
            s = sessions.get(response.json()["sessionId"])
            when = datetime.fromtimestamp(s.created_at + db.ttl_seconds + 60, timezone.utc)
            self.assertEqual(asyncio.run(app_main.purge_expired_sessions(when)), 1)
        self.assertIsNone(sessions.get(s.id))


class _CapturingSession:
    """Async SQLAlchemy session double that records statements (as existing db tests mock)."""

    def __init__(self, scalar_results):
        self.statements = []
        self.committed = False
        self.rolled_back = False
        self._scalars = list(scalar_results)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, stmt):
        self.statements.append(stmt)
        result = mock.Mock()
        result.rowcount = 3
        value = self._scalars.pop(0) if self._scalars else None
        result.scalar_one_or_none.return_value = value
        result.scalars.return_value.all.return_value = value or []
        return result

    async def commit(self):
        self.committed = True

    async def rollback(self):
        self.rolled_back = True


def _sql(stmt):
    from sqlalchemy.dialects import postgresql
    return str(stmt.compile(dialect=postgresql.dialect()))


class DatabaseRetentionSqlTests(unittest.TestCase):
    def _db(self, session):
        from backend.app.db import Database
        d = Database()
        d.enabled = True
        d._sessionmaker = lambda: session
        return d

    def test_grandfather_first_run_extends_and_records_marker(self):
        session = _CapturingSession(["retention_grandfather_v1"])
        result = asyncio.run(self._db(session).grandfather_retention())
        self.assertEqual(result, {"short": 3, "long": 3, "kept_ownerless": 3})
        self.assertTrue(session.committed)
        sql = [_sql(s) for s in session.statements]
        self.assertEqual(len(sql), 4)
        # ownerless legacy rows are kept (never expire), before the span-based steps
        self.assertIn("sessions.owner_host_id IS NULL", sql[1])
        self.assertIn("INSERT INTO maintenance_markers", sql[0])
        self.assertIn("ON CONFLICT (key) DO NOTHING", sql[0])
        for update_sql in sql[1:]:
            self.assertTrue(update_sql.startswith("UPDATE sessions SET expires_at="))
            # only ever raises: rows already beyond the new countdown are not matched
            self.assertIn("sessions.expires_at < ", update_sql)
            self.assertNotIn("DELETE", update_sql)

    def test_grandfather_second_run_is_noop(self):
        session = _CapturingSession([None])  # marker already present
        self.assertIsNone(asyncio.run(self._db(session).grandfather_retention()))
        self.assertEqual(len(session.statements), 1)
        self.assertTrue(session.rolled_back)
        self.assertFalse(session.committed)

    def test_delete_removes_children_then_session_under_lock(self):
        session = _CapturingSession([["abc123"]])
        now = datetime.now(timezone.utc)
        gone = asyncio.run(self._db(session).delete_expired_sessions(["abc123", "zzz"], now))
        self.assertEqual(gone, ["abc123"])
        sql = [_sql(s) for s in session.statements]
        self.assertIn("FOR UPDATE", sql[0])
        self.assertIn("sessions.expires_at < ", sql[0])
        deleted = [s.split()[2] for s in sql[1:]]
        self.assertEqual(deleted, [
            "votes", "statements", "transcript_entries", "participants",
            "common_ground_runs", "report_snapshots", "audit_events", "sessions",
        ])
        self.assertTrue(session.committed)

    def test_delete_nothing_confirmed_deletes_nothing(self):
        session = _CapturingSession([[]])
        gone = asyncio.run(self._db(session).delete_expired_sessions(["abc"], datetime.now(timezone.utc)))
        self.assertEqual(gone, [])
        self.assertEqual(len(session.statements), 1)

    def test_disabled_database_does_nothing(self):
        from backend.app.db import Database
        d = Database()
        d.enabled = False
        self.assertIsNone(asyncio.run(d.grandfather_retention()))
        self.assertEqual(asyncio.run(d.expired_sessions(datetime.now(timezone.utc), 10)), [])
        self.assertEqual(asyncio.run(d.delete_expired_sessions(["a"], datetime.now(timezone.utc))), [])


class StartupCountdownTests(unittest.TestCase):
    def test_startup_step_marks_ready_and_skips_when_off(self):
        with mock.patch.dict(app_main._retention_state, {"ready": False}), \
                mock.patch.dict(os.environ, {"BILLING_MODE": "off", "SESSION_RETENTION_ENFORCED": ""}), \
                mock.patch.object(db, "enabled", True), \
                mock.patch.object(db, "grandfather_retention", mock.AsyncMock()) as step:
            asyncio.run(app_main.grandfather_retention())
            step.assert_not_awaited()  # no marker written, so turning billing on later still runs it
            self.assertFalse(app_main._retention_state["ready"])
        with mock.patch.dict(app_main._retention_state, {"ready": False}), \
                mock.patch.dict(os.environ, {"BILLING_MODE": "on"}), \
                mock.patch.object(db, "enabled", True), \
                mock.patch.object(db, "grandfather_retention", mock.AsyncMock(return_value=None)):
            asyncio.run(app_main.grandfather_retention())  # already ran earlier: still ready
            self.assertTrue(app_main._retention_state["ready"])

    def test_failed_step_keeps_purge_off(self):
        with mock.patch.dict(app_main._retention_state, {"ready": False}), \
                mock.patch.dict(os.environ, {"BILLING_MODE": "on"}), \
                mock.patch.object(db, "enabled", True), \
                mock.patch.object(db, "grandfather_retention", mock.AsyncMock(side_effect=RuntimeError("x"))), \
                mock.patch.object(db, "expired_sessions", mock.AsyncMock()) as listing:
            asyncio.run(app_main.grandfather_retention())
            self.assertFalse(app_main._retention_state["ready"])
            self.assertEqual(asyncio.run(app_main.purge_expired_sessions()), 0)
            listing.assert_not_awaited()


@unittest.skipUnless(os.environ.get("MURMI_PG_TESTS") == "1", "set MURMI_PG_TESTS=1 to run against local Postgres")
class PostgresRetentionTests(unittest.TestCase):
    """Real SQL against the local Postgres from .env, inside a throwaway schema."""

    def test_grandfather_and_purge_on_real_postgres(self):
        asyncio.run(self._run())

    async def _run(self):
        import uuid as _uuid
        from dotenv import dotenv_values
        from sqlalchemy import text
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from backend.app.db import Base, Database

        env = dotenv_values(os.path.join(os.path.dirname(__file__), "..", "..", ".env"))
        schema = "retention_test_" + _uuid.uuid4().hex[:8]
        d = Database()
        d.host = env.get("POSTGRES_HOST") or "localhost"
        d.enabled = True
        with mock.patch.dict(os.environ, {k: v for k, v in env.items() if k.startswith("POSTGRES_") and v}):
            url = d._url()
        admin = create_async_engine(url)
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        d.engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        d._sessionmaker = async_sessionmaker(d.engine, expire_on_commit=False)
        try:
            async with d.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            now = datetime.now(timezone.utc)
            rows = {
                "free_old": (now - timedelta(days=5), timedelta(hours=48), "h1"),
                "free_new": (now - timedelta(hours=1), timedelta(hours=48), "h1"),
                "comm_old": (now - timedelta(days=200), timedelta(days=90), "h2"),
                "pro": (now - timedelta(days=400), timedelta(seconds=NEVER_EXPIRES_SECONDS), "h3"),
                # legacy self-host row: no owner, old 48 h TTL -> kept, never purged
                "legacy": (now - timedelta(days=150), timedelta(hours=48), None),
            }
            async with d.engine.begin() as conn:
                for sid, (created, span, owner) in rows.items():
                    await conn.execute(text(
                        "INSERT INTO sessions (id, owner_host_id, created_at, expires_at, current_round, threshold, "
                        "vote_type, voting_open, voting_lifetime_hours, report_status, report_version, "
                        "common_ground_mode, vote_comments_public, analysis_quality, ai_paused, recommendations_used) "
                        "VALUES (:id, :o, :c, :e, 1, 5, 'likert', true, 24, 'none', 0, 'policy', true, 'standard', false, 0)"
                    ), {"id": sid, "o": owner, "c": created, "e": created + span})
                    await conn.execute(text(
                        "INSERT INTO statements (id, session_id, text, round, approved, custom, tension, edited, created_at) "
                        "VALUES (:i, :s, 'x', 1, true, false, false, false, 0)"), {"i": sid + "_st", "s": sid})
                    await conn.execute(text(
                        "INSERT INTO votes (id, session_id, statement_id, participant_id, vote, voted_at) "
                        "VALUES (:i, :s, :st, 'p', 'agree', 0)"), {"i": sid + "_v", "s": sid, "st": sid + "_st"})
                    await conn.execute(text(
                        "INSERT INTO transcript_entries (id, session_id, ts, payload) VALUES (:i, :s, 0, '{}')"),
                        {"i": sid + "_t", "s": sid})
                    await conn.execute(text(
                        "INSERT INTO participants (id, session_id, client_id, name, auto_approve, is_host) "
                        "VALUES (:i, :s, 'c', 'n', false, false)"), {"i": sid + "_p", "s": sid})
                    await conn.execute(text(
                        "INSERT INTO common_ground_runs (id, session_id, payload, created_at) VALUES (:i, :s, '{}', now())"),
                        {"i": sid + "_cg", "s": sid})
                    await conn.execute(text(
                        "INSERT INTO report_snapshots (id, session_id, version, status, source_hash, source_language, "
                        "analysis_version, payload, created_at) VALUES (:i, :s, 1, 'draft_ready', 'h', 'en', 'v', '{}', now())"),
                        {"i": sid + "_r", "s": sid})

            first = await d.grandfather_retention(now)
            self.assertEqual(first, {"short": 2, "long": 1, "kept_ownerless": 1})
            self.assertIsNone(await d.grandfather_retention(now + timedelta(hours=1)))  # idempotent
            self.assertEqual(await d.expired_sessions(now, 100), [])  # nothing due on deploy
            expiries = {
                r[0]: r[1] for r in (await self._fetch(d, "SELECT id, expires_at FROM sessions"))
            }
            self.assertEqual(expiries["free_old"], now + timedelta(hours=48))
            self.assertEqual(expiries["free_new"], now + timedelta(hours=48))
            self.assertEqual(expiries["comm_old"], now + timedelta(days=90))
            self.assertEqual(
                expiries["legacy"], rows["legacy"][0] + timedelta(seconds=NEVER_EXPIRES_SECONDS)
            )

            later = now + timedelta(hours=49)
            due = [r["id"] for r in await d.expired_sessions(later, 100)]
            self.assertEqual(sorted(due), ["free_new", "free_old"])
            self.assertEqual(sorted(await d.delete_expired_sessions(due, later)), sorted(due))
            remaining = {r[0] for r in await self._fetch(d, "SELECT id FROM sessions")}
            self.assertEqual(remaining, {"comm_old", "pro", "legacy"})
            for table in ("statements", "votes", "transcript_entries", "participants",
                          "common_ground_runs", "report_snapshots"):
                left = {r[0] for r in await self._fetch(d, f"SELECT session_id FROM {table}")}
                self.assertEqual(left, {"comm_old", "pro", "legacy"}, table)
        finally:
            await d.engine.dispose()
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()

    async def _fetch(self, d, sql):
        from sqlalchemy import text
        async with d._sessionmaker() as s:
            return (await s.execute(text(sql))).all()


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
