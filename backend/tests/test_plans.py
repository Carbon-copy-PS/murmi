import json
import unittest
from dataclasses import fields
from decimal import Decimal

from backend.app import plans
from backend.app.plans import PLANS, PUBLIC_PLAN_ORDER, Plan, get_plan, plan_public, pcm16_seconds


class PlanCatalogueTests(unittest.TestCase):
    def test_public_order_and_prices(self):
        public = [PLANS[plan_id] for plan_id in PUBLIC_PLAN_ORDER]
        self.assertEqual([p.id for p in public], ["free", "community", "pro", "organisation"])
        self.assertEqual(
            [p.price_chf for p in public],
            [Decimal(0), Decimal(12), Decimal(39), Decimal(149)],
        )
        self.assertTrue(all(isinstance(p.price_chf, Decimal) for p in public))
        self.assertEqual(PLANS["event_pass"].price_chf, Decimal(19))
        self.assertIsNone(PLANS["partner"].price_chf)
        self.assertIs(PLANS["community"].recommended, True)
        self.assertEqual([p.id for p in PLANS.values() if p.recommended], ["community"])

    def test_allowances_minutes(self):
        self.assertEqual(PLANS["free"].allowance_minutes, 30)
        self.assertEqual(PLANS["community"].allowance_minutes, 180)
        self.assertEqual(PLANS["pro"].allowance_minutes, 720)
        self.assertEqual(PLANS["organisation"].allowance_minutes, 3000)
        self.assertEqual(PLANS["event_pass"].allowance_minutes, 180)
        self.assertIsNone(PLANS["partner"].allowance_minutes)

    def test_billing_kinds_retention_and_limits(self):
        self.assertEqual(
            {p.id: p.billing for p in PLANS.values()},
            {
                "free": "free",
                "community": "monthly",
                "pro": "monthly",
                "organisation": "monthly",
                "event_pass": "one_time",
                "partner": "custom",
            },
        )
        self.assertEqual(PLANS["free"].retention_days, 2)
        self.assertEqual(PLANS["community"].retention_days, 90)
        for plan_id in ("pro", "organisation", "event_pass", "partner"):
            self.assertIsNone(PLANS[plan_id].retention_days)
        self.assertTrue(PLANS["organisation"].archive)
        self.assertFalse(PLANS["pro"].archive)
        streams = {p.id: p.max_concurrent_streams for p in PLANS.values()}
        self.assertEqual(
            streams,
            {"free": 1, "community": 1, "pro": 1, "event_pass": 1, "organisation": 10, "partner": 10},
        )
        cohosts = {p.id: p.max_cohosts for p in PLANS.values()}
        self.assertEqual(
            cohosts,
            {"free": 0, "community": 0, "pro": 4, "event_pass": 4, "organisation": 10, "partner": 10},
        )
        self.assertEqual(
            {p.id: p.stripe_lookup_key for p in PLANS.values()},
            {
                "free": None,
                "community": "murmi_community_monthly",
                "pro": "murmi_pro_monthly",
                "organisation": "murmi_organisation_monthly",
                "event_pass": "murmi_event_pass",
                "partner": None,
            },
        )

    def test_participants_never_capped(self):
        self.assertNotIn("max_participants", {f.name for f in fields(Plan)})
        for plan in PLANS.values():
            self.assertFalse(hasattr(plan, "max_participants"))
            self.assertNotIn("maxParticipants", plan_public(plan))
        self.assertFalse(hasattr(plans, "room_has_capacity"))

    def test_old_plan_ids_do_not_resolve(self):
        for old in ("trial", "circle", "commons", "", None):
            self.assertIsNone(get_plan(old))
        self.assertIs(get_plan("pro"), PLANS["pro"])

    def test_feature_matrix_matches_brief(self):
        order = ["free", "community", "pro", "organisation", "partner", "event_pass"]
        yes_no = {
            # feature: plans that have it
            "custom_cg_instructions": {"community", "pro", "organisation", "partner", "event_pass"},
            "pdf_export": {"community", "pro", "organisation", "partner", "event_pass"},
            "data_export": {"pro", "organisation", "partner", "event_pass"},
            "presenter_mode": {"community", "pro", "organisation", "partner", "event_pass"},
            "cohosts": {"pro", "organisation", "partner", "event_pass"},
            "facilitator_review": {"pro", "organisation", "partner", "event_pass"},
            "templates": {"pro", "organisation", "partner", "event_pass"},
            "team_workspace": {"organisation", "partner"},
            "parallel_rooms": {"organisation", "partner"},
            "workshop_structure": {"organisation", "partner"},
            "research_export": {"organisation", "partner"},
            "audit_log": {"organisation", "partner"},
            "invoice_billing": {"organisation", "partner"},
            "priority_support": {"organisation", "partner"},
            "enhanced_analysis": {"pro", "organisation", "partner", "event_pass"},
            "transcription_model_choice": {"pro", "organisation", "partner", "event_pass"},
            "byok": {"partner"},
        }
        feature_names = {f.name for f in fields(plans.PlanFeatures)}
        self.assertEqual(feature_names, set(yes_no) | {"branding"})
        for feature, having in yes_no.items():
            for plan_id in order:
                self.assertIs(
                    getattr(PLANS[plan_id].features, feature),
                    plan_id in having,
                    f"{feature} on {plan_id}",
                )
        self.assertEqual(
            [PLANS[p].features.branding for p in ("free", "community", "pro", "organisation")],
            ["shown", "shown", "removed", "own_logo"],
        )
        self.assertEqual(PLANS["event_pass"].features.branding, "removed")
        self.assertEqual(PLANS["partner"].features.branding, "own_logo")

    def test_no_token_words_in_public_payload(self):
        for plan in PLANS.values():
            self.assertNotIn("token", json.dumps(plan_public(plan)).lower())

    def test_public_payload_shape(self):
        payload = plan_public(PLANS["pro"])
        self.assertEqual(payload["id"], "pro")
        self.assertEqual(payload["priceChf"], 39)
        self.assertEqual(payload["allowanceMinutes"], 720)
        self.assertEqual(payload["retentionDays"], None)
        self.assertIs(payload["features"]["presenterMode"], True)
        self.assertEqual(payload["features"]["branding"], "removed")
        text = json.dumps(payload)
        self.assertNotIn("murmi_pro_monthly", text)
        self.assertNotIn("stripe", text.lower())
        json.dumps(plan_public(PLANS["partner"]))  # None price serialises

    def test_nonprofit_eligibility(self):
        eligible = {p.id for p in PLANS.values() if p.nonprofit_eligible}
        self.assertEqual(eligible, {"community", "pro", "organisation"})

    def test_pcm16_seconds_kept(self):
        self.assertEqual(pcm16_seconds(b"\x00\x00" * 24000), 1.0)
        self.assertEqual(pcm16_seconds(b""), 0.0)


if __name__ == "__main__":
    unittest.main()
