"""The audit log over HTTP (ADR-0006 D4 to D6).

``GET /audit`` pages through the whole log, newest first, for the ``admin``
role: filter by time, actor, action, project or target, and pass the answer's
``next_cursor`` back as ``before`` for the next page.

The history routes answer a narrower question — who touched *this* run, failure
group or gate — and are open to whoever may read the thing itself, because "who
marked this fixed" belongs on the failure's own panel:

.. code-block:: shell

    curl -s localhost:8000/api/v1/runs/$RUN/history | jq '.entries[] | [.action, .actor_name]'
    curl -s "localhost:8000/api/v1/audit?action=token.revoked&since=2026-11-01T00:00:00Z" \\
      -H "Authorization: Bearer $TEST_BASE_ADMIN_TOKEN"
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime

from test_base.api.deps import Context, require_admin, require_read
from test_base.domain.access import AuditPage
from test_base.service.audit import AuditFilter, AuditService
from test_base.service.gates import project_key as valid_project_key

router = APIRouter(tags=["audit"])


@router.get(
    "/audit",
    response_model=AuditPage,
    summary="Read the audit log",
    dependencies=[Depends(require_admin)],
    responses={403: {"description": "An administrator token is required."}},
)
def read_audit(
    context: Context,
    since: Annotated[AwareDatetime | None, Query(description="Entries at or after this.")] = None,
    until: Annotated[AwareDatetime | None, Query(description="Entries before this.")] = None,
    actor: Annotated[
        str | None, Query(description="A principal id (token:…, env:…, user:…) or a name.")
    ] = None,
    action: Annotated[
        list[str] | None, Query(description="run.opened, gate.set, token.revoked, … Repeatable.")
    ] = None,
    project: Annotated[str | None, Query(description="A project key.")] = None,
    target_type: Annotated[
        str | None, Query(description="run, failure_group, gate, token, grant, retention, audit.")
    ] = None,
    target_id: Annotated[str | None, Query()] = None,
    before: Annotated[
        int | None, Query(ge=1, description="The `next_cursor` of the previous page.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> AuditPage:
    return AuditService(context).page(
        AuditFilter(
            since=since,
            until=until,
            actor=actor,
            actions=[part for value in action or [] for part in value.split(",")],
            project_key=project,
            target_type=target_type,
            target_id=target_id,
            before=before,
            limit=limit,
        )
    )


@router.get(
    "/runs/{run_id}/history",
    response_model=AuditPage,
    summary="Who opened, published to and finished a run",
    dependencies=[Depends(require_read)],
)
def run_history(context: Context, run_id: uuid.UUID) -> AuditPage:
    return AuditService(context).history("run", str(run_id))


@router.get(
    "/failures/{fingerprint}/history",
    response_model=AuditPage,
    summary="Who triaged a failure group, and how",
    dependencies=[Depends(require_read)],
)
def failure_history(context: Context, fingerprint: str) -> AuditPage:
    return AuditService(context).history("failure_group", fingerprint)


@router.get(
    "/gates/{project_key}/history",
    response_model=AuditPage,
    summary="Who changed a project's quality gate, and from what",
    dependencies=[Depends(require_read)],
)
def gate_history(context: Context, project_key: str) -> AuditPage:
    return AuditService(context).history("gate", valid_project_key(project_key))
