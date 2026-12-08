from __future__ import annotations

import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import (
    String,
    Integer,
    Float,
    Boolean,
    Text,
    DateTime,
    ForeignKey,
    UniqueConstraint,
    select,
    func,
    delete,
    update,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


NEVER_EXPIRES_SECONDS = 100 * 365 * 24 * 3600  # ~100 years


class Base(DeclarativeBase):
    pass


class SessionRow(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(12), primary_key=True)
    topic: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    language: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    current_round: Mapped[int] = mapped_column(Integer, default=1)
    threshold: Mapped[int] = mapped_column(Integer, default=5)
    vote_type: Mapped[str] = mapped_column(String(16), default="likert", server_default="likert")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    voting_open: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    voting_lifetime_hours: Mapped[float] = mapped_column(Float, default=24.0, server_default="24")
    voting_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    voting_activity: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    public_id: Mapped[Optional[str]] = mapped_column(String(24), nullable=True, unique=True, index=True)
    report_status: Mapped[str] = mapped_column(
        String(24), default="none", server_default="none"
    )
    report_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    finalized_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    common_ground_history: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    common_ground_mode: Mapped[str] = mapped_column(String(16), default="policy", server_default="policy")
    common_ground_instructions: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    vote_comments_public: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    owner_host_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    entitlement_source: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    analysis_quality: Mapped[str] = mapped_column(
        String(16), default="standard", server_default="standard"
    )
    transcription_model: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    ai_paused: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    room_group_id: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    template_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    recommendations_used: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    transcript = relationship(
        "TranscriptRow", cascade="all, delete-orphan", passive_deletes=True
    )
    statements = relationship(
        "StatementRow", cascade="all, delete-orphan", passive_deletes=True
    )
    votes = relationship(
        "VoteRow", cascade="all, delete-orphan", passive_deletes=True
    )


class TranscriptRow(Base):
    __tablename__ = "transcript_entries"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), index=True
    )
    ts: Mapped[float] = mapped_column(Float, default=0.0)
    payload: Mapped[dict] = mapped_column(JSONB)


class StatementRow(Base):
    __tablename__ = "statements"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), index=True
    )
    text: Mapped[str] = mapped_column(Text)
    round: Mapped[int] = mapped_column(Integer, default=1)
    approved: Mapped[bool] = mapped_column(Boolean, default=False)
    custom: Mapped[bool] = mapped_column(Boolean, default=False)
    tension: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    edited: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[float] = mapped_column(Float, default=0.0)
    source_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source_speaker: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)


class VoteRow(Base):
    __tablename__ = "votes"
    __table_args__ = (UniqueConstraint("statement_id", "participant_id"),)

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: uuid.uuid4().hex
    )
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), index=True
    )
    statement_id: Mapped[str] = mapped_column(
        ForeignKey("statements.id", ondelete="CASCADE"), index=True
    )
    participant_id: Mapped[str] = mapped_column(String(64))
    vote: Mapped[str] = mapped_column(String(32))
    voted_at: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class ParticipantRow(Base):
    __tablename__ = "participants"
    __table_args__ = (UniqueConstraint("session_id", "client_id"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), index=True
    )
    client_id: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(120))
    language: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    auto_approve: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    is_host: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Joined as the room's owner account (signed in as owner_host_id), not as a co-host.
    is_owner: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")


class CommonGroundRow(Base):
    __tablename__ = "common_ground_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), index=True
    )
    payload: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ReportSnapshotRow(Base):
    __tablename__ = "report_snapshots"
    __table_args__ = (UniqueConstraint("session_id", "version"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), index=True
    )
    version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(24), default="draft_ready")
    source_hash: Mapped[str] = mapped_column(String(64), index=True)
    source_language: Mapped[str] = mapped_column(String(8), default="en")
    analysis_version: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class HostRow(Base):
    __tablename__ = "hosts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    trial_used: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    email_verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    canonical_email: Mapped[Optional[str]] = mapped_column(String(320), nullable=True, index=True)
    stripe_customer_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, unique=True, index=True
    )
    nonprofit_status: Mapped[str] = mapped_column(
        String(16), default="none", server_default="none"
    )  # none|pending|approved|rejected
    nonprofit_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    trial_seconds_used: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    grace_seconds_used: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    brand_logo_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    signup_ip_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Cookies issued before this instant are rejected (password reset, deletion).
    password_changed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Partner plan: minutes per month agreed manually, and whether the partner brings its own key.
    custom_allowance_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    byok: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")


class SubscriptionRow(Base):
    __tablename__ = "subscriptions"

    host_id: Mapped[str] = mapped_column(
        ForeignKey("hosts.id", ondelete="CASCADE"), primary_key=True
    )
    plan_id: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(24), default="active", server_default="active")
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    tokens_used: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    tokens_limit: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    stripe_subscription_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, unique=True, index=True
    )
    cancel_at_period_end: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    seconds_used: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    grace_seconds_used: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    past_due_since: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    pending_plan_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    term_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    term_end: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class UsageEventRow(Base):
    __tablename__ = "usage_events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    host_id: Mapped[str] = mapped_column(
        ForeignKey("hosts.id", ondelete="CASCADE"), index=True
    )
    session_id: Mapped[Optional[str]] = mapped_column(String(12), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(16))
    tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    stream_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    seconds_raw: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    seconds_billed: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    model: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    prompt_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # source: subscription|trial|pass|grace|unmetered


class EventPassRow(Base):
    __tablename__ = "event_passes"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    host_id: Mapped[str] = mapped_column(
        ForeignKey("hosts.id", ondelete="CASCADE"), index=True
    )
    stripe_payment_intent_id: Mapped[str] = mapped_column(String(64), unique=True)
    purchased_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    seconds_total: Mapped[int] = mapped_column(Integer)
    seconds_used: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    refunded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class StripeEventRow(Base):
    """Webhook idempotency: one row per processed Stripe event id."""

    __tablename__ = "stripe_events"

    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    type: Mapped[str] = mapped_column(String(80))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NonprofitApplicationRow(Base):
    __tablename__ = "nonprofit_applications"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    host_id: Mapped[str] = mapped_column(
        ForeignKey("hosts.id", ondelete="CASCADE"), index=True
    )
    org_name: Mapped[str] = mapped_column(String(200))
    registry_or_website: Mapped[str] = mapped_column(Text)
    intended_use: Mapped[str] = mapped_column(Text)
    category: Mapped[Optional[str]] = mapped_column(String(48), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewer_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class AuthTokenRow(Base):
    __tablename__ = "auth_tokens"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    host_id: Mapped[str] = mapped_column(
        ForeignKey("hosts.id", ondelete="CASCADE"), index=True
    )
    purpose: Mapped[str] = mapped_column(String(16))  # verify|reset
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkspaceRow(Base):
    __tablename__ = "workspaces"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    owner_host_id: Mapped[str] = mapped_column(
        ForeignKey("hosts.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class WorkspaceMemberRow(Base):
    __tablename__ = "workspace_members"

    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True
    )
    host_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    role: Mapped[str] = mapped_column(String(16), default="member", server_default="member")
    invited_email: Mapped[Optional[str]] = mapped_column(String(320), nullable=True)
    joined_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class SessionTemplateRow(Base):
    __tablename__ = "session_templates"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    host_id: Mapped[str] = mapped_column(
        ForeignKey("hosts.id", ondelete="CASCADE"), index=True
    )
    workspace_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(200))
    config: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AuditEventRow(Base):
    __tablename__ = "audit_events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[Optional[str]] = mapped_column(String(12), nullable=True, index=True)
    actor: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    kind: Mapped[str] = mapped_column(String(48))
    payload: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MaintenanceMarkerRow(Base):
    """One row per one-time data step that has run (keeps such steps idempotent)."""

    __tablename__ = "maintenance_markers"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


RETENTION_GRANDFATHER_KEY = "retention_grandfather_v1"
# Sessions whose stored lifetime (expires_at - created_at) is at most this were created
# under the 48-hour rule (Free, or the old SESSION_TTL_HOURS default). Anything longer
# but still finite is treated as Community (90 days), the longest finite retention.
_SHORT_RETENTION_SPAN = timedelta(hours=49)
# Child tables holding a session's content, deleted before the session row itself.
_SESSION_CHILD_TABLES = (
    VoteRow, StatementRow, TranscriptRow, ParticipantRow,
    CommonGroundRow, ReportSnapshotRow, AuditEventRow,
)


class Database:
    """Postgres persistence with per-session isolation and TTL-based deletion."""

    def __init__(self):
        self.host = os.environ.get("POSTGRES_HOST", "").strip()
        self.enabled = bool(self.host)
        self.ttl_hours = float(os.environ.get("SESSION_TTL_HOURS", "48"))
        self.engine = None
        self._sessionmaker = None

    @property
    def ttl_seconds(self) -> float:
        return self.ttl_hours * 3600

    def _url(self) -> str:
        user = os.environ.get("POSTGRES_USER", "postgres")
        password = os.environ.get("POSTGRES_PASSWORD", "")
        port = os.environ.get("POSTGRES_PORT", "5432")
        name = os.environ.get("POSTGRES_DB", "hear_the_room")
        return f"postgresql+asyncpg://{user}:{password}@{self.host}:{port}/{name}"

    async def connect(self) -> bool:
        if not self.enabled:
            return False
        self.engine = create_async_engine(self._url(), pool_pre_ping=True)
        self._sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            # Existing databases used varchar(16), which rejects strongly_disagree.
            vote_length = await conn.scalar(text(
                "SELECT character_maximum_length FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'votes' "
                "AND column_name = 'vote'"
            ))
            if vote_length is not None and vote_length < 32:
                await conn.execute(text("ALTER TABLE votes ALTER COLUMN vote TYPE varchar(32)"))
            await conn.execute(text(
                "ALTER TABLE participants "
                "ADD COLUMN IF NOT EXISTS auto_approve boolean NOT NULL DEFAULT false"
            ))
            await conn.execute(text(
                "ALTER TABLE participants "
                "ALTER COLUMN auto_approve SET DEFAULT false"
            ))
            await conn.execute(text(
                "ALTER TABLE participants "
                "ADD COLUMN IF NOT EXISTS is_host boolean NOT NULL DEFAULT false"
            ))
            await conn.execute(text(
                "ALTER TABLE participants "
                "ADD COLUMN IF NOT EXISTS is_owner boolean NOT NULL DEFAULT false"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS vote_type varchar(16) NOT NULL DEFAULT 'likert'"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS language varchar(8)"
            ))
            await conn.execute(text(
                "UPDATE sessions AS s SET language = host.language "
                "FROM ("
                "SELECT DISTINCT ON (session_id) session_id, language "
                "FROM participants "
                "WHERE is_host = true AND language IS NOT NULL "
                "ORDER BY session_id, id"
                ") AS host "
                "WHERE s.id = host.session_id AND s.language IS NULL"
            ))
            await conn.execute(text(
                "ALTER TABLE statements "
                "ADD COLUMN IF NOT EXISTS tension boolean NOT NULL DEFAULT false"
            ))
            await conn.execute(text(
                "ALTER TABLE statements "
                "ADD COLUMN IF NOT EXISTS edited boolean NOT NULL DEFAULT false"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS voting_open boolean NOT NULL DEFAULT true"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS voting_lifetime_hours double precision NOT NULL DEFAULT 24"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS voting_expires_at timestamptz"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS voting_activity jsonb"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS public_id varchar(24)"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS report_status varchar(24) NOT NULL DEFAULT 'none'"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS report_version integer NOT NULL DEFAULT 0"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS finalized_at timestamptz"
            ))
            await conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_sessions_public_id "
                "ON sessions (public_id)"
            ))
            await conn.execute(text(
                "ALTER TABLE votes "
                "ADD COLUMN IF NOT EXISTS voted_at double precision NOT NULL DEFAULT 0"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS common_ground_history jsonb"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS common_ground_depth varchar(16) NOT NULL DEFAULT 'extended'"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS common_ground_mode varchar(16) NOT NULL DEFAULT 'policy'"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS common_ground_instructions text"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS vote_comments_public boolean NOT NULL DEFAULT true"
            ))
            await conn.execute(text(
                "ALTER TABLE statements "
                "ADD COLUMN IF NOT EXISTS source_text text"
            ))
            await conn.execute(text(
                "ALTER TABLE statements "
                "ADD COLUMN IF NOT EXISTS source_speaker varchar(120)"
            ))
            await conn.execute(text(
                "ALTER TABLE votes "
                "ADD COLUMN IF NOT EXISTS comment text"
            ))
            await conn.execute(text(
                """
                UPDATE sessions
                SET common_ground_mode = 'policy'
                WHERE common_ground_mode IS NULL
                   OR common_ground_mode = ''
                   OR common_ground_mode IN ('basic', 'extended', 'comprehensive')
                """
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS owner_host_id varchar(64)"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS recommendations_used integer NOT NULL DEFAULT 0"
            ))
            await conn.execute(text(
                "ALTER TABLE hosts "
                "ADD COLUMN IF NOT EXISTS email_verified_at timestamptz"
            ))
            await conn.execute(text(
                "ALTER TABLE hosts "
                "ADD COLUMN IF NOT EXISTS canonical_email varchar(320)"
            ))
            await conn.execute(text(
                "ALTER TABLE hosts "
                "ADD COLUMN IF NOT EXISTS stripe_customer_id varchar(64)"
            ))
            await conn.execute(text(
                "ALTER TABLE hosts "
                "ADD COLUMN IF NOT EXISTS nonprofit_status varchar(16) NOT NULL DEFAULT 'none'"
            ))
            await conn.execute(text(
                "ALTER TABLE hosts "
                "ADD COLUMN IF NOT EXISTS nonprofit_until timestamptz"
            ))
            await conn.execute(text(
                "ALTER TABLE hosts "
                "ADD COLUMN IF NOT EXISTS trial_seconds_used integer NOT NULL DEFAULT 0"
            ))
            await conn.execute(text(
                "ALTER TABLE hosts "
                "ADD COLUMN IF NOT EXISTS grace_seconds_used integer NOT NULL DEFAULT 0"
            ))
            await conn.execute(text(
                "ALTER TABLE hosts "
                "ADD COLUMN IF NOT EXISTS brand_logo_url text"
            ))
            await conn.execute(text(
                "ALTER TABLE hosts "
                "ADD COLUMN IF NOT EXISTS deleted_at timestamptz"
            ))
            await conn.execute(text(
                "ALTER TABLE hosts "
                "ADD COLUMN IF NOT EXISTS signup_ip_hash varchar(64)"
            ))
            await conn.execute(text(
                "ALTER TABLE hosts "
                "ADD COLUMN IF NOT EXISTS password_changed_at timestamptz"
            ))
            await conn.execute(text(
                "ALTER TABLE hosts "
                "ADD COLUMN IF NOT EXISTS custom_allowance_minutes integer"
            ))
            await conn.execute(text(
                "ALTER TABLE hosts "
                "ADD COLUMN IF NOT EXISTS byok boolean NOT NULL DEFAULT false"
            ))
            await conn.execute(text(
                "ALTER TABLE subscriptions "
                "ADD COLUMN IF NOT EXISTS stripe_subscription_id varchar(64)"
            ))
            await conn.execute(text(
                "ALTER TABLE subscriptions "
                "ADD COLUMN IF NOT EXISTS cancel_at_period_end boolean NOT NULL DEFAULT false"
            ))
            await conn.execute(text(
                "ALTER TABLE subscriptions "
                "ADD COLUMN IF NOT EXISTS seconds_used integer NOT NULL DEFAULT 0"
            ))
            await conn.execute(text(
                "ALTER TABLE subscriptions "
                "ADD COLUMN IF NOT EXISTS grace_seconds_used integer NOT NULL DEFAULT 0"
            ))
            await conn.execute(text(
                "ALTER TABLE subscriptions "
                "ADD COLUMN IF NOT EXISTS past_due_since timestamptz"
            ))
            await conn.execute(text(
                "ALTER TABLE subscriptions "
                "ADD COLUMN IF NOT EXISTS pending_plan_id varchar(32)"
            ))
            await conn.execute(text(
                "ALTER TABLE subscriptions "
                "ADD COLUMN IF NOT EXISTS term_start timestamptz"
            ))
            await conn.execute(text(
                "ALTER TABLE subscriptions "
                "ADD COLUMN IF NOT EXISTS term_end timestamptz"
            ))
            await conn.execute(text(
                "ALTER TABLE usage_events "
                "ADD COLUMN IF NOT EXISTS stream_id varchar(64)"
            ))
            await conn.execute(text(
                "ALTER TABLE usage_events "
                "ADD COLUMN IF NOT EXISTS seconds_raw double precision"
            ))
            await conn.execute(text(
                "ALTER TABLE usage_events "
                "ADD COLUMN IF NOT EXISTS seconds_billed double precision"
            ))
            await conn.execute(text(
                "ALTER TABLE usage_events "
                "ADD COLUMN IF NOT EXISTS model varchar(64)"
            ))
            await conn.execute(text(
                "ALTER TABLE usage_events "
                "ADD COLUMN IF NOT EXISTS prompt_tokens integer"
            ))
            await conn.execute(text(
                "ALTER TABLE usage_events "
                "ADD COLUMN IF NOT EXISTS completion_tokens integer"
            ))
            await conn.execute(text(
                "ALTER TABLE usage_events "
                "ADD COLUMN IF NOT EXISTS source varchar(16)"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS entitlement_source varchar(64)"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS analysis_quality varchar(16) NOT NULL DEFAULT 'standard'"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS transcription_model varchar(64)"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS ai_paused boolean NOT NULL DEFAULT false"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS room_group_id varchar(12)"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS archived_at timestamptz"
            ))
            await conn.execute(text(
                "ALTER TABLE sessions "
                "ADD COLUMN IF NOT EXISTS template_id varchar(64)"
            ))
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_hosts_canonical_email "
                "ON hosts (canonical_email)"
            ))
            await conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_hosts_stripe_customer_id "
                "ON hosts (stripe_customer_id)"
            ))
            await conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_subscriptions_stripe_subscription_id "
                "ON subscriptions (stripe_subscription_id)"
            ))
            # v1 -> v2 plan ids. Idempotent; paid (Stripe-backed) rows are never touched.
            await conn.execute(text(
                "UPDATE subscriptions SET plan_id = 'free' "
                "WHERE plan_id IN ('trial', 'circle', 'commons') "
                "AND stripe_subscription_id IS NULL"
            ))
            # v1 tokens_used/tokens_limit stay physically in Postgres (dropping is irreversible).
        return True

    async def disconnect(self):
        if self.engine is not None:
            await self.engine.dispose()
            self.engine = None

    def _session_values(self, session) -> dict:
        created = datetime.fromtimestamp(session.created_at, timezone.utc)
        # No expiry (unlimited plan, or billing off) is stored as a far-future date so the
        # not-null column stays populated. Inserts never overwrite an existing expiry.
        expires_epoch = session.expires_at or (session.created_at + NEVER_EXPIRES_SECONDS)
        voting_expires = getattr(session, "voting_expires_at", None)
        return {
            "id": session.id,
            "topic": session.topic,
            "language": getattr(session, "language", None),
            "current_round": 1,
            "threshold": 5,
            "vote_type": getattr(session, "vote_type", "likert"),
            "created_at": created,
            "expires_at": datetime.fromtimestamp(expires_epoch, timezone.utc),
            "voting_open": getattr(session, "voting_open", True),
            "voting_lifetime_hours": getattr(session, "voting_lifetime_hours", 24.0),
            "voting_expires_at": datetime.fromtimestamp(voting_expires, timezone.utc) if voting_expires else None,
            "voting_activity": getattr(session, "voting_activity", []),
            "public_id": getattr(session, "public_id", None),
            "report_status": getattr(session, "report_status", "none"),
            "report_version": getattr(session, "report_version", 0),
            "finalized_at": (
                datetime.fromtimestamp(session.finalized_at, timezone.utc)
                if getattr(session, "finalized_at", None)
                else None
            ),
            "common_ground_history": getattr(session, "common_ground_history", []) or [],
            "common_ground_mode": getattr(session, "common_ground_mode", "policy") or "policy",
            "common_ground_instructions": getattr(session, "common_ground_instructions", None),
            "vote_comments_public": bool(getattr(session, "vote_comments_public", True)),
            "owner_host_id": getattr(session, "owner_host_id", None),
            "recommendations_used": int(getattr(session, "recommendations_used", 0) or 0),
            "entitlement_source": getattr(session, "entitlement_source", None) or "plan",
            "analysis_quality": getattr(session, "analysis_quality", None) or "standard",
            "ai_paused": bool(getattr(session, "ai_paused", False)),
            "template_id": getattr(session, "template_id", None),
        }

    async def _ensure_session(self, db, session):
        await db.execute(
            pg_insert(SessionRow)
            .values(**self._session_values(session))
            .on_conflict_do_nothing(index_elements=["id"])
        )

    async def _ensure_statement(self, db, session_id: str, s):
        await db.execute(
            pg_insert(StatementRow)
            .values(
                id=s.id,
                session_id=session_id,
                text=s.text,
                round=s.round,
                approved=s.approved,
                custom=s.custom,
                tension=getattr(s, "tension", False),
                edited=getattr(s, "edited", False),
                created_at=float(s.created_at),
                source_text=getattr(s, "source_text", None),
                source_speaker=getattr(s, "source_speaker", None),
            )
            .on_conflict_do_update(
                index_elements=["id"],
                set_={
                    "approved": s.approved,
                    "text": s.text,
                    "edited": getattr(s, "edited", False),
                    "source_text": getattr(s, "source_text", None),
                    "source_speaker": getattr(s, "source_speaker", None),
                },
            )
        )

    async def save_session(self, session):
        if not self.enabled:
            return
        async with self._sessionmaker() as db:
            await self._ensure_session(db, session)
            await db.commit()

    async def save_common_ground(self, session_or_id, item=None):
        """Persist common ground for a session.

        Supports both call styles used across the codebase:
        - save_common_ground(session) → mode + full history JSONB (+ upsert rows)
        - save_common_ground(session_id, item) → upsert one CommonGroundRow item
        """
        if not self.enabled:
            return

        # Item-style: save_common_ground(session_id: str, item: dict)
        if item is not None:
            session_id = session_or_id
            if not item or not item.get("id"):
                return
            generated_at = float(item.get("generatedAt") or 0.0) or datetime.now(
                timezone.utc
            ).timestamp()
            async with self._sessionmaker() as db:
                await db.execute(
                    pg_insert(CommonGroundRow)
                    .values(
                        id=item["id"],
                        session_id=session_id,
                        payload=item,
                        created_at=datetime.fromtimestamp(generated_at, timezone.utc),
                    )
                    .on_conflict_do_update(
                        index_elements=["id"],
                        set_={"payload": item},
                    )
                )
                await db.commit()
            return

        session = session_or_id
        if session is None:
            return
        history = getattr(session, "common_ground_history", []) or []
        mode = getattr(session, "common_ground_mode", "policy") or "policy"
        async with self._sessionmaker() as db:
            await self._ensure_session(db, session)
            await db.execute(
                update(SessionRow)
                .where(SessionRow.id == session.id)
                .values(
                    common_ground_history=history,
                    common_ground_mode=mode,
                )
            )
            for entry in history:
                if not isinstance(entry, dict) or not entry.get("id"):
                    continue
                generated_at = float(entry.get("generatedAt") or 0.0) or datetime.now(
                    timezone.utc
                ).timestamp()
                await db.execute(
                    pg_insert(CommonGroundRow)
                    .values(
                        id=entry["id"],
                        session_id=session.id,
                        payload=entry,
                        created_at=datetime.fromtimestamp(generated_at, timezone.utc),
                    )
                    .on_conflict_do_update(
                        index_elements=["id"],
                        set_={"payload": entry},
                    )
                )
            await db.commit()

    async def update_round(self, session_id: str, current_round: int):
        if not self.enabled:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                update(SessionRow).where(SessionRow.id == session_id).values(current_round=current_round)
            )
            await db.commit()

    async def update_vote_type(self, session_id: str, vote_type: str):
        if not self.enabled:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                update(SessionRow).where(SessionRow.id == session_id).values(vote_type=vote_type)
            )
            await db.commit()

    async def update_voting(self, session):
        if not self.enabled:
            return
        voting_expires = getattr(session, "voting_expires_at", None)
        async with self._sessionmaker() as db:
            await self._ensure_session(db, session)
            await db.execute(
                update(SessionRow)
                .where(SessionRow.id == session.id)
                .values(
                    voting_open=getattr(session, "voting_open", True),
                    voting_lifetime_hours=getattr(session, "voting_lifetime_hours", 24.0),
                    voting_expires_at=datetime.fromtimestamp(voting_expires, timezone.utc) if voting_expires else None,
                    voting_activity=getattr(session, "voting_activity", []),
                )
            )
            await db.commit()

    async def update_public_id(self, session_id: str, public_id: str):
        if not self.enabled:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                update(SessionRow).where(SessionRow.id == session_id).values(public_id=public_id)
            )
            await db.commit()

    async def load_by_public_id(self, public_id: str) -> Optional[dict]:
        if not self.enabled or not public_id:
            return None
        async with self._sessionmaker() as db:
            result = await db.execute(
                select(SessionRow).where(SessionRow.public_id == public_id)
            )
            row = result.scalar_one_or_none()
            if not row:
                return None
            return await self._build_session_dict(db, row)

    async def update_common_ground_instructions(self, session):
        if not self.enabled or session is None:
            return
        async with self._sessionmaker() as db:
            await self._ensure_session(db, session)
            await db.execute(
                update(SessionRow)
                .where(SessionRow.id == session.id)
                .values(common_ground_instructions=getattr(session, "common_ground_instructions", None))
            )
            await db.commit()

    async def update_vote_comments_public(self, session):
        if not self.enabled or session is None:
            return
        async with self._sessionmaker() as db:
            await self._ensure_session(db, session)
            await db.execute(
                update(SessionRow)
                .where(SessionRow.id == session.id)
                .values(vote_comments_public=bool(getattr(session, "vote_comments_public", True)))
            )
            await db.commit()

    async def update_topic(self, session_id: str, topic: str | None):
        if not self.enabled:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                update(SessionRow).where(SessionRow.id == session_id).values(topic=topic)
            )
            await db.commit()

    async def update_language(self, session_id: str, language: str | None):
        if not self.enabled:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                update(SessionRow).where(SessionRow.id == session_id).values(language=language)
            )
            await db.commit()

    async def save_transcript_entry(self, session, entry: dict):
        if not self.enabled:
            return
        entry_id = str(entry.get("id") or uuid.uuid4().hex)
        ts = float(entry.get("timestamp") or 0.0)
        async with self._sessionmaker() as db:
            await self._ensure_session(db, session)
            await db.execute(
                pg_insert(TranscriptRow)
                .values(id=entry_id, session_id=session.id, ts=ts, payload=entry)
                .on_conflict_do_update(index_elements=["id"], set_={"payload": entry, "ts": ts})
            )
            await db.commit()

    async def save_statements(self, session, statements: list) -> None:
        if not self.enabled or not statements:
            return
        async with self._sessionmaker() as db:
            await self._ensure_session(db, session)
            for s in statements:
                await self._ensure_statement(db, session.id, s)
            await db.commit()

    async def set_statements_approved(self, statement_ids: list[str]):
        if not self.enabled or not statement_ids:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                update(StatementRow)
                .where(StatementRow.id.in_(statement_ids))
                .values(approved=True)
            )
            await db.commit()

    async def delete_statements(self, statement_ids: list[str]):
        if not self.enabled or not statement_ids:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                delete(StatementRow).where(StatementRow.id.in_(statement_ids))
            )
            await db.commit()

    async def save_vote(self, session, statement, participant_id: str, vote: str, comment: str | None = None):
        if not self.enabled or statement is None:
            return
        now = time.time()
        comment_value = comment
        if comment_value is None:
            comments = getattr(statement, "vote_comments", None) or {}
            comment_value = comments.get(participant_id)
        async with self._sessionmaker() as db:
            await self._ensure_session(db, session)
            await self._ensure_statement(db, session.id, statement)
            await db.execute(
                pg_insert(VoteRow)
                .values(
                    id=uuid.uuid4().hex,
                    session_id=session.id,
                    statement_id=statement.id,
                    participant_id=participant_id,
                    vote=vote,
                    voted_at=now,
                    comment=comment_value or None,
                )
                .on_conflict_do_update(
                    index_elements=["statement_id", "participant_id"],
                    set_={"vote": vote, "voted_at": now, "comment": comment_value or None},
                )
            )
            await db.commit()

    async def delete_vote(self, statement_id: str, participant_id: str):
        if not self.enabled:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                delete(VoteRow).where(
                    VoteRow.statement_id == statement_id,
                    VoteRow.participant_id == participant_id,
                )
            )
            await db.commit()

    async def save_participant(
        self, session, participant_id: str, client_id: str, name: str, language,
        is_host: bool = False, is_owner: Optional[bool] = None,
    ):
        """`is_owner=None` leaves the stored owner flag as it is."""
        if not self.enabled or not client_id:
            return
        update_set = {"name": name, "language": language, "is_host": is_host}
        if is_owner is not None:
            update_set["is_owner"] = bool(is_owner)
        async with self._sessionmaker() as db:
            await self._ensure_session(db, session)
            await db.execute(
                pg_insert(ParticipantRow)
                .values(
                    id=participant_id,
                    session_id=session.id,
                    client_id=client_id,
                    name=name,
                    language=language,
                    is_host=is_host,
                    is_owner=bool(is_owner),
                )
                .on_conflict_do_update(
                    index_elements=["session_id", "client_id"],
                    set_=update_set,
                )
            )
            await db.commit()

    async def set_host_flag(self, session_id: str, client_id: str, is_host: bool):
        if not self.enabled or not client_id:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                update(ParticipantRow)
                .where(
                    ParticipantRow.session_id == session_id,
                    ParticipantRow.client_id == client_id,
                )
                .values(is_host=is_host)
            )
            await db.commit()

    async def save_auto_approve(self, session_id: str, client_id: str, value: bool):
        if not self.enabled or not client_id:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                update(ParticipantRow)
                .where(
                    ParticipantRow.session_id == session_id,
                    ParticipantRow.client_id == client_id,
                )
                .values(auto_approve=value)
            )
            await db.commit()

    async def delete_common_ground(self, common_ground_id: str):
        if not self.enabled or not common_ground_id:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                delete(CommonGroundRow).where(
                    CommonGroundRow.id == common_ground_id
                )
            )
            await db.commit()

    async def update_report_status(self, session):
        if not self.enabled or session is None:
            return
        finalized_at = getattr(session, "finalized_at", None)
        async with self._sessionmaker() as db:
            await db.execute(
                update(SessionRow)
                .where(SessionRow.id == session.id)
                .values(
                    report_status=getattr(session, "report_status", "none"),
                    report_version=getattr(session, "report_version", 0),
                    finalized_at=(
                        datetime.fromtimestamp(finalized_at, timezone.utc)
                        if finalized_at
                        else None
                    ),
                )
            )
            await db.commit()

    async def save_report_snapshot(self, session, snapshot: dict):
        if not self.enabled or session is None or not snapshot:
            return
        created_at = float(snapshot.get("generatedAt") or time.time())
        published_at = snapshot.get("publishedAt")
        async with self._sessionmaker() as db:
            await self._ensure_session(db, session)
            await db.execute(
                pg_insert(ReportSnapshotRow)
                .values(
                    id=uuid.uuid4().hex,
                    session_id=session.id,
                    version=int(snapshot["version"]),
                    status=snapshot.get("status", "draft_ready"),
                    source_hash=snapshot["sourceHash"],
                    source_language=snapshot.get("sourceLanguage", "en"),
                    analysis_version=snapshot.get("analysisVersion", "unknown"),
                    payload=snapshot,
                    created_at=datetime.fromtimestamp(created_at, timezone.utc),
                    published_at=(
                        datetime.fromtimestamp(float(published_at), timezone.utc)
                        if published_at
                        else None
                    ),
                )
                .on_conflict_do_update(
                    index_elements=["session_id", "version"],
                    set_={
                        "status": snapshot.get("status", "draft_ready"),
                        "payload": snapshot,
                        "published_at": (
                            datetime.fromtimestamp(float(published_at), timezone.utc)
                            if published_at
                            else None
                        ),
                    },
                )
            )
            await db.execute(
                update(SessionRow)
                .where(SessionRow.id == session.id)
                .values(
                    voting_open=getattr(session, "voting_open", False),
                    voting_expires_at=(
                        datetime.fromtimestamp(
                            float(session.voting_expires_at), timezone.utc
                        )
                        if getattr(session, "voting_expires_at", None)
                        else None
                    ),
                    report_status=getattr(session, "report_status", "draft_ready"),
                    report_version=getattr(session, "report_version", 0),
                    finalized_at=datetime.fromtimestamp(
                        float(session.finalized_at), timezone.utc
                    ),
                )
            )
            await db.commit()

    async def _build_session_dict(self, db, row: SessionRow) -> dict:
        transcript = (await db.execute(
            select(TranscriptRow)
            .where(TranscriptRow.session_id == row.id)
            .order_by(TranscriptRow.ts)
        )).scalars().all()
        statements = (await db.execute(
            select(StatementRow)
            .where(StatementRow.session_id == row.id)
            .order_by(StatementRow.created_at)
        )).scalars().all()
        votes = (await db.execute(
            select(VoteRow).where(VoteRow.session_id == row.id)
        )).scalars().all()
        participants = (await db.execute(
            select(ParticipantRow).where(ParticipantRow.session_id == row.id)
        )).scalars().all()
        common_ground = (await db.execute(
            select(CommonGroundRow)
            .where(CommonGroundRow.session_id == row.id)
            .order_by(CommonGroundRow.created_at)
        )).scalars().all()
        latest_report = (await db.execute(
            select(ReportSnapshotRow)
            .where(ReportSnapshotRow.session_id == row.id)
            .order_by(ReportSnapshotRow.version.desc())
            .limit(1)
        )).scalar_one_or_none()

        votes_by_statement: dict[str, dict[str, str]] = {}
        vote_times_by_statement: dict[str, dict[str, float]] = {}
        comments_by_statement: dict[str, dict[str, str]] = {}
        for v in votes:
            votes_by_statement.setdefault(v.statement_id, {})[v.participant_id] = v.vote
            voted_at = float(getattr(v, "voted_at", 0) or 0)
            if voted_at > 0:
                vote_times_by_statement.setdefault(v.statement_id, {})[v.participant_id] = voted_at
            comment = getattr(v, "comment", None)
            if comment:
                comments_by_statement.setdefault(v.statement_id, {})[v.participant_id] = comment

        statement_payloads = []
        for s in statements:
            stmt_votes = votes_by_statement.get(s.id, {})
            vote_times = vote_times_by_statement.get(s.id, {})
            last_vote_at = max(vote_times.values()) if vote_times else 0.0
            if stmt_votes and not last_vote_at:
                last_vote_at = float(s.created_at or 0)
            statement_payloads.append({
                "id": s.id,
                "text": s.text,
                "round": s.round,
                "approved": s.approved,
                "custom": s.custom,
                "tension": getattr(s, "tension", False),
                "edited": getattr(s, "edited", False),
                "created_at": s.created_at,
                "source_text": getattr(s, "source_text", None),
                "source_speaker": getattr(s, "source_speaker", None),
                "votes": stmt_votes,
                "vote_times": vote_times,
                "vote_comments": comments_by_statement.get(s.id, {}),
                "last_vote_at": last_vote_at,
            })

        return {
            "id": row.id,
            "topic": row.topic,
            "language": getattr(row, "language", None),
            "current_round": row.current_round,
            "threshold": row.threshold,
            "vote_type": row.vote_type,
            "created_at": row.created_at.timestamp(),
            "expires_at": row.expires_at.timestamp(),
            "voting_open": getattr(row, "voting_open", True),
            "voting_lifetime_hours": getattr(row, "voting_lifetime_hours", 24.0),
            "voting_expires_at": row.voting_expires_at.timestamp() if getattr(row, "voting_expires_at", None) else None,
            "voting_activity": getattr(row, "voting_activity", None) or [],
            "public_id": getattr(row, "public_id", None),
            "report_status": getattr(row, "report_status", "none"),
            "report_version": getattr(row, "report_version", 0),
            "finalized_at": (
                row.finalized_at.timestamp()
                if getattr(row, "finalized_at", None)
                else None
            ),
            "report_snapshot": latest_report.payload if latest_report else None,
            "common_ground_history": (
                [item.payload for item in common_ground]
                if common_ground
                else (getattr(row, "common_ground_history", None) or [])
            ),
            "common_ground_mode": getattr(row, "common_ground_mode", None)
                or getattr(row, "common_ground_depth", None)
                or "policy",
            "common_ground_instructions": getattr(row, "common_ground_instructions", None),
            "vote_comments_public": bool(getattr(row, "vote_comments_public", True)),
            "owner_host_id": getattr(row, "owner_host_id", None),
            "recommendations_used": int(getattr(row, "recommendations_used", 0) or 0),
            "entitlement_source": getattr(row, "entitlement_source", None) or "plan",
            "analysis_quality": getattr(row, "analysis_quality", None) or "standard",
            "ai_paused": bool(getattr(row, "ai_paused", False)),
            "template_id": getattr(row, "template_id", None),
            "archived": getattr(row, "archived_at", None) is not None,
            "transcript": [t.payload for t in transcript],
            "statements": statement_payloads,
            "members": {
                p.client_id: {
                    "participant_id": p.id,
                    "name": p.name,
                    "language": p.language,
                    "auto_approve": p.auto_approve,
                    "is_host": p.is_host,
                    "is_owner": bool(getattr(p, "is_owner", False)),
                }
                for p in participants
            },
        }

    async def load_active_sessions(self) -> list[dict]:
        if not self.enabled:
            return []
        async with self._sessionmaker() as db:
            rows = (await db.execute(select(SessionRow))).scalars().all()
            return [await self._build_session_dict(db, row) for row in rows]

    async def load_session(self, session_id: str) -> Optional[dict]:
        if not self.enabled:
            return None
        async with self._sessionmaker() as db:
            row = (await db.execute(
                select(SessionRow).where(SessionRow.id == session_id)
            )).scalar_one_or_none()
            if row is None:
                return None
            return await self._build_session_dict(db, row)

    _HOST_FIELDS = (
        "email", "password_hash", "canonical_email", "email_verified_at",
        "stripe_customer_id", "nonprofit_status", "nonprofit_until", "trial_seconds_used",
        "grace_seconds_used", "brand_logo_url", "deleted_at", "signup_ip_hash", "password_changed_at",
        "custom_allowance_minutes", "byok",
    )
    _SUB_FIELDS = (
        "plan_id", "status", "period_start", "period_end", "stripe_subscription_id",
        "cancel_at_period_end", "seconds_used", "grace_seconds_used", "past_due_since",
        "pending_plan_id", "term_start", "term_end",
    )
    _PASS_FIELDS = (
        "host_id", "stripe_payment_intent_id", "purchased_at", "expires_at",
        "seconds_total", "seconds_used", "refunded_at",
    )

    async def save_host(self, host):
        """Upsert every v2 host column (soft delete is a save with deleted_at set)."""
        if not self.enabled or host is None:
            return
        values = {name: getattr(host, name) for name in self._HOST_FIELDS}
        async with self._sessionmaker() as db:
            await db.execute(
                pg_insert(HostRow)
                .values(id=host.id, created_at=host.created_at, **values)
                .on_conflict_do_update(index_elements=["id"], set_=values)
            )
            await db.commit()

    async def save_subscription(self, sub):
        if not self.enabled or sub is None:
            return
        values = {name: getattr(sub, name) for name in self._SUB_FIELDS}
        async with self._sessionmaker() as db:
            await db.execute(
                pg_insert(SubscriptionRow)
                .values(host_id=sub.host_id, **values)
                .on_conflict_do_update(index_elements=["host_id"], set_=values)
            )
            await db.commit()

    _APPLICATION_FIELDS = (
        "host_id", "org_name", "registry_or_website", "intended_use", "category", "status",
        "created_at", "reviewed_at", "reviewer_note",
    )

    async def save_nonprofit_application(self, application):
        if not self.enabled or application is None:
            return
        values = {name: getattr(application, name) for name in self._APPLICATION_FIELDS}
        async with self._sessionmaker() as db:
            await db.execute(
                pg_insert(NonprofitApplicationRow)
                .values(id=application.id, **values)
                .on_conflict_do_update(index_elements=["id"], set_=values)
            )
            await db.commit()

    async def load_nonprofit_applications(self) -> list[dict]:
        if not self.enabled:
            return []
        async with self._sessionmaker() as db:
            rows = (await db.execute(select(NonprofitApplicationRow))).scalars().all()
            return [
                {"id": r.id, **{name: getattr(r, name) for name in self._APPLICATION_FIELDS}}
                for r in rows
            ]

    async def insert_event_pass(self, event_pass) -> bool:
        """Create a pass row, never overwrite one (unique id and payment intent)."""
        if not self.enabled or event_pass is None:
            return True
        values = {name: getattr(event_pass, name) for name in self._PASS_FIELDS}
        async with self._sessionmaker() as db:
            result = await db.execute(
                pg_insert(EventPassRow)
                .values(id=event_pass.id, **values)
                .on_conflict_do_nothing()
                .returning(EventPassRow.id)
            )
            inserted = result.scalar_one_or_none() is not None
            await db.commit()
            return inserted

    async def save_event_pass(self, event_pass):
        if not self.enabled or event_pass is None:
            return
        values = {name: getattr(event_pass, name) for name in self._PASS_FIELDS}
        async with self._sessionmaker() as db:
            await db.execute(
                pg_insert(EventPassRow)
                .values(id=event_pass.id, **values)
                .on_conflict_do_update(index_elements=["id"], set_=values)
            )
            await db.commit()

    async def insert_auth_token(self, token_hash: str, host_id: str, purpose: str, expires_at):
        if not self.enabled:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                pg_insert(AuthTokenRow).values(
                    token_hash=token_hash, host_id=host_id, purpose=purpose,
                    expires_at=expires_at, used_at=None,
                )
            )
            await db.commit()

    async def mark_auth_tokens_used(self, token_hashes: list[str], used_at):
        if not self.enabled or not token_hashes:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                update(AuthTokenRow)
                .where(AuthTokenRow.token_hash.in_(list(token_hashes)))
                .where(AuthTokenRow.used_at.is_(None))
                .values(used_at=used_at)
            )
            await db.commit()

    async def insert_stripe_event(self, event_id: str, event_type: str, received_at) -> bool:
        """Webhook dedupe, insert-first. False when the event id was already recorded."""
        if not self.enabled:
            return True
        async with self._sessionmaker() as db:
            result = await db.execute(
                pg_insert(StripeEventRow)
                .values(id=event_id, type=(event_type or "")[:80], received_at=received_at)
                .on_conflict_do_nothing(index_elements=["id"])
                .returning(StripeEventRow.id)
            )
            inserted = result.scalar_one_or_none() is not None
            await db.commit()
            return inserted

    async def delete_stripe_event(self, event_id: str) -> None:
        """Forget an event whose handler failed, so Stripe's retry is processed."""
        if not self.enabled:
            return
        async with self._sessionmaker() as db:
            await db.execute(delete(StripeEventRow).where(StripeEventRow.id == event_id))
            await db.commit()

    async def load_accounts(self) -> dict:
        empty = {"hosts": [], "subscriptions": [], "passes": [], "tokens": []}
        if not self.enabled:
            return empty
        now = datetime.now(timezone.utc)
        async with self._sessionmaker() as db:
            hosts = (await db.execute(select(HostRow))).scalars().all()
            subs = (await db.execute(select(SubscriptionRow))).scalars().all()
            passes = (await db.execute(select(EventPassRow))).scalars().all()
            tokens = (await db.execute(
                select(AuthTokenRow)
                .where(AuthTokenRow.used_at.is_(None))
                .where(AuthTokenRow.expires_at > now)
            )).scalars().all()

        def _row(obj, names):
            return {name: getattr(obj, name) for name in names}

        return {
            "hosts": [_row(r, ("id", "created_at") + self._HOST_FIELDS) for r in hosts],
            "subscriptions": [_row(r, ("host_id",) + self._SUB_FIELDS) for r in subs],
            "passes": [_row(r, ("id",) + self._PASS_FIELDS) for r in passes],
            "tokens": [
                _row(r, ("token_hash", "host_id", "purpose", "expires_at", "used_at"))
                for r in tokens
            ],
        }

    async def update_ai_paused(self, session_id: str, paused: bool):
        if not self.enabled:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                update(SessionRow)
                .where(SessionRow.id == session_id)
                .values(ai_paused=bool(paused))
            )
            await db.commit()

    _USAGE_FIELDS = (
        "id", "host_id", "session_id", "kind", "tokens", "created_at", "stream_id",
        "seconds_raw", "seconds_billed", "model", "prompt_tokens", "completion_tokens", "source",
    )

    async def insert_usage_events(self, rows: list[dict]):
        """Idempotent on id: a retried metering flush never duplicates a row."""
        if not self.enabled or not rows:
            return
        values = [{name: row.get(name) for name in self._USAGE_FIELDS} for row in rows]
        async with self._sessionmaker() as db:
            await db.execute(
                pg_insert(UsageEventRow)
                .values(values)
                .on_conflict_do_nothing(index_elements=["id"])
            )
            await db.commit()

    async def list_sessions_for_owner(self, host_id: str, limit: int = 200) -> list[dict]:
        """History rows for an account: newest first, with counts and billed seconds."""
        if not self.enabled or not host_id:
            return []
        statements = (
            select(func.count()).select_from(StatementRow)
            .where(StatementRow.session_id == SessionRow.id).scalar_subquery()
        )
        participants = (
            select(func.count()).select_from(ParticipantRow)
            .where(ParticipantRow.session_id == SessionRow.id).scalar_subquery()
        )
        billed = (
            select(func.coalesce(func.sum(UsageEventRow.seconds_billed), 0.0))
            .where(UsageEventRow.session_id == SessionRow.id).scalar_subquery()
        )
        query = (
            select(
                SessionRow.id, SessionRow.topic, SessionRow.created_at, SessionRow.expires_at,
                SessionRow.archived_at, statements, participants, billed,
            )
            .where(SessionRow.owner_host_id == host_id)
            .order_by(SessionRow.created_at.desc())
            .limit(int(limit))
        )
        async with self._sessionmaker() as db:
            rows = (await db.execute(query)).all()
        return [
            {
                "id": row[0],
                "topic": row[1],
                "created_at": row[2].timestamp() if row[2] else None,
                "expires_at": row[3].timestamp() if row[3] else None,
                "archived": row[4] is not None,
                "statement_count": int(row[5] or 0),
                "participant_count": int(row[6] or 0),
                "billed_seconds": float(row[7] or 0.0),
            }
            for row in rows
        ]

    async def billed_seconds_for_sessions(self, session_ids: list[str]) -> dict[str, float]:
        if not self.enabled or not session_ids:
            return {}
        async with self._sessionmaker() as db:
            rows = (await db.execute(
                select(UsageEventRow.session_id, func.coalesce(func.sum(UsageEventRow.seconds_billed), 0.0))
                .where(UsageEventRow.session_id.in_(session_ids))
                .group_by(UsageEventRow.session_id)
            )).all()
        return {row[0]: float(row[1] or 0.0) for row in rows}

    async def update_recommendations_used(self, session_id: str, used: int):
        if not self.enabled:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                update(SessionRow)
                .where(SessionRow.id == session_id)
                .values(recommendations_used=int(used))
            )
            await db.commit()

    async def grandfather_retention(self, now: datetime | None = None) -> Optional[dict]:
        """One-time step before retention deletion is enforced: give every existing
        session with a finite expiry a fresh countdown, so nothing is deleted on deploy.

        Sets expires_at = max(expires_at, now + that plan's retention) for every session
        whose expiry is past or within its window. Records a marker row in the same
        transaction; returns None (and changes nothing) when the marker already exists.
        """
        if not self.enabled:
            return None
        from .plans import PLANS

        now = now or datetime.now(timezone.utc)
        short_until = now + timedelta(days=PLANS["free"].retention_days)
        long_until = now + timedelta(days=PLANS["community"].retention_days)
        span = SessionRow.expires_at - SessionRow.created_at
        async with self._sessionmaker() as db:
            marker = (await db.execute(
                pg_insert(MaintenanceMarkerRow)
                .values(key=RETENTION_GRANDFATHER_KEY, applied_at=now)
                .on_conflict_do_nothing(index_elements=["key"])
                .returning(MaintenanceMarkerRow.key)
            )).scalar_one_or_none()
            if marker is None:
                await db.rollback()
                return None
            # Ownerless sessions predate organiser accounts (written under the old
            # self-host TTL). They have no plan, so keep them: never expire. Runs first so
            # the span-based steps below only see owned sessions.
            keep = await db.execute(
                update(SessionRow)
                .where(
                    SessionRow.owner_host_id.is_(None),
                    SessionRow.expires_at
                    < SessionRow.created_at + timedelta(seconds=NEVER_EXPIRES_SECONDS),
                )
                .values(expires_at=SessionRow.created_at + timedelta(seconds=NEVER_EXPIRES_SECONDS))
            )
            # The 90-day step runs first: once a short row is raised its span grows,
            # so running the 48-hour step first would let the next step match it again.
            long = await db.execute(
                update(SessionRow)
                .where(span > _SHORT_RETENTION_SPAN, SessionRow.expires_at < long_until)
                .values(expires_at=long_until)
            )
            short = await db.execute(
                update(SessionRow)
                .where(span <= _SHORT_RETENTION_SPAN, SessionRow.expires_at < short_until)
                .values(expires_at=short_until)
            )
            await db.commit()
        return {
            "short": int(short.rowcount or 0),
            "long": int(long.rowcount or 0),
            "kept_ownerless": int(keep.rowcount or 0),
        }

    async def expired_sessions(
        self, now: datetime, limit: int, exclude_ids=()
    ) -> list[dict]:
        """Sessions whose expires_at has passed (oldest expiry first), at most `limit`."""
        if not self.enabled:
            return []
        query = (
            select(
                SessionRow.id, SessionRow.owner_host_id,
                SessionRow.created_at, SessionRow.entitlement_source,
            )
            .where(SessionRow.expires_at < now)
            .order_by(SessionRow.expires_at)
            .limit(int(limit))
        )
        if exclude_ids:
            query = query.where(SessionRow.id.notin_(list(exclude_ids)))
        async with self._sessionmaker() as db:
            rows = (await db.execute(query)).all()
        return [
            {
                "id": r[0], "owner_host_id": r[1],
                "created_at": r[2].timestamp() if r[2] else None,
                "entitlement_source": r[3],
            }
            for r in rows
        ]

    async def delete_expired_sessions(self, session_ids: list[str], now: datetime) -> list[str]:
        """Delete these sessions and all their child rows, in one transaction.

        Rows are re-checked under a row lock, so a session whose expiry was raised in the
        meantime (an upgrade) is kept. Usage events (billing records, no content) are kept.
        Returns the ids actually deleted.
        """
        if not self.enabled or not session_ids:
            return []
        async with self._sessionmaker() as db:
            confirmed = list((await db.execute(
                select(SessionRow.id)
                .where(SessionRow.id.in_(list(session_ids)), SessionRow.expires_at < now)
                .with_for_update()
            )).scalars().all())
            if confirmed:
                for model in _SESSION_CHILD_TABLES:
                    await db.execute(delete(model).where(model.session_id.in_(confirmed)))
                await db.execute(delete(SessionRow).where(SessionRow.id.in_(confirmed)))
            await db.commit()
        return confirmed

    async def raise_session_expiry(self, session_id: str, until: datetime) -> None:
        """Raise one session's expires_at to `until`. Never lowers it."""
        if not self.enabled:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                update(SessionRow)
                .where(SessionRow.id == session_id, SessionRow.expires_at < until)
                .values(expires_at=until)
            )
            await db.commit()

    async def extend_owner_sessions(self, host_id: str, retention_days: int | None) -> int:
        """Raise expires_at of a host's sessions to created_at + retention. Never shortens.

        retention_days None means unlimited. Returns the number of rows extended.
        """
        if not self.enabled or not host_id:
            return 0
        span = (
            timedelta(seconds=NEVER_EXPIRES_SECONDS)
            if retention_days is None
            else timedelta(days=int(retention_days))
        )
        target = SessionRow.created_at + span
        async with self._sessionmaker() as db:
            result = await db.execute(
                update(SessionRow)
                .where(SessionRow.owner_host_id == host_id, SessionRow.expires_at < target)
                .values(expires_at=target)
            )
            await db.commit()
        return int(result.rowcount or 0)

    async def _set_archived(self, session_id: str, archived: bool) -> None:
        if not self.enabled:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                update(SessionRow)
                .where(SessionRow.id == session_id)
                .values(archived_at=datetime.now(timezone.utc) if archived else None)
            )
            await db.commit()

    async def archive_session(self, session_id: str) -> None:
        await self._set_archived(session_id, True)

    async def unarchive_session(self, session_id: str) -> None:
        await self._set_archived(session_id, False)

    # --- admin dashboard (read-only aggregates) ---

    async def get_marker_time(self, key: str) -> Optional[datetime]:
        if not self.enabled:
            return None
        async with self._sessionmaker() as db:
            return (await db.execute(
                select(MaintenanceMarkerRow.applied_at).where(MaintenanceMarkerRow.key == key)
            )).scalar_one_or_none()

    async def set_marker_time(self, key: str, at: datetime) -> None:
        if not self.enabled:
            return
        async with self._sessionmaker() as db:
            await db.execute(
                pg_insert(MaintenanceMarkerRow)
                .values(key=key, applied_at=at)
                .on_conflict_do_update(index_elements=["key"], set_={"applied_at": at})
            )
            await db.commit()

    async def count_sessions_created_since(self, since: list[datetime]) -> list[int]:
        """Sessions created after each cut-off (one query)."""
        if not self.enabled or not since:
            return []
        columns = [
            func.count().filter(SessionRow.created_at >= cut) for cut in since
        ]
        async with self._sessionmaker() as db:
            row = (await db.execute(select(*columns).select_from(SessionRow))).one()
        return [int(value or 0) for value in row]

    async def usage_summary_for_host(self, host_id: str, since: datetime) -> dict:
        """Billed seconds and event counts by source since `since`, plus the last event time."""
        if not self.enabled or not host_id:
            return {}
        async with self._sessionmaker() as db:
            rows = (await db.execute(
                select(
                    UsageEventRow.source,
                    func.count(),
                    func.coalesce(func.sum(UsageEventRow.seconds_billed), 0.0),
                )
                .where(UsageEventRow.host_id == host_id, UsageEventRow.created_at >= since)
                .group_by(UsageEventRow.source)
            )).all()
            last = (await db.execute(
                select(func.max(UsageEventRow.created_at)).where(UsageEventRow.host_id == host_id)
            )).scalar_one_or_none()
        return {
            "bySource": {
                (row[0] or "unknown"): {"events": int(row[1] or 0), "secondsBilled": float(row[2] or 0.0)}
                for row in rows
            },
            "lastEventAt": last.isoformat() if last else None,
        }
