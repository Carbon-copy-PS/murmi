import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from backend.app import entitlements as E
from backend.app.entitlements import (
    AccountState,
    PassState,
    entitlements_for,
    retention_expiry,
    session_entitlements,
)

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)


def state(**kw):
    base = dict(
        host_id="h1", email_verified=True, plan_id="free", sub_status=None,
        period_start=None, period_end=None, past_due_since=None,
        seconds_used=0, grace_seconds_used=0, trial_seconds_used=0,
        passes=(), nonprofit=False,
    )
    base.update(kw)
    return AccountState(**base)


def valid_pass(**kw):
    base = dict(id="p1", expires_at=NOW + timedelta(days=10), seconds_total=10800,
                seconds_used=0, refunded=False)
    base.update(kw)
    return PassState(**base)


class EntitlementsForTests(unittest.TestCase):
    def test_unverified_email_blocks_ai(self):
        ent = entitlements_for(state(email_verified=False), NOW)
        self.assertFalse(ent.ai_allowed)
        self.assertEqual(ent.block_reason, "email_unverified")

    def test_free_has_30_minutes_once(self):
        ent = entitlements_for(state(), NOW)
        self.assertEqual(ent.trial_seconds_left, 1800)
        self.assertTrue(ent.ai_allowed)
        used = state(trial_seconds_used=1800)
        self.assertEqual(entitlements_for(used, NOW).trial_seconds_left, 0)
        later = entitlements_for(used, NOW + timedelta(days=31))
        self.assertEqual(later.trial_seconds_left, 0)

    def test_exhausted_blocks_after_grace(self):
        ent = entitlements_for(state(trial_seconds_used=1800, grace_seconds_used=1200), NOW)
        self.assertFalse(ent.ai_allowed)
        self.assertEqual(ent.block_reason, "allowance_exhausted")
        self.assertEqual(ent.grace_seconds_left, 0)

    def test_grace_keeps_ai_allowed(self):
        ent = entitlements_for(state(trial_seconds_used=1800, grace_seconds_used=300), NOW)
        self.assertEqual(ent.grace_seconds_left, 900)
        self.assertTrue(ent.ai_allowed)

    def test_paid_exhausted_can_use_unused_trial(self):
        ent = entitlements_for(
            state(plan_id="community", sub_status="active", seconds_used=10800), NOW)
        self.assertTrue(ent.ai_allowed)
        self.assertEqual(ent.trial_seconds_left, 1800)

    def test_naive_and_aware_datetimes_mix(self):
        naive_now = NOW.replace(tzinfo=None)
        p = valid_pass(expires_at=NOW.replace(tzinfo=None) + timedelta(days=1))
        ent = entitlements_for(state(passes=(p,)), NOW, session_source="pass:p1")
        self.assertEqual(ent.pass_seconds_left, 10800)
        ent = entitlements_for(state(passes=(p,)), naive_now, session_source="pass:p1")
        self.assertEqual(ent.pass_seconds_left, 10800)
        since = (NOW - timedelta(days=1)).replace(tzinfo=None)
        ent = entitlements_for(
            state(plan_id="pro", sub_status="past_due", past_due_since=since), NOW)
        self.assertTrue(ent.past_due)

    def test_community_full_allowance(self):
        ent = entitlements_for(state(plan_id="community", sub_status="active"), NOW)
        self.assertEqual(ent.effective_plan_id, "community")
        self.assertEqual(ent.subscription_seconds_left, 10800)

    def test_subscription_floor_at_zero(self):
        ent = entitlements_for(
            state(plan_id="community", sub_status="active", seconds_used=99999), NOW)
        self.assertEqual(ent.subscription_seconds_left, 0)

    def test_past_due_keeps_plan_for_7_days_then_free(self):
        since = NOW - timedelta(days=6, hours=21, minutes=36)  # 6.9 days
        ent = entitlements_for(
            state(plan_id="pro", sub_status="past_due", past_due_since=since), NOW)
        self.assertEqual(ent.effective_plan_id, "pro")
        self.assertTrue(ent.past_due)
        self.assertEqual(ent.past_due_days_left, 1)
        since = NOW - timedelta(days=7, minutes=15)
        ent = entitlements_for(
            state(plan_id="pro", sub_status="past_due", past_due_since=since), NOW)
        self.assertEqual(ent.effective_plan_id, "free")
        self.assertEqual(ent.retention_days, 2)

    def test_canceled_falls_back_to_free_without_touching_sessions(self):
        for status in ("canceled", "unpaid", "incomplete_expired", None):
            ent = entitlements_for(state(plan_id="pro", sub_status=status), NOW)
            self.assertEqual(ent.effective_plan_id, "free")
            self.assertEqual(ent.retention_days, 2)

    def test_event_pass_session_gets_pro_features(self):
        ent = entitlements_for(state(passes=(valid_pass(),)), NOW, session_source="pass:p1")
        self.assertTrue(ent.features.cohosts)
        self.assertIsNone(ent.retention_days)
        self.assertEqual(ent.pass_seconds_left, 10800)
        self.assertEqual(ent.subscription_seconds_left, 0)
        self.assertEqual(ent.trial_seconds_left, 0)

    def test_refunded_pass_gives_nothing(self):
        ent = entitlements_for(state(passes=(valid_pass(refunded=True),)), NOW, session_source="pass:p1")
        self.assertEqual(ent.pass_seconds_left, 0)
        self.assertEqual(ent.effective_plan_id, "free")

    def test_spent_or_expired_pass_keeps_features_but_stops_ai_time(self):
        # #26: the session keeps what the pass grants once its minutes or 30 days are
        # used up; only AI minutes stop (the account's own plan minutes never fund it).
        account = dict(plan_id="pro", sub_status="active", seconds_used=0)
        for p in (valid_pass(expires_at=NOW - timedelta(seconds=1)), valid_pass(seconds_used=10800)):
            ent = entitlements_for(state(passes=(p,), **account), NOW, session_source="pass:p1")
            self.assertEqual(ent.effective_plan_id, "event_pass")
            self.assertTrue(ent.features.cohosts)
            self.assertEqual(ent.max_cohosts, 4)
            self.assertIsNone(ent.retention_days)
            self.assertEqual(ent.pass_seconds_left, 0)
            self.assertEqual(ent.subscription_seconds_left, 0)
            self.assertEqual(ent.trial_seconds_left, 0)
        # Same on a Free account: features stay, no minutes appear from the trial.
        spent = valid_pass(seconds_used=10800)
        ent = entitlements_for(state(passes=(spent,)), NOW, session_source="pass:p1")
        self.assertEqual(ent.effective_plan_id, "event_pass")
        self.assertTrue(ent.features.cohosts)
        self.assertEqual(ent.trial_seconds_left, 0)

    def test_unused_time_does_not_roll_over(self):
        new_period = state(plan_id="pro", sub_status="active", seconds_used=0)
        self.assertEqual(entitlements_for(new_period, NOW).subscription_seconds_left, 720 * 60)

    def test_partner_without_custom_allowance_is_zero(self):
        ent = entitlements_for(state(plan_id="partner", sub_status="active"), NOW)
        self.assertEqual(ent.subscription_seconds_left, 0)
        ent = entitlements_for(
            state(plan_id="partner", sub_status="active", custom_allowance_minutes=100), NOW)
        self.assertEqual(ent.subscription_seconds_left, 6000)

    def test_grace_buffer_env(self):
        with mock.patch.dict(os.environ, {"GRACE_BUFFER_MINUTES": "5"}):
            ent = entitlements_for(state(), NOW)
        self.assertEqual(ent.grace_seconds_left, 300)


class RetentionTests(unittest.TestCase):
    def test_expiry(self):
        free = entitlements_for(state(), NOW)
        self.assertEqual(retention_expiry(free, 1000.0), 1000.0 + 2 * 86400)
        pro = entitlements_for(state(plan_id="pro", sub_status="active"), NOW)
        self.assertIsNone(retention_expiry(pro, 1000.0))


class SessionEntitlementsTests(unittest.TestCase):
    def tearDown(self):
        E.set_account_state_provider(None)

    def test_billing_enabled(self):
        with mock.patch.dict(os.environ, {"BILLING_MODE": "on", "STRIPE_SECRET_KEY": ""}):
            self.assertTrue(E.billing_enabled())
        with mock.patch.dict(os.environ, {"BILLING_MODE": "off", "STRIPE_SECRET_KEY": "sk"}):
            self.assertFalse(E.billing_enabled())
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk"}):
            os.environ.pop("BILLING_MODE", None)
            self.assertTrue(E.billing_enabled())
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": ""}):
            os.environ.pop("BILLING_MODE", None)
            self.assertFalse(E.billing_enabled())

    def test_billing_off_is_open(self):
        with mock.patch.dict(os.environ, {"BILLING_MODE": "off"}):
            for owner in (None, "h1"):
                ent = session_entitlements(SimpleNamespace(owner_host_id=owner), NOW)
                self.assertEqual(ent.effective_plan_id, "open")
                self.assertTrue(ent.ai_allowed)
                self.assertTrue(ent.features.cohosts and ent.features.byok)
                self.assertEqual(ent.features.branding, "shown")
                self.assertIsNone(ent.retention_days)
                self.assertEqual(ent.max_concurrent_streams, 10_000)

    def test_billing_on_ownerless(self):
        with mock.patch.dict(os.environ, {"BILLING_MODE": "on"}):
            ent = session_entitlements(SimpleNamespace(owner_host_id=None), NOW)
        self.assertFalse(ent.ai_allowed)
        self.assertEqual(ent.block_reason, "no_owner")

    def test_billing_on_uses_provider(self):
        seen = []

        def provider(host_id, now):
            seen.append(host_id)
            return state(host_id=host_id, plan_id="community", sub_status="active")

        E.set_account_state_provider(provider)
        with mock.patch.dict(os.environ, {"BILLING_MODE": "on"}):
            ent = session_entitlements(SimpleNamespace(owner_host_id="h9"), NOW)
        self.assertEqual(seen, ["h9"])
        self.assertEqual(ent.effective_plan_id, "community")

    def test_session_pass_source(self):
        E.set_account_state_provider(lambda h, n: state(host_id=h, passes=(valid_pass(),)))
        with mock.patch.dict(os.environ, {"BILLING_MODE": "on"}):
            ent = session_entitlements(
                SimpleNamespace(owner_host_id="h1", entitlement_source="pass:p1"), NOW)
        self.assertTrue(ent.features.cohosts)
        self.assertIsNone(ent.retention_days)
        self.assertEqual(ent.pass_seconds_left, 10800)

    def test_no_provider_warns_once(self):
        E._warned_no_provider = False
        with mock.patch.dict(os.environ, {"BILLING_MODE": "on"}):
            with self.assertLogs(E.__name__, "WARNING") as cm:
                session_entitlements(SimpleNamespace(owner_host_id="h"), NOW)
                session_entitlements(SimpleNamespace(owner_host_id="h"), NOW)
        self.assertEqual(len(cm.records), 1)

    def test_billing_on_no_account_blocks(self):
        E.set_account_state_provider(lambda h, n: None)
        with mock.patch.dict(os.environ, {"BILLING_MODE": "on"}):
            ent = session_entitlements(SimpleNamespace(owner_host_id="h9"), NOW)
        self.assertFalse(ent.ai_allowed)
        self.assertEqual(ent.block_reason, "no_owner")


if __name__ == "__main__":
    unittest.main()
