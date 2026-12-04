"""agent session history: title, latest ticket, soft delete

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-04 10:45:00
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import app.db.base

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("agent_sessions") as batch:
        batch.add_column(sa.Column("title", sa.String(length=120), nullable=True))
        batch.add_column(sa.Column("last_ticket_number", sa.String(length=20), nullable=True))
        batch.add_column(sa.Column("deleted_at", app.db.base.UTCDateTime(), nullable=True))
    # The history list: one customer's live sessions, most recent first.
    op.create_index("ix_agent_sessions_customer_activity", "agent_sessions",
                    ["customer_number", "last_activity_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_agent_sessions_customer_activity", table_name="agent_sessions")
    with op.batch_alter_table("agent_sessions") as batch:
        batch.drop_column("deleted_at")
        batch.drop_column("last_ticket_number")
        batch.drop_column("title")
