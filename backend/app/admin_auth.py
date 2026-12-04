"""Admin sign-in for /api/admin/*: one operator account configured in the environment.

Configuration (read per request, so tests can patch os.environ):
- ADMIN_EMAIL + ADMIN_PASSWORD_HASH (preferred in production; `pbkdf2$<salt>$<digest>` as
  made by accounts.hash_password) or ADMIN_PASSWORD (plaintext, compared in constant time).
  When ADMIN_PASSWORD_HASH is set, ADMIN_PASSWORD is ignored.
- ADMIN_TOKEN (optional): `Authorization: Bearer <ADMIN_TOKEN>` for scripts and tests.

With neither configured, every /api/admin/* route answers 404.

A successful login sets the httpOnly cookie `murmi_admin` (`v1.<issued_ms>.<sig>`, 8 hours,
SameSite=Strict, Path=/api/admin). The signature covers the admin email and a fingerprint
of the configured password (or hash), so changing either invalidates every outstanding
cookie. Logout records an "admin session epoch": cookies issued at or before it are dead.
The epoch is kept in memory (single worker) and in Postgres when it is enabled.
Cookie-authenticated requests that change state must carry `X-Murmi-Admin: 1`.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import logging
import os
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .accounts import _secret, accounts, normalize_email, verify_password

_log = logging.getLogger(__name__)

ADMIN_COOKIE_NAME = "murmi_admin"
ADMIN_COOKIE_PATH = "/api/admin"
ADMIN_COOKIE_MAX_AGE_SECONDS = 8 * 3600
ADMIN_CSRF_HEADER = "x-murmi-admin"
ADMIN_LOGIN_FAILURES_MAX = 5
ADMIN_LOGIN_FAILURE_WINDOW_SECONDS = 15 * 60
# Across all addresses: past this many failures in the window, sign-in is slowed to one
# attempt per ADMIN_GLOBAL_SLOW_SECONDS (queued), never hard-locked. Bearer ADMIN_TOKEN
# is not slowed, so it stays the break-glass way in.
ADMIN_GLOBAL_FAILURES_MAX = 50
ADMIN_GLOBAL_SLOW_SECONDS = 3.0
ADMIN_GLOBAL_MAX_WAIT_SECONDS = 30.0
ADMIN_TOKEN_MIN = 32
ADMIN_TOKEN_MIN_DISTINCT = 16
# Throttle table bound: past this many keys the oldest (least recently failed) go first.
# Evicting a key only hands that address the 5 attempts a fresh address has anyway.
ADMIN_THROTTLE_MAX_KEYS = 20_000
ADMIN_PASSWORD_MIN = 16
ADMIN_EPOCH_KEY = "admin_session_epoch"
_PASSWORD_INPUT_MAX = 1024
_SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
_LOCAL_HOSTNAMES = ("localhost", "127.0.0.1", "::1")


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def admin_email() -> str:
    return normalize_email(_env("ADMIN_EMAIL"))


def _password_hash_setting() -> str:
    return _env("ADMIN_PASSWORD_HASH")


def _password_setting() -> str:
    # Not stripped beyond the env helper: a password with surrounding spaces is unlikely
    # and .env editors trim them anyway.
    return _env("ADMIN_PASSWORD")


def login_configured() -> bool:
    return bool(admin_email() and (_password_hash_setting() or _password_setting()))


def admin_token() -> str:
    return _env("ADMIN_TOKEN")


def admin_configured() -> bool:
    return login_configured() or bool(admin_token())


def valid_password_hash(value: str) -> bool:
    parts = (value or "").split("$")
    if len(parts) != 3 or parts[0] != "pbkdf2":
        return False
    try:
        return len(bytes.fromhex(parts[1])) >= 8 and len(bytes.fromhex(parts[2])) == 32
    except ValueError:
        return False


def config_problems() -> list[str]:
    """Problems with the admin settings (for startup_safety_checks)."""
    problems = []
    token = admin_token()
    if token and (len(token) < ADMIN_TOKEN_MIN or len(set(token)) < ADMIN_TOKEN_MIN_DISTINCT):
        problems.append(f"ADMIN_TOKEN is shorter than {ADMIN_TOKEN_MIN} characters or has fewer than "
                        f"{ADMIN_TOKEN_MIN_DISTINCT} distinct characters")
    if not _env("ADMIN_EMAIL"):
        return problems
    hashed = _password_hash_setting()
    if hashed:
        if not valid_password_hash(hashed):
            problems.append("ADMIN_PASSWORD_HASH is not in the pbkdf2$<salt>$<digest> format")
    elif not _password_setting():
        problems.append("ADMIN_EMAIL is set but neither ADMIN_PASSWORD nor ADMIN_PASSWORD_HASH is (admin sign-in is off)")
    elif len(_password_setting()) < ADMIN_PASSWORD_MIN:
        problems.append(f"ADMIN_PASSWORD is shorter than {ADMIN_PASSWORD_MIN} characters")
    return problems


# --- Cookie -------------------------------------------------------------------

def _cookie_key() -> bytes:
    """A key of its own, derived from HOST_AUTH_SECRET (host cookies cannot be replayed)."""
    return hmac.new(_secret(), b"murmi-admin-cookie-v1", hashlib.sha256).digest()


def _credential_fingerprint() -> str:
    material = _password_hash_setting() or _password_setting()
    return hashlib.sha256(f"{admin_email()}\n{material}".encode("utf-8")).hexdigest()


def _sign(issued_ms: int) -> str:
    payload = f"admin.v1.{admin_email()}.{issued_ms}.{_credential_fingerprint()}"
    return hmac.new(_cookie_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _now_ms() -> int:
    return int(time.time() * 1000)


class _State:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.epoch_ms = 0
        self.epoch_loaded = False
        # throttle key -> failure times, ordered by last failure (oldest first), so expired
        # keys are pruned from the front in O(expired) and eviction is oldest-first.
        self.failures: "OrderedDict[str, deque]" = OrderedDict()
        self.global_failures: deque = deque()  # time-ordered
        self.prune_steps = 0  # entries examined by pruning (tests assert it stays small)
        self.next_slow_slot = 0.0
        self.loopback_warned = False
        self.clock = time.time


state = _State()


def reset_state() -> None:
    """Forget the logout epoch and throttles (tests)."""
    state.reset()


def make_cookie(issued_ms: Optional[int] = None) -> str:
    issued = int(issued_ms if issued_ms is not None else _now_ms())
    issued = max(issued, state.epoch_ms + 1)
    return f"v1.{issued}.{_sign(issued)}"


def cookie_valid(value: Optional[str], now_ms: Optional[int] = None) -> bool:
    if not value or not login_configured() or value.count(".") != 2:
        return False
    version, issued_s, sig = value.split(".")
    if version != "v1" or not (issued_s.isascii() and issued_s.isdigit() and len(issued_s) <= 16):
        return False
    issued = int(issued_s)
    if not hmac.compare_digest(_sign(issued), sig):
        return False
    current = int(now_ms if now_ms is not None else _now_ms())
    if issued > current + 60_000 or current - issued > ADMIN_COOKIE_MAX_AGE_SECONDS * 1000:
        return False
    return issued > state.epoch_ms


async def _db():
    db = accounts.db
    return db if db is not None and getattr(db, "enabled", False) else None


async def ensure_epoch_loaded() -> None:
    """Read the persisted logout epoch once per process."""
    if state.epoch_loaded:
        return
    db = await _db()
    if db is not None:
        try:
            stored = await db.get_marker_time(ADMIN_EPOCH_KEY)
        except Exception as exc:  # keep admin usable; the in-memory epoch still applies
            _log.warning("Could not load the admin session epoch: %s", exc)
            return
        if stored is not None:
            state.epoch_ms = max(state.epoch_ms, int(stored.timestamp() * 1000))
    state.epoch_loaded = True


async def revoke_all_sessions() -> None:
    state.epoch_ms = max(_now_ms(), state.epoch_ms + 1)
    db = await _db()
    if db is not None:
        try:
            await db.set_marker_time(
                ADMIN_EPOCH_KEY, datetime.fromtimestamp(state.epoch_ms / 1000, tz=timezone.utc)
            )
        except Exception as exc:
            _log.error("Could not persist the admin session epoch: %s", exc)


def _cookie_secure(request: Request) -> bool:
    """Secure over https, and always on a public deployment (decided from configuration,
    not from the Host header, which a reverse proxy may rewrite to 127.0.0.1)."""
    from .main import is_public_deployment  # late import: main imports this module

    return request.url.scheme == "https" or is_public_deployment()


def set_admin_cookie(response: Response, request: Request) -> None:
    response.set_cookie(
        ADMIN_COOKIE_NAME,
        make_cookie(),
        httponly=True,
        samesite="strict",
        secure=_cookie_secure(request),
        path=ADMIN_COOKIE_PATH,
        max_age=ADMIN_COOKIE_MAX_AGE_SECONDS,
    )


def clear_admin_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        ADMIN_COOKIE_NAME,
        path=ADMIN_COOKIE_PATH,
        httponly=True,
        samesite="strict",
        secure=_cookie_secure(request),
    )


# --- Checks -------------------------------------------------------------------

def _bearer_supplied(request: Request) -> Optional[str]:
    header = request.headers.get("authorization") or ""
    scheme, _, supplied = header.partition(" ")
    return supplied.strip() if scheme.lower() == "bearer" else None


def _bearer_check(request: Request) -> bool:
    """True for the right ADMIN_TOKEN. A wrong one counts as a failure for the caller's
    address (per-address limit only: the global slowdown never applies to Bearer)."""
    expected = admin_token()
    supplied = _bearer_supplied(request)
    if not expected or supplied is None:
        return False
    key = "bearer:" + throttle_key(_client_ip(request))  # own bucket: failed logins never block it
    now = state.clock()
    if _recent_failures(key, now) >= ADMIN_LOGIN_FAILURES_MAX:
        _log.warning("Admin Bearer throttled for %s", key)
        raise HTTPException(status_code=429, detail={"code": "too_many_attempts"})
    ok = hmac.compare_digest(
        hashlib.sha256(supplied.encode("utf-8")).digest(),
        hashlib.sha256(expected.encode("utf-8")).digest(),
    )
    if not ok:
        _note_failure(key, now, global_count=False)
        _log.warning("Admin Bearer token refused from %s", key)
    return ok


async def admin_identity(request: Request) -> Optional[dict]:
    """{'via': 'token'|'cookie', 'email': ...} for an authenticated admin, else None."""
    if _bearer_check(request):
        return {"via": "token", "email": None}
    await ensure_epoch_loaded()
    if cookie_valid(request.cookies.get(ADMIN_COOKIE_NAME)):
        return {"via": "cookie", "email": admin_email()}
    return None


async def require_admin(request: Request) -> dict:
    if not admin_configured():
        raise HTTPException(status_code=404, detail="Not Found")
    identity = await admin_identity(request)
    if identity is None:
        raise HTTPException(status_code=401, detail={"code": "admin_unauthorized"})
    if (identity["via"] == "cookie" and request.method.upper() not in _SAFE_METHODS
            and request.headers.get(ADMIN_CSRF_HEADER) != "1"):
        raise HTTPException(status_code=403, detail={"code": "admin_csrf"})
    return identity


def _client_ip(request: Request) -> str:
    # Uvicorn's ProxyHeadersMiddleware already resolves X-Forwarded-For from trusted
    # proxies (FORWARDED_ALLOW_IPS); never parse the header here (it is spoofable).
    return request.client.host if request.client else "unknown"


def throttle_key(ip: str) -> str:
    """IPv4 per address; IPv6 per /64 (one host usually owns a whole /64)."""
    try:
        address = ipaddress.ip_address((ip or "").strip("[]"))
    except ValueError:
        return ip or "unknown"
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network((address, 64), strict=False))
    return str(address)


def _prune(now: float) -> None:
    """Drop keys whose last failure left the window, from the oldest end only."""
    cutoff = now - ADMIN_LOGIN_FAILURE_WINDOW_SECONDS
    failures = state.failures
    while failures:
        key, times = next(iter(failures.items()))
        state.prune_steps += 1
        if times and times[-1] > cutoff:
            break
        failures.popitem(last=False)
    while state.global_failures and state.global_failures[0] <= cutoff:
        state.prune_steps += 1
        state.global_failures.popleft()


def _recent_failures(key: str, now: float) -> int:
    """Failures of `key` inside the window (each key holds at most the limit's worth)."""
    _prune(now)
    cutoff = now - ADMIN_LOGIN_FAILURE_WINDOW_SECONDS
    times = state.failures.get(key)
    return sum(1 for t in times if t > cutoff) if times else 0


def _recent_global_failures(now: float) -> int:
    _prune(now)
    return len(state.global_failures)


def _note_failure(key: str, now: float, *, global_count: bool = True) -> None:
    times = state.failures.get(key)
    if times is None:
        times = state.failures[key] = deque(maxlen=ADMIN_LOGIN_FAILURES_MAX)
    times.append(now)
    state.failures.move_to_end(key)
    while len(state.failures) > ADMIN_THROTTLE_MAX_KEYS:
        state.failures.popitem(last=False)
    if global_count:
        state.global_failures.append(now)


def _forget_failure(key: str, now: float) -> None:
    """Undo one reserved attempt (it succeeded)."""
    for bucket in (state.failures.get(key), state.global_failures):
        if bucket and now in bucket:
            bucket.remove(now)


def _warn_if_loopback(ip: str) -> None:
    """On a public deployment, sign-in from loopback means the proxy does not forward
    the client address: every visitor then shares one throttle bucket."""
    if state.loopback_warned:
        return
    try:
        loopback = ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return
    from .main import is_public_deployment

    if loopback and is_public_deployment():
        state.loopback_warned = True
        _log.warning("Admin sign-in arrives from %s on a public deployment: the reverse proxy is "
                     "probably not sending X-Forwarded-For (see docs/billing-runbook.md, 'Admin')", ip)


def _check_password(supplied: str) -> bool:
    supplied = supplied[:_PASSWORD_INPUT_MAX + 1]
    hashed = _password_hash_setting()
    if hashed:
        return verify_password(supplied, hashed)
    expected = _password_setting()
    return hmac.compare_digest(
        hashlib.sha256(supplied.encode("utf-8")).digest(),
        hashlib.sha256(expected.encode("utf-8")).digest(),
    )


async def check_login(email: str, password: str) -> bool:
    email_ok = hmac.compare_digest(
        hashlib.sha256(normalize_email(email).encode("utf-8")).digest(),
        hashlib.sha256(admin_email().encode("utf-8")).digest(),
    )
    # Always check the password too, so a wrong email takes as long as a wrong password.
    password_ok = await asyncio.to_thread(_check_password, password or "")
    return email_ok and password_ok


# --- Routes -------------------------------------------------------------------

class AdminLoginRequest(BaseModel):
    email: str = Field("", max_length=320)
    password: str = Field("", max_length=_PASSWORD_INPUT_MAX)


auth_router = APIRouter(prefix="/api/admin")


def _require_configured() -> None:
    if not admin_configured():
        raise HTTPException(status_code=404, detail="Not Found")


def _dev_tools_enabled() -> bool:
    from .main import is_public_deployment  # late import: main imports this module

    return not is_public_deployment()


@auth_router.post("/login")
async def admin_login(body: AdminLoginRequest, request: Request, response: Response):
    _require_configured()
    if not login_configured():
        raise HTTPException(status_code=401, detail={"code": "admin_unauthorized"})
    ip = _client_ip(request)
    key = throttle_key(ip)
    _warn_if_loopback(ip)
    now = state.clock()
    if _recent_failures(key, now) >= ADMIN_LOGIN_FAILURES_MAX:
        _log.warning("Admin sign-in throttled for %s", key)
        raise HTTPException(status_code=429, detail={"code": "too_many_attempts"})
    delay = 0.0
    if _recent_global_failures(now) >= ADMIN_GLOBAL_FAILURES_MAX:
        # Under a distributed attack: queue attempts one per ADMIN_GLOBAL_SLOW_SECONDS.
        slot = max(now, state.next_slow_slot)
        delay = slot - now
        if delay > ADMIN_GLOBAL_MAX_WAIT_SECONDS:
            _log.warning("Admin sign-in queue full; refused %s", key)
            raise HTTPException(status_code=429, detail={"code": "too_many_attempts"})
        state.next_slow_slot = slot + ADMIN_GLOBAL_SLOW_SECONDS
    # Count the attempt before any await, so concurrent requests cannot all pass the
    # check above before one of them records its failure. Undone on success.
    _note_failure(key, now)
    if delay > 0:
        await asyncio.sleep(delay)
    if not await check_login(body.email, body.password):
        _log.warning("Admin sign-in failed from %s", key)
        raise HTTPException(status_code=401, detail={"code": "admin_unauthorized"})
    _forget_failure(key, now)
    state.failures.pop(key, None)
    await ensure_epoch_loaded()
    set_admin_cookie(response, request)
    _log.info("Admin signed in from %s", key)
    return {"email": admin_email(), "devTools": _dev_tools_enabled()}


@auth_router.post("/logout")
async def admin_logout(request: Request, response: Response):
    _require_configured()
    identity = await admin_identity(request)
    if identity is not None and identity["via"] == "cookie":
        if request.headers.get(ADMIN_CSRF_HEADER) != "1":
            raise HTTPException(status_code=403, detail={"code": "admin_csrf"})
        await revoke_all_sessions()
    clear_admin_cookie(response, request)
    return {"signedOut": True}


@auth_router.get("/me")
async def admin_me(request: Request):
    identity = await require_admin(request)
    return {"email": identity["email"], "via": identity["via"], "devTools": _dev_tools_enabled()}
