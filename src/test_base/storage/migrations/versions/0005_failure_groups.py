"""Failure groups: ``attempts.failure_group`` and the ``failure_groups`` table.

Every failed or errored attempt gets the fingerprint of what it failed with
(``test_base.domain.failures``), and every fingerprint a row that keeps its
triage. The upgrade backfills both from the attempts already stored, so a
dashboard opened right after it shows the groups history already had, rather
than starting from nothing.

The backfill imports the grouping rules from the application, deliberately:
the fingerprints it writes must be exactly the ones the running code computes,
or the first new failure after the upgrade would open a second group beside
its own history.

Revision ID: 0005_failure_groups
Revises: 0004_run_shards
Create Date: 2026-11-17 00:00:00.000000

"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0005_failure_groups"
down_revision: str | None = "0004_run_shards"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The storage forms used since 0001: see its header.
TIMESTAMP = sa.String(32)
UUID = sa.Uuid()
SLUG = sa.String(120)
SHORT = sa.String(512)
#: The rendering of test_base.storage.models.UtcDateTime, for the rows written here.
_ISO_UTC = "%Y-%m-%dT%H:%M:%S.%f+00:00"
_BATCH = 500


def upgrade() -> None:
    op.add_column("attempts", sa.Column("failure_group", sa.String(16), nullable=True))
    op.create_index("ix_attempts_failure_group", "attempts", ["failure_group"])
    op.create_table(
        "failure_groups",
        sa.Column("fingerprint", sa.String(16), nullable=False),
        sa.Column("workspace_id", UUID, nullable=False),
        sa.Column("project_key", SLUG, nullable=False),
        sa.Column("exception_type", SHORT, nullable=True),
        sa.Column("title", SHORT, nullable=False),
        sa.Column("signature", SHORT, nullable=False),
        sa.Column("location", SHORT, nullable=True),
        sa.Column("first_seen_at", TIMESTAMP, nullable=True),
        sa.Column("first_seen_run_id", UUID, nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("owner", SHORT, nullable=True),
        sa.Column("issue_url", sa.String(2048), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("triaged_at", TIMESTAMP, nullable=True),
        sa.Column("resolved_at", TIMESTAMP, nullable=True),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        sa.Column("updated_at", TIMESTAMP, nullable=False),
        sa.PrimaryKeyConstraint("fingerprint", name="pk_failure_groups"),
    )
    op.create_index(
        "ix_failure_groups_workspace_id_project_key",
        "failure_groups",
        ["workspace_id", "project_key"],
    )
    op.create_index("ix_failure_groups_status", "failure_groups", ["status"])
    _backfill()


def _backfill() -> None:
    from test_base.domain.failures import case_location, fingerprint_of, signature_of, title_of

    attempts = sa.table(
        "attempts",
        sa.column("id", UUID),
        sa.column("run_id", UUID),
        sa.column("test_id", UUID),
        sa.column("status", sa.String(16)),
        sa.column("failure", sa.JSON()),
        sa.column("failure_group", sa.String(16)),
    )
    runs = sa.table(
        "runs",
        sa.column("id", UUID),
        sa.column("workspace_id", UUID),
        sa.column("project_key", SLUG),
        sa.column("started_at", TIMESTAMP),
        sa.column("created_at", TIMESTAMP),
    )
    cases = sa.table(
        "test_cases",
        sa.column("run_id", UUID),
        sa.column("test_id", UUID),
        sa.column("name", SHORT),
        sa.column("suite_path", SHORT),
    )
    groups = sa.table(
        "failure_groups",
        sa.column("fingerprint", sa.String(16)),
        sa.column("workspace_id", UUID),
        sa.column("project_key", SLUG),
        sa.column("exception_type", SHORT),
        sa.column("title", SHORT),
        sa.column("signature", SHORT),
        sa.column("location", SHORT),
        sa.column("first_seen_at", TIMESTAMP),
        sa.column("first_seen_run_id", UUID),
        sa.column("status", sa.String(16)),
        sa.column("created_at", TIMESTAMP),
        sa.column("updated_at", TIMESTAMP),
    )

    bind = op.get_bind()
    # Streamed, not loaded: a long history holds a great many failures, each
    # with its stack trace, and only the small results below need to be kept.
    # The option goes on this one statement, never on `bind`: a Connection's
    # execution_options() changes that connection in place, and on PostgreSQL
    # every later statement of the migration — these UPDATEs and INSERTs, and
    # alembic's own UPDATE of alembic_version — would then be sent through a
    # server-side cursor, which accepts only queries, and fail.
    rows = bind.execute(
        sa.select(
            attempts.c.id,
            attempts.c.failure,
            runs.c.id,
            runs.c.workspace_id,
            runs.c.project_key,
            runs.c.started_at,
            runs.c.created_at,
            cases.c.suite_path,
            cases.c.name,
        )
        .select_from(
            attempts.join(runs, runs.c.id == attempts.c.run_id).outerjoin(
                cases,
                sa.and_(cases.c.run_id == attempts.c.run_id, cases.c.test_id == attempts.c.test_id),
            )
        )
        .where(attempts.c.status.in_(("failed", "error"))),
        execution_options={"stream_results": True, "max_row_buffer": _BATCH},
    )

    now = datetime.now(UTC).strftime(_ISO_UTC)
    updates: list[dict[str, Any]] = []
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        attempt_id, failure, run_id, workspace_id, project_key, started_at, created_at = row[:7]
        suite_path, name = row[7], row[8]
        if isinstance(failure, str):
            failure = json.loads(failure)
        if not isinstance(failure, dict):
            continue
        signature = signature_of(
            failure.get("type"),
            failure.get("message"),
            failure.get("stack_trace"),
            test=case_location(suite_path, name),
        )
        if signature is None:
            continue
        fingerprint = fingerprint_of(
            workspace=workspace_id, project=project_key, signature=signature.text
        )
        updates.append({"attempt": attempt_id, "fingerprint": fingerprint})
        # Stored timestamps are fixed-width UTC strings, so the smallest string
        # is the earliest moment.
        seen = started_at or created_at
        earlier = found.get(fingerprint)
        if earlier is not None and not (seen and seen < (earlier["first_seen_at"] or "~")):
            continue
        found[fingerprint] = {
            "fingerprint": fingerprint,
            "workspace_id": workspace_id,
            "project_key": project_key,
            "exception_type": (failure.get("type") or None) and str(failure["type"])[:512],
            "title": title_of(failure.get("type"), failure.get("message")),
            "signature": signature.text,
            "location": signature.location,
            "first_seen_at": seen,
            "first_seen_run_id": run_id,
            "status": "untriaged",
            "created_at": now,
            "updated_at": now,
        }

    statement = (
        attempts.update()
        .where(attempts.c.id == sa.bindparam("attempt"))
        .values(failure_group=sa.bindparam("fingerprint"))
    )
    for start in range(0, len(updates), _BATCH):
        bind.execute(statement, updates[start : start + _BATCH])
    values = list(found.values())
    for start in range(0, len(values), _BATCH):
        bind.execute(groups.insert(), values[start : start + _BATCH])


def downgrade() -> None:
    op.drop_index("ix_failure_groups_status", table_name="failure_groups")
    op.drop_index("ix_failure_groups_workspace_id_project_key", table_name="failure_groups")
    op.drop_table("failure_groups")
    op.drop_index("ix_attempts_failure_group", table_name="attempts")
    with op.batch_alter_table("attempts") as batch:
        batch.drop_column("failure_group")
