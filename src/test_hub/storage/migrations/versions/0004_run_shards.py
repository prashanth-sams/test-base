"""Add ``runs.shards``: a sharded run's expected and finished shards.

Derived state, like ``runs.counts``: the fold rebuilds it from the run's
``run.queued``/``run.started``/``run.finished`` events after every batch. It is
stored rather than computed on read because every run page and list wants to
say "3 of 4 shards in" without reading the event log.

Nullable with no default, so the upgrade is one ``ALTER TABLE ... ADD COLUMN``
on both SQLite and PostgreSQL and touches no existing row: a run nobody sharded
keeps ``NULL``.

Revision ID: 0004_run_shards
Revises: 0003_postgresql_bigint
Create Date: 2026-11-17 00:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_run_shards"
down_revision: str | None = "0003_postgresql_bigint"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("shards", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("runs") as batch:
        batch.drop_column("shards")
