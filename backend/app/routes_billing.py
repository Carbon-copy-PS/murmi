"""HTTP routes for organiser accounts (/api/auth/*, /api/account)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from pydantic import BaseModel

from .accounts import COOKIE_MAX_AGE_SECONDS, COOKIE_NAME, AccountError, accounts, sign_host_token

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
        sign_host_token(host_id),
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
