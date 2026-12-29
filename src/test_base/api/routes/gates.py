"""Quality gates — a run's verdict, and the gates verdicts are made by.

``GET /runs/{run_id}/gate`` is the question a pipeline asks before it lets a
change through: does this run meet its project's gate? It is a read, open to
whoever may read results, and it is safe to poll — the verdict says ``pending``
until the run has finished, and nothing is written by asking.

``/gates`` holds the gates themselves, one per project. Reading one is open to
every reader, because a check that fails should be able to say what it checked.
Changing one is not: ``PUT`` and ``DELETE`` need the ``maintain`` role on the
project, or ``admin`` (:func:`~test_base.api.deps.require_maintain`, ADR-0006
D7) — a role no publishing token can hold, since the token that publishes a
project's results must not be able to lower the bar they are judged by.

.. code-block:: shell

    curl -X PUT localhost:8000/api/v1/gates/payments-api \\
      -H "Authorization: Bearer $TEST_BASE_ADMIN_TOKEN" -H 'content-type: application/json' \\
      -d '{"max_newly_failing": 0, "min_pass_rate": 95, "baseline_branch": "main"}'

    curl -s localhost:8000/api/v1/runs/$RUN/gate | jq -r .verdict
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends

from test_base.api.deps import Context, CurrentCaller, require_maintain, require_read
from test_base.domain.gates import GateList, GateResult, GateRules, ProjectGate
from test_base.service.gates import GateService

router = APIRouter(tags=["gates"])


@router.get(
    "/runs/{run_id}/gate",
    response_model=GateResult,
    summary="A run's verdict against its project's quality gate",
    dependencies=[Depends(require_read)],
    responses={404: {"description": "No such run."}},
)
def evaluate_run(context: Context, run_id: uuid.UUID) -> GateResult:
    """``passed``, ``failed`` or ``pending``, with every condition behind it.

    Judged by the project's own gate, or by the default gate — nothing failed,
    and at least one test ran — when it has none. ``pending`` until the run has
    finished: a gate never passes a run that is still going.
    """
    return GateService(context).evaluate(run_id)


@router.get(
    "/gates",
    response_model=GateList,
    summary="Every project's quality gate",
    dependencies=[Depends(require_read)],
)
def list_gates(context: Context) -> GateList:
    return GateService(context).gates()


@router.get(
    "/gates/{project_key}",
    response_model=ProjectGate,
    summary="The quality gate a project's runs are judged by",
    dependencies=[Depends(require_read)],
)
def read_gate(context: Context, project_key: str) -> ProjectGate:
    """The project's own gate, or the default — `configured` says which."""
    return GateService(context).gate(project_key)


@router.put(
    "/gates/{project_key}",
    response_model=ProjectGate,
    summary="Set a project's quality gate",
    dependencies=[Depends(require_maintain)],
    responses={403: {"description": "The maintain role on the project is required."}},
)
def set_gate(
    context: Context, caller: CurrentCaller, project_key: str, body: GateRules
) -> ProjectGate:
    """Replace the project's gate with exactly these rules. A rule left out is not checked."""
    return GateService(context, caller).set_gate(project_key, body)


@router.delete(
    "/gates/{project_key}",
    response_model=ProjectGate,
    summary="Remove a project's quality gate",
    dependencies=[Depends(require_maintain)],
    responses={403: {"description": "The maintain role on the project is required."}},
)
def clear_gate(context: Context, caller: CurrentCaller, project_key: str) -> ProjectGate:
    """Judge the project by the default gate again. Removing a gate it does not have is not
    an error."""
    return GateService(context, caller).clear_gate(project_key)
