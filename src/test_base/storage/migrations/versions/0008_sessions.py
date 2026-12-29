"""Sessions: dashboard sign-ins with a personal token (ADR-0006 D10).

One new table. A session row is keyed by a SHA-256 of the cookie's random value
— never the value itself — and names the principal that signed in, which is
checked again on every request, so revoking a token ends its sessions without
anything here being touched.

Revision ID: 0008_sessions
Revises: 0007_access_and_audit
Create Date: 2026-11-20 00:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008_sessions"
down_revision: str | None = "0007_access_and_audit"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The storage forms used since 0001: see its header.
TIMESTAMP = sa.String(32)
UUID = sa.Uuid()
SHORT = sa.String(512)


def upgrade() -> None:
    op.create_table(
        "sessions",
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("workspace_id", UUID, nullable=False),
        sa.Column("principal_id", SHORT, nullable=False),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        sa.Column("expires_at", TIMESTAMP, nullable=False),
        sa.Column("ended_at", TIMESTAMP, nullable=True),
        sa.Column("client", sa.String(64), nullable=True),
        sa.Column("user_agent", SHORT, nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_sessions"),
    )
    op.create_index("ix_sessions_principal_id", "sessions", ["principal_id"])


def downgrade() -> None:
    op.drop_index("ix_sessions_principal_id", table_name="sessions")
    op.drop_table("sessions")
