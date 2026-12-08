"""Add the chat message report queue (P2-T16).

Revision ID: chat0002
Revises: chat0001
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "chat0002"
down_revision = "chat0001"
branch_labels = None
depends_on = None

POLICY = (
    "(nullif(current_setting('app.tenant_id', true), '') IS NULL OR "
    "tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)"
)


def upgrade() -> None:
    op.create_table(
        "chat_message_reports",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("channel_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("message_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reporter_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reason", sa.String(length=16), nullable=False),
        sa.Column("detail", sa.String(length=1000), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="OPEN"),
        sa.Column("resolved_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolution_note", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("updated_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_chat_message_reports"),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["chat_channels.id"],
            name="fk_chat_reports_channel_id_chat_channels",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["message_id"],
            ["chat_messages.id"],
            name="fk_chat_reports_message_id_chat_messages",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("message_id", "reporter_id", name="uq_chat_reports_reporter"),
        sa.CheckConstraint(
            "reason IN ('SPAM','ABUSE','OFF_TOPIC','OTHER')", name="reason"
        ),
        sa.CheckConstraint(
            "status IN ('OPEN','RESOLVED','DISMISSED')", name="status"
        ),
    )
    op.create_index(
        "ix_chat_reports_tenant_id", "chat_message_reports", ["tenant_id"]
    )
    op.create_index(
        "ix_chat_reports_status",
        "chat_message_reports",
        ["tenant_id", "status", "created_at"],
    )

    op.execute("ALTER TABLE chat_message_reports ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE chat_message_reports FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON chat_message_reports "
        f"USING ({POLICY}) WITH CHECK ({POLICY})"
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON chat_message_reports")
    op.execute("ALTER TABLE chat_message_reports NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE chat_message_reports DISABLE ROW LEVEL SECURITY")
    op.drop_index("ix_chat_reports_status", table_name="chat_message_reports")
    op.drop_index("ix_chat_reports_tenant_id", table_name="chat_message_reports")
    op.drop_table("chat_message_reports")
