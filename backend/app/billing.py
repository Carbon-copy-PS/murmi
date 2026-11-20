"""Feature gate bridge. Accounts live in accounts.py; Stripe arrives in a later task."""

from __future__ import annotations

from datetime import datetime, timezone

from .entitlements import session_entitlements


# v1 feature names the v2 brief makes available on every plan.
_UNIVERSAL_FEATURES = frozenset({
    "common_ground",
    "common_ground_policy",
    "recommendations",
    "recommendations_repeat",
    "report_finalize",
    "report_regenerate",
    "public_results",
    "basic_export",
})
_RENAMED_FEATURES = {"common_ground_instructions": "custom_cg_instructions"}


def allows_feature(session, feature: str, now: datetime | None = None) -> bool:
    """v1 feature names resolved against the session's v2 entitlements."""
    if feature in _UNIVERSAL_FEATURES:
        return True
    ent = session_entitlements(session, now or datetime.now(timezone.utc))
    name = _RENAMED_FEATURES.get(feature, feature)
    value = getattr(ent.features, name, False)
    if isinstance(value, bool):
        return value
    return False
