"""Static v2 plan catalogue (CHF). Stripe is referenced by lookup key only."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Literal, Optional


PlanId = Literal["free", "community", "pro", "organisation", "event_pass", "partner"]

AUDIO_TOKENS_PER_MINUTE = 1200
AUDIO_SAMPLE_RATE = 24000
AUDIO_TOKENS_PER_SECOND = AUDIO_TOKENS_PER_MINUTE / 60.0


@dataclass(frozen=True)
class PlanFeatures:
    custom_cg_instructions: bool
    pdf_export: bool
    data_export: bool
    presenter_mode: bool
    cohosts: bool
    facilitator_review: bool
    templates: bool
    branding: Literal["shown", "removed", "own_logo"]
    team_workspace: bool
    parallel_rooms: bool
    workshop_structure: bool
    research_export: bool
    audit_log: bool
    invoice_billing: bool
    priority_support: bool
    enhanced_analysis: bool
    transcription_model_choice: bool
    byok: bool


@dataclass(frozen=True)
class Plan:
    id: PlanId
    name: str
    price_chf: Optional[Decimal]
    billing: Literal["free", "monthly", "one_time", "custom"]
    allowance_minutes: Optional[int]  # None = custom (partner)
    retention_days: Optional[int]  # None = unlimited
    archive: bool
    max_concurrent_streams: int
    max_cohosts: int
    stripe_lookup_key: Optional[str]
    nonprofit_eligible: bool
    recommended: bool
    features: PlanFeatures
    # Annual billing (behind ANNUAL_BILLING_ENABLED): about 17% off twelve months.
    # The allowance still resets monthly within a yearly term.
    price_chf_yearly: Optional[Decimal] = None
    stripe_lookup_key_yearly: Optional[str] = None


_NO_FEATURES = PlanFeatures(
    custom_cg_instructions=False,
    pdf_export=False,
    data_export=False,
    presenter_mode=False,
    cohosts=False,
    facilitator_review=False,
    templates=False,
    branding="shown",
    team_workspace=False,
    parallel_rooms=False,
    workshop_structure=False,
    research_export=False,
    audit_log=False,
    invoice_billing=False,
    priority_support=False,
    enhanced_analysis=False,
    transcription_model_choice=False,
    byok=False,
)

_FREE_FEATURES = _NO_FEATURES
_COMMUNITY_FEATURES = replace(
    _NO_FEATURES,
    custom_cg_instructions=True,
    pdf_export=True,
    presenter_mode=True,
)
_PRO_FEATURES = replace(
    _COMMUNITY_FEATURES,
    data_export=True,
    cohosts=True,
    facilitator_review=True,
    templates=True,
    branding="removed",
    enhanced_analysis=True,
    transcription_model_choice=True,
)
_ORGANISATION_FEATURES = replace(
    _PRO_FEATURES,
    branding="own_logo",
    team_workspace=True,
    parallel_rooms=True,
    workshop_structure=True,
    research_export=True,
    audit_log=True,
    invoice_billing=True,
    priority_support=True,
)
_PARTNER_FEATURES = replace(_ORGANISATION_FEATURES, byok=True)

FREE = Plan(
    id="free",
    name="Free",
    price_chf=Decimal(0),
    billing="free",
    allowance_minutes=30,
    retention_days=2,
    archive=False,
    max_concurrent_streams=1,
    max_cohosts=0,
    stripe_lookup_key=None,
    nonprofit_eligible=False,
    recommended=False,
    features=_FREE_FEATURES,
)

COMMUNITY = Plan(
    id="community",
    name="Community",
    price_chf=Decimal(12),
    billing="monthly",
    allowance_minutes=180,
    retention_days=90,
    archive=False,
    max_concurrent_streams=1,
    max_cohosts=0,
    stripe_lookup_key="murmi_community_monthly",
    nonprofit_eligible=True,
    recommended=True,
    features=_COMMUNITY_FEATURES,
    price_chf_yearly=Decimal(119),
    stripe_lookup_key_yearly="murmi_community_yearly",
)

PRO = Plan(
    id="pro",
    name="Pro",
    price_chf=Decimal(39),
    billing="monthly",
    allowance_minutes=720,
    retention_days=None,
    archive=False,
    max_concurrent_streams=1,
    max_cohosts=4,
    stripe_lookup_key="murmi_pro_monthly",
    nonprofit_eligible=True,
    recommended=False,
    features=_PRO_FEATURES,
    price_chf_yearly=Decimal(389),
    stripe_lookup_key_yearly="murmi_pro_yearly",
)

ORGANISATION = Plan(
    id="organisation",
    name="Organisation",
    price_chf=Decimal(149),
    billing="monthly",
    allowance_minutes=3000,
    retention_days=None,
    archive=True,
    max_concurrent_streams=10,
    max_cohosts=10,
    stripe_lookup_key="murmi_organisation_monthly",
    nonprofit_eligible=True,
    recommended=False,
    features=_ORGANISATION_FEATURES,
    price_chf_yearly=Decimal(1489),
    stripe_lookup_key_yearly="murmi_organisation_yearly",
)

EVENT_PASS = Plan(
    id="event_pass",
    name="Event Pass",
    price_chf=Decimal(19),
    billing="one_time",
    allowance_minutes=180,
    retention_days=None,
    archive=False,
    max_concurrent_streams=1,
    max_cohosts=4,
    stripe_lookup_key="murmi_event_pass",
    nonprofit_eligible=False,
    recommended=False,
    features=_PRO_FEATURES,
)

PARTNER = Plan(
    id="partner",
    name="Partner",
    price_chf=None,
    billing="custom",
    allowance_minutes=None,
    retention_days=None,
    archive=True,
    max_concurrent_streams=10,
    max_cohosts=10,
    stripe_lookup_key=None,
    nonprofit_eligible=False,
    recommended=False,
    features=_PARTNER_FEATURES,
)

PLANS: dict[str, Plan] = {
    plan.id: plan for plan in (FREE, COMMUNITY, PRO, ORGANISATION, EVENT_PASS, PARTNER)
}
PUBLIC_PLAN_ORDER = ("free", "community", "pro", "organisation")


BILLING_INTERVALS = ("monthly", "yearly")


def lookup_key_for(plan: Plan, interval: str = "monthly") -> Optional[str]:
    """The Stripe price lookup key for `plan` billed per `interval`."""
    if interval == "yearly":
        return plan.stripe_lookup_key_yearly
    return plan.stripe_lookup_key


def plan_for_lookup_key(lookup_key: Optional[str]) -> Optional[Plan]:
    """The plan behind a monthly or yearly price lookup key (the same plan for both)."""
    if not lookup_key:
        return None
    for plan in PLANS.values():
        if lookup_key in (plan.stripe_lookup_key, plan.stripe_lookup_key_yearly):
            return plan
    return None


def get_plan(plan_id: str | None) -> Optional[Plan]:
    if not plan_id:
        return None
    return PLANS.get(plan_id)


def features_payload(features: PlanFeatures) -> dict:
    return {
        "customCgInstructions": features.custom_cg_instructions,
        "pdfExport": features.pdf_export,
        "dataExport": features.data_export,
        "presenterMode": features.presenter_mode,
        "cohosts": features.cohosts,
        "facilitatorReview": features.facilitator_review,
        "templates": features.templates,
        "branding": features.branding,
        "teamWorkspace": features.team_workspace,
        "parallelRooms": features.parallel_rooms,
        "workshopStructure": features.workshop_structure,
        "researchExport": features.research_export,
        "auditLog": features.audit_log,
        "invoiceBilling": features.invoice_billing,
        "prioritySupport": features.priority_support,
        "enhancedAnalysis": features.enhanced_analysis,
        "transcriptionModelChoice": features.transcription_model_choice,
        "byok": features.byok,
    }


def _price_json(price: Optional[Decimal]):
    if price is None:
        return None
    return int(price) if price == price.to_integral_value() else float(price)


def plan_public(plan: Plan) -> dict:
    """Client-safe plan description: minutes, never tokens; no Stripe identifiers."""
    return {
        "id": plan.id,
        "name": plan.name,
        "priceChf": _price_json(plan.price_chf),
        "priceChfYearly": _price_json(plan.price_chf_yearly),
        "billing": plan.billing,
        "allowanceMinutes": plan.allowance_minutes,
        "retentionDays": plan.retention_days,
        "archive": plan.archive,
        "maxConcurrentStreams": plan.max_concurrent_streams,
        "maxCohosts": plan.max_cohosts,
        "nonprofitEligible": plan.nonprofit_eligible,
        "recommended": plan.recommended,
        "features": features_payload(plan.features),
    }


EVENT_PASS_VALID_DAYS = 30


def event_pass_public() -> dict:
    """The Event Pass as a separate offer: one-time price, minutes, validity, features."""
    plan = EVENT_PASS
    return {
        "id": plan.id,
        "name": plan.name,
        "priceChf": _price_json(plan.price_chf),
        "billing": plan.billing,
        "minutes": plan.allowance_minutes,
        "validityDays": EVENT_PASS_VALID_DAYS,
        "retentionDays": plan.retention_days,
        "maxCohosts": plan.max_cohosts,
        "nonprofitEligible": plan.nonprofit_eligible,
        "features": features_payload(plan.features),
    }


def pcm16_seconds(pcm: bytes, sample_rate: int = AUDIO_SAMPLE_RATE) -> float:
    if not pcm:
        return 0.0
    return (len(pcm) // 2) / float(sample_rate)


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, len(text) // 4)


# --- Cost estimation (self-contained; independent of plan definitions) ---

# (model, prompt_tokens, completion_tokens)
LlmUsage = tuple[str, int, int]

# USD per 1M tokens: (input, output)
COST_TABLE: dict[str, tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.00, 8.00),
    "gpt-4o": (2.50, 10.00),
}

# USD per audio minute
TRANSCRIPTION_COST_PER_MINUTE: dict[str, float] = {
    "gpt-4o-transcribe": 0.006,
    "gpt-4o-mini-transcribe": 0.003,
    "whisper-1": 0.006,
}


def _usd_to_chf() -> float:
    try:
        return float(os.environ.get("USD_TO_CHF", "0.9"))
    except ValueError:
        return 0.9


def estimate_cost_chf(
    usages: list[LlmUsage], audio_seconds: float, transcription_model: str
) -> float:
    usd = 0.0
    for model, prompt_tokens, completion_tokens in usages:
        in_rate, out_rate = COST_TABLE.get(model, COST_TABLE["gpt-4o-mini"])
        usd += (prompt_tokens * in_rate + completion_tokens * out_rate) / 1_000_000
    per_minute = TRANSCRIPTION_COST_PER_MINUTE.get(
        transcription_model, TRANSCRIPTION_COST_PER_MINUTE["gpt-4o-transcribe"]
    )
    usd += (max(0.0, audio_seconds) / 60.0) * per_minute
    return usd * _usd_to_chf()
