"""HTTP routes for organiser accounts (/api/auth/*, /api/account) and Stripe billing
(/api/billing/*, /api/stripe/webhook)."""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from . import billing
from .admin_auth import require_admin
from .accounts import COOKIE_MAX_AGE_SECONDS, COOKIE_NAME, AccountError, accounts, verify_turnstile
from .db import NEVER_EXPIRES_SECONDS
from .entitlements import billing_enabled, entitlements_for
from .plans import BILLING_INTERVALS, get_plan, lookup_key_for

router = APIRouter()
_log = logging.getLogger(__name__)

_STATUS = {
    "email_taken": 409,
    "invalid_credentials": 401,
    "auth_required": 401,
    "signup_throttled": 429,
    "too_many_attempts": 429,
    "too_many_requests": 429,
    "billing_unavailable": 503,
}


class SignupRequest(BaseModel):
    email: str = ""
    password: str = ""
    turnstileToken: Optional[str] = None


class LoginRequest(BaseModel):
    email: str = ""
    password: str = ""


class TokenRequest(BaseModel):
    token: str = ""


class ForgotRequest(BaseModel):
    email: str = ""


class ResetRequest(BaseModel):
    token: str = ""
    password: str = ""


def account_http_error(exc: AccountError) -> HTTPException:
    return HTTPException(status_code=_STATUS.get(exc.code, 400), detail={"code": exc.code})


def cookie_host_id(cookies) -> str | None:
    token = cookies.get(COOKIE_NAME) if cookies is not None else None
    return accounts.host_id_from_cookie(token)


def _host_cookie_secure(request: Request) -> bool:
    """Secure over https, and always on a public deployment (decided from configuration,
    like the admin cookie), so it never depends on the proxy sending X-Forwarded-Proto."""
    from .main import is_public_deployment  # late import: main imports this module

    return request.url.scheme == "https" or is_public_deployment()


def set_host_cookie(response: Response, host_id: str, request: Request) -> None:
    # Host-only cookie for the API host. SameSite=Lax still sends it to api.murmi.org from
    # https://murmi.org (same site, different origin) on credentialed fetches and sockets.
    response.set_cookie(
        COOKIE_NAME,
        accounts.cookie_for(host_id),
        httponly=True,
        samesite="lax",
        secure=_host_cookie_secure(request),
        path="/",
        max_age=COOKIE_MAX_AGE_SECONDS,
    )


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _require_host(request: Request) -> str:
    host_id = cookie_host_id(request.cookies)
    if not host_id:
        raise HTTPException(status_code=401, detail={"code": "auth_required"})
    return host_id


@router.get("/api/auth/me")
async def auth_me(request: Request, background: BackgroundTasks):
    host_id = cookie_host_id(request.cookies)
    now = datetime.now(timezone.utc)
    if billing.needs_resync(host_id, now):
        # Re-fetch a stale subscription after the reply (missed webhooks self-heal).
        billing.mark_resync(host_id, now)
        background.add_task(billing.resync, host_id)
    await accounts.auto_verify_if_optional(host_id)
    return accounts.account_payload(host_id)


@router.post("/api/auth/signup")
async def auth_signup(body: SignupRequest, request: Request, response: Response):
    try:
        host = await accounts.signup(
            body.email, body.password, turnstile_token=body.turnstileToken, ip=_client_ip(request)
        )
    except AccountError as exc:
        raise account_http_error(exc) from exc
    set_host_cookie(response, host.id, request)
    return accounts.account_payload(host.id)


@router.post("/api/auth/login")
async def auth_login(body: LoginRequest, request: Request, response: Response):
    try:
        host = await accounts.authenticate(body.email, body.password)
        await accounts.auto_verify_if_optional(host.id)
    except AccountError as exc:
        raise account_http_error(exc) from exc
    set_host_cookie(response, host.id, request)
    return accounts.account_payload(host.id)


@router.post("/api/auth/logout")
async def auth_logout(response: Response):
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"authenticated": False}


@router.post("/api/auth/verify")
async def auth_verify(body: TokenRequest):
    try:
        await accounts.verify_email(body.token)
    except AccountError as exc:
        raise account_http_error(exc) from exc
    return {"verified": True}


@router.post("/api/auth/resend-verification")
async def auth_resend_verification(request: Request):
    host_id = _require_host(request)
    try:
        sent = await accounts.resend_verification(host_id)
    except AccountError as exc:
        raise account_http_error(exc) from exc
    return {"sent": sent}


@router.post("/api/auth/forgot")
async def auth_forgot(body: ForgotRequest, background: BackgroundTasks):
    # Same response, same timing for known and unknown emails: the work runs after the reply.
    background.add_task(accounts.request_password_reset, body.email)
    return {"ok": True}


@router.post("/api/auth/reset")
async def auth_reset(body: ResetRequest, request: Request, response: Response):
    try:
        host = await accounts.reset_password(body.token, body.password)
    except AccountError as exc:
        raise account_http_error(exc) from exc
    set_host_cookie(response, host.id, request)
    return accounts.account_payload(host.id)


@router.delete("/api/account")
async def delete_account(request: Request, response: Response):
    host_id = _require_host(request)
    try:
        await accounts.delete_account(host_id)
    except AccountError as exc:
        raise account_http_error(exc) from exc
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"deleted": True}


HISTORY_LIMIT = 200
_NEVER_EXPIRES_EPOCH = 4_000_000_000  # db rows keep a far-future expiry for "no expiry"


def _history_expiry(value) -> float | None:
    if value is None or value >= _NEVER_EXPIRES_EPOCH:
        return None
    return value


@router.get("/api/account/sessions")
async def account_sessions(request: Request):
    """The signed-in organiser's sessions (history), newest first. Timestamps are epoch seconds."""
    host_id = _require_host(request)
    from . import main  # late import: main imports this module

    from .metering import ledger

    items: dict[str, dict] = {}
    if main.db.enabled:
        for row in await main.db.list_sessions_for_owner(host_id, HISTORY_LIMIT):
            items[row["id"]] = {
                "id": row["id"],
                "topic": row.get("topic"),
                "createdAt": row.get("created_at"),
                "expiresAt": _history_expiry(row.get("expires_at")),
                "archived": bool(row.get("archived")),
                "billedSeconds": float(row.get("billed_seconds") or 0.0),
                "statementCount": int(row.get("statement_count") or 0),
                "participantCount": int(row.get("participant_count") or 0),
            }
    for session in list(main.sessions.sessions.values()):
        if session.owner_host_id != host_id:
            continue
        previous = items.get(session.id, {})
        items[session.id] = {
            "id": session.id,
            "topic": session.topic,
            "createdAt": session.created_at,
            "expiresAt": _history_expiry(session.expires_at),
            "archived": bool(session.archived),
            "billedSeconds": previous.get("billedSeconds", 0.0),
            "statementCount": len(session.statements),
            "participantCount": max(len(session.participant_names), len(session.participants)),
        }
    ordered = sorted(items.values(), key=lambda item: item["createdAt"] or 0, reverse=True)
    result = []
    for item in ordered[:HISTORY_LIMIT]:
        seconds = item.pop("billedSeconds") + ledger.pending_billed_seconds(item["id"])
        item["billedMinutes"] = round(seconds / 60, 1)
        result.append(item)
    return {"sessions": result}


class ArchiveRequest(BaseModel):
    archived: bool = True


@router.post("/api/account/sessions/{session_id}/archive")
async def archive_session(session_id: str, body: ArchiveRequest, request: Request):
    """Hide a session from the active list (kept forever) or bring it back. Owner only."""
    host_id = _require_host(request)
    from . import main  # late import: main imports this module

    session = main.sessions.get(session_id)
    if session is None or session.owner_host_id != host_id:
        raise HTTPException(status_code=404, detail={"code": "not_found"})
    ent = _owner_entitlements(host_id)
    if ent is None or not get_plan(ent.effective_plan_id).archive:
        raise HTTPException(status_code=403, detail={"code": "feature_locked"})
    session.archived = body.archived
    if main.db.enabled:
        if body.archived:
            await main.db.archive_session(session_id)
        else:
            await main.db.unarchive_session(session_id)
    return {"id": session_id, "archived": session.archived}


def _owner_entitlements(host_id: str, now: datetime | None = None):
    now = now or datetime.now(timezone.utc)
    state = accounts.state(host_id, now)
    return entitlements_for(state, now) if state is not None else None


async def apply_retention_upgrade(host_id: str, now: datetime | None = None) -> int:
    """Extend a host's sessions to its current plan retention. Only ever extends.

    Called after an upgrade (Stripe apply step). A downgrade or lapse never calls this
    in a way that shortens: expiries are only raised, so existing sessions are kept.
    Returns the number of sessions extended (database rows plus in-memory only sessions).
    """
    if not billing_enabled():
        return 0
    ent = _owner_entitlements(host_id, now)
    if ent is None:
        return 0
    from . import main  # late import: main imports this module

    days = ent.retention_days
    extended = 0
    if main.db.enabled:
        extended = await main.db.extend_owner_sessions(host_id, days)
    for session in list(main.sessions.sessions.values()):
        if session.owner_host_id != host_id or session.expires_at is None:
            continue
        target = session.created_at + (
            NEVER_EXPIRES_SECONDS if days is None else days * 86400
        )
        if target > session.expires_at:
            session.expires_at = target
            if not main.db.enabled:
                extended += 1
    return extended


# --- Stripe billing -------------------------------------------------------------

_DEFAULT_RETURN = "/dashboard"
_LOCAL_ORIGIN_HOSTS = ("localhost", "127.0.0.1", "[::1]", "::1")
_warned_origin_fallback = False


class CheckoutRequest(BaseModel):
    plan: str = ""
    interval: str = "monthly"  # "monthly" | "yearly" (subscriptions only)
    returnTo: Optional[str] = None


class ConfirmRequest(BaseModel):
    cs: str = ""


class PortalRequest(BaseModel):
    returnTo: Optional[str] = None


def safe_return_path(value) -> str:
    """A same-origin relative path, else /dashboard (no //host, schemes, backslashes,
    control characters or fragments)."""
    if not isinstance(value, str) or not value or len(value) > 512:
        return _DEFAULT_RETURN
    if not value.startswith("/") or value.startswith("//") or "\\" in value or "#" in value:
        return _DEFAULT_RETURN
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return _DEFAULT_RETURN
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc:
        return _DEFAULT_RETURN
    return value


def _with_query(path: str, query: str) -> str:
    return f"{path}{'&' if '?' in path else '?'}{query}"


def _billing_base_url(request: Request) -> Optional[str]:
    """PUBLIC_BASE_URL; when unset, a localhost Origin (local dev only), else None."""
    global _warned_origin_fallback
    configured = os.environ.get("PUBLIC_BASE_URL", "").strip()
    if configured:
        return configured.rstrip("/")
    origin = (request.headers.get("origin") or "").strip()
    parsed = urlparse(origin)
    if parsed.scheme in ("http", "https") and (parsed.hostname or "") in _LOCAL_ORIGIN_HOSTS:
        if not _warned_origin_fallback:
            _warned_origin_fallback = True
            _log.warning("PUBLIC_BASE_URL is unset; using the local Origin %s for Stripe return URLs", origin)
        return origin.rstrip("/")
    return None


def _not_configured() -> HTTPException:
    return HTTPException(status_code=503, detail={"code": "billing_not_configured"})


def _provider_error(exc: Exception) -> HTTPException:
    _log.error("Stripe call failed: %s", exc)
    return HTTPException(status_code=502, detail={"code": "payment_provider_error"})


def _billing_gateway():
    if not billing_enabled():
        raise _not_configured()
    gateway = billing.get_gateway()
    if gateway is None:
        raise _not_configured()
    return gateway


@router.get("/api/billing/config")
async def billing_config():
    return {
        "publishableKey": os.environ.get("STRIPE_PUBLISHABLE_KEY", "").strip(),
        "annualEnabled": billing.annual_enabled(),
        "pricesIncludeVat": billing.prices_include_vat(),
        "turnstileSiteKey": os.environ.get("TURNSTILE_SITE_KEY", "").strip(),
        "dpaUrl": os.environ.get("DPA_URL", "").strip(),
        "supportPriorityEmail": os.environ.get("SUPPORT_PRIORITY_EMAIL", "").strip(),
    }


@router.post("/api/billing/checkout")
async def billing_checkout(body: CheckoutRequest, request: Request):
    host_id = _require_host(request)
    gateway = _billing_gateway()
    host = accounts.get(host_id)
    if host is None:
        raise HTTPException(status_code=401, detail={"code": "auth_required"})
    if host.email_verified_at is None:
        raise HTTPException(status_code=403, detail={"code": "email_unverified"})
    plan = get_plan(body.plan) if body.plan in billing.CHECKOUT_PLANS else None
    if plan is None:
        raise HTTPException(status_code=400, detail={"code": "invalid_plan"})
    interval = body.interval or "monthly"
    if interval not in BILLING_INTERVALS:
        raise HTTPException(status_code=400, detail={"code": "invalid_interval"})
    if interval == "yearly" and (
        plan.id not in billing.SUBSCRIPTION_PLANS or lookup_key_for(plan, "yearly") is None
    ):
        raise HTTPException(status_code=400, detail={"code": "invalid_interval"})
    if interval == "yearly" and not billing.annual_enabled():
        raise HTTPException(status_code=400, detail={"code": "annual_unavailable"})
    base = _billing_base_url(request)
    if base is None:
        raise _not_configured()
    return_to = safe_return_path(body.returnTo)
    now = datetime.now(timezone.utc)
    subscription_mode = plan.id in billing.SUBSCRIPTION_PLANS
    try:
        if subscription_mode and billing.has_open_subscription(host_id):
            row = accounts.subscriptions.get(host_id)
            if not (row and row.stripe_subscription_id and host.stripe_customer_id):
                # A manual Partner row: nothing to manage in the portal; a Checkout
                # subscription must not overwrite it.
                raise HTTPException(status_code=409, detail={"code": "existing_subscription"})
            portal_url = await billing._call(
                gateway.create_portal, host.stripe_customer_id, base + return_to
            )
            raise HTTPException(status_code=409, detail={"code": "use_portal", "portalUrl": portal_url})
        customer = await billing._call(gateway.ensure_customer, host.id, host.email, host.stripe_customer_id)
        await billing.set_customer_id(host.id, customer)
        price_id = await billing._call(gateway.price_id, lookup_key_for(plan, interval))
        cs_id, url = await billing._call(
            gateway.create_checkout,
            customer=customer,
            mode="subscription" if subscription_mode else "payment",
            price_id=price_id,
            host_id=host.id,
            success_url=base + _with_query(return_to, "checkout=success&cs={CHECKOUT_SESSION_ID}"),
            cancel_url=base + _with_query(return_to, "checkout=cancel"),
            coupon=billing.nonprofit_coupon_for(host, plan.id, now),
            idempotency_key=billing.checkout_idempotency_key(host.id, plan.id, now, interval),
            automatic_tax=billing.prices_include_vat(),
            expires_at=billing.checkout_expires_at(now),
        )
        if subscription_mode:
            # Only one subscription checkout may be open: expire earlier tabs/plans.
            # Done after the (idempotent) create so a double click keeps its own session.
            try:
                await billing._call(gateway.expire_open_checkouts, customer, cs_id)
            except Exception as exc:
                _log.error("Could not expire older checkout sessions for %s: %s", host.id, exc)
    except HTTPException:
        raise
    except Exception as exc:
        raise _provider_error(exc) from exc
    if not url:
        # The reused (idempotent) session was already paid a moment ago.
        raise HTTPException(status_code=409, detail={"code": "checkout_completed", "id": cs_id})
    return {"id": cs_id, "url": url}


@router.post("/api/billing/confirm")
async def billing_confirm(body: ConfirmRequest, request: Request):
    """Activate from the success page without waiting for the webhook."""
    host_id = _require_host(request)
    gateway = _billing_gateway()
    if not body.cs or len(body.cs) > 255:
        raise HTTPException(status_code=400, detail={"code": "invalid_checkout_session"})
    try:
        cs = await billing._call(gateway.retrieve_checkout, body.cs)
    except Exception as exc:
        if billing._is_missing(exc):
            raise HTTPException(status_code=404, detail={"code": "checkout_not_found"}) from exc
        raise _provider_error(exc) from exc
    if cs.get("client_reference_id") != host_id:
        raise HTTPException(status_code=403, detail={"code": "checkout_forbidden"})
    if cs.get("status") != "complete":
        raise HTTPException(status_code=409, detail={"code": "checkout_incomplete"})
    try:
        applied = await billing.fulfil_checkout(cs, datetime.now(timezone.utc))
    except Exception as exc:
        raise _provider_error(exc) from exc
    if applied != host_id:
        raise HTTPException(status_code=403, detail={"code": "checkout_forbidden"})
    return accounts.account_payload(host_id)


@router.post("/api/billing/portal")
async def billing_portal(body: PortalRequest, request: Request):
    host_id = _require_host(request)
    gateway = _billing_gateway()
    host = accounts.get(host_id)
    if host is None or not host.stripe_customer_id:
        raise HTTPException(status_code=409, detail={"code": "no_billing_account"})
    base = _billing_base_url(request)
    if base is None:
        raise _not_configured()
    try:
        url = await billing._call(gateway.create_portal, host.stripe_customer_id,
                                  base + safe_return_path(body.returnTo))
    except Exception as exc:
        raise _provider_error(exc) from exc
    return {"url": url}


@router.post("/api/stripe/webhook")
async def stripe_webhook(request: Request):
    # Never accept unsigned events: no secret, no webhook.
    if not billing.webhook_configured():
        raise _not_configured()
    gateway = billing.get_gateway()
    if gateway is None:
        raise _not_configured()
    payload = await request.body()
    signature = request.headers.get("stripe-signature") or ""
    try:
        event = gateway.construct_event(payload, signature)
    except Exception:
        raise HTTPException(status_code=400, detail={"code": "invalid_signature"})
    event_id = event.get("id") or ""
    if not await billing.record_event(event_id, event.get("type") or "", datetime.now(timezone.utc)):
        return {"received": True, "duplicate": True}
    try:
        await billing.handle_event(event)
    except Exception as exc:
        _log.exception("Stripe event %s (%s) failed", event_id, event.get("type"))
        await billing.forget_event(event_id)
        raise HTTPException(status_code=500, detail={"code": "webhook_failed"}) from exc
    return {"received": True}


# --- Nonprofit & research programme, Partner contact ---------------------------------

_FIELD_LIMITS = {"orgName": 200, "registryOrWebsite": 500, "intendedUse": 2000}
PARTNER_INTERESTS = ("protocol", "sponsored_feature", "facilitation", "self_hosting", "sla", "ai_hours")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PARTNER_CONTACT_PER_HOUR = 5
_partner_contact_log: dict[str, list[float]] = {}


class NonprofitApplyRequest(BaseModel):
    orgName: str = ""
    registryOrWebsite: str = ""
    intendedUse: str = ""
    category: str = ""


class PartnerContactRequest(BaseModel):
    name: str = ""
    org: str = ""
    email: str = ""
    message: str = ""
    interest: str = ""
    turnstileToken: Optional[str] = None


def _application_payload(application) -> dict:
    return {
        "id": application.id,
        "orgName": application.org_name,
        "registryOrWebsite": application.registry_or_website,
        "intendedUse": application.intended_use,
        "category": application.category,
        "status": application.status,
        "createdAt": application.created_at.isoformat(),
    }


@router.post("/api/nonprofit/apply")
async def nonprofit_apply(body: NonprofitApplyRequest, request: Request):
    host_id = _require_host(request)
    values = {
        "orgName": body.orgName.strip(),
        "registryOrWebsite": body.registryOrWebsite.strip(),
        "intendedUse": body.intendedUse.strip(),
    }
    for name, value in values.items():
        if not value or len(value) > _FIELD_LIMITS[name]:
            raise HTTPException(status_code=400, detail={"code": "invalid_application", "field": name})
    if body.category not in billing.NONPROFIT_CATEGORIES:
        raise HTTPException(status_code=400, detail={"code": "invalid_application", "field": "category"})
    application = await billing.submit_nonprofit_application(
        host_id, values["orgName"], values["registryOrWebsite"], values["intendedUse"],
        body.category, datetime.now(timezone.utc),
    )
    if application is None:
        raise HTTPException(status_code=409, detail={"code": "application_pending"})
    return {"status": "pending"}


@router.get("/api/nonprofit/application")
async def nonprofit_application(request: Request):
    """The organiser's latest application (prefills the form on renewal) and discount status."""
    host_id = _require_host(request)
    host = accounts.get(host_id)
    latest = billing.latest_application(host_id)
    return {
        "nonprofitStatus": host.nonprofit_status if host else "none",
        "nonprofitUntil": host.nonprofit_until.isoformat() if host and host.nonprofit_until else None,
        "application": _application_payload(latest) if latest else None,
    }


@router.post("/api/partner/contact")
async def partner_contact(body: PartnerContactRequest, request: Request):
    if not await verify_turnstile(body.turnstileToken, _client_ip(request)):
        raise HTTPException(status_code=400, detail={"code": "turnstile_failed"})
    name, org, email, message = (v.strip() for v in (body.name, body.org, body.email, body.message))
    if (not name or len(name) > 200 or len(org) > 200 or not message or len(message) > 5000
            or not _EMAIL_RE.match(email) or len(email) > 320 or body.interest not in PARTNER_INTERESTS):
        raise HTTPException(status_code=400, detail={"code": "invalid_contact"})
    now = datetime.now(timezone.utc).timestamp()
    key = _client_ip(request) or "unknown"
    recent = [t for t in _partner_contact_log.get(key, []) if t > now - 3600]
    if len(recent) >= _PARTNER_CONTACT_PER_HOUR:
        raise HTTPException(status_code=429, detail={"code": "too_many_requests"})
    recent.append(now)
    _partner_contact_log[key] = recent
    if len(_partner_contact_log) > 10_000:
        _partner_contact_log.clear()
    await billing.notify_ops(
        f"Murmi: partner enquiry ({body.interest})",
        f"From: {name} <{email}>\nOrganisation: {org or '-'}\nInterest: {body.interest}\n\n{message}",
    )
    return {"sent": True}


# --- Admin (signed-in admin cookie, or Bearer $ADMIN_TOKEN; 404 when neither is configured).
# Sign-in, the cookie and the CSRF header live in admin_auth.py.

# Every route added to this router is behind the admin check.
admin_router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)])


class DecisionRequest(BaseModel):
    approve: bool
    note: str = ""


class InvoiceSubscriptionRequest(BaseModel):
    hostId: str = ""
    plan: str = ""
    daysUntilDue: int = 30
    replaceExisting: bool = False


class PartnerRequest(BaseModel):
    hostId: str = ""
    minutesPerMonth: int = 0
    byok: bool = False
    replaceExisting: bool = False


@admin_router.get("/nonprofit")
async def admin_nonprofit_list(status: str = "pending", page: int = 1, pageSize: int = 25):
    """Applications, paginated on the server.

    `status=pending` (default): pending, oldest first. `status=decided`: approved or
    rejected, newest decision first. `status=all`: pending first, then decided.
    """
    pending = sorted(
        (a for a in billing.applications.values() if a.status == "pending"),
        key=lambda a: a.created_at,
    )
    decided = sorted(
        (a for a in billing.applications.values() if a.status != "pending"),
        key=lambda a: a.reviewed_at or a.created_at, reverse=True,
    )
    if status == "decided":
        rows = decided
    elif status == "all":
        rows = pending + decided
    else:
        rows = pending
    page_size = max(1, min(int(pageSize), 100))
    total = len(rows)
    pages = max(1, -(-total // page_size))
    page = max(1, min(int(page), pages))
    start = (page - 1) * page_size
    items = []
    for application in rows[start:start + page_size]:
        host = accounts.get(application.host_id)
        items.append({**_application_payload(application), "hostId": application.host_id,
                      "email": host.email if host else None,
                      "reviewedAt": application.reviewed_at.isoformat() if application.reviewed_at else None,
                      "reviewerNote": application.reviewer_note})
    return {"applications": items, "total": total, "page": page, "pageSize": page_size, "pages": pages}


@admin_router.post("/nonprofit/{application_id}/decision")
async def admin_nonprofit_decision(application_id: str, body: DecisionRequest):
    application = billing.applications.get(application_id)
    if application is None:
        raise HTTPException(status_code=404, detail={"code": "not_found"})
    decided = await billing.decide_nonprofit_application(
        application_id, body.approve, body.note.strip()[:2000], datetime.now(timezone.utc)
    )
    if decided is None:
        raise HTTPException(status_code=409, detail={"code": "already_decided"})
    return {"id": decided.id, "status": decided.status}


@admin_router.post("/invoice-subscription")
async def admin_invoice_subscription(body: InvoiceSubscriptionRequest):
    gateway = _billing_gateway()  # noqa: F841 (503 when Stripe is not configured)
    if body.plan not in ("organisation", "partner") or not 1 <= body.daysUntilDue <= 365:
        raise HTTPException(status_code=400, detail={"code": "invalid_request"})
    if accounts.get(body.hostId) is None:
        raise HTTPException(status_code=404, detail={"code": "host_not_found"})
    try:
        return await billing.create_invoice_subscription(
            body.hostId, body.plan, body.daysUntilDue, datetime.now(timezone.utc),
            replace_existing=body.replaceExisting,
        )
    except billing.ExistingSubscription as exc:
        raise HTTPException(status_code=409, detail=exc.payload()) from exc
    except billing.ReplacementFailed as exc:
        _log.error("Admin replacement failed: %s", exc.__cause__)
        raise HTTPException(status_code=502, detail=exc.payload()) from exc
    except Exception as exc:
        raise _provider_error(exc) from exc


_INVOICE_ID_RE = re.compile(r"^in_[A-Za-z0-9_]{1,200}$")


@admin_router.post("/invoice/{invoice_id}/mark-paid")
async def admin_invoice_mark_paid(invoice_id: str):
    if not _INVOICE_ID_RE.match(invoice_id):
        raise HTTPException(status_code=404, detail={"code": "not_found"})
    gateway = _billing_gateway()
    try:
        await billing._call(gateway.pay_invoice_out_of_band, invoice_id)
    except Exception as exc:
        if billing._is_missing(exc):
            raise HTTPException(status_code=404, detail={"code": "not_found"}) from exc
        raise _provider_error(exc) from exc
    return {"paid": True, "invoiceId": invoice_id}


@admin_router.post("/partner")
async def admin_partner(body: PartnerRequest):
    if not 1 <= body.minutesPerMonth <= 1_000_000:
        raise HTTPException(status_code=400, detail={"code": "invalid_request"})
    if accounts.get(body.hostId) is None:
        raise HTTPException(status_code=404, detail={"code": "host_not_found"})
    try:
        await billing.set_partner(body.hostId, body.minutesPerMonth, body.byok, datetime.now(timezone.utc),
                                  replace_existing=body.replaceExisting)
    except billing.ExistingSubscription as exc:
        raise HTTPException(status_code=409, detail=exc.payload()) from exc
    except billing.ReplacementFailed as exc:
        _log.error("Admin replacement failed: %s", exc.__cause__)
        raise HTTPException(status_code=502, detail=exc.payload()) from exc
    except Exception as exc:
        raise _provider_error(exc) from exc
    return {"hostId": body.hostId, "planId": "partner", "minutesPerMonth": body.minutesPerMonth,
            "byok": body.byok}


class DebitRequest(BaseModel):
    hostId: str = ""
    seconds: int = 0


@admin_router.post("/debit")
async def admin_debit(body: DebitRequest):
    """Manual QA only: use up `seconds` of an organiser's discussion time.

    With a live stream on one of the host's sessions (the most recent), the seconds go
    through that stream exactly as audio would: 80 % warning, grace, pause. Without one,
    the account counters are debited directly. The owner gets fresh plan/billing state.
    """
    from .main import is_public_deployment  # late import: main imports this module

    if is_public_deployment():  # QA tool: never on a public deployment
        raise HTTPException(status_code=404, detail="Not Found")
    if not billing_enabled():
        raise HTTPException(status_code=409, detail={"code": "billing_off"})
    if not 1 <= body.seconds <= 1_000_000:
        raise HTTPException(status_code=400, detail={"code": "invalid_request"})
    if accounts.get(body.hostId) is None:
        raise HTTPException(status_code=404, detail={"code": "host_not_found"})
    from . import main  # late import: main imports this module
    from .metering import ledger

    now = datetime.now(timezone.utc)
    live = []
    for session_id, (_pid, stream_id) in list(main.recording_streams.items()):
        session = main.sessions.get(session_id)
        if session is not None and session.owner_host_id == body.hostId and ledger.has_stream(stream_id):
            live.append((session.created_at or 0, session, stream_id))
    if live:
        _created, session, stream_id = max(live, key=lambda item: item[0])
        result = ledger.debit_billed(stream_id, body.seconds, now)
        if result.status in ("paused", "blocked"):
            await main.pause_ai(session.id, result)
        else:
            main._billing_state_sent_at.pop(stream_id, None)  # no 15 s throttle for QA
            await main.report_debit(session, stream_id, result)
            await main.push_plan_usage(session.id, force=True)
        mode = "stream"
    else:
        result = ledger.debit_account(body.hostId, body.seconds, now)
        status = "grace" if result.status == "grace_started" else result.status
        for session in list(main.sessions.sessions.values()):
            if session.owner_host_id != body.hostId:
                continue
            await main.send_to_billing_owner(session, main._plan_payload(session, "plan_status"))
            await main.send_to_billing_owner(session, main._billing_state(status, result))
        mode = "account"
    payload = accounts.account_payload(body.hostId)
    return {
        "hostId": body.hostId,
        "mode": mode,
        "status": result.status,
        "minutesLeft": payload.get("minutesLeft"),
        "graceSecondsLeft": result.grace_seconds_left,
    }


router.include_router(admin_router)

from .admin_auth import auth_router as admin_auth_router  # noqa: E402
from .routes_admin import dashboard_router as admin_dashboard_router  # noqa: E402

router.include_router(admin_auth_router)
router.include_router(admin_dashboard_router)
