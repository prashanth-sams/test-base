"""Access and audit: ``api_tokens``, ``access_grants`` and ``audit_log`` (ADR-0006).

Three new tables and nothing else: no column is added to an existing table, so
nothing is backfilled and an upgrade costs the same on an empty database as on
one with a year of runs. Environment tokens keep working without a row — the
token store is an addition, not a replacement — and the audit log starts empty,
because there is nothing honest to say about who did what before it existed.

``access_grants`` arrives with the token store rather than with project
permissions (phase 3), because a stored token's powers are grants from the
first token issued: ``publish`` and ``triage`` on ``*``, or ``admin``.

Revision ID: 0007_access_and_audit
Revises: 0006_quality_gates
Create Date: 2026-11-19 00:00:01.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_access_and_audit"
down_revision: str | None = "0006_quality_gates"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The storage forms used since 0001: see its header.
TIMESTAMP = sa.String(32)
UUID = sa.Uuid()
SLUG = sa.String(120)
SHORT = sa.String(512)
#: test_base.storage.models.Counter: BIGINT on PostgreSQL, INTEGER on SQLite —
#: where an INTEGER PRIMARY KEY is the rowid, and so only ever grows.
COUNTER = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "api_tokens",
        sa.Column("id", sa.String(16), nullable=False),
        sa.Column("workspace_id", UUID, nullable=False),
        sa.Column("name", SLUG, nullable=False),
        sa.Column("token_hash", sa.String(255), nullable=False),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        sa.Column("created_by", SHORT, nullable=True),
        sa.Column("expires_at", TIMESTAMP, nullable=True),
        sa.Column("revoked_at", TIMESTAMP, nullable=True),
        sa.Column("revoked_by", SHORT, nullable=True),
        sa.Column("last_used_at", TIMESTAMP, nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_api_tokens"),
    )
    op.create_index(
        "ux_api_tokens_active_name",
        "api_tokens",
        ["workspace_id", "name"],
        unique=True,
        sqlite_where=sa.text("revoked_at IS NULL"),
        postgresql_where=sa.text("revoked_at IS NULL"),
    )

    op.create_table(
        "access_grants",
        sa.Column("id", UUID, nullable=False),
        sa.Column("workspace_id", UUID, nullable=False),
        sa.Column("subject", SHORT, nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("project", SLUG, nullable=False),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        sa.Column("created_by", SHORT, nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_access_grants"),
        sa.UniqueConstraint(
            "workspace_id", "subject", "role", "project", name="uq_access_grants_subject_role"
        ),
    )
    op.create_index(
        "ix_access_grants_workspace_id_subject", "access_grants", ["workspace_id", "subject"]
    )

    op.create_table(
        "audit_log",
        sa.Column("id", COUNTER, nullable=False, autoincrement=True),
        sa.Column("workspace_id", UUID, nullable=False),
        sa.Column("at", TIMESTAMP, nullable=False),
        sa.Column("actor_id", SHORT, nullable=False),
        sa.Column("actor_name", SHORT, nullable=False),
        sa.Column("via", sa.String(16), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("project_key", SLUG, nullable=True),
        sa.Column("target_type", sa.String(32), nullable=True),
        sa.Column("target_id", SHORT, nullable=True),
        sa.Column("changes", sa.JSON(), nullable=False),
        sa.Column("request_id", sa.String(64), nullable=True),
        sa.Column("client", sa.String(64), nullable=True),
        sa.Column("user_agent", SHORT, nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_audit_log"),
    )
    op.create_index("ix_audit_log_workspace_id_at", "audit_log", ["workspace_id", "at"])
    op.create_index("ix_audit_log_target_type_target_id", "audit_log", ["target_type", "target_id"])
    op.create_index("ix_audit_log_project_key_at", "audit_log", ["project_key", "at"])
    op.create_index("ix_audit_log_actor_id", "audit_log", ["actor_id"])


def downgrade() -> None:
    op.drop_index("ix_audit_log_actor_id", table_name="audit_log")
    op.drop_index("ix_audit_log_project_key_at", table_name="audit_log")
    op.drop_index("ix_audit_log_target_type_target_id", table_name="audit_log")
    op.drop_index("ix_audit_log_workspace_id_at", table_name="audit_log")
    op.drop_table("audit_log")
    op.drop_index("ix_access_grants_workspace_id_subject", table_name="access_grants")
    op.drop_table("access_grants")
    op.drop_index("ux_api_tokens_active_name", table_name="api_tokens")
    op.drop_table("api_tokens")
