"""Failure groups — the distinct ways tests fail, and what people decided about them.

``GET /failures`` lists the groups that failed inside the window and filters
the rest of the dashboard uses, with their counts read from those runs.
``GET /failures/{fingerprint}`` is one group in full. ``PATCH`` records triage:
a status, an owner, an issue link, a note. Triage is a note on the failure,
never a change to the results — an ignored failure still fails its run.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query

from test_base.api.deps import Context, require_read, require_triage
from test_base.api.routes.queries import Filter
from test_base.api.schemas import TriageRequest
from test_base.domain.failures import TriageStatus
from test_base.domain.models import FailureGroupDetail, FailureGroupList, FailureGroupSummary
from test_base.errors import NotFoundError, ValidationError
from test_base.storage.failures import REGRESSED

router = APIRouter(tags=["failures"])

#: What `triage=` accepts: every stored status, plus `regressed`.
_TRIAGE_FILTERS = frozenset({*(status.value for status in TriageStatus), REGRESSED})


def _triage_filter(values: list[str] | None) -> list[str]:
    wanted: list[str] = []
    for value in values or []:
        wanted.extend(part.strip() for part in value.split(",") if part.strip())
    unknown = sorted(set(wanted) - _TRIAGE_FILTERS)
    if unknown:
        raise ValidationError(
            f"unknown triage filter {', '.join(unknown)}; use any of "
            f"{', '.join(sorted(_TRIAGE_FILTERS))}",
            detail={"triage": unknown},
        )
    return wanted


@router.get(
    "/failures",
    response_model=FailureGroupList,
    summary="Failure groups in the window",
    dependencies=[Depends(require_read)],
)
def list_failures(
    context: Context,
    run_filter: Filter,
    triage: Annotated[
        list[str] | None,
        Query(
            description="Triage statuses to include — untriaged, investigating, known, fixed, "
            "ignored, or regressed (fixed, and failing again). Repeat or comma-separate."
        ),
    ] = None,
    q: Annotated[
        str | None, Query(max_length=200, description="Search titles, owners and issue links.")
    ] = None,
    sort: Annotated[
        Literal["recent", "occurrences"],
        Query(description="recent: last seen first. occurrences: most failures first."),
    ] = "recent",
) -> FailureGroupList:
    wanted = _triage_filter(triage)
    with context.uow_factory(read_only=True) as uow:
        return uow.failures.list_groups(run_filter, triage=wanted, search=q, sort=sort)


@router.get(
    "/failures/{fingerprint}",
    response_model=FailureGroupDetail,
    summary="One failure group, with its tests and recent occurrences",
    dependencies=[Depends(require_read)],
    responses={404: {"description": "No such failure group."}},
)
def get_failure(context: Context, fingerprint: str, run_filter: Filter) -> FailureGroupDetail:
    with context.uow_factory(read_only=True) as uow:
        detail = uow.failures.get_group(fingerprint, run_filter)
    if detail is None:
        raise NotFoundError(f"failure group {fingerprint} does not exist")
    return detail


@router.patch(
    "/failures/{fingerprint}",
    response_model=FailureGroupSummary,
    summary="Triage a failure group",
    dependencies=[Depends(require_triage)],
    responses={404: {"description": "No such failure group."}},
)
def triage_failure(context: Context, fingerprint: str, body: TriageRequest) -> FailureGroupSummary:
    changes = {field: getattr(body, field) for field in body.model_fields_set}
    if not changes:
        raise ValidationError("nothing to change: send status, owner, issue_url or note")
    with context.uow_factory() as uow:
        group = uow.failures.triage(fingerprint, context.workspace_id, changes)
        if group is None:
            raise NotFoundError(f"failure group {fingerprint} does not exist")
        uow.commit()
    return group
