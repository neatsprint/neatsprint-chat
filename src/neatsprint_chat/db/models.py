"""Chat service models (ADR-030)."""

from __future__ import annotations

import uuid
from datetime import date, datetime, time

from neatsprint_lib.db import Base, SoftDeleteMixin, TenantMixin, TimestampMixin
from neatsprint_lib.events import OutboxEvent as OutboxEvent  # noqa: F401 - register table
from neatsprint_lib.ids import new_id
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY as PG_ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

CHANNEL_TYPES = ("TEAM", "PROJECT")


class ChatChannel(Base, TenantMixin, TimestampMixin, SoftDeleteMixin):
    """A conversation bound to one team (and optionally a project)."""

    __tablename__ = "chat_channels"
    __table_args__ = (
        UniqueConstraint("tenant_id", "team_id", "name", name="uq_chat_channels_team_name"),
        CheckConstraint("type IN ('TEAM','PROJECT')", name="type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=new_id
    )
    team_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    type: Mapped[str] = mapped_column(String(16), nullable=False, default="TEAM")
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    standup_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    standup_time: Mapped[time | None] = mapped_column(Time())
    standup_prompt: Mapped[str | None] = mapped_column(Text)
    standup_last_posted_on: Mapped[date | None] = mapped_column(Date)


class ChatMessage(Base, TenantMixin, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "chat_messages"
    __table_args__ = (
        UniqueConstraint("channel_id", "client_id", name="uq_chat_messages_client"),
        Index("ix_chat_messages_channel", "channel_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=new_id
    )
    channel_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("chat_channels.id", ondelete="CASCADE"),
        nullable=False,
    )
    author_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    body: Mapped[str] = mapped_column(Text, nullable=False)
    mentions: Mapped[list[uuid.UUID]] = mapped_column(
        PG_ARRAY(PG_UUID(as_uuid=True)), nullable=False, default=list
    )
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    client_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    system: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )


class ChatRead(Base, TenantMixin):
    __tablename__ = "chat_reads"

    channel_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("chat_channels.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    last_read_message_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


REPORT_REASONS = ("SPAM", "ABUSE", "OFF_TOPIC", "OTHER")
REPORT_STATUSES = ("OPEN", "RESOLVED", "DISMISSED")


class ChatMessageReport(Base, TenantMixin, TimestampMixin):
    """A member's report about a message, reviewed by a moderator (P2-T16)."""

    __tablename__ = "chat_message_reports"
    __table_args__ = (
        UniqueConstraint("message_id", "reporter_id", name="uq_chat_reports_reporter"),
        Index("ix_chat_reports_status", "tenant_id", "status", "created_at"),
        CheckConstraint(
            "reason IN ('SPAM','ABUSE','OFF_TOPIC','OTHER')", name="reason"
        ),
        CheckConstraint(
            "status IN ('OPEN','RESOLVED','DISMISSED')", name="status"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=new_id
    )
    channel_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("chat_channels.id", ondelete="CASCADE"),
        nullable=False,
    )
    message_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("chat_messages.id", ondelete="CASCADE"),
        nullable=False,
    )
    reporter_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    reason: Mapped[str] = mapped_column(String(16), nullable=False)
    detail: Mapped[str | None] = mapped_column(String(1000))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="OPEN")
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution_note: Mapped[str | None] = mapped_column(String(500))
