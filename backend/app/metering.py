"""Per-stream AI-time metering: allowance debits, grace buffer, hard caps, spend alerts.

One stream is one `(session, recorder participant)` recording. Seconds come from the
PCM length of frames actually forwarded to the realtime provider. Account counters
live in `AccountDirectory` (in memory, single worker); the ledger only applies debits
to them and flushes them, with `usage_events` rows, to Postgres every 15 s and on stop.

Held in memory only (reset on restart, accepted): the UTC-day spend estimate, per-account
daily raw audio seconds, the 1 h alert window and the alert de-duplication.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Literal, Optional

from . import mailer
from .entitlements import (
    FREE_TRIAL_SECONDS,
    AccountState,
    _pass_left,
    billing_enabled,
    entitlements_for,
)
from .plans import AUDIO_TOKENS_PER_SECOND, estimate_cost_chf, get_plan

_log = logging.getLogger(__name__)

DebitStatus = Literal["ok", "warn_80", "grace_started", "grace", "paused", "blocked"]
WARN_FRACTION = 0.8
ACCOUNT_ALERT_FRACTION = 0.5
ACCOUNT_ALERT_WINDOW = timedelta(hours=1)
_EPSILON = 1e-6

# The per-account daily cap is a runaway backstop, not a limit on paid use: it scales
# with the plan's parallel rooms (ACCOUNT_DAILY_MINUTES_CAP per stream slot) and counts
# raw audio seconds (provider cost), not billed (Enhanced-multiplied) seconds. At the
# cap new recordings are refused; live ones keep running (still bounded by the
# allowance and grace) until LIVE_STREAM_CAP_FACTOR x the cap.
LIVE_STREAM_CAP_FACTOR = 2.0
_MAX_CAP_SLOTS = 50

SYNTHESIS_MIN_INTERVAL_SECONDS = 30
SYNTHESIS_MAX_PER_SESSION = 30
SynthesisKind = Literal["common_ground", "report", "recommendations"]


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def enhanced_multiplier() -> float:
    return max(1.0, _env_float("ENHANCED_MULTIPLIER", 2.0))


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass
class DebitResult:
    status: DebitStatus
    seconds_left: int
    grace_seconds_left: int
    reason: Optional[str] = None  # why a stream paused other than grace running out


@dataclass
class _Stream:
    stream_id: str
    session_id: str
    host_id: str
    source: str
    multiplier: float
    pass_id: Optional[str]
    carry: float = 0.0
    in_grace: bool = False
    paused: bool = False
    pause_reason: Optional[str] = None
    last_frame_at: Optional[datetime] = None


@dataclass
class _Split:
    taken: tuple
    overflow: int
    balance_after: int
    grace_after: int
    warn: bool


@dataclass
class _AudioEvent:
    host_id: str
    session_id: str
    stream_id: str
    source: str
    seconds_billed: int = 0
    seconds_raw: float = 0.0


@dataclass
class _Day:
    day: date
    spend_raw_seconds: float = 0.0
    host_seconds: dict = field(default_factory=dict)
    alerts: set = field(default_factory=set)


class Ledger:
    def __init__(self, accounts, clock: Optional[Callable[[], datetime]] = None):
        self.accounts = accounts
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.reset()

    def reset(self) -> None:
        """Forget streams and in-memory counters (tests). Account counters are untouched."""
        self._streams: dict[str, _Stream] = {}
        self._events: dict[tuple[str, str], _AudioEvent] = {}
        self._llm_rows: list[dict] = []
        self._unsent: list[dict] = []
        self._dirty: set[str] = set()
        self._flushing = False
        self._today = _Day(day=date.min)
        self._recent: dict[str, deque] = {}
        self._mail_tasks: set = set()

    def _now(self, now: Optional[datetime]) -> datetime:
        return _utc(now or self.clock())

    # --- day counters ------------------------------------------------------------

    def _day(self, now: datetime) -> _Day:
        if self._today.day != now.date():
            self._today = _Day(day=now.date())
            self._recent.clear()
        return self._today

    @staticmethod
    def _spend_chf(raw_seconds: float) -> float:
        """Estimated provider spend. SPEND_PASSES counts each audio second that many times
        (default 2: the realtime stream plus the final re-transcription of each turn)."""
        model = os.environ.get("OPENAI_REALTIME_TRANSCRIPTION_MODEL", "gpt-4o-transcribe")
        passes = max(0.0, _env_float("SPEND_PASSES", 2.0))
        return estimate_cost_chf([], raw_seconds * passes, model)

    def spend_today_chf(self, now: Optional[datetime] = None) -> float:
        return self._spend_chf(self._day(self._now(now)).spend_raw_seconds)

    # --- streams -----------------------------------------------------------------

    def active_streams(self, host_id: str) -> int:
        return sum(1 for s in self._streams.values() if s.host_id == host_id)

    def has_stream(self, stream_id: str) -> bool:
        return stream_id in self._streams

    @staticmethod
    def _pass_id(source: str) -> Optional[str]:
        if source and source.startswith("pass:"):
            return source[len("pass:"):]
        return None

    @staticmethod
    def _pass_seconds_left(state: AccountState, pass_id: str, now: datetime) -> int:
        chosen = next((p for p in state.passes if p.id == pass_id), None)
        return _pass_left(chosen, now) if chosen is not None else 0

    def _balance(self, state: AccountState, ent, pass_id: Optional[str], now: datetime):
        """(pass_left, subscription_left, trial_left) for this stream's debit order."""
        if pass_id:
            return self._pass_seconds_left(state, pass_id, now), 0, 0
        return 0, ent.subscription_seconds_left, ent.trial_seconds_left

    def start_stream(
        self,
        session_id: str,
        stream_id: str,
        host_id: Optional[str],
        *,
        source: str = "plan",
        quality: str = "standard",
        now: Optional[datetime] = None,
    ) -> Optional[str]:
        """None when the stream may start, else the refusal reason."""
        if not billing_enabled():
            return None
        if stream_id in self._streams:
            return None
        if not host_id:
            return "no_owner"
        now = self._now(now)
        state = self.accounts.state(host_id, now)
        if state is None:
            return "no_owner"
        if not state.email_verified:
            return "email_unverified"
        day = self._day(now)
        if self._spend_chf(day.spend_raw_seconds) >= _env_float("DAILY_AI_SPEND_HARD_LIMIT_CHF", 200):
            return "global_spend_limit"
        source = source or "plan"
        pass_id = self._pass_id(source)
        ent = entitlements_for(state, now, session_source=source)
        if day.host_seconds.get(host_id, 0) >= self.daily_cap_seconds(state, now, ent):
            return "daily_cap"
        if sum(self._balance(state, ent, pass_id, now)) <= 0:
            return "allowance_exhausted"  # new recordings never start in grace
        if self.active_streams(host_id) >= ent.max_concurrent_streams:
            return "concurrent_streams"
        self._streams[stream_id] = _Stream(
            stream_id=stream_id,
            session_id=session_id,
            host_id=host_id,
            source=source,
            multiplier=enhanced_multiplier() if quality == "enhanced" else 1.0,
            pass_id=pass_id,
            last_frame_at=now,
        )
        return None

    @staticmethod
    def daily_cap_seconds(state: AccountState, now: datetime, ent=None) -> float:
        """ACCOUNT_DAILY_MINUTES_CAP per parallel room the account (or this session) may
        run: 600 min for one-room plans, 6000 min for Organisation and Partner by default."""
        slots = entitlements_for(state, now).max_concurrent_streams
        if ent is not None:
            slots = max(slots, ent.max_concurrent_streams)
        slots = min(max(1, int(slots)), _MAX_CAP_SLOTS)
        return _env_float("ACCOUNT_DAILY_MINUTES_CAP", 600) * 60 * slots

    def end_stream(self, stream_id: str) -> None:
        stream = self._streams.pop(stream_id, None)
        if stream is not None:
            self._dirty.add(stream.host_id)

    def expire_idle(self, now: Optional[datetime] = None) -> list[str]:
        """End streams that sent no frame for STREAM_IDLE_TIMEOUT_SECONDS (default 120)
        and return their ids, so a lost stop never holds a concurrency slot."""
        now = self._now(now)
        timeout = timedelta(seconds=max(1.0, _env_float("STREAM_IDLE_TIMEOUT_SECONDS", 120)))
        expired = [
            s.stream_id for s in self._streams.values()
            if s.last_frame_at is not None and now - s.last_frame_at > timeout
        ]
        for stream_id in expired:
            self.end_stream(stream_id)
        return expired

    # --- debit -------------------------------------------------------------------

    @staticmethod
    def _crossed_warn(state: AccountState, ent, pass_id, take_pass, take_sub, take_trial) -> bool:
        if pass_id:
            chosen = next((p for p in state.passes if p.id == pass_id), None)
            if chosen is None:
                return False
            allowance, used, taken = chosen.seconds_total, chosen.seconds_used, take_pass
        elif ent.effective_plan_id != "free":
            plan = get_plan(ent.effective_plan_id)
            minutes = plan.allowance_minutes if plan else None
            if minutes is None:
                minutes = state.custom_allowance_minutes or 0
            allowance, used, taken = minutes * 60, state.seconds_used, take_sub
        else:
            allowance, used, taken = FREE_TRIAL_SECONDS, state.trial_seconds_used, take_trial
        if allowance <= 0 or taken <= 0:
            return False
        threshold = allowance * WARN_FRACTION
        return used < threshold <= used + taken

    def debit(self, stream_id: str, raw_seconds: float, now: Optional[datetime] = None) -> DebitResult:
        if not billing_enabled():
            return DebitResult("ok", 0, 0)
        stream = self._streams.get(stream_id)
        if stream is None:
            return DebitResult("blocked", 0, 0)
        if stream.paused:
            return DebitResult("paused", 0, 0, stream.pause_reason)
        now = self._now(now)
        stream.last_frame_at = now
        state = self.accounts.state(stream.host_id, now)
        if state is None or not state.email_verified:
            return DebitResult("blocked", 0, 0)
        ent = entitlements_for(state, now, session_source=stream.source)
        cap_seconds = self.daily_cap_seconds(state, now, ent)
        if self._day(now).host_seconds.get(stream.host_id, 0) >= cap_seconds * LIVE_STREAM_CAP_FACTOR:
            # Backstop for runaway streams (far past the cap that refuses new recordings).
            # Paused for good: a new UTC day does not revive it.
            stream.paused = True
            stream.pause_reason = "daily_cap"
            return DebitResult("paused", 0, 0, "daily_cap")

        raw = max(0.0, float(raw_seconds or 0.0))
        stream.carry += raw * stream.multiplier
        whole = int(stream.carry + _EPSILON)
        stream.carry = max(0.0, stream.carry - whole)

        split = self._split_debit(stream.host_id, state, ent, stream.pass_id, whole, now)
        for source, seconds in split.taken:
            if seconds:
                self._note_event(stream, source, seconds, seconds / stream.multiplier)
        overflow = split.overflow
        if split.balance_after > 0:
            status: DebitStatus = "warn_80" if split.warn else "ok"
        elif overflow > 0 or split.grace_after <= 0:
            stream.paused = True
            status = "paused"
        elif not stream.in_grace:
            stream.in_grace = True
            status = "grace_started"
        else:
            status = "grace"
        balance_after, grace_after = split.balance_after, split.grace_after

        # A frame that pauses the stream is not forwarded, so it costs nothing upstream.
        self._count_usage(stream.host_id, 0.0 if status == "paused" else raw, now)
        return DebitResult(status, max(0, balance_after), max(0, grace_after))

    def _split_debit(
        self, host_id: str, state: AccountState, ent, pass_id: Optional[str], whole: int, now: datetime
    ):
        """Split `whole` billed seconds over pass, subscription, trial and grace (in that
        order), apply them to the account counters and report what is left."""
        pass_left, sub_left, trial_left = self._balance(state, ent, pass_id, now)
        grace_left = ent.grace_seconds_left
        take_pass = min(whole, pass_left)
        take_sub = min(whole - take_pass, sub_left)
        take_trial = min(whole - take_pass - take_sub, trial_left)
        rest = whole - take_pass - take_sub - take_trial
        take_grace = min(rest, grace_left)
        warn = self._crossed_warn(state, ent, pass_id, take_pass, take_sub, take_trial)
        if take_pass or take_sub or take_trial or take_grace:
            self.accounts.apply_debit(
                host_id,
                subscription=take_sub,
                trial=take_trial,
                grace=take_grace,
                pass_id=pass_id,
                pass_seconds=take_pass,
            )
            self._dirty.add(host_id)
        return _Split(
            taken=(("pass", take_pass), ("subscription", take_sub),
                   ("trial", take_trial), ("grace", take_grace)),
            overflow=rest - take_grace,
            balance_after=pass_left + sub_left + trial_left - take_pass - take_sub - take_trial,
            grace_after=grace_left - take_grace,
            warn=warn,
        )

    def debit_billed(self, stream_id: str, billed_seconds: int, now: Optional[datetime] = None) -> DebitResult:
        """Debit `billed_seconds` of discussion time on a live stream (manual QA: the
        stream's quality multiplier is undone so exactly this much is billed)."""
        stream = self._streams.get(stream_id)
        multiplier = stream.multiplier if stream is not None else 1.0
        return self.debit(stream_id, max(0, int(billed_seconds)) / multiplier, now)

    def debit_account(self, host_id: str, billed_seconds: int, now: Optional[datetime] = None) -> DebitResult:
        """Manual QA only: debit the account's plan counters with no live stream. Uses the
        same split as a stream debit; the in-memory day counters are left alone."""
        if not billing_enabled():
            return DebitResult("ok", 0, 0)
        now = self._now(now)
        state = self.accounts.state(host_id, now)
        if state is None:
            return DebitResult("blocked", 0, 0)
        ent = entitlements_for(state, now)
        split = self._split_debit(host_id, state, ent, None, max(0, int(billed_seconds)), now)
        if split.balance_after > 0:
            status: DebitStatus = "warn_80" if split.warn else "ok"
        elif split.overflow > 0 or split.grace_after <= 0:
            status = "paused"
        else:
            status = "grace"
        return DebitResult(status, max(0, split.balance_after), max(0, split.grace_after))

    def _note_event(self, stream: _Stream, source: str, billed: int, raw: float) -> None:
        key = (stream.stream_id, source)
        event = self._events.get(key)
        if event is None:
            event = self._events[key] = _AudioEvent(
                host_id=stream.host_id,
                session_id=stream.session_id,
                stream_id=stream.stream_id,
                source=source,
            )
        event.seconds_billed += billed
        event.seconds_raw += raw

    # --- hard caps and alerts ----------------------------------------------------

    def _count_usage(self, host_id: str, raw: float, now: datetime) -> None:
        """Day counters for the hard caps and alerts, in raw (forwarded) audio seconds:
        Enhanced quality bills more discussion time but costs no more upstream."""
        day = self._day(now)
        spend_before = self._spend_chf(day.spend_raw_seconds)
        day.spend_raw_seconds += raw
        day.host_seconds[host_id] = day.host_seconds.get(host_id, 0) + raw
        spend_after = self._spend_chf(day.spend_raw_seconds)
        alert_at = _env_float("DAILY_AI_SPEND_ALERT_CHF", 50)
        if spend_before < alert_at <= spend_after:
            self._alert(
                day, "global_spend",
                f"Murmi: estimated AI spend today passed CHF {alert_at:g}",
                f"Estimated AI transcription spend for {day.day.isoformat()} (UTC) is "
                f"CHF {spend_after:.2f}, above the alert threshold of CHF {alert_at:g}.\n"
                f"New recordings are refused at CHF "
                f"{_env_float('DAILY_AI_SPEND_HARD_LIMIT_CHF', 200):g}.",
            )

        window = self._recent.setdefault(host_id, deque())
        minute = now.replace(second=0, microsecond=0)
        if window and window[-1][0] == minute:
            window[-1][1] += raw
        else:
            window.append([minute, raw])
        while window and window[0][0] <= now - ACCOUNT_ALERT_WINDOW:
            window.popleft()
        # The fast-use alert stays on the unscaled per-room cap, so ops still hear about
        # a multi-room event even though the cap itself scales with the plan.
        cap_seconds = _env_float("ACCOUNT_DAILY_MINUTES_CAP", 600) * 60
        last_hour = sum(item[1] for item in window)
        if cap_seconds > 0 and last_hour > cap_seconds * ACCOUNT_ALERT_FRACTION:
            self._alert(
                day, f"account:{host_id}",
                "Murmi: one account is using AI time unusually fast",
                f"Account {host_id} used {last_hour / 60:.1f} minutes of AI time in the last hour, "
                f"more than half of the daily cap of {cap_seconds / 60:g} minutes.",
            )

    def _alert(self, day: _Day, key: str, subject: str, text: str) -> None:
        to = os.environ.get("OPS_ALERT_EMAIL", "").strip()
        if not to or key in day.alerts:
            return
        day.alerts.add(key)
        _log.warning("Ops alert: %s", subject)
        coro = self._send_alert(to, subject, text)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(coro)
            return
        task = loop.create_task(coro)
        self._mail_tasks.add(task)
        task.add_done_callback(self._mail_tasks.discard)

    @staticmethod
    async def _send_alert(to: str, subject: str, text: str) -> None:
        try:
            await mailer.send_mail(to, subject, text)
        except Exception as exc:
            _log.error("Ops alert mail failed: %s", exc)

    # --- periods and telemetry ---------------------------------------------------

    def reset_period(self, host_id: str, period_start: datetime, period_end: datetime) -> None:
        self.accounts.reset_period(host_id, period_start, period_end)
        for stream in self._streams.values():
            if stream.host_id == host_id:
                stream.in_grace = False
        self._dirty.add(host_id)

    def record_llm_usage(self, host_id: Optional[str], session_id: Optional[str], usages, now=None) -> None:
        """Telemetry only (source="unmetered"): LLM calls never debit discussion time."""
        if not billing_enabled() or not host_id or not usages:
            return
        created = self._now(now)
        for model, prompt_tokens, completion_tokens in usages:
            self._llm_rows.append({
                "id": uuid.uuid4().hex,
                "host_id": host_id,
                "session_id": session_id,
                "kind": "llm",
                "tokens": int(prompt_tokens) + int(completion_tokens),
                "created_at": created,
                "stream_id": None,
                "seconds_raw": None,
                "seconds_billed": None,
                "model": model,
                "prompt_tokens": int(prompt_tokens),
                "completion_tokens": int(completion_tokens),
                "source": "unmetered",
            })

    def pending_billed_seconds(self, session_id: str) -> float:
        """Billed audio seconds for a session not yet written to usage_events."""
        total = 0.0
        for event in self._events.values():
            if event.session_id == session_id:
                total += event.seconds_billed
        for row in self._unsent:
            if row.get("session_id") == session_id and row.get("seconds_billed"):
                total += row["seconds_billed"]
        return total

    # --- persistence -------------------------------------------------------------

    def _drain_rows(self, now: datetime) -> list[dict]:
        rows = []
        for event in self._events.values():
            rows.append({
                "id": uuid.uuid4().hex,
                "host_id": event.host_id,
                "session_id": event.session_id,
                "kind": "audio",
                # usage_report reads `tokens`; keep the audio-token scale for it.
                "tokens": int(round(event.seconds_raw * AUDIO_TOKENS_PER_SECOND)),
                "created_at": now,
                "stream_id": event.stream_id,
                "seconds_raw": round(event.seconds_raw, 3),
                "seconds_billed": event.seconds_billed,
                "model": None,
                "prompt_tokens": None,
                "completion_tokens": None,
                "source": event.source,
            })
        self._events = {}
        rows.extend(self._llm_rows)
        self._llm_rows = []
        return rows

    async def flush(self, db) -> None:
        """Write dirty account counters and pending usage rows. On failure everything is
        kept and retried on the next call; rows keep their ids so retries never duplicate."""
        if self._flushing:
            return  # the running flush or the next tick picks this up
        self._flushing = True
        rows = self._unsent + self._drain_rows(self._now(None))
        dirty = set(self._dirty)
        self._dirty.clear()
        done = False
        try:
            if db is None or not getattr(db, "enabled", False):
                done = True
                return
            for host_id in sorted(dirty):
                await self.accounts.persist_counters(host_id, db)
            if rows:
                await db.insert_usage_events(rows)
            done = True
        except Exception as exc:
            _log.error("Metering flush failed (retrying next tick): %s", exc)
        finally:
            if done:
                self._unsent = []
            else:
                self._unsent = rows
                self._dirty |= dirty
            self._flushing = False


class SynthesisRateLimiter:
    """On-demand synthesis is unmetered but rate limited: 1 request per 30 s and 30 per
    session, counted separately per kind. Only allowed requests are counted."""

    def __init__(self) -> None:
        self._last: dict[tuple[str, str], datetime] = {}
        self._count: dict[tuple[str, str], int] = {}

    def allow(self, session_id: str, kind: SynthesisKind, now: datetime) -> bool:
        key = (session_id, kind)
        now = _utc(now)
        if self._count.get(key, 0) >= SYNTHESIS_MAX_PER_SESSION:
            return False
        last = self._last.get(key)
        if last is not None and (now - last).total_seconds() < SYNTHESIS_MIN_INTERVAL_SECONDS:
            return False
        self._last[key] = now
        self._count[key] = self._count.get(key, 0) + 1
        return True

    def retry_after_seconds(self, session_id: str, kind: SynthesisKind, now: datetime) -> int:
        key = (session_id, kind)
        if self._count.get(key, 0) >= SYNTHESIS_MAX_PER_SESSION:
            return SYNTHESIS_MIN_INTERVAL_SECONDS
        last = self._last.get(key)
        if last is None:
            return 0
        wait = SYNTHESIS_MIN_INTERVAL_SECONDS - (_utc(now) - last).total_seconds()
        return max(1, int(wait + 0.999))

    def forget(self, session_id: str) -> None:
        for table in (self._last, self._count):
            for key in [k for k in table if k[0] == session_id]:
                del table[key]

    def reset(self) -> None:
        self._last.clear()
        self._count.clear()


synthesis_limiter = SynthesisRateLimiter()


def _build_ledger() -> Ledger:
    from .accounts import accounts

    return Ledger(accounts)


ledger = _build_ledger()
