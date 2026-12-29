"""Quality gates: the ``quality_gates`` table, one row per project with a gate of its own.

A project without a row is judged by the default gate, which lives in the code
(``test_base.domain.gates.default_rules``) rather than here, so nothing needs
backfilling: every project that existed before this migration simply keeps
being judged by the default until somebody sets a gate for it.

Revision ID: 0006_quality_gates
Revises: 0005_failure_groups
Create Date: 2026-11-19 00:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_quality_gates"
down_revision: str | None = "0005_failure_groups"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The storage forms used since 0001: see its header.
TIMESTAMP = sa.String(32)
UUID = sa.Uuid()
SLUG = sa.String(120)


def upgrade() -> None:
    op.create_table(
        "quality_gates",
        sa.Column("workspace_id", UUID, nullable=False),
        sa.Column("project_key", SLUG, nullable=False),
        sa.Column("rules", sa.JSON(), nullable=False),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        sa.Column("updated_at", TIMESTAMP, nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "project_key", name="pk_quality_gates"),
    )


def downgrade() -> None:
    op.drop_table("quality_gates")
