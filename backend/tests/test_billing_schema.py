import unittest

from backend.app.db import Base


def _cols(table):
    return set(Base.metadata.tables[table].columns.keys())


class BillingSchemaTests(unittest.TestCase):
    def test_hosts_columns(self):
        self.assertTrue({
            "email_verified_at", "canonical_email", "stripe_customer_id", "nonprofit_status",
            "nonprofit_until", "trial_seconds_used", "brand_logo_url", "deleted_at",
            "signup_ip_hash",
        } <= _cols("hosts"))

    def test_subscriptions_columns(self):
        self.assertTrue({
            "stripe_subscription_id", "status", "cancel_at_period_end", "seconds_used",
            "grace_seconds_used", "past_due_since", "pending_plan_id",
        } <= _cols("subscriptions"))

    def test_usage_event_columns(self):
        self.assertTrue({
            "stream_id", "seconds_raw", "seconds_billed", "model", "prompt_tokens",
            "completion_tokens", "source",
        } <= _cols("usage_events"))

    def test_session_columns(self):
        self.assertTrue({
            "entitlement_source", "analysis_quality", "transcription_model", "ai_paused",
            "room_group_id", "archived_at", "template_id",
        } <= _cols("sessions"))

    def test_new_tables(self):
        expected = {
            "event_passes": {"id", "host_id", "stripe_payment_intent_id", "purchased_at",
                             "expires_at", "seconds_total", "seconds_used", "refunded_at"},
            "stripe_events": {"id", "type", "received_at"},
            "nonprofit_applications": {"id", "host_id", "org_name", "registry_or_website",
                                       "intended_use", "category", "status", "created_at",
                                       "reviewed_at", "reviewer_note"},
            "auth_tokens": {"token_hash", "host_id", "purpose", "expires_at", "used_at"},
            "session_templates": {"id", "host_id", "workspace_id", "name", "config", "created_at"},
            "workspaces": {"id", "name", "owner_host_id", "created_at"},
            "workspace_members": {"workspace_id", "host_id", "role", "invited_email", "joined_at"},
            "audit_events": {"id", "session_id", "actor", "kind", "payload", "created_at"},
        }
        for table, cols in expected.items():
            self.assertIn(table, Base.metadata.tables, table)
            self.assertTrue(cols <= _cols(table), f"{table}: {cols - _cols(table)}")

    def test_unique_and_defaults(self):
        t = Base.metadata.tables
        self.assertTrue(t["hosts"].c.stripe_customer_id.unique or any(
            i.unique and "stripe_customer_id" in i.columns for i in t["hosts"].indexes))
        self.assertTrue(t["event_passes"].c.stripe_payment_intent_id.unique)
        self.assertEqual(str(t["hosts"].c.nonprofit_status.server_default.arg), "none")
        self.assertEqual(str(t["sessions"].c.analysis_quality.server_default.arg), "standard")


if __name__ == "__main__":
    unittest.main()
