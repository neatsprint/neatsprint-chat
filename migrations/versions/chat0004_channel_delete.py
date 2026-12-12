"""Add soft delete to chat channels (channel delete, P3-T21 follow-up).

Revision ID: chat0004
Revises: chat0003
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "chat0004"
down_revision = "chat0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "chat_channels",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_chat_channels_tenant_deleted",
        "chat_channels",
        ["tenant_id", "deleted_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_chat_channels_tenant_deleted", table_name="chat_channels")
    op.drop_column("chat_channels", "deleted_at")
