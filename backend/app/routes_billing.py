"""HTTP routes for organiser accounts (/api/auth/*, /api/account)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from pydantic import BaseModel

from .accounts import COOKIE_MAX_AGE_SECONDS, COOKIE_NAME, AccountError, accounts

router = APIRouter()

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
async def auth_me(request: Request):
    return accounts.account_payload(cookie_host_id(request.cookies))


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
            "archived": bool(previous.get("archived", False)),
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
