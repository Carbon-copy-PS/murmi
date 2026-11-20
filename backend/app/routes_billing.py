"""HTTP routes for organiser accounts (/api/auth/*, /api/account) and Stripe billing
(/api/billing/*, /api/stripe/webhook)."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from pydantic import BaseModel

from . import billing
from .accounts import COOKIE_MAX_AGE_SECONDS, COOKIE_NAME, AccountError, accounts
from .db import NEVER_EXPIRES_SECONDS
from .entitlements import billing_enabled, entitlements_for
from .plans import get_plan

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


def set_host_cookie(response: Response, host_id: str, request: Request) -> None:
    response.set_cookie(
        COOKIE_NAME,
        accounts.cookie_for(host_id),
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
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
    base = _billing_base_url(request)
    if base is None:
        raise _not_configured()
    return_to = safe_return_path(body.returnTo)
    now = datetime.now(timezone.utc)
    subscription_mode = plan.id in billing.SUBSCRIPTION_PLANS
    try:
        if subscription_mode and billing.has_open_subscription(host_id) and host.stripe_customer_id:
            portal_url = await billing._call(
                gateway.create_portal, host.stripe_customer_id, base + return_to
            )
            raise HTTPException(status_code=409, detail={"code": "use_portal", "portalUrl": portal_url})
        customer = await billing._call(gateway.ensure_customer, host.id, host.email, host.stripe_customer_id)
        await billing.set_customer_id(host.id, customer)
        price_id = await billing._call(gateway.price_id, plan.stripe_lookup_key)
        cs_id, url = await billing._call(
            gateway.create_checkout,
            customer=customer,
            mode="subscription" if subscription_mode else "payment",
            price_id=price_id,
            host_id=host.id,
            success_url=base + _with_query(return_to, "checkout=success&cs={CHECKOUT_SESSION_ID}"),
            cancel_url=base + _with_query(return_to, "checkout=cancel"),
            coupon=billing.nonprofit_coupon_for(host, plan.id, now),
            idempotency_key=billing.checkout_idempotency_key(host.id, plan.id, now),
            automatic_tax=billing.prices_include_vat(),
        )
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
