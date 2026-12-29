"""Triage — a person's verdict on a failure group, and the record of who gave it.

The fold creates failure groups; people triage them. A triage is a note on the
failure and never a change to a result, but it is a decision somebody made —
"ignored", "fixed", an owner, a ticket — and the next person to read it will
want to know whose (ADR-0006 D5). So a triage is written in one unit of work
with its audit entry, which keeps each field that changed as ``{"from", "to"}``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from test_base.domain.access import AuditAction, Caller, Role
from test_base.domain.models import FailureGroupSummary, FailureTriage
from test_base.errors import NotFoundError, ValidationError
from test_base.service.access import require_role
from test_base.service.audit import cli_caller, record
from test_base.service.runtime import AppContext

__all__ = ["TriageService"]

#: The fields a triage may change, in the order an audit entry lists them.
TRIAGE_FIELDS = ("status", "owner", "issue_url", "note")


def _value(triage: FailureTriage, field: str) -> Any:
    value = getattr(triage, field)
    return value.value if field == "status" and value is not None else value


class TriageService:
    """Record a person's triage of a failure group, and audit it."""

    def __init__(self, context: AppContext, caller: Caller | None = None) -> None:
        self._context = context
        self._caller = caller or cli_caller()

    def project_of(self, fingerprint: str) -> str:
        """The project a failure group belongs to — what triaging it needs a grant on."""
        with self._context.uow_factory(read_only=True) as uow:
            current = uow.failures.current_triage(fingerprint, self._context.workspace_id)
        if current is None:
            raise NotFoundError(f"failure group {fingerprint} does not exist")
        return current[0]

    def triage(self, fingerprint: str, changes: Mapping[str, Any]) -> FailureGroupSummary:
        """Apply ``changes`` — only the keys present move — and record what actually changed."""
        if not changes:
            raise ValidationError("nothing to change: send status, owner, issue_url or note")
        # Asked before the write transaction opens: a refusal is recorded in a
        # transaction of its own, which must not queue behind this one's lock.
        require_role(self._context, self._caller, Role.TRIAGE, self.project_of(fingerprint))
        workspace = self._context.workspace_id
        with self._context.uow_factory() as uow:
            current = uow.failures.current_triage(fingerprint, workspace)
            if current is None:
                raise NotFoundError(f"failure group {fingerprint} does not exist")
            _, before = current
            group = uow.failures.triage(fingerprint, workspace, changes)
            if group is None:  # pragma: no cover - found a moment ago, in this transaction
                raise NotFoundError(f"failure group {fingerprint} does not exist")
            moved = {
                field: {"from": _value(before, field), "to": _value(group.triage, field)}
                for field in TRIAGE_FIELDS
                if field in changes and _value(before, field) != _value(group.triage, field)
            }
            if moved:
                record(
                    uow,
                    workspace,
                    self._caller,
                    AuditAction.FAILURE_TRIAGED,
                    project_key=group.project_key,
                    target_type="failure_group",
                    target_id=fingerprint,
                    changes=moved,
                )
            uow.commit()
        return group
