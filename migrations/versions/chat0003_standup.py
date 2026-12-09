"""Daily scrum scheduling on channels and system-authored messages (P2-T06).

Revision ID: chat0003
Revises: chat0002
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "chat0003"
down_revision = "chat0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "chat_channels",
        sa.Column(
            "standup_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column("chat_channels", sa.Column("standup_time", sa.Time(), nullable=True))
    op.add_column("chat_channels", sa.Column("standup_prompt", sa.Text(), nullable=True))
    op.add_column("chat_channels", sa.Column("standup_last_posted_on", sa.Date(), nullable=True))

    op.add_column(
        "chat_messages",
        sa.Column(
            "system",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    # Standup prompts are posted by the service, not a person.
    op.alter_column("chat_messages", "author_id", existing_type=sa.UUID(), nullable=True)


def downgrade() -> None:
    op.alter_column("chat_messages", "author_id", existing_type=sa.UUID(), nullable=False)
    op.drop_column("chat_messages", "system")
    op.drop_column("chat_channels", "standup_last_posted_on")
    op.drop_column("chat_channels", "standup_prompt")
    op.drop_column("chat_channels", "standup_time")
    op.drop_column("chat_channels", "standup_enabled")
