from __future__ import annotations

import asyncio
import logging
import base64
import binascii
import os
import time
import uuid
from copy import copy, deepcopy
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response
from starlette.websockets import WebSocketState
from pydantic import BaseModel
from typing import Optional

from .session import SessionManager, DEFAULT_COMMON_GROUND_MODE, normalize_common_ground_mode
from .transcription import TranscriptionService
from .analysis import AnalysisService, CG_PROMPT_VERSION
from .argument_queue import ArgumentQueue
from .realtime_transcription import RealtimeTranscriptionSession
from .transcript_writer import TranscriptWriter
from .opinion_analysis import get_opinion_analysis
from .opinion_themes import OpinionThemeService, capture_group_profiles, restore_group_profiles
from .db import NEVER_EXPIRES_SECONDS, Database
from .languages import LANGUAGE_CODES as PARTICIPANT_LANGUAGES
from .reporting import (
    build_opinion_landscape,
    build_report_snapshot,
    build_transcript_revision,
    build_selected_overlaps,
    freeze_report_source,
    narrative_evidence,
)
from .accounts import accounts, public_base_url
from .entitlements import (
    billing_enabled,
    entitlements_for,
    retention_enforced,
    retention_expiry,
    session_entitlements,
    set_account_state_provider,
)
from .metering import DebitResult, SynthesisRateLimiter, ledger, synthesis_limiter
from .plans import PUBLIC_PLAN_ORDER, event_pass_public, get_plan, pcm16_seconds, plan_public
from .routes_billing import cookie_host_id, router as billing_router
from . import admin_auth, billing

load_dotenv()

db = Database()
accounts.attach_db(db)
sessions = SessionManager(ttl_seconds=None)
_log = logging.getLogger(__name__)
transcription = TranscriptionService()
analysis = AnalysisService()
opinion_themes = OpinionThemeService(analysis.generate_opinion_themes, enabled=not analysis._mock)

METERING_FLUSH_SECONDS = 15
BILLING_STATE_INTERVAL_SECONDS = 15
SESSION_PURGE_INTERVAL_SECONDS = float(os.environ.get("SESSION_PURGE_INTERVAL_MINUTES", "15")) * 60
REPORT_NARRATIVE_TIMEOUT_SECONDS = float(
    os.environ.get("REPORT_NARRATIVE_TIMEOUT_SECONDS", "45")
)


async def _safe_db(coro):
    try:
        await coro
        return True
    except Exception as exc:
        print(f"DB write error: {exc}")
        return False


async def persist_session(session):
    if not db.enabled or session is None:
        return
    await _safe_db(db.save_session(session))


_plan_push_at: dict[str, float] = {}


def _cookie_host_id(cookies) -> str | None:
    return cookie_host_id(cookies)


_HARD_AI_BLOCKS = ("email_unverified", "no_owner")


def ai_block(session) -> str | None:
    """Account-level block for unmetered AI work (synthesis, analysis): an unverified
    owner or no owner. Discussion time is enforced per stream by the metering ledger,
    so an exhausted allowance never blocks synthesis."""
    if session is None:
        return None
    ent = session_entitlements(session, datetime.now(timezone.utc))
    if ent.block_reason in _HARD_AI_BLOCKS:
        return ent.block_reason
    return None


def _is_billing_owner(session_id: str, participant_id: str) -> bool:
    session = sessions.get(session_id)
    participant = session.participants.get(participant_id) if session else None
    return bool(participant is not None and getattr(participant, "billing_owner", False))


def _billing_owner_participants(session) -> list:
    return [
        participant for participant in list(session.participants.values())
        if getattr(participant, "billing_owner", False)
    ]


def _plan_payload(session, kind: str) -> dict:
    payload = accounts.account_payload(session.owner_host_id)
    payload["type"] = kind
    payload["billingOwner"] = True
    payload["recommendationsUsed"] = int(session.recommendations_used or 0)
    payload["aiPaused"] = bool(session.ai_paused)
    source = session.entitlement_source or "plan"
    payload["sessionSource"] = "pass" if source.startswith("pass:") else "plan"
    if payload["sessionSource"] == "pass":
        ent = session_entitlements(session, datetime.now(timezone.utc))
        payload["sessionPassMinutesLeft"] = ent.pass_seconds_left // 60
    return payload


async def push_plan_usage(session_id: str, force: bool = False) -> None:
    session = sessions.get(session_id)
    if not session or not session.owner_host_id:
        return
    now = time.time()
    if not force and now - _plan_push_at.get(session_id, 0) < 2:
        return
    _plan_push_at[session_id] = now
    payload = _plan_payload(session, "plan_usage")
    for participant in _billing_owner_participants(session):
        try:
            await participant.websocket.send_json(payload)
        except Exception:
            pass


async def send_to_billing_owner(session, payload: dict) -> None:
    for participant in _billing_owner_participants(session):
        try:
            await participant.websocket.send_json(payload)
        except Exception:
            pass


async def reject_feature(websocket: WebSocket, feature: str, *, owner: bool) -> None:
    """`feature_locked` is billing UI: only the session's billing owner receives it."""
    if not owner:
        return
    try:
        await websocket.send_json({
            "type": "plan_limit",
            "code": "feature_locked",
            "feature": feature,
        })
    except Exception:
        pass


def _participant_for(session, websocket):
    if session is None:
        return None
    for participant in list(session.participants.values()):
        if participant.websocket is websocket:
            return participant
    return None


async def require_feature(websocket: WebSocket, session, feature: str) -> bool:
    """True when the session's plan includes `feature`. When it does not, only the billing
    owner hears `plan_limit feature_locked`; anyone else gets a neutral `not_available`."""
    ent = session_entitlements(session, datetime.now(timezone.utc))
    if getattr(ent.features, feature, False) is True:
        return True
    await _deny_feature(websocket, session, feature)
    return False


async def _deny_feature(websocket: WebSocket, session, feature: str) -> None:
    participant = _participant_for(session, websocket)
    owner = bool(participant is not None and getattr(participant, "billing_owner", False))
    if owner:
        await reject_feature(websocket, feature, owner=True)
        return
    try:
        await websocket.send_json({"type": "error", "code": "not_available"})
    except Exception:
        pass


async def allow_synthesis(websocket: WebSocket, session_id: str, kind: str) -> bool:
    """Per-session synthesis rate limit with billing on (not billing info, so any host may
    be told). Billing off keeps production's unlimited synthesis."""
    if not billing_enabled():
        return True  # billing off (self-host, murmi.org today): no synthesis limits, as before
    now = datetime.now(timezone.utc)
    if synthesis_limiter.allow(session_id, kind, now):
        return True
    try:
        await websocket.send_json({
            "type": "rate_limited",
            "kind": kind,
            "retryAfterSeconds": synthesis_limiter.retry_after_seconds(session_id, kind, now),
        })
    except Exception:
        pass
    return False


async def notify_plan_limit(session_id: str, code: str, feature: str | None = None) -> None:
    session = sessions.get(session_id)
    if not session:
        return
    payload = {"type": "plan_limit", "code": code}
    if feature:
        payload["feature"] = feature
    await send_to_billing_owner(session, payload)
    await push_plan_usage(session_id, force=True)


async def record_llm_usage(session_id: str, usages) -> None:
    """Telemetry only: LLM calls are unmetered (usage_events source="unmetered")."""
    session = sessions.get(session_id)
    if session is not None:
        ledger.record_llm_usage(session.owner_host_id, session_id, usages)


# --- Metering ------------------------------------------------------------------
# session_id -> (recorder participant_id, stream_id). One live stream per session.
recording_streams: dict[str, tuple[str, str]] = {}
_billing_state_sent_at: dict[str, float] = {}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def flush_ledger() -> None:
    try:
        await ledger.flush(db)
    except Exception as exc:
        print(f"Metering flush error: {exc}")


async def expire_idle_streams(now: datetime | None = None) -> None:
    """End ledger streams with no frames for STREAM_IDLE_TIMEOUT_SECONDS and drop their
    mapping; a still-recording session starts a fresh stream on its next frame."""
    expired = set(ledger.expire_idle(now or _utcnow()))
    if not expired:
        return
    for session_id, entry in list(recording_streams.items()):
        if entry[1] in expired:
            recording_streams.pop(session_id, None)
            _billing_state_sent_at.pop(entry[1], None)


async def metering_flush_loop():
    while True:
        await asyncio.sleep(METERING_FLUSH_SECONDS)
        try:
            await expire_idle_streams()
        except Exception as exc:
            print(f"Metering idle check error: {exc}")
        await flush_ledger()


async def end_recording_stream(
    session_id: str, participant_id: str | None = None, flush: bool = True
) -> None:
    """Idempotent. Ends the session's live stream (only `participant_id`'s, if given)."""
    entry = recording_streams.get(session_id)
    if not entry or (participant_id is not None and entry[0] != participant_id):
        return
    recording_streams.pop(session_id, None)
    _billing_state_sent_at.pop(entry[1], None)
    ledger.end_stream(entry[1])
    if flush:
        await flush_ledger()


async def begin_recording_stream(session_id: str, participant_id: str) -> str | None:
    """None when `participant_id` may stream audio now, else the refusal reason."""
    session = sessions.get(session_id)
    if session is None:
        return "no_owner"
    entry = recording_streams.get(session_id)
    if entry and entry[0] == participant_id and (ledger.has_stream(entry[1]) or not billing_enabled()):
        return None
    if entry:
        await end_recording_stream(session_id)
    stream_id = f"{session_id}:{participant_id}:{int(time.time() * 1000)}"
    reason = ledger.start_stream(
        session_id,
        stream_id,
        session.owner_host_id,
        source=session.entitlement_source or "plan",
        quality=session.analysis_quality or "standard",
        now=_utcnow(),
    )
    if reason:
        return reason
    recording_streams[session_id] = (participant_id, stream_id)
    await set_ai_paused(session_id, False)
    return None


async def set_ai_paused(session_id: str, paused: bool) -> None:
    """Co-hosts (hosts who are not the billing owner) only learn that AI paused/resumed."""
    session = sessions.get(session_id)
    if session is None or session.ai_paused == paused:
        return
    session.ai_paused = paused
    await _safe_db(db.update_ai_paused(session_id, paused))
    payload = {"type": "ai_status", "paused": paused}
    for pid, participant in list(session.participants.items()):
        if getattr(participant, "billing_owner", False) or not sessions.is_host(session_id, pid):
            continue
        try:
            await participant.websocket.send_json(payload)
        except Exception:
            pass


async def resume_owner_sessions(host_id: str) -> None:
    """Billing activation hook (upgrade, new period, recovered payment): un-pause the
    owner's sessions that may use AI again and push the owner a fresh plan_status."""
    now = _utcnow()
    for session in list(sessions.sessions.values()):
        if session.owner_host_id != host_id:
            continue
        if session.ai_paused and session_entitlements(session, now).ai_allowed:
            await set_ai_paused(session.id, False)
        await send_to_billing_owner(session, _plan_payload(session, "plan_status"))
        await push_export_access(session.id)


billing.register_activation_hook(resume_owner_sessions)


async def tell_requester_ai_unavailable(session_id: str, participant_id: str) -> None:
    """A host who is not the billing owner gets the neutral status, never the reason."""
    if _is_billing_owner(session_id, participant_id):
        return
    session = sessions.get(session_id)
    participant = session.participants.get(participant_id) if session else None
    if participant is None:
        return
    try:
        await participant.websocket.send_json({"type": "ai_status", "paused": True})
    except Exception:
        pass


def _billing_state(status: str, result: DebitResult) -> dict:
    payload = {
        "type": "billing_state",
        "status": status,
        "minutesLeft": max(0, result.seconds_left) // 60,
        "graceSecondsLeft": max(0, result.grace_seconds_left),
    }
    if status == "paused" and result.reason:
        # e.g. daily_cap: a safety backstop, so the client shows a notice, not an upgrade.
        payload["reason"] = result.reason
    return payload


async def report_debit(session, stream_id: str, result: DebitResult) -> None:
    if result.status == "warn_80":
        await send_to_billing_owner(session, _billing_state("warn_80", result))
        await push_plan_usage(session.id, force=True)
    elif result.status == "grace_started":
        _billing_state_sent_at[stream_id] = time.monotonic()
        await send_to_billing_owner(session, _billing_state("grace", result))
    elif result.status == "grace":
        now = time.monotonic()
        if now - _billing_state_sent_at.get(stream_id, 0) >= BILLING_STATE_INTERVAL_SECONDS:
            _billing_state_sent_at[stream_id] = now
            await send_to_billing_owner(session, _billing_state("grace", result))


async def pause_ai(session_id: str, result: DebitResult) -> None:
    """Grace ran out (or the account became unusable): stop AI, keep voting and cards."""
    session = sessions.get(session_id)
    if session is None:
        return
    code = result.reason or "ai_paused"
    if result.status != "paused":
        ent = session_entitlements(session, _utcnow())
        code = ent.block_reason or "allowance_exhausted"
    await end_recording_stream(session_id)
    await sessions.set_recording(session_id, False)  # neutral recording_stopped to everyone
    await close_realtime_sessions(session_id)
    await set_ai_paused(session_id, True)
    if result.status == "paused":
        await send_to_billing_owner(session, _billing_state("paused", result))
    await notify_plan_limit(session_id, code)


async def stop_for_plan_limit(session_id: str, code: str, participant_id: str | None = None) -> None:
    session = sessions.get(session_id)
    await end_recording_stream(session_id)
    if session and session.recording:
        await sessions.set_recording(session_id, False)  # broadcasts recording_stopped
        await close_realtime_sessions(session_id)
    await notify_plan_limit(session_id, code)
    if participant_id:
        await tell_requester_ai_unavailable(session_id, participant_id)


def export_access(session, participant_id: str) -> dict:
    """Which result exports this participant may use. Spec p3: report export (PDF) on
    Community, Pro and Organisation; transcript, votes and data export (CSV/JSON, raw
    votes) on Pro and Organisation; an Event Pass session gets Pro's (full) exports.
    Participants never export with billing on; copying the on-screen summary stays open
    to every host. `ownerNote` (say which plan includes a locked export) is set for the
    billing owner only. Billing off keeps the previous behaviour: everything, for everyone.
    There is no server export route (Task 13): exports are built in the browser from the
    results the room already shows, so this is what the server decides and sends."""
    if not billing_enabled():
        return {"pdf": True, "data": True, "summary": True, "ownerNote": False}
    if session is None or not sessions.is_host(session.id, participant_id):
        return {"pdf": False, "data": False, "summary": False, "ownerNote": False}
    features = session_entitlements(session, _utcnow()).features
    return {
        "pdf": bool(features.pdf_export),
        "data": bool(features.data_export),
        "summary": True,
        "ownerNote": _is_billing_owner(session.id, participant_id),
    }


async def push_export_access(session_id: str) -> None:
    session = sessions.get(session_id)
    if session is None:
        return
    for pid, participant in list(session.participants.items()):
        try:
            await participant.websocket.send_json({"type": "export_access", **export_access(session, pid)})
        except Exception:
            pass


async def send_plan_status(websocket: WebSocket, session, billing_owner: bool) -> None:
    if not session or not session.owner_host_id or not billing_owner:
        return
    payload = _plan_payload(session, "plan_status")
    try:
        await websocket.send_json(payload)
    except Exception:
        pass


async def drop_session(session_id: str):
    session = sessions.get(session_id)
    if not session:
        return
    try:
        await sessions.broadcast(session_id, {"type": "session_expired"})
    except Exception:
        pass
    await end_recording_stream(session_id)
    await close_realtime_sessions(session_id)
    await argument_queue.cancel(session_id)
    for participant in list(session.participants.values()):
        try:
            await participant.websocket.close(code=4001, reason="Session expired")
        except Exception:
            pass
    sessions.sessions.pop(session_id, None)
    mock_index.pop(session_id, None)
    auto_play_tasks.pop(session_id, None)


PURGE_BATCH_SIZE = 200


def _session_is_live(session_id: str) -> bool:
    """A session with someone connected, or a microphone recording, is never purged."""
    if session_id in recording_streams:
        return True
    session = sessions.get(session_id)
    return bool(session and session.participants)


def _retention_floor(row: dict, now: datetime) -> Optional[float]:
    """The earliest moment this session may be deleted under the rules as they stand now.

    None means never. Event-pass sessions are unlimited. For an owned session with billing
    on, the owner's current plan is checked too, so a missed upgrade hook can never let a
    Pro, Organisation or Partner session be deleted. Otherwise the stored expiry stands.
    """
    source = row.get("entitlement_source") or ""
    if source.startswith("pass:"):
        return None
    created = row.get("created_at") or 0.0
    owner = row.get("owner_host_id")
    if billing_enabled() and owner:
        state = accounts.state(owner, now)
        if state is not None:
            days = entitlements_for(state, now).retention_days
            if days is None:
                return None
            return created + days * 86400
    return created


async def purge_expired_sessions(now: datetime | None = None) -> int:
    """Delete sessions whose retention has ended, with all their content.

    Runs only when retention is enforced (billing on, or SESSION_RETENTION_ENFORCED=1).
    Live or recording sessions are skipped. Logs the count only.
    """
    if not retention_enforced():
        return 0
    if db.enabled and not _retention_state["ready"]:
        # The one-time fresh countdown has not been confirmed; deleting now could
        # remove sessions on deploy, so wait for a successful startup step.
        return 0
    now = now or datetime.now(timezone.utc)
    now_ts = now.timestamp()
    deleted = 0
    if db.enabled:
        skipped: set[str] = set()
        while True:
            rows = await db.expired_sessions(now, PURGE_BATCH_SIZE, skipped)
            if not rows:
                break
            batch = []
            for row in rows:
                session_id = row["id"]
                if _session_is_live(session_id):
                    skipped.add(session_id)
                    continue
                floor = _retention_floor(row, now)
                if floor is None or floor > now_ts:
                    keep_until = floor if floor is not None else (
                        (row.get("created_at") or now_ts) + NEVER_EXPIRES_SECONDS
                    )
                    await db.raise_session_expiry(
                        session_id, datetime.fromtimestamp(keep_until, timezone.utc)
                    )
                    live_copy = sessions.get(session_id)
                    if live_copy is not None and (live_copy.expires_at or 0) < keep_until:
                        live_copy.expires_at = keep_until
                    continue
                batch.append(session_id)
            if batch:
                gone = await db.delete_expired_sessions(batch, now)
                deleted += len(gone)
                for session_id in gone:
                    await drop_session(session_id)
            if len(rows) < PURGE_BATCH_SIZE:
                break
    else:
        for session_id, session in list(sessions.sessions.items()):
            if session.expires_at is None or session.expires_at >= now_ts:
                continue
            if _session_is_live(session_id):
                continue
            await drop_session(session_id)
            deleted += 1
    if deleted:
        _log.info("Retention purge deleted %d expired session(s)", deleted)
        print(f"Retention purge: deleted {deleted} expired session(s)")
    return deleted


_retention_state = {"ready": False}


async def grandfather_retention() -> None:
    """One-time fresh countdown for sessions that existed before deletion was enforced."""
    if not retention_enforced() or not db.enabled:
        return
    try:
        result = await db.grandfather_retention()
    except Exception as exc:
        print(f"Retention countdown step failed ({type(exc).__name__}); purge stays off")
        return
    _retention_state["ready"] = True
    if result is not None:
        print(
            "Retention: fresh countdown applied to "
            f"{result['short']} short-retention and {result['long']} 90-day session(s); "
            f"{result.get('kept_ownerless', 0)} ownerless session(s) kept"
        )


async def purge_loop():
    while True:
        await asyncio.sleep(SESSION_PURGE_INTERVAL_SECONDS)
        try:
            await purge_expired_sessions()
        except Exception as exc:
            print(f"Retention purge failed: {type(exc).__name__}")


VOTING_WATCH_INTERVAL_SECONDS = 30


async def auto_close_expired_voting():
    now = time.time()
    for session_id, session in list(sessions.sessions.items()):
        if session.voting_open and session.voting_expires_at and now >= session.voting_expires_at:
            session.voting_open = False
            session.voting_expires_at = None
            sessions._log_voting_activity(session, "expired", "")
            await _safe_db(db.update_voting(session))
            await sessions.broadcast(session_id, {
                "type": "voting_status_updated",
                **sessions.voting_status(session_id),
            })


async def voting_watch_loop():
    while True:
        await asyncio.sleep(VOTING_WATCH_INTERVAL_SECONDS)
        try:
            await auto_close_expired_voting()
        except Exception as exc:
            print(f"Voting watch error: {exc}")


_DEFAULT_AUTH_SECRETS = ("", "change-me", "murmi-dev-host-secret")
_LOCAL_HOSTNAMES = ("localhost", "127.0.0.1", "::1")


def _is_local_host(host: str) -> bool:
    host = (host or "").strip().lower().strip("[]")
    return host in _LOCAL_HOSTNAMES or host.endswith(".localhost")


def _is_local_url(url: str) -> bool:
    return _is_local_host(urlparse(url).hostname or "") if url else True


def _live_stripe_key() -> bool:
    key = os.environ.get("STRIPE_SECRET_KEY", "").strip()
    return key.startswith(("sk_live_", "rk_live_"))


def effective_public_host() -> str:
    """The host organisers' links, Checkout returns and cookies are for: PUBLIC_BASE_URL's
    host, else the localhost fallback that `accounts.public_base_url()` uses."""
    return (urlparse(public_base_url()).hostname or "").lower()


def local_dev_flag() -> bool:
    """MURMI_LOCAL_DEV=1: an explicit statement that this is a developer machine."""
    return os.environ.get("MURMI_LOCAL_DEV", "").strip().lower() in ("1", "true", "yes", "on")


def is_public_deployment() -> bool:
    """Not local dev. A live Stripe key always means public (real customers, whatever else
    is set). Otherwise MURMI_LOCAL_DEV=1 means local, and else the effective public host
    decides. An unset PUBLIC_BASE_URL with admin or billing configured is refused at
    startup (see `_public_url_check`), so "unset means localhost" only applies to a
    plain self-host or to an explicit local-dev machine."""
    if _live_stripe_key():
        return True
    if local_dev_flag():
        return False
    return not _is_local_host(effective_public_host())


def _public_url_check() -> None:
    """With admin or billing configured, PUBLIC_BASE_URL is required unless MURMI_LOCAL_DEV=1.
    Otherwise one missing variable would silently mark a server as local (no Secure admin
    cookie, debit and dev tools on, no token or password minimums)."""
    env = lambda name: os.environ.get(name, "").strip()  # noqa: E731
    if env("PUBLIC_BASE_URL") or local_dev_flag():
        return
    configured = [name for name in ("ADMIN_EMAIL", "ADMIN_TOKEN") if env(name)]
    if billing_enabled():
        configured.append("billing")
    if configured:
        raise RuntimeError(
            "Refusing to start: PUBLIC_BASE_URL is not set while " + ", ".join(configured)
            + " is configured. Set PUBLIC_BASE_URL to the public origin, or MURMI_LOCAL_DEV=1 "
            "on a developer machine."
        )


def turnstile_optional() -> bool:
    """TURNSTILE_OPTIONAL=1 lets a public deployment run billing without the sign-up bot check."""
    return os.environ.get("TURNSTILE_OPTIONAL", "").strip().lower() in ("1", "true", "yes", "on")


def _billing_config_problems() -> tuple[list[str], list[str]]:
    """(problems the BILLING_ALLOW_INSECURE_DEV escape hatch may waive, problems it may not)."""
    env = lambda name: os.environ.get(name, "").strip()  # noqa: E731
    waivable, hard = [], []
    if not env("PUBLIC_BASE_URL"):
        waivable.append("PUBLIC_BASE_URL is not set (links and Checkout return to http://localhost:5173)")
    if not env("TURNSTILE_SECRET_KEY"):
        if turnstile_optional():
            # Deliberate opt-out (e.g. a Stripe test-mode soft launch): warn, don't refuse.
            print(
                "WARNING: TURNSTILE_OPTIONAL=1 and TURNSTILE_SECRET_KEY is empty: organiser sign-up "
                "has no bot check. Only the per-network sign-up limit and email verification "
                "protect the free trial. Set the Turnstile keys before a real launch."
            )
        else:
            waivable.append(
                "TURNSTILE_SECRET_KEY is empty (signup has no captcha; set TURNSTILE_OPTIONAL=1 "
                "to launch without one on purpose)"
            )
    if not env("STRIPE_WEBHOOK_SECRET"):
        waivable.append("STRIPE_WEBHOOK_SECRET is empty (/api/stripe/webhook answers 503; renewals and cancellations are missed)")
    if not env("SMTP_HOST"):
        waivable.append("SMTP_HOST is empty (verification and password-reset links are printed to the logs)")
    if env("HOST_AUTH_SECRET") in _DEFAULT_AUTH_SECRETS:
        hard.append("HOST_AUTH_SECRET is empty or a default value (login cookies can be forged)")
    return waivable, hard


def _admin_safety_checks(*, warn: bool) -> None:
    """Admin settings: on a public deployment refuse an ADMIN_TOKEN shorter than 32
    characters and, with ADMIN_EMAIL set, a password shorter than 16 characters, a malformed
    ADMIN_PASSWORD_HASH or a default HOST_AUTH_SECRET (the admin cookie key derives from
    it). Locally these are warnings."""
    problems = admin_auth.config_problems()
    if admin_auth.login_configured() and os.environ.get("HOST_AUTH_SECRET", "").strip() in _DEFAULT_AUTH_SECRETS:
        problems.append("HOST_AUTH_SECRET is empty or a default value (admin cookies can be forged)")
    if not problems:
        return
    if is_public_deployment():
        raise RuntimeError(
            "Refusing to start: admin settings are unsafe: " + "; ".join(problems)
            + ". See docs/billing-runbook.md, 'Admin'."
        )
    if warn:
        print("".join(f"WARNING: {problem} (allowed for local development only)\n" for problem in problems), end="")


def startup_safety_checks(db_enabled: bool, *, warn: bool = True) -> None:
    """Refuse to start in configurations that would be unsafe or lose billing state.

    With BILLING_MODE=on on a public deployment (see `is_public_deployment`), every
    secret billing depends on must be set. Local dev (localhost, test Stripe key) only
    gets warnings. BILLING_ALLOW_INSECURE_DEV=1 turns the refusal into warnings for a
    non-local test deployment, except for HOST_AUTH_SECRET and never with a live key.
    """
    workers = os.environ.get("WEB_CONCURRENCY", "").strip()
    if workers:
        try:
            many = int(workers) > 1
        except ValueError:
            many = True
        if many:
            raise RuntimeError(
                "WEB_CONCURRENCY must be unset or 1: the in-memory account ledger needs a single worker"
            )
    if billing_enabled() and not db_enabled:
        raise RuntimeError("BILLING_MODE=on requires Postgres")
    _public_url_check()
    _admin_safety_checks(warn=warn)
    from .accounts import email_verification_required
    if warn and not email_verification_required():
        print(
            "WARNING: EMAIL_VERIFICATION_REQUIRED=false: organisers are not asked to confirm "
            "their email (the pricing brief requires it). Turn it back on once mail is set up."
        )
    secret = os.environ.get("HOST_AUTH_SECRET", "").strip()
    public_url = os.environ.get("PUBLIC_BASE_URL", "").strip().lower()
    if not billing_enabled():
        if secret in _DEFAULT_AUTH_SECRETS and public_url.startswith("https://"):
            raise RuntimeError(
                "HOST_AUTH_SECRET is empty or 'change-me' on a public https deployment; set a long random value"
            )
        return
    waivable, hard = _billing_config_problems()
    if not waivable and not hard:
        return
    if is_public_deployment():
        hatch = os.environ.get("BILLING_ALLOW_INSECURE_DEV", "").strip().lower() in ("1", "true", "yes", "on")
        refused = hard if hatch and not _live_stripe_key() else waivable + hard
        if refused:
            where = "a live Stripe key" if _live_stripe_key() else f"public host {effective_public_host()!r}"
            raise RuntimeError(
                f"Refusing to start: BILLING_MODE=on with {where}, but: " + "; ".join(refused)
                + ". Set them in .env (see docs/billing-runbook.md, 'Production launch')."
            )
        label = "on a non-local test deployment (BILLING_ALLOW_INSECURE_DEV=1)"
    else:
        label = "for local development only"
    if warn:
        print(
            "WARNING " + "!" * 20 + "\n"
            + "".join(f"WARNING: {problem}\n" for problem in waivable + hard)
            + f"WARNING: allowed {label}: the public host is {effective_public_host()!r}. "
            "Never deploy like this.\n"
            "WARNING " + "!" * 20
        )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    purge_task = None
    startup_safety_checks(db.enabled)
    log_cors_origins()
    try:
        connected = await db.connect()
        if connected:
            await accounts.restore()
            await billing.restore_applications()
            # Before hydrating, so in-memory copies carry the fresh countdown.
            await grandfather_retention()
            loaded = await db.load_active_sessions()
            for data in loaded:
                sessions.hydrate(data)
            print(f"DB connected — hydrated {len(loaded)} active session(s)")
    except Exception as exc:
        print(f"DB init failed ({exc}); continuing in-memory only")
        db.enabled = False
        sessions.ttl_seconds = None
    # A DB that failed to connect must not leave billing running on an empty in-memory ledger.
    startup_safety_checks(db.enabled, warn=False)
    set_account_state_provider(accounts.state)
    accounts.gateway = billing.get_gateway()  # cancels Stripe subscriptions on account deletion
    purge_task = asyncio.create_task(purge_loop())
    voting_task = asyncio.create_task(voting_watch_loop())
    flush_task = asyncio.create_task(metering_flush_loop())
    tasks = [purge_task, voting_task, flush_task]
    if billing_enabled():
        tasks.append(asyncio.create_task(billing.dunning_loop()))
    try:
        yield
    finally:
        for session_id in {key[0] for key in realtime_sessions}:
            await close_realtime_sessions(session_id)
        await argument_queue.close()
        await transcript_writer.close()
        for task in tasks:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await opinion_themes.close()
        for session_id in list(recording_streams):
            await end_recording_stream(session_id, flush=False)
        await flush_ledger()
        await db.disconnect()


app = FastAPI(title="Murmi", lifespan=lifespan)
app.include_router(billing_router)

# Split hosting: the frontend (e.g. https://murmi.org on Amplify) calls this backend
# (https://api.murmi.org) cross-origin with the host and admin cookies, so CORS lists the
# exact frontend origins and allows credentials. Never a wildcard: with credentials it
# would let any site act with an organiser's or admin's cookie.
CORS_ALLOW_HEADERS = ["Content-Type", "X-Murmi-Admin"]
CORS_ALLOW_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]


def _exact_origin(origin: str, source: str) -> str:
    """scheme://host[:port], lower-cased; anything else (wildcards, `null`, paths) refused."""
    parsed = urlparse(origin)
    if (
        origin == "*"
        or parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or "*" in origin
        or parsed.path
        or parsed.params
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise RuntimeError(
            f"{source} has an invalid entry {origin!r}: list exact origins such as "
            "https://murmi.org (no wildcard, path or trailing slash)"
        )
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _is_bare_domain(host: str) -> bool:
    if _is_local_host(host) or host.startswith("www.") or host.count(".") != 1:
        return False
    return not host.replace(".", "").isdigit()


def public_base_origins(raw: str | None = None) -> list[str]:
    """The frontend named by PUBLIC_BASE_URL, plus its www. variant for a bare domain
    (https://murmi.org -> https://www.murmi.org). It is the trusted frontend by definition,
    so split hosting keeps working even before CORS_ALLOW_ORIGINS is set. Unset = none."""
    if raw is None:
        raw = os.environ.get("PUBLIC_BASE_URL", "")
    raw = raw.strip()
    if not raw:
        return []
    parsed = urlparse(raw)
    try:
        origin = _exact_origin(f"{parsed.scheme}://{parsed.netloc}", "PUBLIC_BASE_URL")
    except RuntimeError:
        print(f"WARNING: PUBLIC_BASE_URL {raw!r} is not an http(s) origin; it is not added to CORS")
        return []
    origins = [origin]
    host = (parsed.hostname or "").lower()
    if _is_bare_domain(host):
        origins.append(origin.replace("://", "://www.", 1))
    return origins


def cors_allow_origins(raw: str | None = None, public_base_url: str | None = None,
                       public: bool | None = None) -> list[str]:
    """Origins allowed to call the API with cookies: PUBLIC_BASE_URL's origin (and its www.
    variant) plus CORS_ALLOW_ORIGINS (comma-separated exact origins scheme://host[:port]).
    Both empty adds no CORS headers, so only same-origin pages can call the API: local dev
    through the Vite proxy and a single server without PUBLIC_BASE_URL need nothing.
    On a public deployment a CORS_ALLOW_ORIGINS entry must be https (or localhost).
    The Stripe webhook is server-to-server and never depends on CORS."""
    if raw is None:
        raw = os.environ.get("CORS_ALLOW_ORIGINS", "")
    if public is None:
        public = is_public_deployment()
    origins: list[str] = list(public_base_origins(public_base_url))
    for item in raw.split(","):
        origin = item.strip().rstrip("/")
        if not origin:
            continue
        normalized = _exact_origin(origin, "CORS_ALLOW_ORIGINS")
        parsed = urlparse(normalized)
        if public and parsed.scheme != "https" and not _is_local_host(parsed.hostname or ""):
            raise RuntimeError(
                f"CORS_ALLOW_ORIGINS entry {origin!r} is not https on a public deployment; "
                "credentialed CORS must not trust a plain-http origin"
            )
        if normalized not in origins:
            origins.append(normalized)
    return origins


def log_cors_origins() -> None:
    if CORS_ALLOWED_ORIGINS:
        print("CORS: credentialed requests allowed from " + ", ".join(CORS_ALLOWED_ORIGINS))
    else:
        print("CORS: same-origin only (set PUBLIC_BASE_URL or CORS_ALLOW_ORIGINS for a separate frontend)")


CORS_ALLOWED_ORIGINS = cors_allow_origins()
if CORS_ALLOWED_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ALLOWED_ORIGINS,
        allow_credentials=True,
        allow_methods=CORS_ALLOW_METHODS,
        allow_headers=CORS_ALLOW_HEADERS,
        max_age=600,
    )

FRONTEND_DIST = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"
realtime_sessions: dict[tuple[str, str], RealtimeTranscriptionSession] = {}
realtime_unavailable: set[tuple[str, str]] = set()
realtime_errors_seen: set[tuple[str, str]] = set()
TRANSCRIPT_MERGE_WINDOW_SECONDS = 12
FILLER_TRANSCRIPTS = {
    "uh",
    "um",
    "äh",
    "ähm",
    "eh",
    "euh",
    "hmm",
    "mm",
    "okay",
    "ok",
    "yeah",
    "yes",
    "no",
}
GENERIC_ASR_HALLUCINATION_MARKERS = (
    "ladies and gentlemen",
    "as we gather here today",
    "future of our community",
    "fundamental values that bind us together",
    "pursuit of happiness",
    "thank you for watching",
    "don't forget to subscribe",
    "like and subscribe",
)


class CreateSessionRequest(BaseModel):
    topic: Optional[str] = None
    voteType: Optional[str] = None
    language: Optional[str] = None
    usePassId: Optional[str] = None
    analysisQuality: Optional[str] = None
    templateId: Optional[str] = None
    expectedMinutes: Optional[int] = None


@app.get("/api/plans")
async def list_plans():
    return {
        "plans": [plan_public(get_plan(plan_id)) for plan_id in PUBLIC_PLAN_ORDER],
        "eventPass": event_pass_public(),
    }


@app.post("/api/sessions")
async def create_session(request: Request, req: CreateSessionRequest = CreateSessionRequest()):
    host_id = None
    if billing_enabled():
        host_id = _cookie_host_id(request.cookies)
        if not host_id:
            raise HTTPException(status_code=401, detail={"code": "auth_required"})
        host = accounts.get(host_id)
        if host is None or host.email_verified_at is None:
            raise HTTPException(status_code=403, detail={"code": "email_unverified"})
    topic = req.topic.strip() if req.topic else None
    vote_type = req.voteType if req.voteType in ("binary", "likert") else "likert"
    language = normalize_language(req.language)
    quality = req.analysisQuality if req.analysisQuality in ("standard", "enhanced") else "standard"
    template_id = (req.templateId or "").strip()[:64] or None
    source = "plan"
    now = datetime.now(timezone.utc)
    if billing_enabled() and req.usePassId:
        # Only a valid pass of this account can fund a session.
        state = accounts.state(host_id, now)
        chosen = next((p for p in state.passes if p.id == req.usePassId), None) if state else None
        if chosen is None or chosen.refunded or chosen.expires_at <= now \
                or chosen.seconds_total - chosen.seconds_used <= 0:
            raise HTTPException(status_code=400, detail={"code": "invalid_pass"})
        source = f"pass:{chosen.id}"
    session_id = sessions.create(
        topic=topic,
        vote_type=vote_type,
        language=language,
        owner_host_id=host_id,
        entitlement_source=source,
        template_id=template_id,
    )
    session = sessions.get(session_id)
    ent = session_entitlements(session, now)
    if billing_enabled():
        # Plan-driven retention; unlimited plans and passes get the far-future expiry.
        expiry = retention_expiry(ent, session.created_at)
        session.expires_at = (
            expiry if expiry is not None else session.created_at + NEVER_EXPIRES_SECONDS
        )
    elif retention_enforced():
        # Self-host opt-in (SESSION_RETENTION_ENFORCED=1): SESSION_TTL_HOURS applies.
        session.expires_at = session.created_at + db.ttl_seconds
    if quality == "enhanced" and not (
        ent.features.enhanced_analysis and _enhanced_analysis_enabled()
    ):
        quality = "standard"
    session.analysis_quality = quality
    remaining_minutes = None
    short_warning = False
    ai_available = True
    if billing_enabled():
        if source.startswith("pass:"):
            left = ent.pass_seconds_left
        else:
            left = ent.subscription_seconds_left + ent.trial_seconds_left
        remaining_minutes = int(left // 60)
        threshold = 15.0
        if req.expectedMinutes is not None and req.expectedMinutes > 0:
            threshold = float(req.expectedMinutes)
        short_warning = left / 60 < threshold
        ai_available = left > 0 and ent.block_reason not in _HARD_AI_BLOCKS
    await persist_session(session)
    return {
        "sessionId": session_id,
        "topic": topic,
        "voteType": vote_type,
        "language": language,
        "publicId": session.public_id,
        "remainingMinutes": remaining_minutes,
        "shortTimeWarning": short_warning,
        "aiAvailable": ai_available,
        "analysisQualityApplied": quality,
    }


def _enhanced_analysis_enabled() -> bool:
    return os.environ.get("ENHANCED_ANALYSIS_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


MOCK_TRANSCRIPT = [
    ("Anna", "I think Switzerland needs to take a much stronger stance on AI regulation. We're falling behind the EU."),
    ("Beat", "I disagree. Over-regulation will kill our startup ecosystem. Zurich and Lausanne are thriving precisely because we haven't strangled innovation."),
    ("Clara", "But we need some guardrails. Look at what happened with facial recognition in public spaces — there was no framework at all."),
    ("Anna", "Exactly. And it's not just about startups. Public trust matters. People won't adopt AI in healthcare if they don't trust the oversight."),
    ("David", "Healthcare is a good example though. The Swiss approach of sector-specific guidelines has actually worked quite well there."),
    ("Beat", "I agree with David. A horizontal AI law like the EU AI Act would be too blunt for our system. We should regulate by sector."),
    ("Clara", "Sector-specific sounds nice but it creates gaps. What about cross-cutting issues like algorithmic bias? No single sector owns that."),
    ("David", "That's a fair point. Maybe we need a lightweight federal framework plus sector-specific rules on top."),
    ("Anna", "And we absolutely need transparency requirements. Citizens should know when they're interacting with an AI system."),
    ("Beat", "Transparency yes, but mandatory disclosure for every chatbot interaction is excessive. It should be risk-based."),
    ("Clara", "I think the bigger issue is data sovereignty. Swiss data should stay in Switzerland, especially for sensitive domains."),
    ("David", "Data localization is expensive and impractical for smaller companies. Cloud infrastructure doesn't respect borders."),
    ("Anna", "But national security and health data are different. We can't have patient records processed on foreign servers."),
    ("Beat", "We already have the FADP for that. Adding AI-specific data rules on top creates regulatory overlap."),
    ("Clara", "The FADP wasn't designed for AI. It doesn't address training data, model outputs, or synthetic data at all."),
]

mock_index: dict[str, int] = {}


@app.post("/api/sessions/{session_id}/mock")
async def mock_transcript(session_id: str):
    """Inject 3 fake transcript entries to trigger analysis. Call multiple times."""
    session_id = session_id.upper()
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    idx = mock_index.get(session_id, 0)
    if idx >= len(MOCK_TRANSCRIPT):
        mock_index[session_id] = 0
        idx = 0

    added = []
    for i in range(3):
        if idx + i >= len(MOCK_TRANSCRIPT):
            break
        speaker, text = MOCK_TRANSCRIPT[idx + i]
        entry = {
            "type": "transcript",
            "text": text,
            "speaker": speaker,
            "timestamp": time.time() + i,
        }
        should_analyze = sessions.add_transcript_entry(session_id, entry)
        await sessions.broadcast(session_id, entry)
        await _safe_db(db.save_transcript_entry(session, entry))
        added.append(entry)

        if should_analyze:
            sessions.mark_analysis_started(session_id)
            asyncio.create_task(run_analysis(session_id))

    mock_index[session_id] = idx + len(added)
    return {
        "added": len(added),
        "total": len(session.transcript),
        "remaining": max(0, len(MOCK_TRANSCRIPT) - mock_index[session_id]),
    }


auto_play_tasks: dict[str, asyncio.Task] = {}


async def auto_play(session_id: str):
    idx = mock_index.get(session_id, 0)
    while idx < len(MOCK_TRANSCRIPT):
        session = sessions.get(session_id)
        if not session:
            break
        speaker, text = MOCK_TRANSCRIPT[idx]
        entry = {
            "type": "transcript",
            "text": text,
            "speaker": speaker,
            "timestamp": time.time(),
        }
        should_analyze = sessions.add_transcript_entry(session_id, entry)
        await sessions.broadcast(session_id, entry)
        await _safe_db(db.save_transcript_entry(session, entry))
        idx += 1
        mock_index[session_id] = idx

        if should_analyze:
            sessions.mark_analysis_started(session_id)
            asyncio.create_task(run_analysis(session_id))

        await asyncio.sleep(2)

    auto_play_tasks.pop(session_id, None)


@app.post("/api/sessions/{session_id}/mock/auto")
async def mock_auto_play(session_id: str):
    session_id = session_id.upper()
    session = sessions.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    if session_id in auto_play_tasks and not auto_play_tasks[session_id].done():
        return {"status": "already_running"}

    task = asyncio.create_task(auto_play(session_id))
    auto_play_tasks[session_id] = task
    remaining = len(MOCK_TRANSCRIPT) - mock_index.get(session_id, 0)
    return {"status": "started", "entries": remaining}


@app.get("/api/sessions/{session_id}")
async def get_session(session_id: str):
    sid = session_id.upper()
    session = sessions.get(sid)
    if not session and db.enabled:
        restored = await db.load_session(sid)
        if restored:
            sessions.hydrate(restored)
            session = sessions.get(sid)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    return {
        "sessionId": session.id,
        "participantCount": len(session.participants),
        "recording": session.recording,
    }


def auto_approve_if_no_host(session_id: str, statements: list) -> list:
    pending_ids = [s.id for s in statements if not s.approved]
    if pending_ids and not sessions.has_active_host(session_id):
        return sessions.approve_statements(session_id, set(pending_ids))
    return []


async def run_analysis(session_id: str):
    session = sessions.get(session_id)
    if not session:
        return
    try:
        if session.ai_paused or ai_block(session):
            return
        usage_token = analysis.begin_usage()
        try:
            new_texts = await analysis.extract_statements(
                transcript_entries=session.transcript,
                existing_statements=[s.text for s in session.statements],
                topic=session.topic,
                language=session_statement_language(session_id),
            )
        finally:
            await record_llm_usage(session_id, analysis.end_usage(usage_token))
        if not new_texts:
            return

        added = sessions.add_statements(session_id, new_texts)
        auto_approve_if_no_host(session_id, added)
        await _safe_db(db.save_statements(session, added))
        await sessions.broadcast_statements(session_id)
    except Exception as e:
        print(f"Analysis task error: {e}")
    finally:
        sessions.mark_analysis_done(session_id)


COMMON_GROUND_TIMEOUT_SECONDS = float(os.environ.get("COMMON_GROUND_TIMEOUT_SECONDS", "75"))
RECOMMENDATIONS_TIMEOUT_SECONDS = float(os.environ.get("RECOMMENDATIONS_TIMEOUT_SECONDS", os.environ.get("TENSION_TIMEOUT_SECONDS", "45")))
TENSION_TRANSCRIPT_MAX_TURNS = int(os.environ.get("TENSION_TRANSCRIPT_MAX_TURNS", "80"))
TENSION_TRANSCRIPT_MAX_CHARS = int(os.environ.get("TENSION_TRANSCRIPT_MAX_CHARS", "12000"))


def build_transcript_excerpt(session) -> list[dict]:
    if not session or not getattr(session, "transcript", None):
        return []
    turns = []
    for entry in session.transcript:
        text = (entry.get("text") or "").strip()
        if not text:
            continue
        turns.append({"speaker": entry.get("speaker") or "Speaker", "text": text})

    turns = turns[-TENSION_TRANSCRIPT_MAX_TURNS:]

    total = 0
    trimmed = []
    for turn in reversed(turns):
        total += len(turn["text"])
        if total > TENSION_TRANSCRIPT_MAX_CHARS and trimmed:
            break
        trimmed.append(turn)
    trimmed.reverse()
    return trimmed


async def run_recommendations(
    session_id: str,
    participant_id: str,
    payload: dict,
    count: int,
    topic: str | None,
    language: str | None,
):
    session = sessions.get(session_id)
    participant = session.participants.get(participant_id) if session else None
    if not participant:
        return

    await participant.websocket.send_json({"type": "recommendations_pending"})

    payload = dict(payload)
    payload["transcript"] = build_transcript_excerpt(session)

    result: dict | None = None
    usage_token = analysis.begin_usage()
    try:
        result = await asyncio.wait_for(
            analysis.generate_recommendations(payload, count, topic, language),
            timeout=RECOMMENDATIONS_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        print("Recommendations generation timed out")
    except Exception as e:
        print(f"Recommendations task error: {e}")
    finally:
        await record_llm_usage(session_id, analysis.end_usage(usage_token))

    if not sessions.exists(session_id):
        return

    participant = sessions.get(session_id).participants.get(participant_id)
    if not participant:
        return

    succeeded = bool(
        result and (
            result.get("divisiveIssues")
            or result.get("unexploredTopics")
            or result.get("proposedSolutions")
        )
    )
    session = sessions.get(session_id)
    if session is not None and succeeded:
        session.recommendations_used = int(session.recommendations_used or 0) + 1
        await _safe_db(db.update_recommendations_used(session_id, session.recommendations_used))
        await push_plan_usage(session_id)

    if succeeded:
        await participant.websocket.send_json({
            "type": "recommendations_draft",
            "unexploredTopics": result.get("unexploredTopics") or [],
            "divisiveIssues": [
                {"id": f"d{i}", "text": t}
                for i, t in enumerate(result.get("divisiveIssues") or [])
            ],
            "proposedSolutions": result.get("proposedSolutions") or [],
        })
    else:
        await participant.websocket.send_json({
            "type": "recommendations_error",
            "message": "Could not generate recommendations. Try again.",
            "code": "recommendationsFailed",
        })


async def broadcast_common_ground_history(session_id: str, added_id: str | None = None):
    session = sessions.get(session_id)
    if not session:
        return
    for pid, participant in session.participants.items():
        try:
            payload = {
                "type": "common_ground_history",
                "history": sessions.get_common_ground_history(session_id, pid),
            }
            if added_id:
                payload["addedId"] = added_id
            await participant.websocket.send_json(payload)
        except Exception:
            pass


async def broadcast_report_state(session_id: str):
    session = sessions.get(session_id)
    if not session:
        return
    for participant_id, participant in list(session.participants.items()):
        try:
            await participant.websocket.send_json({
                "type": "report_status_updated",
                **sessions.report_state(
                    session_id,
                    include_snapshot=sessions.is_host(
                        session_id, participant_id
                    ),
                ),
            })
        except Exception:
            pass


async def run_report_generation(session_id: str):
    session = sessions.get(session_id)
    if not session:
        return
    try:
        report_source = freeze_report_source(session)
        snapshot = build_report_snapshot(
            report_source,
            version=report_source.report_version + 1,
        )
        snapshot["opinionLandscape"] = await build_opinion_landscape(
            report_source
        )
        restored = restore_group_profiles(
            snapshot["opinionLandscape"], (snapshot.get("commonGroundProposal") or {}).get("groupProfiles"),
            report_source.language, report_source.topic)
        if restored is None:
            restored = restore_group_profiles(
                snapshot["opinionLandscape"], (report_source.report_snapshot or {}).get("groupProfiles"),
                report_source.language, report_source.topic)
        snapshot["opinionLandscape"] = restored if restored is not None else await opinion_themes.enrich(
            report_source, snapshot["opinionLandscape"], wait=True)
        snapshot["groupProfiles"] = capture_group_profiles(
            snapshot["opinionLandscape"], report_source.language, report_source.topic)
        usage_token = analysis.begin_usage()
        try:
            narrative = await asyncio.wait_for(
                analysis.generate_report_narrative(
                    narrative_evidence(snapshot),
                    snapshot.get("sourceLanguage"),
                ),
                timeout=REPORT_NARRATIVE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            narrative = None
            print("Report narrative generation timed out")
        except Exception as exc:
            narrative = None
            print(f"Report narrative generation failed: {exc}")
        finally:
            await record_llm_usage(session_id, analysis.end_usage(usage_token))
        if narrative:
            selected_overlaps = build_selected_overlaps(
                report_source,
                narrative.get("overlapPairs") or [],
            )
            if selected_overlaps:
                snapshot["story"]["overlaps"] = selected_overlaps
                snapshot["story"]["overlapSource"] = "editorial-both-and"
            if narrative.get("keyStatementIds"):
                snapshot["story"]["keyStatementIds"] = (
                    narrative["keyStatementIds"]
                )
            snapshot["narrative"] = {
                snapshot.get("sourceLanguage", "en"): narrative,
            }
        sessions.attach_report_snapshot(session_id, snapshot)
        await _safe_db(db.save_report_snapshot(session, snapshot))
    except Exception as exc:
        print(f"Report generation error: {exc}")
        session.report_status = "failed"
        await _safe_db(db.update_report_status(session))
    await broadcast_report_state(session_id)


async def run_common_ground(
    session_id: str,
    payload: dict,
    topic: str | None,
    language: str | None,
    mode: str = "generic",
    participant_id: str | None = None,
    grouping_snapshot: dict | None = None,
    saved_profiles: dict | None = None,
):
    result = None
    usage_token = analysis.begin_usage()
    try:
        # The grouping and tallies were captured together before this task.
        # Never fetch current live votes after waiting for a model response.
        landscape = grouping_snapshot or {}
        context = SimpleNamespace(id=session_id, language=language, topic=topic)
        enriched = restore_group_profiles(landscape, saved_profiles, language, topic)
        if enriched is None:
            enriched = await opinion_themes.enrich(context, landscape, wait=True)
        payload = {**payload, "groupProfiles": capture_group_profiles(enriched, language, topic)}
        result = await asyncio.wait_for(
            analysis.generate_common_ground(
                payload,
                topic,
                language,
                mode=mode,
                custom_instructions=(
                    sessions.get(session_id).common_ground_instructions
                    if sessions.get(session_id)
                    else None
                ),
            ),
            timeout=COMMON_GROUND_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        print("Common ground generation timed out")
    except Exception as e:
        print(f"Common ground task error: {e}")
    finally:
        await record_llm_usage(session_id, analysis.end_usage(usage_token))

    if not sessions.exists(session_id):
        return

    if result:
        result["generatedAt"] = time.time()
        session = sessions.get(session_id)
        result["promptVersion"] = CG_PROMPT_VERSION
        result["customInstructionsUsed"] = (
            (session.common_ground_instructions or "") if session else ""
        )
        snapshot = {
            "voterCount": payload.get("voterCount") or payload.get("rosterSize"),
            "statementCount": payload.get("statementCount"),
        }
        added = sessions.add_common_ground(session_id, result, participant_id or "", snapshot)
        if added:
            session = sessions.get(session_id)
            stored = (
                sessions._find_common_ground(session, added["id"])
                if session
                else None
            )
            if stored:
                await _safe_db(db.save_common_ground(session_id, stored))
            await _safe_db(db.save_common_ground(session))
        await broadcast_common_ground_history(
            session_id,
            added_id=added.get("id") if added else None,
        )
    else:
        await sessions.broadcast(session_id, {
            "type": "common_ground_error",
            "message": "Could not generate common ground. Please try again.",
            "code": "cgFailed",
        })


def pending_turn_text(entry: dict) -> str:
    full = (entry.get("text") or "").strip()
    analyzed = (entry.get("analyzedText") or "").strip()
    if not analyzed:
        pending = full
    elif full == analyzed:
        pending = ""
    elif full.startswith(analyzed):
        pending = full[len(analyzed):].strip()
    else:
        pending = full
    if is_low_information_transcript(pending):
        return ""
    return pending


async def process_argument_window(session_id: str, snapshots: list[dict]) -> bool:
    session = sessions.get(session_id)
    if not session:
        return True
    if session.ai_paused or ai_block(session):
        # Paused or blocked AI work drops this window: the speech stays in the
        # transcript but is never turned into cards later.
        for snapshot in snapshots:
            entry = next((e for e in session.transcript if e.get("id") == snapshot.get("id")), None)
            if entry:
                entry["argumentDeferred"] = False
                entry["analyzedText"] = snapshot.get("text", "")
                entry["argumentAnalyzed"] = entry.get("text") == entry["analyzedText"]
                await persist_transcript_entry(session, entry)
        return True
    order = {entry.get("id"): index for index, entry in enumerate(session.transcript)}
    # Revisit unfinished ideas only when another batch arrives, never on an idle
    # timer. Keep the carry-over bounded to the last 12 transcript entries.
    captured = {entry["id"]: dict(entry) for entry in snapshots}
    for entry in session.transcript[-12:]:
        if entry.get("argumentDeferred") and entry.get("id") not in captured:
            captured[entry["id"]] = dict(entry)
    snapshots = sorted(captured.values(), key=lambda entry: order.get(entry.get("id"), len(order)))
    contributions = [{"id": entry["id"], "speaker": entry.get("speaker", "Speaker"),
                      "text": entry.get("text", ""), "newText": pending_turn_text(entry)}
                     for entry in snapshots if entry.get("transcriptionStatus") != "missing"]
    contributions = [entry for entry in contributions if entry["newText"]]
    if not contributions:
        return True
    ids = {entry["id"] for entry in contributions}
    last = max((i for i, entry in enumerate(session.transcript) if entry.get("id") in ids), default=-1)
    context = [{"speaker": entry.get("speaker", "Speaker"), "text": entry.get("text", "")}
               for entry in session.transcript[:last + 1]
               if entry.get("id") not in ids and entry.get("transcriptionStatus") != "missing"][-8:]
    usage_token = analysis.begin_usage()
    try:
        selection = await analysis.extract_arguments(
            contributions, context, [s.text for s in session.statements],
            topic=session.topic, language=session_statement_language(session_id))
    finally:
        await record_llm_usage(session_id, analysis.end_usage(usage_token))
    if selection is None:
        return False
    if sessions.get(session_id) is not session:
        return True
    sources = {entry["id"]: entry for entry in contributions}
    added = []
    for argument in selection["arguments"]:
        cited = [sources[key] for key in argument["sourceIds"]]
        speakers = list(dict.fromkeys(entry["speaker"] for entry in cited))
        source_text = "\n".join((f"{entry['speaker']}: " if len(speakers) > 1 else "") + entry["text"] for entry in cited)
        added.extend(sessions.add_statements(
            session_id, [argument["text"]], source_text=source_text,
            source_speaker=", ".join(speakers)))
    if added:
        auto_approve_if_no_host(session_id, added)
        await _safe_db(db.save_statements(session, added))
        await sessions.broadcast_statements(session_id)
    # A deferred source retains its previous analyzed prefix so it remains
    # eligible evidence. Selected cards already join the duplicate check next time.
    deferred = set(selection["deferredSourceIds"])
    for snapshot in snapshots:
        entry = next((e for e in session.transcript if e.get("id") == snapshot.get("id")), None)
        if entry:
            entry["argumentDeferred"] = snapshot["id"] in deferred
            if not entry["argumentDeferred"]:
                entry["analyzedText"] = snapshot.get("text", "")
            entry["argumentAnalyzed"] = not entry["argumentDeferred"] and entry.get("text") == entry.get("analyzedText", "")
            await persist_transcript_entry(session, entry)
    return True


argument_queue = ArgumentQueue(process_argument_window)


def schedule_turn_analysis(session_id: str, entry: dict):
    argument_queue.schedule(session_id, entry)


def normalize_language(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    language = value.strip().lower()
    if not language or language == "auto":
        return None
    return language if language in PARTICIPANT_LANGUAGES else None


def session_statement_language(session_id: str) -> str | None:
    return sessions.get_recorder_language(session_id)


def should_merge_transcript(last_entry: dict | None, speaker: str, now: float) -> bool:
    if not last_entry or last_entry.get("speaker") != speaker or last_entry.get("transcriptionStatus") == "missing":
        return False
    last_updated = last_entry.get("updatedAt", last_entry.get("timestamp", 0))
    return (
        now - last_updated <= TRANSCRIPT_MERGE_WINDOW_SECONDS
        and now - last_entry.get("timestamp", now) <= 30
    )


def merge_transcript_text(existing: str, addition: str) -> str:
    existing = existing.rstrip()
    addition = addition.lstrip()
    if not existing:
        return addition
    if existing.endswith("-"):
        return f"{existing[:-1]}{addition}"
    return f"{existing} {addition}"


def is_low_information_transcript(text: str) -> bool:
    normalized = " ".join(text.strip().lower().split())
    if not normalized:
        return True
    stripped = normalized.strip(".,!?;:…-—()[]\"'")
    if stripped in FILLER_TRANSCRIPTS:
        return True
    if any(marker in stripped for marker in GENERIC_ASR_HALLUCINATION_MARKERS):
        return True
    words = [w for w in stripped.replace("'", " ").split() if w]
    return len(words) == 1 and len(stripped) <= 2


async def add_transcript_text(
    session_id: str,
    text: str,
    speaker: str,
    item_id: str | None = None,
    transcription_item: dict | None = None,
) -> bool:
    text = text.strip()
    if not text:
        return False
    now = time.time()
    session = sessions.get(session_id)
    if not session:
        return False

    # This also protects hydrated transcripts and results redelivered by a
    # replacement bridge. A late result repairs its gap instead of appending.
    if item_id:
        existing = next((entry for entry in session.transcript if item_id in entry.get("itemIds", []) or entry.get("itemId") == item_id), None)
        if existing:
            if existing.get("transcriptionStatus") == "missing":
                existing.update(text=text, transcriptionStatus="complete", updatedAt=now)
                existing["transcriptionItems"] = [transcription_item] if transcription_item else []
                await persist_transcript_entry(session, existing)
                await sessions.broadcast(session_id, {"type": "transcript_update", "entry": existing})
                schedule_turn_analysis(session_id, existing)
            return True

    last_entry = session.transcript[-1] if session.transcript else None
    if should_merge_transcript(last_entry, speaker, now):
        last_entry["text"] = merge_transcript_text(last_entry.get("text", ""), text)
        last_entry["updatedAt"] = now
        last_entry.setdefault("itemIds", [])
        if item_id:
            last_entry["itemIds"].append(item_id)
        if transcription_item:
            last_entry.setdefault("transcriptionItems", []).append(transcription_item)

        await persist_transcript_entry(session, last_entry)
        await sessions.broadcast(session_id, {
            "type": "transcript_update",
            "entry": last_entry,
        })
        schedule_turn_analysis(session_id, last_entry)
        return True

    entry = {
        "type": "transcript",
        "id": uuid.uuid4().hex[:10],
        "text": text,
        "speaker": speaker,
        "timestamp": now,
        "updatedAt": now,
        "argumentAnalyzed": False,
        "analyzedText": "",
    }
    if item_id:
        entry["itemId"] = item_id
        entry["itemIds"] = [item_id]
    if transcription_item:
        entry["transcriptionItems"] = [transcription_item]

    sessions.add_transcript_entry(session_id, entry)
    await persist_transcript_entry(session, entry)
    await sessions.broadcast(session_id, entry)
    schedule_turn_analysis(session_id, entry)
    return True


async def persist_transcript_entry(session, entry: dict):
    transcript_writer.enqueue(session, entry)


async def _save_transcript(session, entry):
    if not db.enabled:
        raise ConnectionError("Transcript database is unavailable")
    await db.save_transcript_entry(session, entry)


async def _transcript_save_status(session_id, saved):
    if saved:
        realtime_errors_seen.discard((session_id, "transcriptSaveFailed"))
        await sessions.broadcast(session_id, {"type": "caption_error_resolved", "code": "transcriptSaveFailed"})
    else:
        await broadcast_caption_error(
            session_id,
            "Some transcript text is not saved yet. Retrying; keep this page open and copy the transcript if needed.",
            "transcriptSaveFailed",
        )


transcript_writer = TranscriptWriter(_save_transcript, _transcript_save_status)


async def mark_transcript_gap(session_id, speaker, item_id):
    session = sessions.get(session_id)
    if not session or any(item_id in e.get("itemIds", []) for e in session.transcript):
        return
    entry = {
        "type": "transcript", "id": uuid.uuid4().hex[:10],
        "text": "", "speaker": speaker, "timestamp": time.time(),
        "itemId": item_id, "itemIds": [item_id], "transcriptionStatus": "missing",
    }
    session.transcript.append(entry)
    await persist_transcript_entry(session, entry)
    await sessions.broadcast(session_id, entry)


async def broadcast_caption_delta(session_id: str, speaker: str, item_id: str, delta: str):
    await sessions.broadcast(session_id, {
        "type": "caption_delta",
        "speaker": speaker,
        "itemId": item_id,
        "delta": delta,
        "timestamp": time.time(),
    })


async def finalize_caption(
    session_id: str,
    speaker: str,
    item_id: str,
    transcript_text: str,
    language: str | None = None,
    model: str | None = None,
):
    # The completed Realtime event already belongs to this exact audio item.
    # Do not retranscribe a shared microphone buffer: it can contain later turns.
    added = await add_transcript_text(
        session_id, transcript_text, speaker, item_id=item_id,
        transcription_item={
            "itemId": item_id,
            "text": transcript_text,
            "language": language,
            "source": "realtime",
            "model": model,
            "receivedAt": time.time(),
        },
    )
    if not added:
        await sessions.broadcast(session_id, {
            "type": "caption_rejected",
            "itemId": item_id,
        })


async def broadcast_caption_error(session_id: str, message: str, code: str | None = None):
    key = (session_id, code or message)
    if key in realtime_errors_seen:
        return
    realtime_errors_seen.add(key)
    await sessions.broadcast(session_id, {
        "type": "caption_error",
        "message": message,
        "code": code,
    })


async def get_realtime_session(
    session_id: str,
    participant_id: str,
) -> RealtimeTranscriptionSession | None:
    key = (session_id, participant_id)
    if key in realtime_unavailable:
        return None

    existing = realtime_sessions.get(key)
    if existing and existing.is_open and not existing.expired:
        return existing

    if existing:
        realtime_sessions.pop(key, None)
        asyncio.create_task(existing.close())

    speaker = sessions.get_participant_name(session_id, participant_id)
    language = (
        sessions.get_participant_language(session_id, participant_id)
        or sessions.get_session_language(session_id)
    )

    async def on_bridge_final(sid: str, label: str, item_id: str, text: str):
        await finalize_caption(
            sid, label, item_id, text, language=bridge.language, model=bridge.transcription_model,
        )

    async def on_bridge_error(sid: str, message: str, code: str | None = None):
        if code in ("openaiQuotaExhausted", "captionsUnavailable"):
            realtime_unavailable.add((session_id, participant_id))
        await broadcast_caption_error(sid, message, code)

    bridge = RealtimeTranscriptionSession(
        session_id=session_id,
        participant_id=participant_id,
        speaker=speaker,
        language=language,
        on_delta=broadcast_caption_delta,
        on_final=on_bridge_final,
        on_error=on_bridge_error,
        on_gap=mark_transcript_gap,
    )
    realtime_sessions[key] = bridge

    if await bridge.start():
        return bridge

    realtime_sessions.pop(key, None)
    if not bridge.available:
        realtime_unavailable.add(key)
    return None


async def close_realtime_sessions(session_id: str, participant_id: str | None = None):
    keys = [
        key for key in realtime_sessions
        if key[0] == session_id and (participant_id is None or key[1] == participant_id)
    ]
    if not keys:
        return
    await sessions.broadcast(session_id, {"type": "caption_status", "status": "finalizing"})
    try:
        for key in keys:
            bridge = realtime_sessions.pop(key, None)
            if bridge:
                await bridge.close()
    finally:
        await sessions.broadcast(session_id, {"type": "caption_status", "status": "idle"})


@app.websocket("/ws/{session_id}")
async def websocket_endpoint(websocket: WebSocket, session_id: str):
    await websocket.accept()
    session_id = session_id.upper()

    init = await websocket.receive_json()
    if init.get("type") != "join":
        await websocket.close(code=4000, reason="First message must be join")
        return

    name = init.get("name", "Anonymous")
    language = normalize_language(init.get("language"))
    wants_host = bool(init.get("wantsHost"))
    client_id = init.get("clientId") or None

    restored_missing_public_id = False
    if not sessions.exists(session_id) and db.enabled:
        restored = await db.load_session(session_id)
        if restored:
            restored_missing_public_id = not restored.get("public_id")
            sessions.hydrate(restored)

    if not sessions.exists(session_id):
        await websocket.send_json({"type": "error", "code": "session_not_found"})
        await websocket.close(code=4004, reason="Session not found")
        return

    session = sessions.get(session_id)
    cookie_host = _cookie_host_id(websocket.cookies)
    if (
        billing_enabled() and session and session.owner_host_id and client_id
        and client_id in session.owner_client_ids and cookie_host != session.owner_host_id
    ):
        # This tab hosted as the owner, but another account (or none) is signed in now.
        # Owner host rights and billing UI follow the account, not the tab's client id.
        sessions.revoke_owner_client(session_id, client_id)
    if session and session.owner_host_id:
        already_host = bool(client_id and client_id in session.host_client_ids)
        if wants_host and not already_host and cookie_host != session.owner_host_id:
            wants_host = False

    if (
        session and session.owner_host_id and wants_host and client_id
        and cookie_host == session.owner_host_id
    ):
        # Host rights follow the account: the owner is host from any signed-in browser.
        session.host_client_ids.add(client_id)
        session.owner_client_ids.add(client_id)

    existed = sessions.exists(session_id)
    participant_id = await sessions.join(
        session_id, websocket, name, language, wants_host=wants_host, client_id=client_id
    )
    if not existed:
        await persist_session(sessions.get(session_id))
    elif restored_missing_public_id:
        _restored = sessions.get(session_id)
        if _restored and _restored.public_id:
            await _safe_db(db.update_public_id(session_id, _restored.public_id))
    session = sessions.get(session_id)
    if session and sessions.is_host(session_id, participant_id) and not session.language and language:
        sessions.set_session_language(session_id, language)
        await _safe_db(db.update_language(session_id, language))
    await _safe_db(db.save_participant(
        sessions.get(session_id), participant_id, client_id, name, language,
        is_host=sessions.is_host(session_id, participant_id),
        is_owner=bool(session and client_id and client_id in session.owner_client_ids),
    ))
    await sessions.broadcast_participants(session_id)
    await sessions.broadcast_hosts(session_id)
    await sessions.broadcast_presence(session_id)
    if session and session.owner_host_id and sessions.is_host(session_id, participant_id):
        is_billing_owner = bool(cookie_host) and cookie_host == session.owner_host_id
        joined_participant = session.participants.get(participant_id)
        if joined_participant is not None:
            joined_participant.billing_owner = is_billing_owner
            if is_billing_owner and client_id:
                session.owner_client_ids.add(client_id)
        await send_plan_status(websocket, session, billing_owner=is_billing_owner)
        if not is_billing_owner and session.ai_paused:
            # A co-host who joins a paused room gets the neutral status, never the reason.
            try:
                await websocket.send_json({"type": "ai_status", "paused": True})
            except Exception:
                pass
    try:
        await websocket.send_json({
            "type": "export_access", **export_access(sessions.get(session_id), participant_id)
        })
    except Exception:
        pass

    try:
        while True:
            # A failed background broadcast can close the send side before the
            # next receive. Route that state through normal disconnect cleanup.
            if websocket.application_state == WebSocketState.DISCONNECTED:
                raise WebSocketDisconnect(code=1006)
            data = await websocket.receive_json()
            msg_type = data.get("type")

            if msg_type == "ping":
                await websocket.send_json({"type": "pong"})

            elif msg_type == "audio_level":
                if not sessions.is_host(session_id, participant_id):
                    continue
                new_active = sessions.update_level(
                    session_id, participant_id, data.get("level", 0)
                )
                if new_active is not None:
                    await sessions.broadcast(session_id, {
                        "type": "active_mic",
                        "participantId": new_active,
                        "name": sessions.get_participant_name(session_id, new_active),
                    })

            elif msg_type == "audio_chunk":
                session = sessions.get(session_id)
                if not session or not session.recording:
                    continue
                if not sessions.is_recorder(session_id, participant_id):
                    continue
                if billing_enabled():
                    # Legacy compressed-chunk path: its duration cannot be metered.
                    continue

                audio_bytes = base64.b64decode(data["audio"])
                text = await transcription.transcribe(audio_bytes)
                if text:
                    await add_transcript_text(
                        session_id,
                        text,
                        sessions.get_participant_name(session_id, participant_id),
                    )

            elif msg_type == "audio_frame":
                session = sessions.get(session_id)
                if not session or not session.recording:
                    continue
                if not sessions.is_recorder(session_id, participant_id):
                    continue

                audio = data.get("audio")
                if not isinstance(audio, str):
                    continue
                try:
                    pcm = base64.b64decode(audio, validate=True)
                except (binascii.Error, ValueError):
                    continue  # undecodable: dropped, never forwarded, never billed
                seconds = pcm16_seconds(pcm)
                if seconds <= 0:
                    continue
                if (session_id, participant_id) in realtime_unavailable:
                    continue

                entry = recording_streams.get(session_id)
                if (
                    entry is None
                    or entry[0] != participant_id
                    or (billing_enabled() and not ledger.has_stream(entry[1]))
                ):
                    # e.g. recording=True restored after a restart, a new recorder,
                    # or a stream that expired while idle.
                    reason = await begin_recording_stream(session_id, participant_id)
                    if reason:
                        await stop_for_plan_limit(session_id, reason, participant_id)
                        continue

                bridge = await get_realtime_session(session_id, participant_id)
                if not bridge:
                    if (session_id, participant_id) not in realtime_unavailable:
                        await broadcast_caption_error(
                            session_id,
                            "Realtime captions unavailable.",
                            "captionsUnavailable",
                        )
                    continue
                entry = recording_streams.get(session_id)
                if entry is None or entry[0] != participant_id:
                    continue  # stopped while the bridge was opening
                result = ledger.debit(entry[1], seconds, _utcnow())
                if result.status in ("paused", "blocked"):
                    await pause_ai(session_id, result)
                    continue
                try:
                    await bridge.send_audio(audio)
                except ConnectionError:
                    await broadcast_caption_error(session_id, "Audio could not be delivered. Some speech may be missing.", "transcriptIncomplete")
                await report_debit(session, entry[1], result)

            elif msg_type == "set_recording":
                if not sessions.is_recorder(session_id, participant_id):
                    continue
                recording = bool(data.get("recording", False))
                session = sessions.get(session_id)
                if recording:
                    reason = await begin_recording_stream(session_id, participant_id)
                    if reason:
                        await notify_plan_limit(session_id, reason)
                        await tell_requester_ai_unavailable(session_id, participant_id)
                        continue
                    realtime_unavailable.discard((session_id, participant_id))
                else:
                    await end_recording_stream(session_id)
                await sessions.set_recording(session_id, recording)
                if not recording:
                    await close_realtime_sessions(session_id)
                    argument_queue.flush(session_id)
                    if session and session.owner_host_id:
                        await push_plan_usage(session_id, force=True)

            elif msg_type == "vote":
                statement_id = data.get("statementId", "")
                vote_value = data.get("vote", "")
                if not sessions.is_voting_open(session_id):
                    await websocket.send_json({
                        "type": "voting_rejected",
                        "code": "votingClosed",
                    })
                    continue
                ok = sessions.record_vote(
                    session_id, participant_id, statement_id, vote_value,
                    comment=data.get("comment") if "comment" in data else None,
                )
                if ok:
                    await sessions.broadcast_vote(session_id, statement_id)
                    await sessions.broadcast_participants(session_id)
                    await sessions.broadcast_presence(session_id)
                    session = sessions.get(session_id)
                    statement = next(
                        (s for s in session.statements if s.id == statement_id), None
                    ) if session else None
                    if vote_value == "undo":
                        await _safe_db(db.delete_vote(statement_id, participant_id))
                    else:
                        stored_comment = None
                        if statement:
                            stored_comment = (statement.vote_comments or {}).get(participant_id)
                        await _safe_db(db.save_vote(
                            session, statement, participant_id, vote_value,
                            comment=stored_comment,
                        ))

            elif msg_type == "get_results":
                result = sessions.vote_matrix(session_id, participant_id)
                session = sessions.get(session_id)
                if session:
                    calculated = await get_opinion_analysis(session)
                    if calculated["live"]:
                        calculated["live"]["landscape"] = await opinion_themes.enrich(
                            session, calculated["landscape"],
                            force=bool(data.get("refreshThemes")) and sessions.is_host(session_id, participant_id))
                    result["opinionAnalysis"] = calculated["live"]
                    result["opinionAnalysisError"] = None if calculated["live"] else calculated["landscape"]["reason"]
                await websocket.send_json({"type": "results", **result})

            elif msg_type == "generate_recommendations":
                if not sessions.is_host(session_id, participant_id):
                    continue
                session = sessions.get(session_id)
                block = ai_block(session)
                if block:
                    await notify_plan_limit(session_id, block)
                    continue
                payload = data.get("analysis")
                if not isinstance(payload, dict):
                    continue
                if not await allow_synthesis(websocket, session_id, "recommendations"):
                    continue
                count = data.get("count", 3)
                session = sessions.get(session_id)
                topic = session.topic if session else None
                language = session_statement_language(session_id) if session else None
                asyncio.create_task(
                    run_recommendations(session_id, participant_id, payload, count, topic, language)
                )

            elif msg_type == "publish_tensions":
                if not sessions.is_host(session_id, participant_id):
                    continue
                raw = data.get("texts")
                if not isinstance(raw, list):
                    continue
                texts = [t.strip() for t in raw if isinstance(t, str) and t.strip()]
                if not texts:
                    continue
                added = sessions.add_tension_statements(session_id, texts)
                if not added:
                    continue
                session = sessions.get(session_id)
                await _safe_db(db.save_statements(session, added))
                await sessions.broadcast_statements(session_id)

            elif msg_type == "get_common_ground":
                if not sessions.is_host(session_id, participant_id):
                    continue
                session = sessions.get(session_id)
                block = ai_block(session)
                if block:
                    await notify_plan_limit(session_id, block)
                    continue
                raw_mode = data.get("mode") or data.get("depth") or (
                    session.common_ground_mode if session else DEFAULT_COMMON_GROUND_MODE
                )
                mode = normalize_common_ground_mode(raw_mode)
                if not session:
                    continue
                source = freeze_report_source(session)
                language = session_statement_language(session_id)
                # Freeze votes, prior reactions and grouping together. Both modes
                # use authoritative server evidence; ignore client-supplied analysis.
                opinion = await get_opinion_analysis(source)
                from .policy_evidence import build_policy_evidence, build_anonymous_common_ground_feedback
                payload = build_policy_evidence(source, opinion["landscape"])
                payload["previousFeedback"] = build_anonymous_common_ground_feedback([
                    item for item in source.common_ground_history
                    if normalize_common_ground_mode(item.get("mode") or item.get("depth")) == mode
                ])
                if not payload.get("arguments") or not payload.get("voterCount"):
                    await sessions.broadcast(session_id, {
                        "type": "common_ground_error",
                        "message": "Need approved statements with votes before generating common ground.",
                        "code": "cgNeedsVotes",
                    })
                    continue
                if not await allow_synthesis(websocket, session_id, "common_ground"):
                    continue
                await sessions.broadcast(session_id, {"type": "common_ground_pending", "mode": mode})
                asyncio.create_task(
                    run_common_ground(session_id, payload, source.topic, language, mode, participant_id,
                        grouping_snapshot=opinion["landscape"],
                        saved_profiles=(source.report_snapshot or {}).get("groupProfiles"))
                )

            elif msg_type == "endorse_common_ground":
                if not sessions.is_host(session_id, participant_id):
                    continue
                cg_id = data.get("id")
                if not cg_id:
                    continue
                endorsed = sessions.endorse_common_ground(session_id, cg_id, participant_id)
                if endorsed:
                    await _safe_db(db.save_common_ground(sessions.get(session_id)))
                    await broadcast_common_ground_history(session_id)
                else:
                    await sessions.broadcast(session_id, {
                        "type": "common_ground_error",
                        "message": "Could not endorse this version. Only the latest working draft can be marked Final.",
                        "code": "cgEndorseFailed",
                    })

            elif msg_type == "set_auto_approve":
                if not sessions.is_host(session_id, participant_id):
                    continue
                value = bool(data.get("autoApprove"))
                client_id = sessions.set_auto_approve(session_id, participant_id, value)
                if client_id:
                    await _safe_db(db.save_auto_approve(session_id, client_id, value))

            elif msg_type == "set_default_statement_permission":
                if not sessions.is_host(session_id, participant_id):
                    continue
                allowed = bool(data.get("allowed", True))
                if sessions.set_default_can_add_statement(session_id, allowed):
                    await sessions.broadcast(session_id, {
                        "type": "default_statement_permission_updated",
                        "allowed": allowed,
                    })

            elif msg_type == "set_voting_open":
                if not sessions.is_host(session_id, participant_id):
                    continue
                is_open = bool(data.get("open", True))
                actor = sessions.get_participant_name(session_id, participant_id)
                if sessions.set_voting_open(session_id, is_open, actor):
                    session = sessions.get(session_id)
                    if is_open and sessions.mark_report_stale(session_id):
                        await _safe_db(
                            db.save_report_snapshot(
                                session, session.report_snapshot
                            )
                        )
                    await _safe_db(db.update_voting(session))
                    await sessions.broadcast(session_id, {
                        "type": "voting_status_updated",
                        **sessions.voting_status(session_id),
                    })
                    if is_open:
                        await broadcast_report_state(session_id)

            elif msg_type in ("finalize_report", "regenerate_report"):
                if not sessions.is_host(session_id, participant_id):
                    continue
                session = sessions.get(session_id)
                status = session.report_status if session else "none"
                regenerating = msg_type == "regenerate_report" or status not in ("none", "failed")
                block = ai_block(session)
                if block:
                    await notify_plan_limit(session_id, block)
                    continue
                if not await allow_synthesis(websocket, session_id, "report"):
                    continue
                if not sessions.begin_report_generation(session_id):
                    continue
                session = sessions.get(session_id)
                actor = sessions.get_participant_name(
                    session_id, participant_id
                )
                sessions._log_voting_activity(session, "finalized", actor)
                await _safe_db(db.update_voting(session))
                await _safe_db(db.update_report_status(session))
                await sessions.broadcast(session_id, {
                    "type": "voting_status_updated",
                    **sessions.voting_status(session_id),
                })
                await broadcast_report_state(session_id)
                asyncio.create_task(run_report_generation(session_id))

            elif msg_type == "attach_report_transcript":
                if not sessions.is_host(session_id, participant_id):
                    continue
                session = sessions.get(session_id)
                try:
                    snapshot = build_transcript_revision(freeze_report_source(session))
                except ValueError as exc:
                    await websocket.send_json({"type": "report_attachment_error", "message": str(exc)})
                    continue
                # Persist before exposing the draft. Existing snapshots stay intact.
                draft_session = copy(session)
                draft_session.report_status = "draft_ready"
                draft_session.report_version = snapshot["version"]
                await db.save_report_snapshot(draft_session, snapshot)
                sessions.attach_report_snapshot(session_id, snapshot)
                await broadcast_report_state(session_id)

            elif msg_type == "publish_report":
                if not sessions.is_host(session_id, participant_id):
                    continue
                snapshot = sessions.publish_report(session_id)
                if not snapshot:
                    continue
                session = sessions.get(session_id)
                await _safe_db(db.save_report_snapshot(session, snapshot))
                await broadcast_report_state(session_id)

            elif msg_type == "set_voting_lifetime":
                if not sessions.is_host(session_id, participant_id):
                    continue
                hours = data.get("hours")
                actor = sessions.get_participant_name(session_id, participant_id)
                if sessions.set_voting_lifetime(session_id, hours, actor):
                    session = sessions.get(session_id)
                    await _safe_db(db.update_voting(session))
                    await sessions.broadcast(session_id, {
                        "type": "voting_status_updated",
                        **sessions.voting_status(session_id),
                    })

            elif msg_type == "set_statement_permission":
                if not sessions.is_host(session_id, participant_id):
                    continue
                target = data.get("participantId")
                allowed = bool(data.get("allowed", True))
                if not target:
                    continue
                if sessions.set_statement_permission(session_id, target, allowed) is None:
                    continue
                await sessions.broadcast_participants(session_id)
                session = sessions.get(session_id)
                target_p = session.participants.get(target) if session else None
                if target_p:
                    try:
                        await target_p.websocket.send_json({
                            "type": "permissions_updated",
                            "canAddStatement": allowed,
                        })
                    except Exception:
                        pass

            elif msg_type == "vote_common_ground":
                cg_id = data.get("id") or ""
                vote_value = data.get("vote", "")
                reason = data.get("reason")
                ok = sessions.record_common_ground_vote(
                    session_id, cg_id, participant_id, vote_value, reason=reason,
                )
                if ok:
                    session = sessions.get(session_id)
                    stored = (
                        sessions._find_common_ground(session, cg_id)
                        if session
                        else None
                    )
                    if stored:
                        await _safe_db(
                            db.save_common_ground(session_id, stored)
                        )
                    await broadcast_common_ground_history(session_id)
                    await _safe_db(db.save_common_ground(sessions.get(session_id)))

            elif msg_type == "dismiss_common_ground":
                if not sessions.is_host(session_id, participant_id):
                    continue
                cg_id = data.get("id") or ""
                if not cg_id or not sessions.remove_common_ground(session_id, cg_id):
                    continue
                await _safe_db(db.delete_common_ground(cg_id))
                await broadcast_common_ground_history(session_id)
                await _safe_db(db.save_common_ground(sessions.get(session_id)))

            elif msg_type == "approve_statement":
                if not sessions.is_host(session_id, participant_id):
                    continue
                ids = data.get("statementIds")
                if isinstance(ids, list):
                    target = set(ids)
                elif data.get("statementId"):
                    target = {data["statementId"]}
                else:
                    target = None
                approved = sessions.approve_statements(session_id, target)
                if approved:
                    await sessions.broadcast_statements(session_id)
                    await sessions.broadcast_participants(session_id)
                    await _safe_db(db.set_statements_approved([s.id for s in approved]))

            elif msg_type == "reject_statement":
                if not sessions.is_host(session_id, participant_id):
                    continue
                ids = data.get("statementIds")
                if isinstance(ids, list):
                    target = set(ids)
                elif data.get("statementId"):
                    target = {data["statementId"]}
                else:
                    target = set()
                removed = sessions.reject_statements(session_id, target)
                if removed:
                    await sessions.broadcast_statements(session_id)
                    await sessions.broadcast_participants(session_id)
                    await _safe_db(db.delete_statements(removed))

            elif msg_type == "delete_statement":
                if not sessions.is_host(session_id, participant_id):
                    continue
                ids = data.get("statementIds")
                if isinstance(ids, list):
                    target = set(ids)
                elif data.get("statementId"):
                    target = {data["statementId"]}
                else:
                    target = set()
                removed = sessions.delete_statements(session_id, target)
                if removed:
                    await sessions.broadcast_statements(session_id)
                    await sessions.broadcast_participants(session_id)
                    await _safe_db(db.delete_statements(removed))

            elif msg_type == "add_statement":
                text = (data.get("text") or "").strip()
                if not text:
                    continue
                is_host = sessions.is_host(session_id, participant_id)
                if is_host:
                    stmt = sessions.add_custom_statement(session_id, text)
                elif sessions.can_add_statement(session_id, participant_id):
                    stmt = sessions.add_participant_statement(
                        session_id, text, sessions.get_participant_name(session_id, participant_id)
                    )
                else:
                    continue
                if stmt:
                    await _safe_db(db.save_statements(sessions.get(session_id), [stmt]))
                    await sessions.broadcast_statements(session_id)
                    if not is_host:
                        await websocket.send_json({"type": "statement_submitted"})

            elif msg_type == "edit_statement":
                if not sessions.is_host(session_id, participant_id):
                    continue
                statement_id = data.get("statementId")
                text = data.get("text")
                if not statement_id or not isinstance(text, str):
                    continue
                stmt = sessions.edit_statement(session_id, statement_id, text)
                if stmt:
                    session = sessions.get(session_id)
                    await _safe_db(db.save_statements(session, [stmt]))
                    await sessions.broadcast_statements(session_id)

            elif msg_type == "set_host":
                if not sessions.is_host(session_id, participant_id):
                    continue
                target = data.get("participantId")
                make_host = bool(data.get("host", True))
                session = sessions.get(session_id)
                if make_host and target and session:
                    target_p = session.participants.get(target)
                    if target_p is not None and not sessions.is_host(session_id, target):
                        if not await require_feature(websocket, session, "cohosts"):
                            continue
                        ent = session_entitlements(session, datetime.now(timezone.utc))
                        cohosts = len(session.host_client_ids - session.owner_client_ids)
                        if cohosts >= ent.max_cohosts:
                            await _deny_feature(websocket, session, "max_cohosts")
                            continue
                if target and sessions.set_host(session_id, target, make_host):
                    session = sessions.get(session_id)
                    target_p = session.participants.get(target) if session else None
                    if target_p and target_p.client_id:
                        await _safe_db(db.set_host_flag(session_id, target_p.client_id, make_host))
                    await sessions.broadcast_hosts(session_id)
                    await push_export_access(session_id)
                    await sessions.broadcast_participants(session_id)
                    await sessions.broadcast_statements(session_id)

            elif msg_type == "set_recorder":
                if not sessions.is_host(session_id, participant_id):
                    continue
                target = data.get("participantId")
                session = sessions.get(session_id)
                target_p = session.participants.get(target) if session and target else None
                if (
                    target_p is not None
                    and target_p.client_id not in session.owner_client_ids
                    and not await require_feature(websocket, session, "cohosts")
                ):
                    continue
                if target and sessions.set_recorder(session_id, target):
                    # The old recorder's stream ends; the new one starts on its first frame.
                    entry = recording_streams.get(session_id)
                    if entry and entry[0] != target:
                        await end_recording_stream(session_id)
                    await sessions.broadcast_hosts(session_id)
                    await sessions.broadcast_participants(session_id)

            elif msg_type == "set_vote_type":
                if not sessions.is_host(session_id, participant_id):
                    continue
                vote_type = sessions.set_vote_type(session_id, data.get("voteType"))
                if vote_type:
                    await _safe_db(db.update_vote_type(session_id, vote_type))
                    await sessions.broadcast(session_id, {
                        "type": "vote_type_updated",
                        "voteType": vote_type,
                    })

            elif msg_type == "set_common_ground_mode":
                if not sessions.is_host(session_id, participant_id):
                    continue
                mode = sessions.set_common_ground_mode(session_id, data.get("mode"))
                if mode:
                    await _safe_db(db.save_common_ground(sessions.get(session_id)))
                    await sessions.broadcast(session_id, {
                        "type": "common_ground_mode_updated",
                        "mode": mode,
                    })

            elif msg_type == "set_common_ground_instructions":
                if not sessions.is_host(session_id, participant_id):
                    continue
                if not await require_feature(websocket, sessions.get(session_id), "custom_cg_instructions"):
                    continue
                instructions = sessions.set_common_ground_instructions(
                    session_id, data.get("instructions"),
                )
                if instructions is None:
                    continue
                await _safe_db(db.update_common_ground_instructions(sessions.get(session_id)))
                await sessions.broadcast(session_id, {
                    "type": "common_ground_instructions_updated",
                    "instructions": instructions,
                })

            elif msg_type == "set_vote_comments_public":
                if not sessions.is_host(session_id, participant_id):
                    continue
                public = sessions.set_vote_comments_public(
                    session_id, bool(data.get("public", True)),
                )
                if public is None:
                    continue
                await _safe_db(db.update_vote_comments_public(sessions.get(session_id)))
                await sessions.broadcast(session_id, {
                    "type": "vote_comments_public_updated",
                    "public": public,
                })
                await sessions.broadcast_statements(session_id)

            elif msg_type == "set_topic":
                if not sessions.is_host(session_id, participant_id):
                    continue
                topic = sessions.set_topic(session_id, data.get("topic"))
                await _safe_db(db.update_topic(session_id, topic))
                await sessions.broadcast(session_id, {
                    "type": "topic_updated",
                    "topic": topic,
                })

            elif msg_type == "set_language":
                if not sessions.is_host(session_id, participant_id):
                    continue
                session = sessions.get(session_id)
                if not session or not session.host_participant_id:
                    continue
                recorder_id = session.host_participant_id
                raw = data.get("language")
                if raw in (None, "", "auto"):
                    language = None
                else:
                    language = normalize_language(raw)
                    if language is None:
                        continue
                recorder = session.participants.get(recorder_id)
                if not recorder or not sessions.set_participant_language(session_id, recorder_id, language):
                    continue
                sessions.set_session_language(session_id, language)
                await _safe_db(db.save_participant(
                    session,
                    recorder_id,
                    recorder.client_id,
                    recorder.name,
                    language,
                    is_host=sessions.is_host(session_id, recorder_id),
                ))
                await _safe_db(db.update_language(session_id, language))
                await close_realtime_sessions(session_id, recorder_id)
                await sessions.broadcast(session_id, {
                    "type": "language_updated",
                    "participantId": recorder_id,
                    "language": language,
                })

            elif msg_type == "rename":
                new_name = (data.get("name") or "").strip()
                if new_name and sessions.rename_participant(session_id, participant_id, new_name):
                    await _safe_db(db.save_participant(
                        sessions.get(session_id), participant_id, client_id, new_name,
                        sessions.get_participant_language(session_id, participant_id),
                        is_host=sessions.is_host(session_id, participant_id),
                    ))
                    await sessions.broadcast_participants(session_id)
                    await sessions.broadcast(session_id, {
                        "type": "participant_renamed",
                        "participantId": participant_id,
                        "name": new_name,
                    })

    except WebSocketDisconnect:
        name = sessions.get_participant_name(session_id, participant_id)
        leave_result = sessions.leave(session_id, participant_id, websocket)
        if not leave_result.get("removed"):
            return
        await end_recording_stream(session_id, participant_id)
        await close_realtime_sessions(session_id, participant_id)
        session = sessions.get(session_id)
        if session:
            await sessions.broadcast(session_id, {
                "type": "participant_left",
                "participantId": participant_id,
                "name": name,
                "participants": sessions._participant_list(session),
            })
            await sessions.broadcast_participants(session_id)
            await sessions.broadcast_hosts(session_id)
            await sessions.broadcast_presence(session_id)
            if leave_result.get("recording_stopped"):
                await end_recording_stream(session_id)
                await sessions.broadcast(session_id, {"type": "recording_stopped"})
    finally:
        # Any exit (disconnect or a handler error) frees this socket's stream, unless the
        # participant already reconnected on a newer socket that now owns the recording.
        current_session = sessions.get(session_id)
        current = current_session.participants.get(participant_id) if current_session else None
        if current is None or current.websocket is websocket:
            await end_recording_stream(session_id, participant_id)


async def _resolve_public_session(public_id: str) -> Optional[str]:
    session_id = sessions.get_by_public_id(public_id)
    if session_id:
        return session_id
    if db.enabled:
        restored = await db.load_by_public_id(public_id)
        if restored:
            sessions.hydrate(restored)
            session_id = restored["id"]
            if not restored.get("public_id"):
                pid = sessions.ensure_public_id(session_id)
                await _safe_db(db.update_public_id(session_id, pid))
            return session_id
    return None


_report_pdf_slots = asyncio.Semaphore(1)


@app.get("/api/public/results/{public_id}/report.pdf")
async def public_report_pdf(public_id: str):
    from .report_pdf import render_report_pdf, report_pdf_filename

    session_id = await _resolve_public_session(public_id)
    data = sessions.public_results(session_id) if session_id else None
    if not data or not data.get("report"):
        raise HTTPException(status_code=404, detail="Published report not found")
    snapshot = deepcopy(data["report"])
    from urllib.parse import quote
    public_url = f"https://murmi.org/r/{quote(public_id, safe='')}"
    # Layout and font subsetting must not block live discussion WebSockets.
    async with _report_pdf_slots:
        payload = await asyncio.to_thread(render_report_pdf, snapshot, public_url)
    return Response(payload, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{report_pdf_filename(snapshot)}"',
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    })


@app.get("/api/public/results/{public_id}")
async def public_results(public_id: str):
    session_id = await _resolve_public_session(public_id)
    if not session_id:
        raise HTTPException(status_code=404, detail="Results not found")
    data = sessions.public_results(session_id)
    if not data:
        raise HTTPException(status_code=404, detail="Results not found")
    if "report" not in data:
        calculated = await get_opinion_analysis(sessions.get(session_id))
        if calculated["live"]:
            calculated["live"]["landscape"] = await opinion_themes.enrich(
                sessions.get(session_id), calculated["landscape"])
        data["opinionAnalysis"] = calculated["live"]
        data["opinionAnalysisError"] = None if calculated["live"] else calculated["landscape"]["reason"]
    return data


def _inject_public_meta(html: str, public_id: str, topic: Optional[str]) -> str:
    import html as _html

    title = _html.escape(topic) if topic else "Live results"
    full_title = f"{title} · Murmi"
    desc = "See the live opinion map, common ground and open tensions from this conversation."
    url = f"/r/{_html.escape(public_id, quote=True)}"
    default_desc = "Better group decisions at the speed of conversation. Murmi turns live discussion into clear claims and shared understanding."

    replacements = {
        '<meta property="og:title" content="Murmi" />':
            f'<meta property="og:title" content="{full_title}" />',
        f'<meta property="og:description" content="{default_desc}" />':
            f'<meta property="og:description" content="{desc}" />',
        '<meta name="twitter:title" content="Murmi" />':
            f'<meta name="twitter:title" content="{full_title}" />',
        f'<meta name="twitter:description" content="{default_desc}" />':
            f'<meta name="twitter:description" content="{desc}" />',
        f'<meta name="description" content="{default_desc}" />':
            f'<meta name="description" content="{desc}" />',
        "<title>Murmi</title>":
            f"<title>{full_title}</title>",
    }
    for old, new in replacements.items():
        html = html.replace(old, new)
    html = html.replace(
        "</head>",
        f'    <meta property="og:url" content="{url}" />\n  </head>',
    )
    return html


if FRONTEND_DIST.is_dir():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    from fastapi.responses import HTMLResponse

    @app.get("/r/{public_id}", response_class=HTMLResponse)
    async def serve_public_results(public_id: str):
        index_html = (FRONTEND_DIST / "index.html").read_text(encoding="utf-8")
        session_id = await _resolve_public_session(public_id)
        topic = None
        if session_id:
            data = sessions.public_results(session_id)
            topic = data.get("topic") if data else None
        return HTMLResponse(_inject_public_meta(index_html, public_id, topic))

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        # Unknown API/WebSocket paths are a 404, never the web app's HTML.
        if full_path == "api" or full_path.startswith(("api/", "ws/")):
            raise HTTPException(status_code=404, detail={"code": "not_found"})
        candidate = (FRONTEND_DIST / full_path).resolve()
        if (
            full_path
            and FRONTEND_DIST in candidate.parents
            and candidate.is_file()
        ):
            return FileResponse(candidate)
        return FileResponse(FRONTEND_DIST / "index.html")
