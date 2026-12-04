"""Read-only admin dashboard data (/api/admin/overview, /accounts, /accounts/{id}).

Behind `require_admin` like every other admin route. Never returns password hashes,
auth tokens or Stripe secrets. Partner enquiries are only emailed to ops (not stored),
so there is no enquiries endpoint.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from . import billing
from .accounts import AccountDirectory, Host, _utc, accounts
from .admin_auth import require_admin
from .db import NEVER_EXPIRES_SECONDS
from .entitlements import FREE_TRIAL_SECONDS, billing_enabled
from .plans import PLANS, get_plan

_log = logging.getLogger(__name__)

dashboard_router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)])

PAGE_SIZE_DEFAULT = 25
PAGE_SIZE_MAX = 100
# Statuses whose subscription is being paid for (past_due is still counted: it is owed).
PAYING_STATUSES = ("active", "trialing", "past_due")
NONPROFIT_DISCOUNT = Decimal("0.5")


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return _utc(dt).isoformat() if dt else None


def _live_hosts() -> list[Host]:
    return [h for h in accounts.hosts.values() if h.deleted_at is None]


def _nonprofit_current(host: Host, now: datetime) -> bool:
    until = _utc(host.nonprofit_until)
    return host.nonprofit_status == "approved" and (until is None or until > now)


def _monthly_value_chf(host: Host, sub, now: datetime) -> Optional[Decimal]:
    """Estimated monthly revenue of one subscription in CHF (list price; yearly / 12;
    the 50 % nonprofit coupon when it is current). None for custom (Partner) prices."""
    plan = get_plan(sub.plan_id)
    if plan is None or plan.billing != "monthly":
        return None
    if sub.term_end and plan.price_chf_yearly is not None:
        value = plan.price_chf_yearly / Decimal(12)
    elif plan.price_chf is not None:
        value = plan.price_chf
    else:
        return None
    if _nonprofit_current(host, now) and plan.nonprofit_eligible:
        value *= NONPROFIT_DISCOUNT
    return value


def _active_passes(host_id: str, now: datetime) -> list:
    return [
        p for p in accounts.passes.get(host_id, [])
        if p.refunded_at is None and _utc(p.expires_at) > now and p.seconds_used < p.seconds_total
    ]


def _account_row(host: Host, now: datetime) -> dict:
    sub = accounts.subscription(host.id)
    plan_id = sub.plan_id if sub else "free"
    view = AccountDirectory._allowance_view(host, sub, plan_id)
    trial_left = max(0, FREE_TRIAL_SECONDS - host.trial_seconds_used) // 60
    return {
        "id": host.id,
        "email": host.email,
        "verified": host.email_verified_at is not None,
        "planId": plan_id,
        "status": sub.status if sub else None,
        "currentPeriodEnd": _iso(sub.period_end) if sub else None,
        "termEnd": _iso(sub.term_end) if sub else None,
        "cancelAtPeriodEnd": bool(sub.cancel_at_period_end) if sub else False,
        "minutesUsed": view["minutesUsed"],
        "allowanceMinutes": view["allowanceMinutes"],
        "trialMinutesLeft": trial_left if host.email_verified_at is not None else None,
        "passMinutesLeft": sum(p.seconds_total - p.seconds_used for p in _active_passes(host.id, now)) // 60,
        "nonprofitStatus": host.nonprofit_status,
        "nonprofitUntil": _iso(host.nonprofit_until),
        "createdAt": _iso(host.created_at),
        "lastLoginAt": None,  # not tracked
    }


def _live_session_ids() -> tuple[set[str], set[str]]:
    """(sessions with someone connected, sessions recording now)."""
    from . import main  # late import: main imports routes_billing, which imports this

    connected = {sid for sid, s in main.sessions.sessions.items() if s.participants}
    recording = set(main.recording_streams)
    return connected, recording


async def _sessions_created(now: datetime) -> tuple[int, int]:
    from . import main

    cuts = [now - timedelta(days=7), now - timedelta(days=30)]
    db = accounts.db
    if db is not None and getattr(db, "enabled", False):
        try:
            counts = await db.count_sessions_created_since(cuts)
            if len(counts) == 2:
                return counts[0], counts[1]
        except Exception as exc:
            _log.warning("Admin overview: session counts failed: %s", exc)
    created = [s.created_at or 0 for s in main.sessions.sessions.values()]
    return (
        sum(1 for c in created if c >= cuts[0].timestamp()),
        sum(1 for c in created if c >= cuts[1].timestamp()),
    )


@dashboard_router.get("/overview")
async def admin_overview():
    now = datetime.now(timezone.utc)
    hosts = _live_hosts()
    by_plan = {plan_id: 0 for plan_id in PLANS}
    by_status: dict[str, int] = {}
    paying = 0
    mrr = Decimal(0)
    custom_paying = 0
    seconds_used = 0
    trial_accounts = 0
    passes_active = 0
    for host in hosts:
        sub = accounts.subscription(host.id)
        plan_id = sub.plan_id if sub else "free"
        by_plan[plan_id] = by_plan.get(plan_id, 0) + 1
        status = sub.status if sub else "none"
        by_status[status] = by_status.get(status, 0) + 1
        if sub is not None:
            seconds_used += sub.seconds_used
            if sub.status in PAYING_STATUSES:
                paying += 1
                value = _monthly_value_chf(host, sub, now)
                if value is None:
                    custom_paying += 1
                else:
                    mrr += value
        elif host.email_verified_at is not None and host.trial_seconds_used < FREE_TRIAL_SECONDS:
            trial_accounts += 1
        passes_active += len(_active_passes(host.id, now))
    connected, recording = _live_session_ids()
    created_7, created_30 = await _sessions_created(now)
    return {
        "generatedAt": now.isoformat(),
        "billingMode": "on" if billing_enabled() else "off",
        "accounts": {
            "total": len(hosts),
            "verified": sum(1 for h in hosts if h.email_verified_at is not None),
            "byPlan": by_plan,
            "byStatus": by_status,
        },
        "activePaying": paying,
        "mrrChf": float(round(mrr, 2)),
        "customPricedPaying": custom_paying,
        "minutesUsedThisPeriod": seconds_used // 60,
        "trialAccounts": trial_accounts,
        "pendingNonprofit": sum(1 for a in billing.applications.values() if a.status == "pending"),
        "eventPassesActive": passes_active,
        "sessionsCreated7d": created_7,
        "sessionsCreated30d": created_30,
        "liveRooms": len(connected | recording),
        "recordingRooms": len(recording),
    }


@dashboard_router.get("/accounts")
async def admin_accounts(q: str = "", plan: str = "", status: str = "", page: int = 1,
                         pageSize: int = PAGE_SIZE_DEFAULT):
    now = datetime.now(timezone.utc)
    page_size = max(1, min(int(pageSize), PAGE_SIZE_MAX))
    needle = q.strip().lower()[:320]
    rows = []
    for host in _live_hosts():
        if needle and needle not in host.email.lower() and needle != host.id.lower():
            continue
        sub = accounts.subscription(host.id)
        if plan and (sub.plan_id if sub else "free") != plan:
            continue
        if status and (sub.status if sub else "none") != status:
            continue
        rows.append(host)
    rows.sort(key=lambda h: _utc(h.created_at) or now, reverse=True)
    total = len(rows)
    pages = max(1, math.ceil(total / page_size))
    page = max(1, min(int(page), pages))
    start = (page - 1) * page_size
    return {
        "items": [_account_row(h, now) for h in rows[start:start + page_size]],
        "total": total,
        "page": page,
        "pageSize": page_size,
        "pages": pages,
    }


@dashboard_router.get("/accounts/{host_id}")
async def admin_account_detail(host_id: str):
    from . import main

    host = accounts.get(host_id)
    if host is None:
        raise HTTPException(status_code=404, detail={"code": "host_not_found"})
    now = datetime.now(timezone.utc)
    sub = accounts.subscription(host.id)
    payload = accounts.account_payload(host.id, now)
    connected, recording = _live_session_ids()

    db = accounts.db
    persisted = db is not None and getattr(db, "enabled", False)
    sessions_out = []
    usage = {}
    if persisted:
        try:
            rows = await db.list_sessions_for_owner(host.id, limit=20)
            sessions_out = [
                {
                    "id": r["id"],
                    "topic": r.get("topic"),
                    "createdAt": r.get("created_at"),
                    "expiresAt": r.get("expires_at"),
                    "archived": r.get("archived", False),
                    "billedMinutes": round((r.get("billed_seconds") or 0) / 60, 1),
                }
                for r in rows
            ]
            usage = await db.usage_summary_for_host(host.id, now - timedelta(days=30))
        except Exception as exc:
            _log.warning("Admin account detail: DB lookups failed: %s", exc)
    if not sessions_out:
        owned = sorted(
            (s for s in main.sessions.sessions.values() if s.owner_host_id == host.id),
            key=lambda s: s.created_at or 0, reverse=True,
        )[:20]
        sessions_out = [
            {"id": s.id, "topic": s.topic, "createdAt": s.created_at, "expiresAt": s.expires_at,
             "archived": bool(s.archived), "billedMinutes": None}
            for s in owned
        ]
    for item in sessions_out:
        created, expires = item.get("createdAt"), item.get("expiresAt")
        if created is not None and expires is not None and expires - created >= NEVER_EXPIRES_SECONDS * 0.99:
            item["expiresAt"] = None  # kept forever
        item["live"] = item["id"] in connected or item["id"] in recording
        item["recording"] = item["id"] in recording

    applications = sorted(
        (a for a in billing.applications.values() if a.host_id == host.id),
        key=lambda a: a.created_at, reverse=True,
    )
    return {
        **_account_row(host, now),
        "effectivePlanId": payload.get("planId"),
        "minutesLeft": payload.get("minutesLeft"),
        "pastDue": payload.get("pastDue"),
        "billingInterval": payload.get("billingInterval"),
        "pendingPlanId": sub.pending_plan_id if sub else None,
        "periodStart": _iso(sub.period_start) if sub else None,
        "pastDueSince": _iso(sub.past_due_since) if sub else None,
        "stripeCustomerId": host.stripe_customer_id,
        "stripeSubscriptionId": sub.stripe_subscription_id if sub else None,
        "customAllowanceMinutes": host.custom_allowance_minutes,
        "byok": host.byok,
        "passes": [
            {
                "id": p.id,
                "purchasedAt": _iso(p.purchased_at),
                "expiresAt": _iso(p.expires_at),
                "minutesTotal": p.seconds_total // 60,
                "minutesUsed": p.seconds_used // 60,
                "refunded": p.refunded_at is not None,
            }
            for p in accounts.passes.get(host.id, [])
        ],
        "nonprofitApplications": [
            {
                "id": a.id,
                "orgName": a.org_name,
                "status": a.status,
                "createdAt": _iso(a.created_at),
                "reviewedAt": _iso(a.reviewed_at),
            }
            for a in applications
        ],
        "sessions": sessions_out,
        "usageLast30Days": usage or None,
        "invoices": None,  # invoices live in Stripe only (not stored in our DB)
        "serverTime": time.time(),
    }
