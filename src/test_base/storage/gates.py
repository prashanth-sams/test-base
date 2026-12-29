"""Quality gates, as stored: one row per project that has a gate of its own.

The rules are kept as the JSON :class:`~test_base.domain.gates.GateRules` writes
and read back through that model, so a gate that could not have been set can
never be evaluated. A key the model no longer knows — a rule a later version
renamed — is dropped on the way back in rather than failing every evaluation
for the project until someone repairs the row by hand.

The default gate is not stored. What "no gate of its own" means is a decision
the code makes (:func:`~test_base.domain.gates.default_rules`), so changing it
is a release, not a migration — and a project that never had a gate follows it.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from test_base.domain.gates import GateRules, ProjectGate
from test_base.domain.models import utcnow
from test_base.logging import get_logger
from test_base.storage.models import QualityGateRow
from test_base.storage.repositories import _insert_if_absent

__all__ = ["SqlGateRepository"]

logger = get_logger(__name__)


def _rules_of(row: QualityGateRow) -> GateRules:
    stored: dict[str, Any] = dict(row.rules or {})
    unknown = sorted(set(stored) - set(GateRules.model_fields))
    if unknown:
        logger.warning(
            "quality gate for %s names rules this version does not know (%s); ignoring them",
            row.project_key,
            ", ".join(unknown),
        )
    return GateRules.model_validate(
        {key: value for key, value in stored.items() if key in GateRules.model_fields}
    )


def _to_model(row: QualityGateRow) -> ProjectGate:
    return ProjectGate(
        project_key=row.project_key,
        configured=True,
        rules=_rules_of(row),
        updated_at=row.updated_at,
    )


class SqlGateRepository:
    """Reads, sets and removes projects' quality gates."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def _row(self, workspace_id: uuid.UUID, project_key: str) -> QualityGateRow | None:
        return self._session.get(QualityGateRow, (workspace_id, project_key))

    def get(self, workspace_id: uuid.UUID, project_key: str) -> ProjectGate | None:
        """The project's own gate, or ``None`` when it is judged by the default."""
        row = self._row(workspace_id, project_key)
        return _to_model(row) if row is not None else None

    def list(self, workspace_id: uuid.UUID) -> list[ProjectGate]:
        """Every project in the workspace with a gate of its own, by project key."""
        rows = self._session.execute(
            select(QualityGateRow)
            .where(QualityGateRow.workspace_id == workspace_id)
            .order_by(QualityGateRow.project_key.asc())
        ).scalars()
        return [_to_model(row) for row in rows]

    def put(self, workspace_id: uuid.UUID, project_key: str, rules: GateRules) -> ProjectGate:
        """Replace the project's gate with ``rules`` — every rule, not only those given."""
        now = utcnow()
        stored = rules.model_dump(mode="json")
        # Insert-or-nothing first, then update: two administrators setting the
        # same new gate at once on PostgreSQL must not fail one of them on the
        # primary key. The second write wins, which is what "set" means.
        _insert_if_absent(
            self._session,
            QualityGateRow.__table__,
            {
                "workspace_id": workspace_id,
                "project_key": project_key,
                "rules": stored,
                "created_at": now,
                "updated_at": now,
            },
        )
        row = self._row(workspace_id, project_key)
        if row is None:  # pragma: no cover - the insert above guarantees a row
            raise RuntimeError(f"the quality gate for {project_key} was not stored")
        row.rules = stored
        row.updated_at = now
        self._session.flush()
        return _to_model(row)

    def delete(self, workspace_id: uuid.UUID, project_key: str) -> bool:
        """Remove the project's gate, so it is judged by the default. False if it had none."""
        row = self._row(workspace_id, project_key)
        if row is None:
            return False
        self._session.delete(row)
        self._session.flush()
        return True
