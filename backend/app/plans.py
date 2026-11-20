"""Static host plans. Stripe price ids stay empty until billing is connected."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional


AUDIO_TOKENS_PER_MINUTE = 1200
AUDIO_SAMPLE_RATE = 24000
AUDIO_TOKENS_PER_SECOND = AUDIO_TOKENS_PER_MINUTE / 60.0


@dataclass(frozen=True)
class PlanFeatures:
    common_ground: bool
    common_ground_policy: bool
    common_ground_instructions: bool
    recommendations: bool
    recommendations_repeat: bool
    report_finalize: bool
    report_regenerate: bool
    public_results: bool
    basic_export: bool


@dataclass(frozen=True)
class Plan:
    id: str
    name: str
    price_usd: int
    period_days: int
    token_limit: int
    max_participants: Optional[int]
    max_hosts: int
    max_voting_lifetime_hours: float
    stripe_price_id: Optional[str]
    features: PlanFeatures


def _full_features() -> PlanFeatures:
    return PlanFeatures(
        common_ground=True,
        common_ground_policy=True,
        common_ground_instructions=True,
        recommendations=True,
        recommendations_repeat=True,
        report_finalize=True,
        report_regenerate=True,
        public_results=True,
        basic_export=True,
    )


TRIAL = Plan(
    id="trial",
    name="Trial",
    price_usd=0,
    period_days=14,
    token_limit=100_000,
    max_participants=40,
    max_hosts=3,
    max_voting_lifetime_hours=720.0,
    stripe_price_id=None,
    features=_full_features(),
)

CIRCLE = Plan(
    id="circle",
    name="Professional",
    price_usd=29,
    period_days=30,
    token_limit=1_200_000,
    max_participants=40,
    max_hosts=1,
    max_voting_lifetime_hours=72.0,
    stripe_price_id=None,
    features=PlanFeatures(
        common_ground=False,
        common_ground_policy=False,
        common_ground_instructions=False,
        recommendations=True,
        recommendations_repeat=False,
        report_finalize=True,
        report_regenerate=False,
        public_results=False,
        basic_export=True,
    ),
)

COMMONS = Plan(
    id="commons",
    name="Enterprise",
    price_usd=79,
    period_days=30,
    token_limit=4_800_000,
    max_participants=None,
    max_hosts=5,
    max_voting_lifetime_hours=720.0,
    stripe_price_id=None,
    features=_full_features(),
)

PLANS: dict[str, Plan] = {
    TRIAL.id: TRIAL,
    CIRCLE.id: CIRCLE,
    COMMONS.id: COMMONS,
}
PLAN_ORDER = (TRIAL.id, CIRCLE.id, COMMONS.id)


def get_plan(plan_id: str | None) -> Optional[Plan]:
    if not plan_id:
        return None
    return PLANS.get(plan_id)


def features_payload(features: PlanFeatures) -> dict:
    return {
        "commonGround": features.common_ground,
        "commonGroundPolicy": features.common_ground_policy,
        "commonGroundInstructions": features.common_ground_instructions,
        "recommendations": features.recommendations,
        "recommendationsRepeat": features.recommendations_repeat,
        "reportFinalize": features.report_finalize,
        "reportRegenerate": features.report_regenerate,
        "publicResults": features.public_results,
        "basicExport": features.basic_export,
    }


def plan_public(plan: Plan) -> dict:
    return {
        "id": plan.id,
        "name": plan.name,
        "priceUsd": plan.price_usd,
        "periodDays": plan.period_days,
        "tokenLimit": plan.token_limit,
        "maxParticipants": plan.max_participants,
        "maxHosts": plan.max_hosts,
        "maxVotingLifetimeHours": plan.max_voting_lifetime_hours,
        "stripePriceId": plan.stripe_price_id,
        "features": features_payload(plan.features),
    }


def pcm16_seconds(pcm: bytes, sample_rate: int = AUDIO_SAMPLE_RATE) -> float:
    if not pcm:
        return 0.0
    return (len(pcm) // 2) / float(sample_rate)


def audio_tokens_for_seconds(seconds: float) -> float:
    if seconds <= 0:
        return 0.0
    return seconds * AUDIO_TOKENS_PER_SECOND


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, len(text) // 4)


def room_has_capacity(
    occupant_count: int,
    *,
    returning: bool,
    max_participants: int | None,
) -> bool:
    """True when another person may enter. Returning members always may."""
    if max_participants is None:
        return True
    if returning:
        return True
    return occupant_count < max_participants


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
