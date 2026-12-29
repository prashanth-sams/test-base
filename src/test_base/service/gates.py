"""Quality gates — judging a run by its project's gate, and keeping the gates.

The verdict is computed on read, every time it is asked for, from the results
as they are stored. Nothing about it is kept: a verdict saved when the run was
three shards in would still say *pending* after the fourth arrived, and one
saved before a gate was tightened would contradict the gate. Derived, it is
always the answer for the results and the rules as they are now — the same
reasoning that has counts folded from attempts rather than trusted.

Every read here opens a read-only unit of work, so a CI job polling a gate while
its shards are still publishing never queues in front of them.
"""

from __future__ import annotations

import uuid

from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from test_base.domain.access import AuditAction, Caller, Role
from test_base.domain.gates import (
    GateList,
    GateResult,
    GateRules,
    ProjectGate,
    default_rules,
    evaluate_gate,
)
from test_base.domain.models import Slug
from test_base.errors import NotFoundError, ValidationError
from test_base.logging import get_logger
from test_base.service.access import require_role
from test_base.service.audit import cli_caller, record
from test_base.service.runtime import AppContext

__all__ = ["GateService"]

logger = get_logger(__name__)

_PROJECT_KEY = TypeAdapter(Slug)


def project_key(value: str) -> str:
    """A project key from a URL or a command line, or a 422 that says why it is not one."""
    try:
        return str(_PROJECT_KEY.validate_python(value.strip()))
    except PydanticValidationError as exc:
        raise ValidationError(
            f"{value!r} is not a project key: it starts with a letter or a digit and may "
            "contain letters, digits, spaces and . _ -",
            detail={"project_key": value},
        ) from exc


def _rules(rules: GateRules) -> dict[str, object]:
    """A gate's rules as an audit entry keeps them: only the ones that are set."""
    dumped: dict[str, object] = rules.model_dump(mode="json", exclude_none=True)
    return dumped


class GateService:
    """Evaluate runs against their gates; read, set and remove projects' gates.

    A change to a gate is audited with the rules before and after
    (``gate.set``, ``gate.cleared``), in the change's own transaction.
    """

    def __init__(self, context: AppContext, caller: Caller | None = None) -> None:
        self._context = context
        self._caller = caller or cli_caller()

    def evaluate(self, run_id: uuid.UUID) -> GateResult:
        """The run's verdict against its project's gate — or the default gate."""
        workspace = self._context.workspace_id
        with self._context.uow_factory(read_only=True) as uow:
            detail = uow.runs.get_run_detail(run_id, comparison=False)
            if detail is None:
                raise NotFoundError(f"run {run_id} does not exist")
            stored = uow.gates.get(workspace, detail.run.project_key)
            rules = stored.rules if stored is not None else default_rules()
            comparison = uow.runs.compare_run(
                run_id, baseline_branch=rules.baseline_branch, finished_only=True
            )
        return evaluate_gate(
            detail,
            rules,
            comparison=comparison,
            source="project" if stored is not None else "default",
        )

    def gate(self, key: str) -> ProjectGate:
        """The gate a project's runs are judged by, whether or not it has one of its own."""
        key = project_key(key)
        with self._context.uow_factory(read_only=True) as uow:
            stored = uow.gates.get(self._context.workspace_id, key)
        return stored or ProjectGate(project_key=key, configured=False, rules=default_rules())

    def gates(self) -> GateList:
        """Every project with a gate of its own, and the default for the rest."""
        with self._context.uow_factory(read_only=True) as uow:
            return GateList(gates=uow.gates.list(self._context.workspace_id))

    def set_gate(self, key: str, rules: GateRules) -> ProjectGate:
        """Replace the project's gate with exactly ``rules``."""
        key = project_key(key)
        require_role(self._context, self._caller, Role.MAINTAIN, key)
        with self._context.uow_factory() as uow:
            before = uow.gates.get(self._context.workspace_id, key)
            stored = uow.gates.put(self._context.workspace_id, key, rules)
            record(
                uow,
                self._context.workspace_id,
                self._caller,
                AuditAction.GATE_SET,
                project_key=key,
                target_type="gate",
                target_id=key,
                changes={
                    "before": _rules(before.rules) if before is not None else None,
                    "after": _rules(stored.rules),
                },
            )
            uow.commit()
        logger.info("quality gate for %s set: %s", key, rules.model_dump(exclude_none=True))
        return stored

    def clear_gate(self, key: str) -> ProjectGate:
        """Remove the project's gate; it is judged by the default from now on."""
        key = project_key(key)
        require_role(self._context, self._caller, Role.MAINTAIN, key)
        with self._context.uow_factory() as uow:
            before = uow.gates.get(self._context.workspace_id, key)
            removed = uow.gates.delete(self._context.workspace_id, key)
            if removed and before is not None:
                record(
                    uow,
                    self._context.workspace_id,
                    self._caller,
                    AuditAction.GATE_CLEARED,
                    project_key=key,
                    target_type="gate",
                    target_id=key,
                    changes={"before": _rules(before.rules), "after": None},
                )
            uow.commit()
        if removed:
            logger.info("quality gate for %s removed; the default gate applies", key)
        return ProjectGate(project_key=key, configured=False, rules=default_rules())
